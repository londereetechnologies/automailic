"""HTTP routes for the conversations surface (split out of api/app.py)."""

from __future__ import annotations

import logging
import asyncio
import base64
import json

import automailic.audit as _audit  # T14.C1 — approval audit hook
from automailic.api.visibility import ConversationVisibility  # Domain 14 — per-caller visibility
from automailic.api.models import ConversationApprovalRequest, ConversationChatRequest, ConversationCompleteRequest, ConversationCreateRequest, ConversationDenyRequest, ConversationFileUploadRequest, ConversationModeRequest, ConversationPauseRequest, ConversationStartRequest, ConversationViewRequest
from automailic.domain import AutomationMode, ConversationRecord, ConversationState
from automailic.drivers.common import parse_from_header
from automailic.events import AgentRunCancelledPayload, ApprovalDeniedPayload, ApprovalGrantedPayload, ApprovalModifiedPayload, ConversationCreatedPayload, EventSource, EventType, ModeChangedPayload, create_event, create_user_chat_event, generate_event_id, get_event_bus
from automailic.tool_framework import ToolValidationError
from fastapi import Header, Query, Request
from fastapi.responses import Response, StreamingResponse
# --- approval queue (Wave 2): the can_decide gate runs the approve route's checks without raising
from fastapi import HTTPException
from automailic.persistence.base import PersistenceNotFoundError
from automailic.visibility import SYSTEM_MAILBOX_ID
# --- end approval queue

logger = logging.getLogger(__name__)


def register(app, deps):
    # Domain 14 — who may see / act on a conversation. Reads call require_visible, mutations
    # require_actionable (visibility + the session's mailbox binding); listings filter.
    # The rule and the 403 convention are documented in automailic/api/visibility.py.
    visibility = ConversationVisibility(deps)

    @app.get("/api/conversations")
    async def list_conversations(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        state: str | None = Query(default=None),
        mailbox_id: str | None = Query(default=None),
        pending_approvals: bool | None = Query(default=None),
        participant: str | None = Query(default=None),
        label: str | None = Query(default=None),
        search: str | None = Query(default=None),
        folder: str | None = Query(default=None),
        kind: str | None = Query(default=None, pattern="^(mail|chat)$"),
        cursor: str | None = Query(default=None),
        since: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        access = await visibility.access(request, resolved_tenant_id)
        return await deps.list_conversation_page(
            resolved_tenant_id,
            state=state,
            mailbox_id=mailbox_id,
            pending_approvals=pending_approvals,
            participant=participant,
            label=label,
            search=search,
            folder=folder,
            kind=kind,
            cursor=cursor,
            since=since,
            limit=limit,
            # The trusted host / org_admin see everything: no filter, exactly the old path.
            visible=None if access.unrestricted else (lambda rows: access.filter(rows, key=lambda row: row)),
        )

    @app.post("/api/conversations")
    async def create_conversation(
        payload: ConversationCreateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation_id = generate_event_id()
        message_id = generate_event_id()
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, payload.mailbox_id)
        deps._require_mailbox_access(request, payload.mailbox_id)
        conversation = ConversationRecord(
            id=conversation_id,
            tenant_id=resolved_tenant_id,
            mailbox_id=mailbox.id,
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id=message_id,
            subject=payload.subject,
            participants=[],
            labels=[],
            # A tenant-level (__system__) chat is stamped with its owner for visibility.
            metadata={"conversation_type": "general", **visibility.owner_metadata(request, mailbox)},
        )
        await deps.async_persistence.upsert_conversation(conversation)
        creation_event = create_event(
            conversation_id,
            EventType.CONVERSATION_CREATED,
            EventSource(kind="system", identity="api.create-conversation"),
            ConversationCreatedPayload(
                conversation_type=conversation.metadata.get("conversation_type", "general"),
                initial_message_id=message_id,
                mailbox_id=mailbox.id,
                automation_mode=conversation.automation_mode,
            ),
        )
        await deps.runtime.conversation_manager.append_event(resolved_tenant_id, conversation_id, creation_event)
        if payload.text:
            chat_event = create_user_chat_event(
                conversation_id,
                deps._actor_id(request, mailbox),
                payload.text,
            )
            await deps.runtime.conversation_manager.append_event(
                resolved_tenant_id, conversation_id, chat_event, dispatch_wake=True,
            )
        return {
            "created": True,
            "conversation": await deps.summarize_conversation(conversation),
        }

    # --- approval queue (Wave 2): each pending-approvals row says whether THIS caller can decide
    # it, and a decision resolves its alert right away (docs/alerts-and-visibility.md §18). The
    # helpers take the tenant the calling route already resolved through deps.get_tenant_id. ---

    async def _approval_queue_fields(
        request: Request, tenant: str, conversation: ConversationRecord, event, cache: dict
    ) -> dict[str, object]:
        """The request id, the mailbox (and whose it is), the blocked tool's name, and
        ``can_decide`` / ``why_not``: the approve route's own checks (``require_actionable`` +
        ``enforce_approval_permission``) run without raising, with a plain reason when not."""
        payload = event.payload.model_dump(mode="json")
        request_id = str(payload.get("request_id") or "")
        mailbox_id = conversation.mailbox_id
        if mailbox_id not in cache["mailboxes"]:
            try:
                cache["mailboxes"][mailbox_id] = await deps.async_persistence.get_mailbox(tenant, mailbox_id)
            except PersistenceNotFoundError:
                cache["mailboxes"][mailbox_id] = None
        mailbox = cache["mailboxes"][mailbox_id]
        owner_id = mailbox.user_id if mailbox is not None else None
        if owner_id and owner_id not in cache["names"]:
            try:
                owner = await deps.async_persistence.get_user(tenant, owner_id)
                cache["names"][owner_id] = owner.display_name or owner.email
            except PersistenceNotFoundError:
                cache["names"][owner_id] = None
        owner_name = cache["names"].get(owner_id) if owner_id else None
        if conversation.id not in cache["tools"]:
            blocked = await deps.runtime.conversation_manager.get_events(
                tenant, conversation.id, type_filter=[EventType.TOOL_CALL_BLOCKED]
            )
            cache["tools"][conversation.id] = {
                str(getattr(item.payload, "approval_request_id", "")): str(getattr(item.payload, "tool_name", ""))
                for item in blocked
            }

        can_decide, why_not = True, None
        session = getattr(request.state, "session_record", None)
        if mailbox is None:
            can_decide, why_not = False, "This mailbox is no longer connected"
        else:
            try:
                await visibility.require_actionable(request, tenant, conversation=conversation)
            except HTTPException:
                can_decide = False
                if session is not None and owner_id == session.user_id:
                    why_not = "Sign in again to approve from this mailbox — it was added after you signed in"
                else:
                    what = "replies" if (payload.get("preview") or {}).get("kind") == "email" else "actions"
                    why_not = f"Only {owner_name or 'the owner of this mailbox'} can approve {what} from this mailbox"
        if can_decide and mailbox is not None:
            try:
                await deps.enforce_approval_permission(tenant, deps._actor_id(request, mailbox), payload)
            except (HTTPException, PersistenceNotFoundError):
                can_decide = False
                why_not = f"Approving this needs the “{payload.get('required_permission')}” permission"
        return {
            "request_id": request_id,
            "can_decide": can_decide,
            "why_not": why_not,
            "tool_name": cache["tools"][conversation.id].get(request_id) or None,
            "mailbox": (
                {"id": mailbox.id, "address": mailbox.address, "owner_user_id": owner_id, "owner_name": owner_name}
                if mailbox is not None and mailbox.id != SYSTEM_MAILBOX_ID
                else None
            ),
        }

    async def _refresh_decided_approval_alerts(tenant: str, conversation_id: str) -> None:
        """Resolve a decided approval's alert now (and raise any the resumed run just asked
        for), so every live Attention view and bell badge follows without a full reconcile.
        Best-effort: the decision itself is already recorded."""
        try:
            await deps._reconcile_approval_alerts(tenant, conversation_ids=[conversation_id])
        except Exception:  # noqa: BLE001 — alerting must never fail a recorded decision
            logger.warning("approval queue: alert refresh failed for %s", conversation_id, exc_info=True)

    # --- end approval queue ---

    @app.get("/api/conversations/pending-approvals")
    async def list_pending_approvals(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        rows = await deps.runtime.conversation_manager.get_pending_approvals_all(resolved_tenant_id)
        rows = await visibility.filter_visible(request, resolved_tenant_id, rows, key=lambda row: row[0])
        queue_cache: dict = {"mailboxes": {}, "names": {}, "tools": {}}  # approval queue
        return {
            "pending_approvals": [
                {
                    "conversation": await deps.summarize_conversation(conversation),
                    "event": event.model_dump(mode="json"),
                    # approval queue: request_id, can_decide, why_not, tool_name, mailbox
                    **await _approval_queue_fields(request, resolved_tenant_id, conversation, event, queue_cache),
                }
                for conversation, event in rows
            ]
        }

    @app.get("/api/conversations/{conversation_id}")
    async def get_conversation(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_visible(request, resolved_tenant_id, conversation_id)
        return await deps.summarize_conversation(conversation)

    @app.get("/api/conversations/{conversation_id}/files")
    async def list_conversation_files(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        path: str = Query(default="/"),
    ) -> dict[str, object]:
        """List the conversation's virtual file system tree at *path*.

        '/mail' holds read-only message bodies + attachments; '/workspace' holds
        generated, versioned files. Entries carry a ``path`` usable as a download ref.
        """
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_visible(request, resolved_tenant_id, conversation_id)
        nodes = await deps.runtime.vfs.list_dir(resolved_tenant_id, conversation_id, path)
        return {"path": path, "entries": [node.to_dict() for node in nodes]}

    @app.get("/api/conversations/{conversation_id}/files/content")
    async def download_conversation_file(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        ref: str = Query(..., description="VFS path, e.g. /workspace/quote.pdf"),
        tenant: str | None = Query(default=None, description="Tenant id (browser download fallback)."),
        version: int | None = Query(default=None, ge=1, description="Exact /workspace version (default: current)."),
        disposition: str = Query(
            default="attachment",
            pattern="^(attachment|inline)$",
            description="'inline' previews in the browser — honored only for PDFs and raster images.",
        ),
    ) -> Response:
        """Stream the bytes of a VFS file for user download or inline preview.

        Resolves a ``file_ref`` (a VFS path) through the same path the agent uses to
        attach a file to a reply — works for generated '/workspace' files and read-only
        '/mail' attachments alike. ``version`` serves an exact /workspace version (what an
        approval card pinned), failing if it no longer exists. ``disposition=inline`` renders
        PDFs / non-SVG images in the browser; every other type is always a download, and all
        responses carry ``nosniff`` + a sandboxing CSP (see ``file_response``). ``tenant`` is
        accepted as a query param so a plain anchor download (which can't set the X-Tenant-Id
        header) works, mirroring the SSE stream endpoint.
        """
        from automailic.api._helpers import file_response  # noqa: PLC0415

        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id or tenant)
        await visibility.require_visible(request, resolved_tenant_id, conversation_id)
        resolved = await deps.runtime.vfs.resolve_file(resolved_tenant_id, conversation_id, ref, version=version)
        return file_response(
            resolved.data, filename=resolved.filename, mime_type=resolved.mime_type, disposition=disposition
        )

    @app.get("/api/conversations/{conversation_id}/events")
    async def get_conversation_events(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        since_sequence: int | None = Query(default=None, ge=1),
        limit: int | None = Query(default=None, ge=1, le=500),
        type_filter: list[str] | None = Query(default=None),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_visible(request, resolved_tenant_id, conversation_id)
        events = await deps.runtime.conversation_manager.get_events(
            resolved_tenant_id,
            conversation_id,
            since_sequence=since_sequence,
            limit=limit,
            type_filter=deps.parse_event_types(type_filter),
        )
        dumped = [event.model_dump(mode="json") for event in events]
        await deps.runtime.conversation_manager.attach_message_previews(resolved_tenant_id, dumped)
        return {"events": dumped}

    @app.get("/api/conversations/{conversation_id}/events/stream")
    async def stream_conversation_events(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        after_sequence: int | None = Query(default=None, ge=1),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        """T02.1: Server-Sent Events stream for a conversation.

        Emits existing events since *after_sequence* (or Last-Event-ID) then
        streams new events in real-time as they are appended.  Reconnects with
        the Last-Event-ID header replay exactly the missed events; no duplicates.

        SSE event shape:
          id: <sequence>
          event: <EventType string>
          data: <JSON-serialised Event>
        """
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_visible(request, resolved_tenant_id, conversation_id)

        # Determine the starting cursor: Last-Event-ID (as sequence int) takes
        # precedence over the query param so reconnects work automatically.
        cursor: int | None = after_sequence
        if last_event_id is not None:
            try:
                cursor = int(last_event_id)
            except ValueError:
                pass  # malformed header — treat as no cursor

        event_bus = get_event_bus()

        async def generate():  # type: ignore[return]
            nonlocal cursor
            # Subscribe before the cold-load query so we don't miss events
            # appended in the tiny window between the list query and subscribe.
            queue = event_bus.subscribe(conversation_id)
            try:
                # --- Cold load: replay events the client missed ---
                backfill = await deps.runtime.conversation_manager.get_events(
                    resolved_tenant_id,
                    conversation_id,
                    since_sequence=cursor,
                )
                for event in backfill:
                    seq = event.sequence
                    event_data = json.dumps(event.model_dump(mode="json"))
                    sse_id = str(seq) if seq is not None else ""
                    yield f"id: {sse_id}\nevent: {event.type}\ndata: {event_data}\n\n"
                    if seq is not None:
                        cursor = seq

                # --- Live tail: stream new events from the bus ---
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        # Keep-alive comment so proxies don't close the connection.
                        yield ": keep-alive\n\n"
                        continue
                    # Skip events the client already has (can arrive via bus
                    # before the cold-load query for very fast appends).
                    if cursor is not None and event.sequence is not None and event.sequence <= cursor:
                        continue
                    seq = event.sequence
                    event_data = json.dumps(event.model_dump(mode="json"))
                    sse_id = str(seq) if seq is not None else ""
                    yield f"id: {sse_id}\nevent: {event.type}\ndata: {event_data}\n\n"
                    if seq is not None:
                        cursor = seq
            finally:
                event_bus.unsubscribe(conversation_id, queue)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/conversations/{conversation_id}/cancel")
    async def cancel_conversation_run(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """T02.2: Signal the active run to stop at the next turn boundary.

        Sets a cooperative cancellation flag that the runtime loop checks between
        turns and after tool dispatch.  Also emits an AGENT_RUN_CANCELLED event
        and releases the conversation lock if no run is active.

        Response: {"cancelled": true, "had_active_run": true|false}
        """
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)

        # Check whether there is actually an active run before setting the flag.
        active_run = await deps.async_persistence.get_active_run(resolved_tenant_id, conversation_id)
        had_active_run = active_run is not None

        if deps.runtime.agent_runtime is not None:
            deps.runtime.agent_runtime.cancel_run(conversation_id)

        if not had_active_run:
            # No run in flight — emit a terminal event immediately so the client
            # sees acknowledgement, and ensure the lock is released.
            user_id = await deps._conversation_actor_id(request, resolved_tenant_id, conversation.mailbox_id)
            await deps.runtime.conversation_manager.append_event(
                resolved_tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.AGENT_RUN_CANCELLED,
                    EventSource(kind="system", identity="agent-runtime"),
                    AgentRunCancelledPayload(
                        run_id="none",
                        cancelled_by=user_id,
                        turns_completed=0,
                    ),
                ),
                dispatch_wake=False,
            )

        return {"cancelled": True, "had_active_run": had_active_run}

    @app.get("/api/conversations/{conversation_id}/messages")
    async def get_conversation_messages(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """The thread's stored emails — the single source the open-thread UI renders.

        Each record carries our durable Message-ID, the rendered representation, and
        the provider_message_id (for on-demand body fetch + reply), so the timeline
        never has to re-source emails from the live folder listing.
        """
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_visible(request, resolved_tenant_id, conversation_id)
        records = await deps.async_persistence.list_messages_by_conversation(resolved_tenant_id, conversation_id)
        messages = [
            {
                "message_id": record.message_id,
                "provider_message_id": record.provider_refs[0].provider_message_id if record.provider_refs else None,
                "agent_message_id": record.agent_message_id,
                "from_address": record.from_address,
                "from_name": parse_from_header(record.headers.get("From"))[1],
                "to": list(record.to),
                "cc": list(record.cc),
                "subject": record.subject,
                "date": record.date.isoformat() if record.date else None,
                "snippet": record.snippet,
                "summary": record.summary,
                "brief": record.brief,
                "unique_body": record.unique_body,
            }
            for record in sorted(records, key=lambda r: r.date)
        ]
        return {"conversation_id": conversation_id, "messages": messages}

    @app.post("/api/conversations/{conversation_id}/files")
    async def upload_conversation_file(
        conversation_id: str,
        payload: ConversationFileUploadRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Store a user-attached file in the conversation VFS (T03.E5 slice 3). Returns its ref;
        the client then sends a chat message carrying that ref in ``file_refs``."""
        import mimetypes  # noqa: PLC0415

        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        # Scope check: the conversation must exist for this tenant, and the caller may act on it.
        await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        try:
            data = base64.b64decode(payload.content_base64)
        except Exception as exc:  # noqa: BLE001
            raise ToolValidationError("content_base64 is not valid base64") from exc
        leaf = (payload.filename or "file").replace("\\", "/").rsplit("/", 1)[-1].strip() or "file"
        mime = payload.content_type or mimetypes.guess_type(leaf)[0] or "application/octet-stream"
        record = await deps.runtime.vfs.write(
            resolved_tenant_id,
            conversation_id,
            f"/workspace/uploads/{leaf}",
            data,
            mime_type=mime,
            filename=leaf,
            kind="upload",
            provenance={"source": "user_upload"},
        )
        return {
            "file_ref": record.path,
            "filename": record.filename,
            "mime_type": record.mime_type,
            "size_bytes": record.size_bytes,
            "is_image": mime.startswith("image/"),
        }

    @app.post("/api/conversations/{conversation_id}/chat")
    async def post_conversation_chat(
        conversation_id: str,
        payload: ConversationChatRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        user_id = await deps._conversation_actor_id(request, resolved_tenant_id, conversation.mailbox_id)
        text, content_parts, file_refs = payload.text, None, []
        if payload.file_refs:
            from automailic.chat_attachments import build_user_chat_content  # noqa: PLC0415

            text, content_parts, file_refs = await build_user_chat_content(
                deps.runtime.vfs, resolved_tenant_id, conversation_id, payload.text, payload.file_refs
            )
        event = await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id,
            conversation_id,
            create_user_chat_event(
                conversation_id,
                user_id,
                text,
                quick_action=payload.quick_action,
                client_message_id=payload.client_message_id,
                file_refs=file_refs,
                content_parts=content_parts,
            ),
            dispatch_wake=True,
            # Respond once the message is stored; the reply streams in. Held open for the
            # whole turn, the request kept the page's Send button disabled in every chat.
            background_wake=True,
        )
        return {"event": event.model_dump(mode="json")}

    @app.post("/api/conversations/{conversation_id}/start")
    async def start_conversation_automation(
        conversation_id: str,
        payload: ConversationStartRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        user_id = await deps._conversation_actor_id(request, resolved_tenant_id, conversation.mailbox_id)
        event = await deps.runtime.conversation_manager.request_automation_start(
            resolved_tenant_id,
            conversation_id,
            requested_by=user_id,
            trigger="button",
            reason=payload.reason,
            # Respond as soon as the request is recorded; the agent's first turn runs in
            # the background and streams in — the New Chat button must not block on it.
            background_wake=True,
        )
        return {"event": event.model_dump(mode="json")}

    @app.post("/api/conversations/{conversation_id}/view")
    async def view_conversation(
        conversation_id: str,
        payload: ConversationViewRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        user_id = await deps._conversation_actor_id(request, resolved_tenant_id, conversation.mailbox_id)
        event = await deps.runtime.conversation_manager.record_conversation_view(
            resolved_tenant_id,
            conversation_id,
            viewed_by=user_id,
            host=payload.host,
        )
        marked = await _mark_thread_read(resolved_tenant_id, conversation, request)
        return {"event": event.model_dump(mode="json"), "marked_read": marked}

    async def _mark_thread_read(resolved_tenant_id: str, conversation, request: Request | None = None) -> int:
        """Seeing a thread here is reading it: set \\Seen on its messages in the mailbox, as a
        mail client does (bodies are fetched with BODY.PEEK, which leaves the flag alone,
        so without this the mail stayed unread here and in Gmail). Best-effort."""
        mailbox_id = getattr(conversation, "mailbox_id", None)
        if not mailbox_id or mailbox_id == SYSTEM_MAILBOX_ID:
            return 0
        try:
            records = await deps.async_persistence.list_messages_by_conversation(resolved_tenant_id, conversation.id)
            driver = await deps.get_mailbox_driver(resolved_tenant_id, mailbox_id)
        except Exception:  # noqa: BLE001
            logger.warning("could not mark %s read", conversation.id, exc_info=True)
            return 0
        marked = 0
        done: list[str] = []
        for record in records:
            refs = [ref for ref in getattr(record, "provider_refs", None) or [] if getattr(ref, "mailbox_id", None) == mailbox_id]
            if not refs:
                continue
            try:
                await driver.set_flags(mailbox_id, refs[-1].provider_message_id, {"read": True})
                marked += 1
                done.append(refs[-1].provider_message_id)
            except Exception:  # noqa: BLE001 - a message deleted since: skip it
                logger.info("could not mark %s read", refs[-1].provider_message_id, exc_info=True)
        service = getattr(deps.get_runtime(request), "mail_catalog_service", None) if request is not None else None
        if done and service is not None:
            # The folder index too, so the list shows it read without waiting for a sync.
            await asyncio.to_thread(service.catalog.set_read, resolved_tenant_id, mailbox_id, done, True)
            service.note_changed(
                resolved_tenant_id, mailbox_id, sorted({pid.rpartition(":")[0] or "INBOX" for pid in done})
            )
        return marked

    @app.post("/api/conversations/{conversation_id}/approve")
    async def approve_conversation_action(
        conversation_id: str,
        payload: ConversationApprovalRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, conversation.mailbox_id)
        request_payload = await deps.ensure_pending_request(resolved_tenant_id, conversation_id, payload.request_id)
        await deps.enforce_approval_permission(resolved_tenant_id, deps._actor_id(request, mailbox), request_payload)
        if payload.modifications:
            event = create_event(
                conversation_id,
                EventType.APPROVAL_MODIFIED,
                EventSource(kind="user", identity=deps._actor_id(request, mailbox)),
                ApprovalModifiedPayload(
                    request_id=payload.request_id,
                    modified_by=deps._actor_id(request, mailbox),
                    modifications=payload.modifications,
                    comment=payload.comment,
                ),
            )
        else:
            event = create_event(
                conversation_id,
                EventType.APPROVAL_GRANTED,
                EventSource(kind="user", identity=deps._actor_id(request, mailbox)),
                ApprovalGrantedPayload(
                    request_id=payload.request_id,
                    granted_by=deps._actor_id(request, mailbox),
                    comment=payload.comment,
                ),
            )
        stored_event = await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id,
            conversation_id,
            event,
            dispatch_wake=True,
        )
        # T14.C1 — audit approval decision
        decision = "modified" if payload.modifications else "granted"
        _audit.get_writer().approval_decision(
            resolved_tenant_id,
            deps._actor_id(request, mailbox),
            decision,
            conversation_id=conversation_id,
            request_id=payload.request_id,
        )
        await _refresh_decided_approval_alerts(resolved_tenant_id, conversation_id)  # approval queue
        return {"event": stored_event.model_dump(mode="json")}

    @app.post("/api/conversations/{conversation_id}/deny")
    async def deny_conversation_action(
        conversation_id: str,
        payload: ConversationDenyRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, conversation.mailbox_id)
        request_payload = await deps.ensure_pending_request(resolved_tenant_id, conversation_id, payload.request_id)
        await deps.enforce_approval_permission(resolved_tenant_id, deps._actor_id(request, mailbox), request_payload)
        event = await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.APPROVAL_DENIED,
                EventSource(kind="user", identity=deps._actor_id(request, mailbox)),
                ApprovalDeniedPayload(
                    request_id=payload.request_id,
                    denied_by=deps._actor_id(request, mailbox),
                    reason=payload.reason,
                ),
            ),
            dispatch_wake=True,
        )
        # T14.C1 — audit approval decision
        _audit.get_writer().approval_decision(
            resolved_tenant_id,
            deps._actor_id(request, mailbox),
            "denied",
            conversation_id=conversation_id,
            request_id=payload.request_id,
        )
        await _refresh_decided_approval_alerts(resolved_tenant_id, conversation_id)  # approval queue
        return {"event": event.model_dump(mode="json")}

    @app.post("/api/conversations/{conversation_id}/pause")
    async def pause_conversation(
        conversation_id: str,
        payload: ConversationPauseRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, conversation.mailbox_id)
        updated = await deps.runtime.conversation_manager.pause_conversation(
            resolved_tenant_id,
            conversation_id,
            reason=payload.reason,
            paused_by=deps._actor_id(request, mailbox),
        )
        return await deps.summarize_conversation(updated)

    @app.post("/api/conversations/{conversation_id}/resume")
    async def resume_conversation(
        conversation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, conversation.mailbox_id)
        updated = await deps.runtime.conversation_manager.resume_conversation(
            resolved_tenant_id,
            conversation_id,
            resumed_by=deps._actor_id(request, mailbox),
        )
        return await deps.summarize_conversation(updated)

    @app.post("/api/conversations/{conversation_id}/complete")
    async def complete_conversation(
        conversation_id: str,
        payload: ConversationCompleteRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_actionable_if_session(request, resolved_tenant_id, conversation_id)
        updated = await deps.runtime.conversation_manager.complete_conversation(
            resolved_tenant_id,
            conversation_id,
            reason=payload.reason,
            summary=payload.summary,
        )
        return await deps.summarize_conversation(updated)

    @app.patch("/api/conversations/{conversation_id}/mode")
    async def update_conversation_mode(
        conversation_id: str,
        payload: ConversationModeRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
        if conversation.automation_mode == payload.mode:
            return await deps.summarize_conversation(conversation)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, conversation.mailbox_id)
        updated = await deps.async_persistence.upsert_conversation(
            conversation.model_copy(update={"automation_mode": payload.mode})
        )
        await deps.runtime.conversation_manager.append_event(
            resolved_tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.MODE_CHANGED,
                EventSource(kind="user", identity=deps._actor_id(request, mailbox)),
                ModeChangedPayload(
                    previous_mode=conversation.automation_mode,
                    new_mode=payload.mode,
                    changed_by=deps._actor_id(request, mailbox),
                    reason=payload.reason,
                ),
            ),
            dispatch_wake=False,
        )
        return await deps.summarize_conversation(updated)

    @app.post("/api/conversations/{conversation_id}/skills/{skill_id}/activate")
    async def activate_skill(
        conversation_id: str,
        skill_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_actionable_if_session(request, resolved_tenant_id, conversation_id)
        return await deps.get_runtime(request).setup_service.activate_skill(
            resolved_tenant_id,
            conversation_id,
            skill_id,
            actor="api.skills.activate",
        )
