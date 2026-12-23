"""HTTP routes for the mail surface (split out of api/app.py)."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

import logging
import json

from automailic import net_guard
from automailic.api import message_id_path  # noqa: F401 - registers the {…:message_id} path convertor
from automailic.api._constants import SYSTEM_MAILBOX_ID
from automailic.api._helpers import _decode_outbound_attachments, _public_origin, build_folder_tree
from automailic.api.visibility import ConversationVisibility  # Domain 14 — mailbox read visibility
from automailic.persistence.base import PersistenceNotFoundError  # Domain 14 — connection authority
from automailic.api.models import ConfirmConnectionRequest, MailFlagsRequest, MailForwardRequest, MailMoveRequest, MailReplyRequest, MailSendRequest, SsoCallbackRequest
from automailic.domain import AutomationMode, ConversationRecord, ConversationState
from automailic.email import (
    AuthorizationError,
    FolderExistsError,
    MessageListItem,
    OutboundMessage,
    ProtectedFolderError,
    is_system_folder_path,
)
from automailic.email_tools.recipients import reply_recipients
from automailic.events import ConversationCreatedPayload, EmailArchivedPayload, EmailDeletedPayload, EmailFlaggedPayload, EmailForwardedPayload, EmailMovedPayload, EmailSentPayload, EventSource, EventType, create_event, generate_event_id
from fastapi import HTTPException, Header, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

logger = logging.getLogger(__name__)


class MailMarkReadRequest(BaseModel):
    folder: str | None = Field(default=None, description="Mark every unread message in this folder read.")
    ids: list[str] = Field(default_factory=list, max_length=5000, description="Or just these provider ids.")
    read: bool = True


class MailFolderCreateRequest(BaseModel):
    name: str = Field(description="The new folder's name (one level: no '/').")
    parent_id: str | None = Field(default=None, description="Create it inside this folder (a folder-tree id).")


class MailFolderRenameRequest(BaseModel):
    name: str = Field(description="The folder's new name; it keeps its parent.")


def _folder_leaf(name: str) -> str:
    """A folder name one level deep: trimmed, not empty, no path separators or controls."""
    leaf = (name or "").strip()
    if not leaf or len(leaf) > 128:
        raise HTTPException(status_code=400, detail="a folder name needs 1 to 128 characters")
    if "/" in leaf or "\\" in leaf or any(ord(char) < 32 for char in leaf):
        raise HTTPException(status_code=400, detail="a folder name can't contain / or \\")
    return leaf


class MailPreviewsRequest(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=200, description="Provider message ids to preview.")


async def _restart_watch_if_connected(deps, resolved_tenant: str, mailbox_id: str, result: object) -> None:
    """After a successful (re)connection, bring the mailbox's ingest watch back to life.

    A watch that died on an expired token stays dead until restart; the user's fresh
    sign-in is exactly the moment to resume polling (and run the first-time backfill).
    Best-effort — never fails the sign-in response.
    """
    supervisor = getattr(deps, "mail_watch_supervisor", None)
    if supervisor is None or not isinstance(result, dict) or not result.get("ok"):
        return
    target = result.get("mailbox_id") or mailbox_id
    if not target or target == SYSTEM_MAILBOX_ID:
        return
    try:
        await supervisor.restart_mailbox(resolved_tenant, str(target))
        # Mailbox tools were hidden while the mailbox was unusable; make them reappear now
        # rather than after the readiness cache expires.
        from automailic.bootstrap import invalidate_tool_readiness

        invalidate_tool_readiness(resolved_tenant)
    except Exception:  # noqa: BLE001
        logger.exception("mail-watch: restart after sign-in failed for %s/%s", resolved_tenant, target)


def register(app, deps):
    # Domain 14 — a mail read needs mailbox visibility (visibility.require_mailbox_visible,
    # checked before any driver call); conversation summaries riding on mail payloads are
    # dropped when the caller may not see that conversation. Rule: automailic/api/visibility.py.
    visibility = ConversationVisibility(deps)

    async def _require_connection_authority(
        request: Request, tenant: str, mailbox_id: str, conversation_id: str | None
    ) -> None:
        """Managing a mailbox's connection (SSO tokens, the went-live check) needs live
        authority over the mailbox the setup service will actually touch — the system or an
        unknown id resolves to a real one, so check that one — and the chat to wake must be
        one the caller may act on. A no-op for the trusted host (no session)."""
        if not visibility.has_session(request):
            return
        try:
            target = await deps.runtime.setup_service._real_mailbox(
                tenant, None if mailbox_id == SYSTEM_MAILBOX_ID else mailbox_id
            )
        except PersistenceNotFoundError:
            target = None  # nothing to manage yet: the service answers "no_mailbox"
        if target is not None:
            await visibility.require_mailbox_authority(request, tenant, target)
        if conversation_id:
            await visibility.require_actionable(request, tenant, conversation_id)

    @app.get("/api/mail/mailboxes")
    async def list_mail_mailboxes(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        mailboxes = await deps.async_persistence.list_mailboxes(resolved_tenant_id)
        access = await visibility.access(request, resolved_tenant_id)
        # The tenant-level system mailbox stays listed: it hosts chats, not anyone's mail.
        mailboxes = [m for m in mailboxes if m.id == SYSTEM_MAILBOX_ID or access.can_see_mailbox(m.id)]
        payload = {
            "mailboxes": [
                {
                    "mailbox_id": mailbox.id,
                    "provider": mailbox.provider,
                    "address": mailbox.address,
                    "user_id": mailbox.user_id,
                    "configured": bool(mailbox.connection_config_ref or mailbox.settings.get("connection")),
                    # Connected through automailic.mailbox_connect ("google" | "microsoft").
                    "server_sign_in": mailbox.settings.get("server_sign_in"),
                }
                for mailbox in mailboxes
            ]
        }
        # "Sync now" (docs/mail-push.md): when each mailbox last synced and whether its mail
        # watch can sync ({last_synced_at, sync_status}), from the watch state — no provider call.
        supervisor = getattr(deps, "mail_watch_supervisor", None)
        if supervisor is not None:
            for row in payload["mailboxes"]:
                if row["mailbox_id"] != SYSTEM_MAILBOX_ID:
                    row.update(await supervisor.sync_summary(resolved_tenant_id, row["mailbox_id"]))
        return payload

    @app.post("/api/mail/{mailbox_id}/sync")
    async def sync_mail(
        mailbox_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Check this mailbox for new mail now — the inbox's Sync button (docs/mail-push.md).

        Pokes the mailbox's mail watch so it polls at once and waits briefly for that poll,
        never starting a second, concurrent one: concurrent calls share it, and a sync that
        finished a few seconds ago answers instead (the per-mailbox rate limit). New mail then
        reaches the UI the usual way. Seeing the mailbox is enough: a sync only fetches what
        the watch would fetch anyway. Returns ``{mailbox_id, status, new_messages, synced_at,
        error, coalesced}``; a problem is a ``status`` (``pending``, ``needs_sign_in``,
        ``error``, ``unsupported``), not an HTTP error.
        """
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        if mailbox.id == SYSTEM_MAILBOX_ID or mailbox.provider == "system" or mailbox.settings.get("system_mailbox"):
            raise HTTPException(status_code=404, detail="this mailbox has no mail to sync")
        from automailic.api.routes.connections import scrub_error  # noqa: PLC0415

        result = await deps.mail_watch_supervisor.sync_now(resolved_tenant_id, mailbox.id)
        return {
            "mailbox_id": mailbox.id,
            "status": result.get("status"),
            "new_messages": int(result.get("new_messages") or 0),
            "synced_at": result.get("synced_at"),
            "error": scrub_error(result.get("error")),
            "coalesced": bool(result.get("coalesced")),
        }

    @app.post("/api/mail/{mailbox_id}/healthcheck")
    async def mail_healthcheck(
        mailbox_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        return await deps.runtime.setup_service.healthcheck_mailbox(
            resolved_tenant_id,
            None if mailbox_id == SYSTEM_MAILBOX_ID else mailbox_id,
        )

    @app.post("/api/mail/{mailbox_id}/confirm-connection")
    async def mail_confirm_connection(
        mailbox_id: str,
        payload: ConfirmConnectionRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Heartbeat target: run a healthcheck and, on the configured→authorized rising
        edge, wake the agent in the given conversation to celebrate. Idempotent — the
        celebration fires once per elevation, so the UI can poll this freely."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await _require_connection_authority(request, resolved_tenant_id, mailbox_id, payload.conversation_id)
        result = await deps.runtime.setup_service.confirm_connection(
            resolved_tenant_id,
            None if mailbox_id == SYSTEM_MAILBOX_ID else mailbox_id,
            conversation_id=payload.conversation_id,
        )
        await _restart_watch_if_connected(deps, resolved_tenant_id, mailbox_id, result)
        return result

    @app.get("/api/mail/{mailbox_id}/sso-descriptor")
    async def mail_sso_descriptor(
        mailbox_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        descriptor = await deps.runtime.setup_service.sso_descriptor(
            resolved_tenant_id,
            None if mailbox_id == SYSTEM_MAILBOX_ID else mailbox_id,
        )
        # The redirect URI must match how the browser actually reached us (and what's
        # registered in Azure) — derive it from the request, not a hardcoded origin.
        descriptor["redirect_uri"] = _public_origin(request)
        return descriptor

    @app.post("/api/mail/{mailbox_id}/sso-callback")
    async def mail_sso_callback(
        mailbox_id: str,
        payload: SsoCallbackRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await _require_connection_authority(request, resolved_tenant_id, mailbox_id, payload.conversation_id)
        result = await deps.runtime.setup_service.complete_sso(
            resolved_tenant_id,
            None if mailbox_id == SYSTEM_MAILBOX_ID else mailbox_id,
            access_token=payload.access_token,
            expires_at=payload.expires_at,
            account_username=payload.account_username,
            conversation_id=payload.conversation_id,
        )
        await _restart_watch_if_connected(deps, resolved_tenant_id, mailbox_id, result)
        return result

    @app.post("/api/mail/webhooks/graph")
    async def graph_webhook(request: Request):
        """Microsoft Graph change-notification receiver (WS-MW).

        Two flows: (1) subscription validation — Graph calls with a
        ``validationToken`` query param that must be echoed verbatim as
        ``text/plain`` within seconds; (2) change notifications — a JSON body of
        ``{value: [{subscriptionId, clientState, resourceData:{id}}...]}``. We
        resolve the owning mailbox from the subscription id, let the driver
        authenticate (clientState) and extract changed ids, then ingest them.
        """
        validation_token = request.query_params.get("validationToken")
        if validation_token is not None:
            return PlainTextResponse(validation_token)

        body = await request.body()
        try:
            envelope = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return JSONResponse(status_code=202, content={"status": "ignored"})
        notifications = envelope.get("value") or []
        subscription_id = next(
            (n.get("subscriptionId") for n in notifications if n.get("subscriptionId")),
            None,
        )
        if subscription_id is None:
            return JSONResponse(status_code=202, content={"status": "ignored"})

        resolved = await deps.mail_watch_supervisor.find_mailbox_by_subscription(subscription_id)
        if resolved is None:
            # Unknown subscription (stale, or belongs to another instance) — ack so
            # Graph doesn't retry-storm, but do nothing.
            return JSONResponse(status_code=202, content={"status": "unknown_subscription"})
        tenant_id, mailbox_id = resolved
        driver = await deps.get_mailbox_driver(tenant_id, mailbox_id)
        headers = {key: value for key, value in request.headers.items()}
        parsed = await driver.parse_webhook(headers, body)
        if not parsed.verified:
            return JSONResponse(
                status_code=403,
                content={"error": {"code": "webhook_unverified", "message": "clientState mismatch"}},
            )
        if parsed.changed_message_ids:
            for provider_message_id in parsed.changed_message_ids:
                await deps.mail_watch_supervisor.ingest_provider_message(
                    tenant_id, mailbox_id, provider_message_id
                )
        else:
            # Notification with no explicit ids ("something changed") — drain the feed.
            await deps.mail_watch_supervisor.drain(tenant_id, mailbox_id)
        return JSONResponse(status_code=202, content={"status": "accepted"})

    @app.post("/api/mail/webhooks/gmail")
    async def gmail_webhook(request: Request):
        """Gmail Pub/Sub push receiver — not implemented this phase (WS-E stub)."""
        return JSONResponse(
            status_code=501,
            content={"error": {"code": "not_implemented", "message": "Gmail webhook not implemented"}},
        )

    @app.get("/api/mail/{mailbox_id}/folders")
    async def list_mail_folders(
        mailbox_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        counts: bool = Query(default=True, description="False: the tree at once, without per-folder counts"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        folders = await driver.list_folders(mailbox_id)
        # Labels/categories are optional metadata and live behind a *different*
        # permission than folders (Graph categories need MailboxSettings.Read, which a
        # mail-scoped token may lack). A categories permission gap must not break folder
        # browsing, so degrade to no labels rather than failing the whole request.
        try:
            labels = await driver.list_labels(mailbox_id)
        except AuthorizationError:
            labels = []
        # WS1 (US-UMT-F01): prefer a driver-reported tree (real unread/total) when
        # the provider supports it; otherwise derive the hierarchy from folder
        # paths with null counts (never fabricate counts). Back-compat: keep the
        # flat folders/labels arrays for the frontend migration window.
        if hasattr(driver, "list_folder_tree"):
            raw_tree = await driver.list_folder_tree(mailbox_id)
            tree = [node.model_dump(mode="json") if hasattr(node, "model_dump") else node for node in raw_tree]
        else:
            tree = build_folder_tree(folders)
            if counts and hasattr(driver, "folder_counts"):
                # IMAP: real unread/total per folder from STATUS — one per folder, seconds on
                # a big mailbox, so on the bulk connection where it can't hold up the list.
                from automailic.mail_catalog import bulk_driver  # noqa: PLC0415

                try:
                    counter = await bulk_driver(deps.get_runtime(request).driver_manager, resolved_tenant_id, mailbox_id)
                    found_counts = await counter.folder_counts(mailbox_id)
                except Exception:  # noqa: BLE001 - counts are optional; never break folder browsing
                    found_counts = {}

                def fill(nodes: list[dict[str, object]]) -> None:
                    for node in nodes:
                        found = found_counts.get(str(node["id"]))
                        if found:
                            node["unread"], node["total"] = found.get("unread"), found.get("total")
                        fill(node.get("children") or [])  # type: ignore[arg-type]

                fill(tree)
        return {
            "mailbox_id": mailbox_id,
            "tree": tree,
            "folders": folders,
            "labels": labels,
        }

    # --- Folder management: create, rename, delete. Folder ids are the folder tree's (Graph
    # folder ids, IMAP/local paths, Gmail label names). The provider's system folders
    # (Inbox, Sent, Trash...) are refused here by name and again by each driver precisely.

    async def _folder_paths(driver: Any, mailbox_id: str) -> dict[str, str]:
        """Folder-tree id -> path ("Projects/2026") for every folder in the mailbox."""
        if not hasattr(driver, "list_folder_tree"):
            return {name: name for name in await driver.list_folders(mailbox_id)}
        paths: dict[str, str] = {}

        def walk(nodes: list[Any], parent: str) -> None:
            for node in nodes:
                path = f"{parent}/{node.name}" if parent else node.name
                paths[node.id] = path
                walk(list(node.children or []), path)

        walk(await driver.list_folder_tree(mailbox_id), "")
        return paths

    async def _folder_driver(request: Request, resolved_tenant_id: str, mailbox_id: str) -> Any:
        """The mailbox's driver, once the caller may change that mailbox."""
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        deps._require_mailbox_access(request, mailbox_id)
        return await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)

    def _refuse_system_folder(path: str, verb: str) -> None:
        if is_system_folder_path(path):
            raise HTTPException(status_code=400, detail=f"{path!r} is a system folder and can't be {verb}")

    def _refuse_system_name(name: str) -> None:
        """A new top-level folder can't take a system folder's name: it would shadow (or
        collide with) the real one."""
        if is_system_folder_path(name):
            raise HTTPException(status_code=400, detail=f"{name!r} is the name of a system folder; choose another name")

    async def _folder_call(call: Any) -> Any:
        """Run a driver folder call, turning its refusals into answers the UI can show."""
        try:
            return await call
        except ProtectedFolderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FolderExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def _folders_changed(request: Request, tenant_id: str, mailbox_id: str, gone: str | None, *changed: str) -> None:
        """Tell the mail index and watching clients: ``gone`` no longer exists (renamed or
        deleted), and ``changed`` folders did."""
        index = getattr(deps.get_runtime(request), "mail_catalog_service", None)
        if index is None:
            return
        if gone:
            index.forget_folder(tenant_id, mailbox_id, gone)
        index.note_changed(tenant_id, mailbox_id, [name for name in (gone, *changed) if name])

    @app.post("/api/mail/{mailbox_id}/folders")
    async def create_mail_folder(
        mailbox_id: str,
        payload: MailFolderCreateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        driver = await _folder_driver(request, resolved_tenant_id, mailbox_id)
        leaf = _folder_leaf(payload.name)
        parent_id = payload.parent_id or None
        if parent_id is None:
            _refuse_system_name(leaf)
        folder_id = await _folder_call(driver.create_folder(mailbox_id, leaf, parent_id))
        _folders_changed(request, resolved_tenant_id, mailbox_id, None, str(folder_id))
        return {"mailbox_id": mailbox_id, "folder_id": folder_id, "name": leaf, "parent_id": parent_id}

    @app.patch("/api/mail/{mailbox_id}/folders/{folder_id:path}")
    async def rename_mail_folder(
        mailbox_id: str,
        folder_id: str,
        payload: MailFolderRenameRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        driver = await _folder_driver(request, resolved_tenant_id, mailbox_id)
        leaf = _folder_leaf(payload.name)
        path = (await _folder_paths(driver, mailbox_id)).get(folder_id, folder_id)
        _refuse_system_folder(path, "renamed")
        if "/" not in path:
            _refuse_system_name(leaf)
        new_id = await _folder_call(driver.rename_folder(mailbox_id, folder_id, leaf))
        new_id = str(new_id or folder_id)
        _folders_changed(request, resolved_tenant_id, mailbox_id, folder_id if new_id != folder_id else None, new_id)
        return {"mailbox_id": mailbox_id, "folder_id": new_id, "previous_folder_id": folder_id, "name": leaf}

    @app.delete("/api/mail/{mailbox_id}/folders/{folder_id:path}")
    async def delete_mail_folder(
        mailbox_id: str,
        folder_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Delete a folder and its subfolders. What happens to the mail inside is the
        provider's: IMAP servers delete it for good, Outlook moves the folder to Deleted
        Items, Gmail only removes the label, the local sandbox moves it to Deleted."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        driver = await _folder_driver(request, resolved_tenant_id, mailbox_id)
        path = (await _folder_paths(driver, mailbox_id)).get(folder_id, folder_id)
        _refuse_system_folder(path, "deleted")
        await _folder_call(driver.delete_folder(mailbox_id, folder_id))
        _folders_changed(request, resolved_tenant_id, mailbox_id, folder_id)
        return {"mailbox_id": mailbox_id, "folder_id": folder_id, "deleted": True}

    @app.post("/api/mail/{mailbox_id}/send")
    async def send_mail(
        mailbox_id: str,
        payload: MailSendRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        outbound = OutboundMessage(
            to=payload.to,
            cc=payload.cc,
            bcc=payload.bcc,
            subject=payload.subject,
            text_body=payload.body,
            html_body=payload.body_html,
            attachments=_decode_outbound_attachments(payload.attachments),
        )
        message_id = await driver.send_message(mailbox_id, outbound)
        # A brand-new compose starts a new thread conversation.
        conversation_id = generate_event_id()
        conversation = ConversationRecord(
            id=conversation_id,
            tenant_id=resolved_tenant_id,
            mailbox_id=mailbox.id,
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id=message_id,
            subject=payload.subject,
            participants=list(payload.to),
            labels=[],
            metadata={"conversation_type": "general"},
        )
        await deps.async_persistence.upsert_conversation(conversation)
        await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.CONVERSATION_CREATED,
                EventSource(kind="user", identity=deps._actor_id(request, mailbox)),
                ConversationCreatedPayload(
                    conversation_type="general",
                    initial_message_id=message_id,
                    mailbox_id=mailbox.id,
                    automation_mode=conversation.automation_mode,
                ),
            ),
            dispatch_wake=False,
        )
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_SENT,
            EmailSentPayload(
                message_id=message_id,
                to=list(payload.to),
                cc=list(payload.cc),
                bcc=list(payload.bcc),
                subject=payload.subject,
                body_preview=(payload.body or "")[:200],
                sent_by=deps._actor_id(request, mailbox),
            ),
            deps._actor_id(request, mailbox),
        )
        return {
            "message_id": message_id,
            "conversation_id": conversation_id,
            "event": event.model_dump(mode="json"),
        }

    @app.post("/api/mail/{mailbox_id}/reply")
    async def reply_mail(
        mailbox_id: str,
        payload: MailReplyRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        original = await driver.get_message(mailbox_id, payload.in_reply_to_message_id)
        recipients = payload.to or [original.raw_headers.get("From", "")]
        recipients = [address for address in recipients if address]
        subject = payload.subject or original.raw_headers.get("Subject", "")
        if subject and not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        outbound = OutboundMessage(
            to=recipients,
            cc=payload.cc,
            bcc=payload.bcc,
            subject=subject,
            text_body=payload.body,
            html_body=payload.body_html,
            in_reply_to=original.message_id,
            attachments=_decode_outbound_attachments(payload.attachments),
        )
        sent_message_id = await driver.send_reply(mailbox_id, payload.in_reply_to_message_id, outbound)
        conversation, _, _ = await deps.get_or_materialize_conversation(
            resolved_tenant_id, mailbox_id, payload.in_reply_to_message_id, raw_message=original
        )
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_SENT,
            EmailSentPayload(
                message_id=sent_message_id,
                in_reply_to=original.message_id,
                to=list(recipients),
                cc=list(payload.cc),
                bcc=list(payload.bcc),
                subject=subject,
                body_preview=(payload.body or "")[:200],
                sent_by=deps._actor_id(request, mailbox),
            ),
            deps._actor_id(request, mailbox),
        )
        return {
            "message_id": sent_message_id,
            "conversation_id": conversation.id,
            "event": event.model_dump(mode="json"),
        }

    @app.post("/api/mail/{mailbox_id}/forward")
    async def forward_mail(
        mailbox_id: str,
        payload: MailForwardRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        from automailic.email_tools import (
            build_forward_html,
            build_forward_text,
            join_text_sections,
            merge_html_sections,
            resolve_forwarded_attachments,
            text_to_html,
        )

        original = await driver.get_message(mailbox_id, payload.original_message_id)
        subject = original.raw_headers.get("Subject", "")
        if subject and not subject.lower().startswith("fwd:"):
            subject = f"Fwd: {subject}"
        # Append the quoted original (headers + body) below the user's note, and carry the
        # original's attachments — same as the agent's forward, so the recipient sees the
        # forwarded content (was a Domain 05 gap: the endpoint referenced but didn't quote).
        note_text = payload.body_prepended or ""
        combined_text = join_text_sections(note_text, build_forward_text(original))
        combined_html = merge_html_sections(text_to_html(note_text), build_forward_html(original))
        forwarded_files = await resolve_forwarded_attachments(
            driver, mailbox_id, payload.original_message_id, original
        )
        outbound = OutboundMessage(
            to=payload.to,
            cc=payload.cc,
            subject=subject,
            text_body=combined_text,
            html_body=combined_html,
            references=[original.message_id] if original.message_id else [],
            attachments=[*_decode_outbound_attachments(payload.attachments), *forwarded_files],
        )
        message_id = await driver.send_message(mailbox_id, outbound)
        conversation, _, _ = await deps.get_or_materialize_conversation(
            resolved_tenant_id, mailbox_id, payload.original_message_id, raw_message=original
        )
        await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_SENT,
            EmailSentPayload(
                message_id=message_id,
                to=list(payload.to),
                cc=list(payload.cc),
                subject=subject,
                body_preview=(payload.body_prepended or "")[:200],
                sent_by=deps._actor_id(request, mailbox),
            ),
            deps._actor_id(request, mailbox),
        )
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_FORWARDED,
            EmailForwardedPayload(
                original_message_id=original.message_id,
                new_message_id=message_id,
                to=list(payload.to),
                body_prepended=payload.body_prepended or None,
                forwarded_by=deps._actor_id(request, mailbox),
            ),
            deps._actor_id(request, mailbox),
        )
        return {
            "message_id": message_id,
            "conversation_id": conversation.id,
            "event": event.model_dump(mode="json"),
        }

    @app.post("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/archive")
    async def archive_mail(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        original = await driver.get_message(mailbox_id, provider_message_id)
        from_folder = original.folders[0] if original.folders else "INBOX"
        moved_to = await driver.archive_message(mailbox_id, provider_message_id)
        conversation, _, _ = await deps.get_or_materialize_conversation(
            resolved_tenant_id, mailbox_id, provider_message_id, raw_message=original
        )
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_ARCHIVED,
            EmailArchivedPayload(message_id=original.message_id, from_folder=from_folder),
            deps._actor_id(request, mailbox),
        )
        return {
            "message_id": original.message_id,
            # Where the message is now (its id can change on a move), for an undo; None
            # when the provider didn't say or the message is gone.
            "provider_message_id": moved_to if isinstance(moved_to, str) else None,
            "conversation_id": conversation.id,
            "event": event.model_dump(mode="json"),
        }

    @app.post("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/trash")
    async def trash_mail(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        permanent: bool = Query(default=False),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        original = await driver.get_message(mailbox_id, provider_message_id)
        conversation, _, _ = await deps.get_or_materialize_conversation(
            resolved_tenant_id, mailbox_id, provider_message_id, raw_message=original
        )
        moved_to = await driver.delete_message(mailbox_id, provider_message_id, permanent=permanent)
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_DELETED,
            EmailDeletedPayload(message_id=original.message_id, permanent=permanent),
            deps._actor_id(request, mailbox),
        )
        return {
            "message_id": original.message_id,
            # Where the message is now (its id can change on a move), for an undo; None
            # when the provider didn't say or the message is gone.
            "provider_message_id": moved_to if isinstance(moved_to, str) else None,
            "conversation_id": conversation.id,
            "event": event.model_dump(mode="json"),
        }

    @app.post("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/flags")
    async def flag_mail(
        mailbox_id: str,
        provider_message_id: str,
        payload: MailFlagsRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        original = await driver.get_message(mailbox_id, provider_message_id)
        previous_flags = await driver.get_flags(mailbox_id, provider_message_id)
        await driver.set_flags(mailbox_id, provider_message_id, payload.flags)
        updated_flags = await driver.get_flags(mailbox_id, provider_message_id)
        await _index_flags(request, resolved_tenant_id, mailbox_id, [provider_message_id], updated_flags)
        conversation, _, _ = await deps.get_or_materialize_conversation(
            resolved_tenant_id, mailbox_id, provider_message_id, raw_message=original
        )
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_FLAGGED,
            EmailFlaggedPayload(
                message_id=original.message_id,
                flags_set=updated_flags,
                previous_flags=previous_flags,
            ),
            deps._actor_id(request, mailbox),
        )
        return {
            "message_id": original.message_id,
            "conversation_id": conversation.id,
            "flags": updated_flags,
            "event": event.model_dump(mode="json"),
        }

    @app.post("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/move")
    async def move_mail(
        mailbox_id: str,
        provider_message_id: str,
        payload: MailMoveRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        original = await driver.get_message(mailbox_id, provider_message_id)
        from_folder = original.folders[0] if original.folders else "INBOX"
        moved_to = await driver.move_message(mailbox_id, provider_message_id, payload.folder)
        index = getattr(deps.get_runtime(request), "mail_catalog_service", None)
        if index is not None:
            # Both folders' lists change: sync them now rather than at the next round.
            index.request_sync(resolved_tenant_id, mailbox_id, _folder_of(provider_message_id))
            index.request_sync(resolved_tenant_id, mailbox_id, payload.folder)
        conversation, _, _ = await deps.get_or_materialize_conversation(
            resolved_tenant_id, mailbox_id, provider_message_id, raw_message=original
        )
        event = await deps._append_manual_event(
            resolved_tenant_id,
            conversation,
            EventType.EMAIL_MOVED,
            EmailMovedPayload(
                message_id=original.message_id,
                from_folder=from_folder,
                to_folder=payload.folder,
            ),
            deps._actor_id(request, mailbox),
        )
        return {
            "message_id": original.message_id,
            # Where the message is now (its id can change on a move), for an undo; None
            # when the provider didn't say or the message is gone.
            "provider_message_id": moved_to if isinstance(moved_to, str) else None,
            "conversation_id": conversation.id,
            "event": event.model_dump(mode="json"),
        }

    async def _index_flags(
        request: Request, resolved_tenant_id: str, mailbox_id: str, ids: list[str], flags: dict[str, Any]
    ) -> None:
        """Mirror a flag change made here into the index, so lists show it at once."""
        catalog = _preview_catalog(request)
        if catalog is None:
            return
        if "read" in flags:
            await asyncio.to_thread(catalog.set_read, resolved_tenant_id, mailbox_id, ids, bool(flags["read"]))
        if "starred" in flags:
            await asyncio.to_thread(catalog.set_flagged, resolved_tenant_id, mailbox_id, ids, bool(flags["starred"]))
        _note_index_change(request, resolved_tenant_id, mailbox_id, ids)

    def _note_index_change(request: Request, resolved_tenant_id: str, mailbox_id: str, ids: list[str]) -> None:
        """Tell clients watching for changes (other tabs, other devices) which folders moved."""
        index = getattr(deps.get_runtime(request), "mail_catalog_service", None)
        if index is not None and ids:
            index.note_changed(resolved_tenant_id, mailbox_id, sorted({_folder_of(pid) for pid in ids}))

    def _folder_of(provider_message_id: str) -> str:
        """The folder in an IMAP ``folder:uid`` provider id; INBOX for other providers' ids."""
        folder, _, uid = provider_message_id.rpartition(":")
        return folder if folder and uid.isdigit() else "INBOX"

    def _index_offset(cursor: str | None) -> int | None:
        """Offset of an index page cursor (``o:<n>``); 0 for the first page; None for a
        mail-server cursor, which keeps paging on the server."""
        if not cursor:
            return 0
        if cursor.startswith("o:") and cursor[2:].isdigit():
            return int(cursor[2:])
        return None

    def _shows(row: MessageListItem, show: list[str]) -> bool:
        """Whether a listed row passes every ``show`` word (unread, read, flagged,
        unflagged). A flag the provider didn't report never hides the row."""
        flags = row.flags or {}
        wanted = {"unread": ("read", False), "read": ("read", True), "flagged": ("starred", True), "unflagged": ("starred", False)}
        return all(flags.get(wanted[word][0], wanted[word][1]) == wanted[word][1] for word in show)

    def _index_item(row: dict[str, Any]) -> MessageListItem:
        received = row.get("received")
        if received:
            when = datetime.fromtimestamp(float(received), tz=timezone.utc)
        elif row.get("date"):
            when = datetime.fromisoformat(str(row["date"]))
        else:
            when = datetime.now(timezone.utc)
        return MessageListItem(
            provider_message_id=row["provider_message_id"],
            from_address=row.get("from_address") or "",
            from_name=row.get("from_name"),
            subject=row.get("subject") or "",
            date=when,
            message_id=row.get("message_id"),
            flags={"read": bool(row.get("read")), "starred": bool(row.get("flagged"))},
        )

    def _preview_catalog(request: Request) -> Any:
        service = getattr(deps.get_runtime(request), "mail_catalog_service", None)
        return getattr(service, "catalog", None)

    async def _attach_stored_previews(
        request: Request, resolved_tenant_id: str, mailbox_id: str, messages: list[dict[str, object]]
    ) -> None:
        """Fill list rows from the local preview store. A row with nothing to show (no stored
        preview, summary or brief) is marked ``preview_pending``; the client asks
        ``POST .../previews`` for those and fills them in as they stream back."""
        catalog = _preview_catalog(request)
        missing = [m for m in messages if not (m.get("snippet") or m.get("summary") or m.get("brief"))]
        stored: dict[str, dict[str, object]] = {}
        if catalog is not None and missing:
            keys = [str(m.get("message_id") or m.get("provider_message_id")) for m in missing]
            stored = await asyncio.to_thread(catalog.previews, resolved_tenant_id, mailbox_id, keys)
        for message in missing:
            found = stored.get(str(message.get("message_id") or message.get("provider_message_id")))
            if found is None:
                message["preview_pending"] = catalog is not None
                continue
            message["snippet"] = found.get("snippet")
            count = int(found.get("attachment_count") or 0)
            message["attachment_count"] = count
            message["has_attachments"] = count > 0

    @app.post("/api/mail/{mailbox_id}/previews")
    async def stream_mail_previews(
        mailbox_id: str,
        payload: MailPreviewsRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> StreamingResponse:
        """Previews for list rows, streamed as NDJSON (one line per message) as they are read:
        the first part of each message on the mailbox's bulk connection (so the list and open
        mail aren't kept waiting), stored locally by Message-ID and never fetched again."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        catalog = _preview_catalog(request)
        from automailic.mail_catalog import bulk_driver  # noqa: PLC0415

        driver = await bulk_driver(deps.get_runtime(request).driver_manager, resolved_tenant_id, mailbox_id)
        if not hasattr(driver, "preview_messages"):
            raise HTTPException(status_code=404, detail="this mailbox's provider lists previews itself")
        ids = list(dict.fromkeys(payload.ids))[:200]

        async def lines():
            for start in range(0, len(ids), 10):
                chunk = ids[start : start + 10]
                try:
                    previews = await driver.preview_messages(mailbox_id, chunk)
                except Exception:  # noqa: BLE001 - one bad batch must not end the stream
                    logger.warning("previews for %s failed", chunk, exc_info=True)
                    previews = [{"provider_message_id": pid, "snippet": None, "failed": True} for pid in chunk]
                if catalog is not None:
                    await asyncio.to_thread(
                        catalog.put_previews, resolved_tenant_id, mailbox_id, [p for p in previews if not p.get("failed")]
                    )
                for preview in previews:
                    yield json.dumps(preview) + "\n"

        return StreamingResponse(lines(), media_type="application/x-ndjson")

    @app.post("/api/mail/{mailbox_id}/mark-read")
    async def mark_mail_read(
        mailbox_id: str,
        payload: MailMarkReadRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Mark many messages read (or unread) at once: a whole folder's unread mail, or a
        list of ids. Quick triage chrome like the single-message flags patch: no card."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        from automailic.mail_catalog import bulk_driver  # noqa: PLC0415

        driver = await bulk_driver(deps.get_runtime(request).driver_manager, resolved_tenant_id, mailbox_id)
        if payload.folder and not payload.ids:
            if not payload.read or not hasattr(driver, "mark_folder_read"):
                raise HTTPException(status_code=400, detail="marking a whole folder works for read, on IMAP mailboxes")
            ids = await driver.mark_folder_read(mailbox_id, payload.folder)
        elif payload.ids and hasattr(driver, "set_flags_bulk"):
            ids = list(dict.fromkeys(payload.ids))
            await driver.set_flags_bulk(mailbox_id, ids, {"read": payload.read})
        elif payload.ids:
            ids = list(dict.fromkeys(payload.ids))
            for provider_message_id in ids:
                await driver.set_flags(mailbox_id, provider_message_id, {"read": payload.read})
        else:
            raise HTTPException(status_code=400, detail="give a folder or ids")
        catalog = _preview_catalog(request)
        if catalog is not None and ids:
            await asyncio.to_thread(catalog.set_read, resolved_tenant_id, mailbox_id, ids, payload.read)
            _note_index_change(request, resolved_tenant_id, mailbox_id, ids)
        return {"mailbox_id": mailbox_id, "count": len(ids), "read": payload.read}

    @app.get("/api/mail/{mailbox_id}/messages")
    async def list_mail_messages(
        mailbox_id: str,
        request: Request,
        response: Response,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        folder: str | None = Query(default=None),
        q: str | None = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        sort: Literal["date_desc", "date_asc", "unread_first", "flagged_first"] = Query(default="date_desc"),
        cursor: str | None = Query(default=None),
        show: str | None = Query(
            default=None, description="Comma list, all must hold: unread, read, flagged, unflagged"
        ),
        hide_tags: str | None = Query(default=None, description="Comma list of tags whose mail is left out"),
        fresh: bool = Query(default=False, description="Sync the folder's index with the server first"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        q = " ".join((q or "").split()) or None  # a blank search box lists the folder
        listing_started = time.perf_counter()
        next_cursor: str | None = None
        total: int | None = None
        shown: str | None = None
        source = "server"
        show_words = [t for t in (show or "").split(",") if t in {"unread", "read", "flagged", "unflagged"}]
        index = getattr(deps.get_runtime(request), "mail_catalog_service", None)
        index_offset = _index_offset(cursor)
        indexed = None
        if not q and index is not None and hasattr(driver, "folder_counts") and index_offset is not None:
            # The folder from our own index (kept in sync in the background); the mail
            # server only for folders not indexed yet.
            if fresh:
                try:
                    await index.sync_folder(resolved_tenant_id, mailbox_id, folder or "INBOX")
                except Exception:  # noqa: BLE001 - serve what the index has
                    logger.warning("index sync before listing failed", exc_info=True)
            indexed = await index.page(
                resolved_tenant_id, mailbox_id, folder or "INBOX", sort=sort, show=show_words,
                offset=index_offset, limit=page_size,
            )

        async def index_page(offset: int) -> tuple[list[Any], str | None, int]:
            found = await index.page(
                resolved_tenant_id, mailbox_id, folder or "INBOX", sort=sort, show=show_words, offset=offset, limit=page_size
            ) or ([], 0)
            rows_found, count = found
            end = offset + len(rows_found)
            return [_index_item(row) for row in rows_found], (f"o:{end}" if end < count else None), count

        if indexed is not None:
            source = "index"
            rows = [_index_item(row) for row in indexed[0]]
            total = indexed[1]
            end = index_offset + len(rows)
            next_cursor = f"o:{end}" if end < total else None
        elif q and hasattr(driver, "search_messages_page"):
            # Keyword search in the open folder, newest first, a page at a time. Read/flag
            # filters apply to each page's rows (the provider's search can't take them).
            source = "search"
            rows, next_cursor, total = await driver.search_messages_page(
                mailbox_id, q, folder=folder, page_cursor=cursor, page_size=page_size
            )
            if show_words:
                rows = [row for row in rows if _shows(row, show_words)]
                total = None
        elif q:
            rows = await driver.search_messages(mailbox_id, q, folder=folder)
            if show_words:
                rows = [row for row in rows if _shows(row, show_words)]
        elif hasattr(driver, "folder_counts") and hasattr(driver, "list_messages_page"):
            # IMAP: date-ordered pages with every sort and filter, plus the match count.
            shown = ",".join(t for t in (show or "").split(",") if t in {"unread", "read", "flagged", "unflagged"}) or None
            rows, next_cursor, total = await driver.list_messages_page(
                mailbox_id, folder=folder, page_cursor=cursor, page_size=page_size, sort=sort, show=shown,
                with_bodies=False,
            )
        elif hasattr(driver, "list_messages_page"):
            # Other drivers order by date only; an unread/flagged-first request stays newest first.
            rows, next_cursor = await driver.list_messages_page(
                mailbox_id, folder=folder, page_cursor=cursor, page_size=page_size,
                sort="date_asc" if sort == "date_asc" else "date_desc",
            )
        else:
            rows = await driver.list_messages(
                mailbox_id, folder=folder, page_size=page_size, sort="date_asc" if sort == "date_asc" else "date_desc"
            )
        listed = time.perf_counter()
        hidden = {tag.strip() for tag in (hide_tags or "").split(",") if tag.strip()}
        messages: list[dict[str, object]] = []
        pages = 0
        while True:
            for row in rows:
                item = await deps.summarize_message_list_item(resolved_tenant_id, mailbox_id, row)
                if hidden and hidden.intersection(item.get("tags") or []):
                    continue
                item["conversation"] = await visibility.visible_summary(request, resolved_tenant_id, item.get("conversation"))
                messages.append(item)
            pages += 1
            # Tags live with our stored copy, not on the server, so hidden mail is dropped
            # here; keep reading pages (a few at most) so a page doesn't come back short.
            if not hidden or not next_cursor or len(messages) >= page_size or pages >= 5 or q:
                break
            if source == "index":
                rows, next_cursor, _ = await index_page(_index_offset(next_cursor) or 0)
            elif hasattr(driver, "folder_counts"):
                rows, next_cursor, _ = await driver.list_messages_page(
                    mailbox_id, folder=folder, page_cursor=next_cursor, page_size=page_size, sort=sort, show=shown,
                    with_bodies=False,
                )
            else:
                rows, next_cursor = await driver.list_messages_page(
                    mailbox_id, folder=folder, page_cursor=next_cursor, page_size=page_size,
                    sort="date_asc" if sort == "date_asc" else "date_desc",
                )
        await _attach_stored_previews(request, resolved_tenant_id, mailbox_id, messages)
        # Where the time went (visible in the browser's network panel): the provider listing
        # (with the IMAP fetch and parse inside it), and the per-row stored-copy lookups.
        timing = [f'{source};dur={(listed - listing_started) * 1000:.0f}']
        detail = getattr(getattr(driver, "sync_driver", None), "last_list_timing", None)
        if isinstance(detail, dict):
            timing.append(f"imap;dur={detail.get('imap_fetch', 0) * 1000:.0f}")
            timing.append(f"parse;dur={detail.get('parse', 0) * 1000:.0f}")
            timing.append(f'bodies;desc="{int(detail.get("body_bytes", 0))} bytes"')
        timing.append(f"rows;dur={(time.perf_counter() - listed) * 1000:.0f}")
        response.headers["Server-Timing"] = ", ".join(timing)
        return {
            "mailbox_id": mailbox_id,
            "messages": messages,
            "next_cursor": next_cursor,
            "total": total,
        }

    @app.get("/api/mail/{mailbox_id}/changes")
    async def mail_changes(
        mailbox_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        since: str | None = Query(default=None, description="The cursor from the last call; omit on the first"),
        wait: float = Query(default=0.0, ge=0.0, le=30.0, description="Seconds to hold the request open for a change"),
    ) -> dict[str, object]:
        """Which folders changed since ``since``: a long poll the UI keeps open so open lists
        and cached folders refresh when mail arrives, moves or changes state anywhere
        (another device, a program, the agent). ``reset``: reload everything."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        index = getattr(deps.get_runtime(request), "mail_catalog_service", None)
        if index is None:
            return {"cursor": None, "folders": [], "reset": False}
        return await index.changes_since(resolved_tenant_id, mailbox_id, since, wait=wait)

    @app.get("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/body")
    async def get_mail_message_body(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        response: Response,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        body_format: str = Query(default="html", alias="format"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        # A provider id names one immutable message (an IMAP UID never changes content), so
        # the browser may reuse a body it fetched for a while; private: never a shared cache.
        response.headers["Cache-Control"] = "private, max-age=600"
        response.headers["Vary"] = "X-Tenant-Id, Cookie"
        return {
            "mailbox_id": mailbox_id,
            "provider_message_id": provider_message_id,
            "format": body_format,
            "body": await driver.get_message_body(mailbox_id, provider_message_id, format=body_format),
        }

    @app.get("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/headers")
    async def get_mail_message_headers(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        return {
            "mailbox_id": mailbox_id,
            "provider_message_id": provider_message_id,
            "headers":await driver.get_message_headers(mailbox_id, provider_message_id),
        }

    @app.get("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/reply-recipients")
    async def get_mail_reply_recipients(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        reply_all: bool = Query(default=False, alias="all"),
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """The To/Cc a reply (``all=true``: reply-all) to this message would prefill — the
        same rule the agent's ``email.reply`` uses. The mailbox owner's own connected
        addresses are left out."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        headers = await driver.get_message_headers(mailbox_id, provider_message_id)
        own = {mailbox.address}
        if mailbox.user_id:
            own.update(m.address for m in await deps.async_persistence.list_mailboxes(resolved_tenant_id, mailbox.user_id))
        recipients = reply_recipients(headers, own, reply_all=reply_all)
        return {"to": recipients.to, "cc": recipients.cc}

    @app.get("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/conversation")
    async def get_mail_message_conversation(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        detail = await deps.message_detail_payload(resolved_tenant_id, mailbox_id, provider_message_id)
        return {"conversation": await visibility.visible_summary(request, resolved_tenant_id, detail["conversation"])}

    @app.post("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/conversation")
    async def create_mail_message_conversation(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        deps._require_mailbox_access(request, mailbox_id)
        # Thread-complete from the mailserver so the conversation holds the whole
        # thread (not just the opened message) and is keyed on the oldest message.
        conversation = await deps.materialize_thread(resolved_tenant_id, mailbox_id, provider_message_id)
        return {"conversation": await deps.summarize_conversation(conversation)}

    @app.get("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}")
    async def get_mail_message(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        proxy_base = f"{request.base_url.scheme}://{request.base_url.netloc}"
        detail = await deps.message_detail_payload(
            resolved_tenant_id, mailbox_id, provider_message_id, image_proxy_base=proxy_base
        )
        detail["conversation"] = await visibility.visible_summary(request, resolved_tenant_id, detail["conversation"])
        return detail

    @app.get("/api/mail/{mailbox_id}/image-proxy")
    async def proxy_remote_image(
        mailbox_id: str,
        request: Request,
        url: str = Query(...),
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        tenant: str | None = Query(default=None),
    ) -> Response:
        """Opt-in proxy for remote inline images. Gated on the mailbox's `mail.remote_images`
        policy being "proxy"; SSRF-guarded and bounded. `tenant` is accepted as a query param
        so a plain <img> (which can't set headers) inside the display iframe still works —
        but only as a header stand-in: a session's pinned tenant always wins (mismatch → 403)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id or tenant)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        if await deps.remote_image_mode(resolved_tenant_id, mailbox_id) != "proxy":
            raise HTTPException(status_code=403, detail="Remote image proxying is disabled")
        fetched = await net_guard.fetch_remote_image_bytes(url)
        if fetched is None:
            raise HTTPException(status_code=404, detail="Image could not be fetched")
        data, content_type = fetched
        return Response(
            content=data,
            media_type=content_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=3600",
            },
        )

    @app.get("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/attachments")
    async def list_mail_attachments(
        mailbox_id: str,
        provider_message_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """List a message's attachments (T07.C2) — id/filename/type/size, and whether the
        part is inline (a cid: image referenced by the body) vs a standalone attachment."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        descriptors = await driver.list_attachments(mailbox_id, provider_message_id)
        return {
            "attachments": [
                {
                    "id": d.id,
                    "filename": d.filename,
                    "mime_type": d.mime_type,
                    "size_bytes": d.size_bytes,
                    "inline": d.disposition == "inline" or d.content_id is not None,
                }
                for d in descriptors
            ]
        }

    @app.get("/api/mail/{mailbox_id}/messages/{provider_message_id:message_id}/attachments/{attachment_id}")
    async def get_mail_attachment(
        mailbox_id: str,
        provider_message_id: str,
        attachment_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        tenant: str | None = Query(default=None),
        download: bool = Query(default=False),
    ) -> Response:
        """Return one attachment's bytes for download/preview. ``tenant`` is accepted as a
        query param so a plain <a download> / <img> (which can't set headers) still works —
        only as a header stand-in: a session's pinned tenant always wins (mismatch → 403).
        Non-image parts are always served as a download (with nosniff) to avoid rendering
        untrusted HTML/SVG same-origin; images may be served inline for preview."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id or tenant)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        descriptors = await driver.list_attachments(mailbox_id, provider_message_id)
        descriptor = next((d for d in descriptors if d.id == attachment_id), None)
        content = await driver.get_attachment(mailbox_id, provider_message_id, attachment_id)
        media_type = descriptor.mime_type if descriptor else "application/octet-stream"
        filename = (descriptor.filename if descriptor else attachment_id).replace('"', "")
        is_image = media_type.startswith("image/")
        disposition = "inline" if (is_image and not download) else "attachment"
        return Response(
            content=content,
            media_type=media_type if is_image else "application/octet-stream",
            headers={
                "Content-Disposition": f'{disposition}; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
            },
        )
