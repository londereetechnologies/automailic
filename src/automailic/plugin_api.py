"""Plugin session, auth exchange, and conversation context helpers."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from automailic.conversation_manager import ConversationManager
from automailic.domain import AgentRunState, ConversationRecord, utc_now
from automailic.drivers.manager import AsyncPersistedMailboxDriverManager
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError
from automailic.tool_framework import ToolValidationError


class PluginModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PluginProvider(StrEnum):
    MICROSOFT = "microsoft"
    GOOGLE = "google"
    SMTP = "smtp"
    IMAP = "imap"
    GENERIC = "generic"


class PluginAuthMethod(StrEnum):
    MSAL_POPUP = "msal_popup"
    OFFICE_JS = "office_js"
    GOOGLE_OAUTH = "google_oauth"
    CLIENT_SESSION = "client_session"
    TOKEN_EXCHANGE = "token_exchange"
    LOCAL_DEV = "local_dev"


class PluginAuthenticationError(RuntimeError):
    pass


class PluginAuthorizationError(RuntimeError):
    pass


class PluginSessionCreateRequest(PluginModel):
    provider: PluginProvider
    auth_method: PluginAuthMethod = PluginAuthMethod.TOKEN_EXCHANGE
    tenant_id: str
    user_id: str
    mailbox_ids: list[str] = Field(default_factory=list)
    external_token: str | None = None
    email: str | None = None
    plugin_origin: str | None = None
    expires_in_seconds: int = 3600
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_auth_material(self) -> PluginSessionCreateRequest:
        if self.auth_method in {
            PluginAuthMethod.MSAL_POPUP,
            PluginAuthMethod.OFFICE_JS,
            PluginAuthMethod.GOOGLE_OAUTH,
            PluginAuthMethod.TOKEN_EXCHANGE,
        } and not self.external_token:
            raise ValueError("external_token is required for delegated plugin token exchange")
        if self.expires_in_seconds < 60 or self.expires_in_seconds > 86_400:
            raise ValueError("expires_in_seconds must be between 60 and 86400")
        return self


class PluginSessionRecord(PluginModel):
    id: str
    tenant_id: str
    user_id: str
    provider: PluginProvider
    auth_method: PluginAuthMethod
    mailbox_ids: list[str] = Field(default_factory=list)
    email: str
    plugin_origin: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    last_validated_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class PluginContextCreateRequest(PluginModel):
    mailbox_id: str
    provider: str
    message_id: str | None = None
    internet_message_id: str | None = None

    @model_validator(mode="after")
    def _validate_message_locator(self) -> PluginContextCreateRequest:
        if self.message_id is None and self.internet_message_id is None:
            raise ValueError("message_id or internet_message_id is required")
        return self


class PluginInfo(PluginModel):
    server_version: str
    supported_providers: list[str] = Field(default_factory=list)
    authentication_methods: dict[str, list[str]] = Field(default_factory=dict)
    branding: dict[str, str] = Field(default_factory=dict)


# Mapping from PluginProvider values (sent by the in-host shell) to the
# driver-level provider strings stored in ProviderMessageRef.provider.
# Gmail messages are stored with provider="gmail" or "gmail_api" (both are
# valid aliases in the driver manager); the shell reports provider="google".
_PROVIDER_ALIASES: dict[str, list[str]] = {
    PluginProvider.GOOGLE: ["gmail", "gmail_api"],
    PluginProvider.MICROSOFT: ["graph", "microsoft", "office365"],
}


class PluginApiService:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        conversation_manager: ConversationManager,
        driver_manager: AsyncPersistedMailboxDriverManager,
        *,
        server_version: str,
        identity_verifiers: dict[str, Any] | None = None,
        trusted_microsoft_apps: Any | None = None,
    ) -> None:
        self._persistence = persistence
        # automailic.auth.TrustedAppsResolver: pins Microsoft sign-ins to this workspace's
        # Entra app + directory (check_microsoft_issuer). None only with injected test verifiers.
        self._trusted_microsoft_apps = trusted_microsoft_apps
        self._conversation_manager = conversation_manager
        self._driver_manager = driver_manager
        self._server_version = server_version
        # provider ("microsoft" / "google") -> automailic.auth.IdentityVerifier. Used to turn
        # the host's external token into a provider-verified email before minting a session.
        self._identity_verifiers = dict(identity_verifiers or {})

    def get_info(self) -> PluginInfo:
        return PluginInfo(
            server_version=self._server_version,
            supported_providers=[provider.value for provider in PluginProvider],
            authentication_methods={
                PluginProvider.MICROSOFT: [PluginAuthMethod.MSAL_POPUP, PluginAuthMethod.OFFICE_JS, PluginAuthMethod.TOKEN_EXCHANGE],
                PluginProvider.GOOGLE: [PluginAuthMethod.GOOGLE_OAUTH, PluginAuthMethod.TOKEN_EXCHANGE],
                PluginProvider.SMTP: [PluginAuthMethod.CLIENT_SESSION, PluginAuthMethod.LOCAL_DEV],
                PluginProvider.IMAP: [PluginAuthMethod.CLIENT_SESSION, PluginAuthMethod.LOCAL_DEV],
                PluginProvider.GENERIC: [PluginAuthMethod.TOKEN_EXCHANGE, PluginAuthMethod.LOCAL_DEV],
            },
            branding={"name": "Automailic", "icon": "thread-panel"},
        )

    async def create_session(
        self, request: PluginSessionCreateRequest, *, require_verified_identity: bool = True
    ) -> dict[str, Any]:
        """Mint a plugin session for ``request.user_id``.

        With ``require_verified_identity`` (any deployment that enforces sessions) the
        caller's claim is never trusted: ``external_token`` is presented to the provider
        (Graph ``/me`` / Google userinfo) and the verified email must belong to the named
        user. Methods with no external proof (``local_dev``, ``client_session``) and
        providers with no verifier are refused. Only the trusted local host — where every
        API route is already open to the caller — may skip verification.
        """
        try:
            user = await self._persistence.get_user(request.tenant_id, request.user_id)
        except PersistenceNotFoundError as exc:
            raise PluginAuthorizationError("unknown plugin user") from exc
        if request.email is not None and request.email.lower() != user.email.lower():
            raise PluginAuthorizationError("plugin session email does not match the selected user")
        if require_verified_identity:
            await self._verify_external_identity(request, user)
        accessible_mailboxes = await self._persistence.list_mailboxes(request.tenant_id, user_id=user.id)
        accessible_ids = {mailbox.id for mailbox in accessible_mailboxes}
        mailbox_ids = request.mailbox_ids or sorted(accessible_ids)
        disallowed = [mailbox_id for mailbox_id in mailbox_ids if mailbox_id not in accessible_ids]
        if disallowed:
            raise PluginAuthorizationError(f"mailboxes not accessible to user {user.id!r}: {', '.join(disallowed)}")

        token_suffix = secrets.token_urlsafe(24)
        token = f"{request.tenant_id}.{token_suffix}"
        expires_at = utc_now() + timedelta(seconds=request.expires_in_seconds)
        record = PluginSessionRecord(
            id=secrets.token_hex(8),
            tenant_id=request.tenant_id,
            user_id=user.id,
            provider=request.provider,
            auth_method=request.auth_method,
            mailbox_ids=mailbox_ids,
            email=user.email,
            plugin_origin=request.plugin_origin,
            expires_at=expires_at,
            metadata={
                **request.metadata,
                "token_received": bool(request.external_token),
                "exchange_method": request.auth_method,
            },
        )
        await self._persistence.set_config(
            request.tenant_id,
            self._session_key(token),
            record.model_dump(mode="json"),
        )
        return {"session_token": token, "session": self._session_summary(record)}

    async def _verify_external_identity(self, request: PluginSessionCreateRequest, user: Any) -> None:
        from automailic.auth import AppAuthError, enforce_identity_issuer  # noqa: PLC0415

        if request.auth_method in {PluginAuthMethod.LOCAL_DEV, PluginAuthMethod.CLIENT_SESSION}:
            raise PluginAuthenticationError(
                f"auth_method {request.auth_method.value!r} is only accepted on the trusted local host"
            )
        verifier = self._identity_verifiers.get(str(request.provider.value))
        if verifier is None or not request.external_token:
            raise PluginAuthenticationError(
                f"plugin sign-in for provider {request.provider.value!r} cannot be verified on this server"
            )
        try:
            identity = await verifier.verify(request.external_token)
            await enforce_identity_issuer(self._trusted_microsoft_apps, request.tenant_id, identity)
        except AppAuthError as exc:
            raise PluginAuthenticationError(str(exc)) from exc
        verified = identity.email.strip().lower()
        if verified == (user.email or "").strip().lower():
            return
        # The verified address may be a mailbox the user owns rather than their login email.
        for mailbox in await self._persistence.list_mailboxes(request.tenant_id, user_id=user.id):
            if (mailbox.address or "").strip().lower() == verified:
                return
        raise PluginAuthorizationError("the signed-in account does not belong to the selected user")

    async def validate_session_token(self, token: str) -> PluginSessionRecord:
        # T03.S3 — Timing-safe verification: parse the token format first, then
        # look up the session directly without branching on tenant existence.
        # We do NOT call _tenant_id_from_token (which did a get_tenant round-trip
        # that reveals whether the tenant prefix is valid via timing/error).
        # Instead: derive the tenant from the prefix, attempt get_config regardless,
        # and surface a uniform error for any failure mode.  The session key is a
        # SHA-256 hash of the full token so an attacker cannot enumerate valid keys.
        if "." not in token:
            raise PluginAuthenticationError("plugin session not found")
        tenant_id, _ = token.split(".", 1)
        if not tenant_id:
            raise PluginAuthenticationError("plugin session not found")

        session_key = self._session_key(token)
        # Fetch unconditionally — if the tenant doesn't exist the persistence layer
        # returns None or raises PersistenceNotFoundError; both map to "not found".
        try:
            raw = await self._persistence.get_config(tenant_id, session_key)
        except PersistenceNotFoundError:
            raw = None

        if raw is None:
            raise PluginAuthenticationError("plugin session not found")

        record = PluginSessionRecord.model_validate(raw)

        # Constant-time verification: confirm the stored record's tenant matches the
        # token's prefix using hmac.compare_digest so the comparison takes constant
        # time regardless of the input — prevents tenant-prefix oracle via timing.
        token_tenant, _ = token.split(".", 1)
        if not hmac.compare_digest(
            hashlib.sha256(token_tenant.encode("utf-8")).digest(),
            hashlib.sha256(record.tenant_id.encode("utf-8")).digest(),
        ):
            # Stored tenant doesn't match token prefix — treat as not found.
            raise PluginAuthenticationError("plugin session not found")

        if record.expires_at <= utc_now():
            await self._persistence.delete_config(tenant_id, session_key)
            raise PluginAuthenticationError("plugin session not found")

        updated = record.model_copy(update={"last_validated_at": utc_now()})
        await self._persistence.set_config(tenant_id, session_key, updated.model_dump(mode="json"))
        return updated

    async def get_recent_conversations(
        self,
        session: PluginSessionRecord,
        *,
        mailbox_id: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        mailbox_ids = await self._allowed_mailbox_ids(session)
        if mailbox_id is not None and mailbox_id not in mailbox_ids:
            raise PluginAuthorizationError(f"mailbox {mailbox_id!r} is not authorized for this session")
        conversations = await self._persistence.list_conversations(session.tenant_id, mailbox_id=mailbox_id)
        filtered = [conversation for conversation in conversations if conversation.mailbox_id in mailbox_ids]
        filtered.sort(key=lambda conversation: conversation.last_activity_at, reverse=True)
        return [await self._conversation_summary(conversation) for conversation in filtered[:limit]]

    async def get_badge(self, session: PluginSessionRecord) -> dict[str, Any]:
        pending_count = 0
        mailbox_ids = await self._allowed_mailbox_ids(session)
        for conversation, _ in await self._conversation_manager.get_pending_approvals_all(session.tenant_id):
            if conversation.mailbox_id not in mailbox_ids:
                continue
            pending_count += 1
        return {"pending_approvals": pending_count}

    async def resolve_context(
        self,
        session: PluginSessionRecord,
        *,
        message_id: str | None,
        provider: str | None,
        internet_message_id: str | None,
        mailbox_id: str | None,
    ) -> dict[str, Any]:
        conversation = await self._find_conversation(
            session,
            message_id=message_id,
            provider=provider,
            internet_message_id=internet_message_id,
        )
        if conversation is None:
            allowed_mailboxes = await self._allowed_mailbox_ids(session)
            if mailbox_id is not None and mailbox_id not in allowed_mailboxes:
                raise PluginAuthorizationError(f"mailbox {mailbox_id!r} is not authorized for this session")
            return {
                "conversation_id": None,
                "conversation_state": None,
                "automation_mode": None,
                "pending_approvals": 0,
                "agent_status": "idle",
                "last_activity_at": None,
                "mailbox_id": mailbox_id,
                "can_create": mailbox_id in allowed_mailboxes if mailbox_id is not None else False,
            }
        return {**await self._conversation_summary(conversation), "can_create": False}

    async def create_context(
        self,
        session: PluginSessionRecord,
        request: PluginContextCreateRequest,
    ) -> dict[str, Any]:
        existing = await self._find_conversation(
            session,
            message_id=request.message_id,
            provider=request.provider,
            internet_message_id=request.internet_message_id,
        )
        if existing is not None:
            return {**await self._conversation_summary(existing), "created": False}
        allowed_mailboxes = await self._allowed_mailbox_ids(session)
        if request.mailbox_id not in allowed_mailboxes:
            raise PluginAuthorizationError(f"mailbox {request.mailbox_id!r} is not authorized for this session")
        if request.message_id is None:
            raise ToolValidationError("message_id is required to create a conversation from mailbox content")
        driver = await self._driver_manager.get_driver(session.tenant_id, request.mailbox_id)
        raw_message = await driver.get_message(request.mailbox_id, request.message_id)
        result = await self._conversation_manager.ingest_message(
            request.mailbox_id, raw_message, background_wake=True, tenant_id=session.tenant_id
        )
        conversation = await self._persistence.get_conversation(session.tenant_id, result.conversation_id)
        return {**await self._conversation_summary(conversation), "created": result.created}

    async def get_conversation(self, session: PluginSessionRecord, conversation_id: str) -> ConversationRecord:
        conversation = await self._persistence.get_conversation(session.tenant_id, conversation_id)
        await self._assert_conversation_allowed(session, conversation)
        return conversation

    async def list_events(
        self,
        session: PluginSessionRecord,
        conversation_id: str,
        *,
        since_sequence: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        conversation = await self.get_conversation(session, conversation_id)
        del conversation
        events = await self._conversation_manager.get_events(
            session.tenant_id,
            conversation_id,
            since_sequence=since_sequence,
            limit=limit,
        )
        return [event.model_dump(mode="json") for event in events]

    async def list_pending_approvals(self, session: PluginSessionRecord, conversation_id: str) -> list[dict[str, Any]]:
        conversation = await self.get_conversation(session, conversation_id)
        del conversation
        approvals = await self._conversation_manager.get_pending_approvals(session.tenant_id, conversation_id)
        return [event.model_dump(mode="json") for event in approvals]

    async def _find_conversation(
        self,
        session: PluginSessionRecord,
        *,
        message_id: str | None,
        provider: str | None,
        internet_message_id: str | None,
    ) -> ConversationRecord | None:
        conversation: ConversationRecord | None = None
        if internet_message_id is not None:
            conversation = await self._conversation_manager.get_conversation_by_message_id(
                session.tenant_id,
                internet_message_id,
            )
        if conversation is None and message_id is not None and provider is not None:
            # Try the provider string as given first (handles callers that already
            # pass the driver-level string, e.g. "gmail" or "graph").
            conversation = await self._conversation_manager.get_conversation_by_provider_id(
                session.tenant_id,
                provider,
                message_id,
            )
            # If not found, try driver-level aliases for the PluginProvider value.
            # The Gmail web app reports provider="google" but messages are stored with
            # provider="gmail" or "gmail_api" (the driver manager alias).  Similarly
            # the Outlook shell reports provider="microsoft" while messages may be
            # stored under "graph" or "office365".
            if conversation is None:
                for alias in _PROVIDER_ALIASES.get(provider, []):
                    conversation = await self._conversation_manager.get_conversation_by_provider_id(
                        session.tenant_id,
                        alias,
                        message_id,
                    )
                    if conversation is not None:
                        break
        if conversation is None:
            return None
        # Multi-account scoping: verify the conversation belongs to one of the
        # session's allowed mailboxes before returning it.  This prevents a user
        # who has sessions for several connected accounts from seeing conversations
        # that belong to a mailbox outside their current session scope.
        await self._assert_conversation_allowed(session, conversation)
        return conversation

    async def _assert_conversation_allowed(self, session: PluginSessionRecord, conversation: ConversationRecord) -> None:
        if conversation.mailbox_id not in await self._allowed_mailbox_ids(session):
            raise PluginAuthorizationError(
                f"conversation {conversation.id!r} is not accessible to this plugin session"
            )

    async def _allowed_mailbox_ids(self, session: PluginSessionRecord) -> set[str]:
        if session.mailbox_ids:
            return set(session.mailbox_ids)
        return {
            mailbox.id for mailbox in await self._persistence.list_mailboxes(session.tenant_id, user_id=session.user_id)
        }

    async def _conversation_summary(self, conversation: ConversationRecord) -> dict[str, Any]:
        active_run = await self._persistence.get_active_run(conversation.tenant_id, conversation.id)
        agent_status = "idle"
        if active_run is not None:
            if active_run.state == AgentRunState.RUNNING:
                agent_status = "thinking"
            elif active_run.state == AgentRunState.WAITING_APPROVAL:
                agent_status = "waiting_approval"
            else:
                agent_status = active_run.state
        elif conversation.pending_approvals > 0:
            agent_status = "waiting_approval"
        return {
            "conversation_id": conversation.id,
            "conversation_state": conversation.state,
            "automation_mode": conversation.automation_mode,
            "pending_approvals": conversation.pending_approvals,
            "agent_status": agent_status,
            "last_activity_at": conversation.last_activity_at,
            "mailbox_id": conversation.mailbox_id,
            "subject": conversation.subject,
            "participants": list(conversation.participants),
        }

    def _session_summary(self, session: PluginSessionRecord) -> dict[str, Any]:
        return {
            "session_id": session.id,
            "tenant_id": session.tenant_id,
            "user_id": session.user_id,
            "provider": session.provider,
            "auth_method": session.auth_method,
            "mailbox_ids": list(session.mailbox_ids),
            "email": session.email,
            "plugin_origin": session.plugin_origin,
            "created_at": session.created_at,
            "expires_at": session.expires_at,
            "last_validated_at": session.last_validated_at,
        }

    async def _tenant_id_from_token(self, token: str) -> str:
        # T03.S3 — This helper is retained for callers outside validate_session_token
        # but NOTE: callers should prefer the full validate_session_token path which
        # avoids the extra get_tenant round-trip that leaks tenant existence.
        # Here we keep the get_tenant call but unify the error message so the
        # response does not distinguish "bad format" from "unknown tenant".
        if "." not in token:
            raise PluginAuthenticationError("plugin session not found")
        tenant_id, _ = token.split(".", 1)
        if not tenant_id:
            raise PluginAuthenticationError("plugin session not found")
        try:
            await self._persistence.get_tenant(tenant_id)
        except PersistenceNotFoundError as exc:
            # Uniform error — do not reveal whether the tenant prefix is valid.
            raise PluginAuthenticationError("plugin session not found") from exc
        return tenant_id

    def _session_key(self, token: str) -> str:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return f"plugin.session.{digest}"