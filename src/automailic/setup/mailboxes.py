"""MailboxSetupMixin for SetupService."""

from __future__ import annotations

import logging
import secrets

from automailic.authz import mailbox_admin_role
from automailic.domain import Mailbox, utc_now
from automailic.drivers.graph_auth import DELEGATED_SCOPES
from automailic.drivers.manager import MailboxConnectionConfig
from automailic.email import CredentialBundle
from automailic.events import EventSource, EventType, MailboxConnectedPayload, SecureInputProvidedPayload, create_event
from automailic.persistence.base import PersistenceNotFoundError
from automailic.tool_framework import ToolValidationError
from automailic.visibility import is_workspace_manager, live_roles
from typing import Any
from automailic.setup.models import MailboxConfigurationRequest, PRIMARY_MAILBOX_ID, SYSTEM_MAILBOX_ID, SecureInputRequestRecord, SecureInputStatus, SecureSecretBundleDraft

logger = logging.getLogger(__name__)

class MailboxSetupMixin:
    async def list_secure_input_requests(self, tenant_id: str) -> list[SecureInputRequestRecord]:
        records: list[SecureInputRequestRecord] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix="secure_input.request."):
            raw = await self._persistence.get_config(tenant_id, key)
            if raw is None:
                continue
            record = SecureInputRequestRecord.model_validate(raw)
            if record.status == SecureInputStatus.PENDING:
                records.append(record)
        return sorted(records, key=lambda item: item.created_at)

    async def list_secure_input_request_summaries(self, tenant_id: str) -> list[dict[str, Any]]:
        return [self._request_summary(item) for item in await self.list_secure_input_requests(tenant_id)]

    @staticmethod
    def _is_system_mailbox(mailbox: Mailbox) -> bool:
        return mailbox.id == SYSTEM_MAILBOX_ID or bool(mailbox.settings.get("system_mailbox"))

    async def _resolve_setup_mailbox(
        self, tenant_id: str, request: MailboxConfigurationRequest, *, actor_user_id: str | None = None
    ) -> Mailbox:
        """Resolve the mailbox a connection-setup call should write to.

        We never let a real connection land on the hidden system mailbox. A named real mailbox
        is honoured. Otherwise the acting person's own mailboxes are considered: the one with
        this address, or one that isn't connected yet, or (no address given) their first. A
        different address is another mailbox, never a rewrite of one already connected: it is
        created, within the person's mailbox allowance (automailic.mailbox_connect).

        ``actor_user_id`` is the person asking; None is a trusted caller (the host itself)."""
        from automailic.mailbox_connect import MailboxAllowance, MailboxAllowanceError, is_connected_mailbox

        try:
            existing = await self._persistence.get_mailbox(tenant_id, request.mailbox_id)
        except PersistenceNotFoundError:
            existing = None
        if existing is not None and not self._is_system_mailbox(existing):
            await self._require_setup_authority(tenant_id, existing, actor_user_id)
            return existing

        mailboxes = await self._persistence.list_mailboxes(tenant_id)
        real = [mailbox for mailbox in mailboxes if not self._is_system_mailbox(mailbox)]
        mine = [mailbox for mailbox in real if actor_user_id in (None, mailbox.user_id)]
        raw_address = (request.driver_config or {}).get("email_address")
        address = raw_address.strip() if isinstance(raw_address, str) else ""
        if not address and mine:
            return mine[0]
        for mailbox in mine:
            if (mailbox.address or "").strip().lower() == address.lower():
                return mailbox
        for mailbox in mine:
            if not is_connected_mailbox(mailbox):
                return mailbox

        users = await self._persistence.list_users(tenant_id)
        user_id = actor_user_id or next((mailbox.user_id for mailbox in mailboxes if mailbox.user_id), None)
        if user_id is None:
            user_id = users[0].id if users else "local-user"
        if actor_user_id is not None:
            try:
                await MailboxAllowance(self._persistence).require_room(tenant_id, actor_user_id)
            except MailboxAllowanceError as exc:
                raise ToolValidationError(
                    f"{exc} (Connections, under Mailboxes). To change a mailbox that is already connected, "
                    "pass its mailbox_id."
                ) from exc
        return await self._persistence.upsert_mailbox(
            Mailbox(
                id=f"mbx_{secrets.token_hex(6)}" if real else PRIMARY_MAILBOX_ID,
                tenant_id=tenant_id,
                user_id=user_id,
                provider=request.provider or "imap_smtp",
                address=address or (users[0].email if users else PRIMARY_MAILBOX_ID),
            )
        )

    async def _require_setup_authority(self, tenant_id: str, mailbox: Mailbox, actor_user_id: str | None) -> None:
        """The chat equivalent of the API's mailbox-authority check: the mailbox's owner, a
        mailbox admin or a workspace manager."""
        if actor_user_id is None or mailbox.user_id == actor_user_id:
            return
        if await is_workspace_manager(self._persistence, tenant_id, actor_user_id):
            return
        if mailbox_admin_role(mailbox.id) in await live_roles(self._persistence, tenant_id, actor_user_id):
            return
        raise ToolValidationError("only the mailbox's owner or an admin can change this mailbox's connection")

    async def configure_mailbox(
        self,
        tenant_id: str,
        request: MailboxConfigurationRequest,
        *,
        conversation_id: str | None,
        actor: str,
        source_kind: str = "tool",
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        mailbox = await self._resolve_setup_mailbox(tenant_id, request, actor_user_id=actor_user_id)
        own_ref = mailbox.settings.get("credential_ref") or f"email.credentials.{mailbox.id}"
        if (
            request.credential_ref not in (None, own_ref)
            and actor_user_id is not None
            and not await is_workspace_manager(self._persistence, tenant_id, actor_user_id)
        ):
            # The ref is a config key we would read and write: never someone else's secret.
            raise ToolValidationError("only an admin can point a mailbox at another credential")
        self._ensure_no_sensitive_values(request.credential_values, source="credential_values")
        connection_key = mailbox.connection_config_ref or f"email.connection.{mailbox.id}"
        credential_ref = request.credential_ref or mailbox.settings.get("credential_ref") or f"email.credentials.{mailbox.id}"
        connection = MailboxConnectionConfig(
            provider=request.provider or mailbox.provider,
            driver_config=dict(request.driver_config),
            credential_ref=credential_ref if request.credential_kind or request.credential_ref else None,
        )
        await self._persistence.set_config(tenant_id, connection_key, connection.model_dump(mode="json"))
        await self._persistence.upsert_mailbox(
            mailbox.model_copy(
                update={
                    "provider": connection.provider or mailbox.provider,
                    "connection_config_ref": connection_key,
                    "settings": {**mailbox.settings, "credential_ref": credential_ref},
                    "updated_at": utc_now(),
                }
            )
        )
        pending_requests: list[SecureInputRequestRecord] = []
        if request.credential_kind is not None:
            if request.secret_fields:
                bundle_key = f"secure_input.bundle.mailbox.{mailbox.id}"
                bundle = SecureSecretBundleDraft(
                    id=bundle_key.split(".")[-1],
                    tenant_id=tenant_id,
                    target_config_key=credential_ref,
                    kind=request.credential_kind,
                    values=dict(request.credential_values),
                    pending_fields=[field.name for field in request.secret_fields],
                    conversation_id=conversation_id,
                )
                await self._persistence.set_config(tenant_id, bundle_key, bundle.model_dump(mode="json"))
                for field in request.secret_fields:
                    pending_requests.append(
                        await self._create_secure_input_request(
                            tenant_id,
                            field,
                            target_config_key=credential_ref,
                            bundle_key=bundle_key,
                            conversation_id=conversation_id,
                            metadata={"mailbox_id": mailbox.id, "provider": connection.provider or mailbox.provider},
                            actor=actor,
                            source_kind=source_kind,
                        )
                    )
            else:
                credential = CredentialBundle(kind=request.credential_kind, values=dict(request.credential_values))
                await self._persistence.set_config(tenant_id, credential_ref, credential.model_dump(mode="json"))
        # Re-arm the connection-went-live celebration: a (re)configure means the next
        # successful healthcheck is a fresh configured→authorized transition worth marking.
        await self._persistence.delete_config(tenant_id, self._connection_state_key(mailbox.id))
        # A newly configured mailbox makes mailbox tools usable: drop the readiness cache so
        # they appear this turn rather than after the TTL.
        from automailic.bootstrap import invalidate_tool_readiness

        invalidate_tool_readiness(tenant_id)
        return {
            "mailbox_id": mailbox.id,
            "provider": connection.provider or mailbox.provider,
            "connection_config_ref": connection_key,
            "credential_ref": credential_ref,
            "pending_secure_inputs": [self._request_summary(item) for item in pending_requests],
            "configured": not pending_requests,
        }

    async def _real_mailbox(self, tenant_id: str, mailbox_id: str | None = None) -> Mailbox:
        """Return the active user's real (non-system) mailbox.

        Single-user for now: there is at most one. A specific id is honoured only when
        it names a real mailbox; the hidden system mailbox is never returned.
        """
        if mailbox_id and mailbox_id != SYSTEM_MAILBOX_ID:
            try:
                mailbox = await self._persistence.get_mailbox(tenant_id, mailbox_id)
            except PersistenceNotFoundError:
                mailbox = None
            if mailbox is not None and not self._is_system_mailbox(mailbox):
                return mailbox
        real = [
            mailbox
            for mailbox in await self._persistence.list_mailboxes(tenant_id)
            if not self._is_system_mailbox(mailbox)
        ]
        if not real:
            raise PersistenceNotFoundError("real mailbox")
        return real[0]

    async def healthcheck_mailbox(
        self, tenant_id: str, mailbox_id: str | None = None
    ) -> dict[str, Any]:
        """Sign in to the mailbox and report whether that works. Mail work already running on
        the shared connection is left alone (see ``check_connection``).

        Reuses the real connect path (IMAP login + SMTP login for imap_smtp), so a
        pass means the stored host/port/credentials actually work — not merely that a
        secret string is on file. Returns a structured result instead of raising so the
        UI and the agent can surface the failure reason.
        """
        if self._driver_manager is None:
            return {"ok": False, "reason": "unavailable", "error": "Driver manager is not configured."}
        try:
            mailbox = await self._real_mailbox(tenant_id, mailbox_id)
        except PersistenceNotFoundError:
            return {"ok": False, "reason": "no_mailbox", "error": "No mailbox has been connected yet."}

        connection = await self._resolve_mailbox_connection(mailbox)
        credential_ref = connection.credential_ref or mailbox.settings.get("credential_ref")
        has_credential = bool(
            isinstance(credential_ref, str)
            and await self._persistence.get_config(tenant_id, credential_ref) is not None
        )
        if not has_credential:
            return {
                "mailbox_id": mailbox.id,
                "ok": False,
                "reason": "no_credential",
                "error": "No password has been provided yet.",
            }

        try:
            await self._driver_manager.check_connection(tenant_id, mailbox.id)
        except Exception as exc:  # noqa: BLE001 — surface any driver/connect failure to the caller
            return {
                "mailbox_id": mailbox.id,
                "ok": False,
                "reason": "connect_failed",
                "error": str(exc) or exc.__class__.__name__,
            }
        return {"mailbox_id": mailbox.id, "ok": True, "reason": None}

    async def _graph_app_identity(self, tenant_id: str, mailbox: Mailbox) -> dict[str, Any]:
        """Read the configured Azure app registration for a Graph mailbox.

        Identifiers (tenant/client id) are non-secret connection settings stored in
        driver_config; the optional client secret lives in the credential bundle.
        """
        connection = await self._resolve_mailbox_connection(mailbox)
        driver_config = connection.driver_config or {}
        credential_ref = connection.credential_ref or mailbox.settings.get("credential_ref")
        raw = await self._persistence.get_config(tenant_id, credential_ref) if credential_ref else None
        values = CredentialBundle.model_validate(raw).values if raw is not None else {}
        application = values.get("application") if isinstance(values.get("application"), dict) else values
        return {
            "credential_ref": credential_ref,
            "values": values,
            "client_id": driver_config.get("client_id") or application.get("client_id"),
            "tenant_id": driver_config.get("tenant_id") or application.get("tenant_id"),
            "client_secret": application.get("client_secret"),
        }

    async def sso_descriptor(self, tenant_id: str, mailbox_id: str | None = None) -> dict[str, Any]:
        """Describe how the UI should launch interactive sign-in for this mailbox.

        Releases only the public client/tenant id (never the client secret) so the
        trusted first-party UI can bootstrap MSAL.
        """
        try:
            mailbox = await self._real_mailbox(tenant_id, mailbox_id)
        except PersistenceNotFoundError:
            return {"ready": False, "reason": "no_mailbox", "error": "No mailbox is connected yet."}
        identity = await self._graph_app_identity(tenant_id, mailbox)
        if not identity["client_id"]:
            return {
                "mailbox_id": mailbox.id,
                "provider": mailbox.provider,
                "ready": False,
                "reason": "missing_app_registration",
                "error": "Configure the Azure application (client) ID and tenant ID first.",
            }
        directory = identity["tenant_id"] or "common"
        return {
            "mailbox_id": mailbox.id,
            "provider": "microsoft_graph",
            "ready": True,
            "flow": "msal",
            "client_id": identity["client_id"],
            "tenant_id": identity["tenant_id"],
            "authority": f"https://login.microsoftonline.com/{directory}",
            "scopes": DELEGATED_SCOPES.split(),
        }

    async def complete_sso(
        self,
        tenant_id: str,
        mailbox_id: str | None,
        *,
        access_token: str,
        expires_at: str | None = None,
        account_username: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Store the delegated access token captured by the browser MSAL sign-in,
        merged into the mailbox credential (preserving any application credential),
        then verify the live connection.

        Delegated access is identity + foreground reauth: we hold the access token
        while valid and the UI re-runs MSAL when it expires. No refresh token is
        stored — durable unattended access is the application credential's job.
        """
        try:
            mailbox = await self._real_mailbox(tenant_id, mailbox_id)
        except PersistenceNotFoundError:
            return {"ok": False, "reason": "no_mailbox", "error": "No mailbox is connected yet."}
        identity = await self._graph_app_identity(tenant_id, mailbox)
        if not identity["credential_ref"]:
            return {
                "ok": False,
                "reason": "missing_app_registration",
                "error": "Configure the Azure application (client) ID first.",
            }
        delegated = {
            "access_token": access_token,
            "expires_at": expires_at,
            "account_username": account_username,
            "client_id": identity["client_id"],
            "tenant_id": identity["tenant_id"],
        }
        merged = {**identity["values"], "delegated": delegated}
        await self._persistence.set_config(
            tenant_id,
            identity["credential_ref"],
            CredentialBundle(kind="microsoft_graph", values=merged).model_dump(mode="json"),
        )
        # Storing the token does not itself authorize the mailbox — the live healthcheck
        # is what proves it. Route through confirm_connection so the "mailbox went live"
        # celebration fires on the actual configured→authorized transition, deduped with
        # the heartbeat (which catches authorizations that arrive without a token here —
        # e.g. consent already granted, so MSAL returns silently with no code to redeem).
        return await self.confirm_connection(
            tenant_id,
            mailbox.id,
            conversation_id=conversation_id,
            account_username=account_username,
        )

    @staticmethod
    def _connection_state_key(mailbox_id: str) -> str:
        return f"mailbox.connection_state.{mailbox_id}"

    async def confirm_connection(
        self,
        tenant_id: str,
        mailbox_id: str | None = None,
        *,
        conversation_id: str | None = None,
        account_username: str | None = None,
    ) -> dict[str, Any]:
        """Run a live healthcheck and, on the configured→authorized rising edge, wake the
        agent to celebrate.

        This is the single source of truth for the "mailbox went live" signal: it fires on
        the *transition itself* — whatever achieved authorization (delegated sign-in, a
        password, application creds, a token refresh) — not on any one auth callback. A
        persisted ``notified`` flag makes the celebration fire once per elevation and
        re-arm if the connection later drops, so a heartbeat can call this repeatedly
        without double-celebrating. The celebration needs a conversation to wake; until one
        is supplied, the flag is left un-armed so the first call that carries a chat still
        fires.
        """
        result = await self.healthcheck_mailbox(tenant_id, mailbox_id)
        resolved_id = result.get("mailbox_id")
        if not isinstance(resolved_id, str):
            return result  # no mailbox to track yet
        state_key = self._connection_state_key(resolved_id)
        raw_state = await self._persistence.get_config(tenant_id, state_key)
        notified = bool(raw_state.get("notified")) if isinstance(raw_state, dict) else False
        now_authorized = bool(result.get("ok"))
        if now_authorized and not notified and conversation_id:
            mailbox = await self._real_mailbox(tenant_id, resolved_id)
            await self._conversation_manager.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.MAILBOX_CONNECTED,
                    EventSource(kind="user", identity=account_username or "operator"),
                    MailboxConnectedPayload(
                        mailbox_id=resolved_id,
                        provider=mailbox.provider,
                        account_username=account_username,
                    ),
                ),
                dispatch_wake=True,
            )
            await self._persistence.set_config(tenant_id, state_key, {"notified": True})
        elif not now_authorized and notified:
            # Connection dropped — re-arm so a genuine reconnect celebrates again.
            await self._persistence.set_config(tenant_id, state_key, {"notified": False})
        return result

    async def provide_secure_input_bundle(
        self,
        tenant_id: str,
        bundle_key: str,
        values: dict[str, str],
        *,
        actor: str = "api",
        source_kind: str = "user",
    ) -> dict[str, Any]:
        """Fill every pending field of a secure-input bundle in one call.

        Used when several secrets are collected together (e.g. a Microsoft Graph
        application's tenant_id + client_id + client_secret). Unmatched fields stay
        pending; the bundle's credential is written once all fields are provided.
        """
        requests = [
            request
            for request in await self.list_secure_input_requests(tenant_id)
            if request.bundle_key == bundle_key
        ]
        if not requests:
            raise PersistenceNotFoundError("secure input bundle")
        results: list[dict[str, Any]] = []
        for request in requests:
            if request.status == SecureInputStatus.PROVIDED:
                continue
            value = values.get(request.field_name)
            if value is None or not str(value).strip():
                continue
            results.append(
                await self.provide_secure_input(
                    tenant_id, request.id, value, actor=actor, source_kind=source_kind
                )
            )
        remaining = [
            request
            for request in await self.list_secure_input_requests(tenant_id)
            if request.bundle_key == bundle_key and request.status != SecureInputStatus.PROVIDED
        ]
        return {
            "bundle_key": bundle_key,
            "completed": not remaining,
            "pending_fields": [request.field_name for request in remaining],
            "results": results,
        }

    async def provide_secure_input(
        self,
        tenant_id: str,
        request_id: str,
        value: str,
        *,
        actor: str = "api",
        source_kind: str = "user",
    ) -> dict[str, Any]:
        request = await self._get_secure_input_request(tenant_id, request_id)
        if request.status == SecureInputStatus.PROVIDED:
            return {
                "request_id": request.id,
                "field_name": request.field_name,
                "stored_in": request.target_config_key,
                "completed": True,
            }
        request = request.model_copy(update={"status": SecureInputStatus.PROVIDED, "provided_at": utc_now()})
        await self._persistence.set_config(
            tenant_id,
            self._secure_input_request_key(request.id),
            request.model_dump(mode="json"),
        )

        completed = True
        if request.bundle_key is not None:
            raw_bundle = await self._persistence.get_config(tenant_id, request.bundle_key)
            if raw_bundle is None:
                raise PersistenceNotFoundError("SecureSecretBundleDraft")
            bundle = SecureSecretBundleDraft.model_validate(raw_bundle)
            values = dict(bundle.values)
            values[request.field_name] = value
            pending_fields = [field for field in bundle.pending_fields if field != request.field_name]
            updated_bundle = bundle.model_copy(update={"values": values, "pending_fields": pending_fields, "updated_at": utc_now()})
            if pending_fields:
                await self._persistence.set_config(tenant_id, request.bundle_key, updated_bundle.model_dump(mode="json"))
                completed = False
            else:
                credential = CredentialBundle(kind=updated_bundle.kind, values=values)
                await self._persistence.set_config(
                    tenant_id,
                    updated_bundle.target_config_key,
                    credential.model_dump(mode="json"),
                )
                await self._persistence.delete_config(tenant_id, request.bundle_key)
        else:
            await self._persistence.set_config(tenant_id, request.target_config_key, value)

        if request.conversation_id is not None:
            await self._conversation_manager.append_event(
                tenant_id,
                request.conversation_id,
                create_event(
                    request.conversation_id,
                    EventType.SECURE_INPUT_PROVIDED,
                    EventSource(kind=source_kind, identity=actor),
                    SecureInputProvidedPayload(
                        request_id=request.id,
                        field_name=request.field_name,
                        stored_in=request.target_config_key,
                    ),
                ),
                # Wake the agent only once the credential is fully provided (the last
                # field of a bundle), so it can resume and verify the connection.
                dispatch_wake=completed,
            )

        return {
            "request_id": request.id,
            "field_name": request.field_name,
            "stored_in": request.target_config_key,
            "completed": completed,
        }

