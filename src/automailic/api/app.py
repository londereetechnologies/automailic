"""Minimal phase 5 FastAPI application factory."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import secrets
import struct
import urllib.parse
import zlib
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from automailic.api.host_guard import HostOriginGuard, PathScopedCORS
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from automailic.alerts import (
    AggregateMonitor,
    AggregateRule,
    AlertSeverity,
    AlertSource,
    AudienceSpec,
    reset_alert_store,
    tenant_alert_topic,
)
from automailic.bootstrap import RuntimeServices, bootstrap_all_tenants, refresh_agent_runtime
from automailic.ingest import MailWatchSupervisor, WatchStateStore
from automailic.logging_config import configure_logging
from automailic.conversation_manager import ConversationFilters
from automailic.domain import (
    AgentRunState,
    ArtifactRecord,
    AutomationMode,
    ConversationRecord,
    ConversationState,
    SEARCH_CONVERSATION_TYPE,
    SHARED_MAILBOX_OWNER_ID,
    SEARCH_TOOL_ACTIVATION_GLOB,
    is_search_conversation,
)
from automailic.contacts import ContactService
from automailic.drivers.common import parse_from_header
from automailic.drivers.manager import ensure_async_driver_manager
from automailic import authz, net_guard
from automailic.api.rate_limit import RateLimitMiddleware, make_rate_limit_middleware_kwargs
from automailic.identity import parse_threading_headers
from automailic.branding import BRANDING_CONFIG_KEY, merge_branding, sanitize_branding_update
from automailic.email import (
    AuthenticationError,
    AuthorizationError,
    EmailDriverError,
    EmailNotFoundError,
    OutboundAttachment,
    OutboundMessage,
    RawMessage,
)
from automailic.events import (
    AgentRunCancelledPayload,
    ApprovalDeniedPayload,
    ApprovalGrantedPayload,
    ApprovalModifiedPayload,
    AutomationStartRequestedPayload,
    ConversationCreatedPayload,
    ConversationViewedPayload,
    EmailArchivedPayload,
    EmailDeletedPayload,
    EmailDraftCreatedPayload,
    EmailDraftDiscardedPayload,
    EmailDraftUpdatedPayload,
    EmailFlaggedPayload,
    EmailForwardedPayload,
    EmailMovedPayload,
    EmailSentPayload,
    EventSource,
    EventType,
    ModeChangedPayload,
    SystemNotePayload,
    create_event,
    create_user_chat_event,
    generate_event_id,
    get_event_bus,
)
from automailic.persistence.base import InvalidStateError, PersistenceNotFoundError, ensure_async_persistence
from automailic.auth import (
    AppAuthError,
    AppAuthService,
    AppSessionRecord,
    AppSessionService,
    GoogleIdentityVerifier,
    GoogleSignInVerifier,
    IdentityVerifier,
    MicrosoftGraphVerifier,
    Principal,
    TrustedMicrosoftApp,
)
from automailic.drivers.rest import HttpxAsyncClient
from automailic.plugin_api import (
    PluginApiService,
    PluginAuthenticationError,
    PluginAuthorizationError,
    PluginAuthMethod,
    PluginContextCreateRequest,
    PluginSessionCreateRequest,
    PluginSessionRecord,
)
from automailic.rules import (
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleMatchConditions,
)
from automailic.domain import RuleScope, RuleScopeKind
from automailic.visibility import is_workspace_manager
from automailic.runtime_bootstrap import AgentRuntimeProvider, EmbeddingProvider
from automailic.setup_tools import (
    MailboxConfigurationRequest,
    McpServerManifest,
    SetupStatus,
    SkillDefinition,
    ToolRegistrationManifest,
)
from automailic.tool_framework import (
    ToolExecutionContext,
    ToolUnavailableError,
    ToolValidationError,
)
import automailic.audit as _audit  # T14.C1 — audit registration + export endpoint
from automailic.web import build_frame_urls, mount_ui_assets, ui_router, well_known_router
from types import SimpleNamespace
from automailic.api.routes import register_system
from automailic.api.routes import register_auth
from automailic.api.routes import register_plugin
from automailic.api.routes import register_conversations
from automailic.api.routes import register_alerts
from automailic.api.routes import register_watches
from automailic.api.routes import register_config
from automailic.api.routes import register_drafts
from automailic.api.routes import register_search
from automailic.api.routes import register_mail
from automailic.api.routes import register_org
from automailic.api._constants import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    DEFAULT_REMOTE_IMAGE_MODE,
    MAIL_REMOTE_IMAGES_CONFIG_KEY,
    PLUGIN_EMBED_ORIGINS,
    REMOTE_IMAGE_MODES,
    SESSION_COOKIE_NAME,
    SYSTEM_MAILBOX_ID,
    _AUTH_EXEMPT_PREFIXES,
    _MUTATING_METHODS,
)
from automailic.api._helpers import (
    _decode_outbound_attachments,
    _make_attachment_fetcher,
    _outbound_from_draft_content,
    _public_origin,
    _read_session_token,
    _serialize_draft_attachments,
    build_folder_tree,
)
from automailic.api.models import (
    AcceptInvitationRequest,
    AgentRuntimeBootstrapRequest,
    AggregateRuleRequest,
    ApiModel,
    ApiSettings,
    BackupExportRequest,
    BackupImportRequest,
    BrandingUpdateRequest,
    ConfirmConnectionRequest,
    ConversationApprovalRequest,
    ConversationChatRequest,
    ConversationCompleteRequest,
    ConversationCreateRequest,
    ConversationDenyRequest,
    ConversationFileUploadRequest,
    ConversationModeRequest,
    ConversationPauseRequest,
    ConversationStartRequest,
    ConversationViewRequest,
    DraftCreateRequest,
    DraftEditRequest,
    DraftUpdateRequest,
    EmbeddingBootstrapRequest,
    EmbeddingSecretRequest,
    InviteUserRequest,
    MailFlagsRequest,
    MailForwardRequest,
    MailMoveRequest,
    MailReplyRequest,
    MailSendRequest,
    MailTrashRequest,
    MapUserToSharedMailboxRequest,
    McpServerRegisterRequest,
    OAuthLoginRequest,
    OutboundAttachmentInput,
    PluginQuickActionRequest,
    RegisterSharedMailboxRequest,
    RuleCreateRequest,
    RuleTestRequest,
    RuleUpdateRequest,
    SearchApproveRequest,
    SearchChatRequest,
    SearchCreateRequest,
    SearchRequeryRequest,
    SecureInputBundleRequest,
    SecureInputProvisionRequest,
    SetDefaultResponderRequest,
    SkillCreateRequest,
    SsoCallbackRequest,
    ToolRegisterRequest,
    ToolScopeRequest,
    WatchCreateRequest,
    resolve_desktop_oauth,
)


# Matches automailic.cli.SYSTEM_MAILBOX_ID; duplicated locally to avoid a circular import
# between automailic.api.app and automailic.cli (cli imports create_app/ApiSettings from here).

# Per-mailbox (falling back to tenant) remote-image policy for the display iframe.
# "proxy" (default) rewrites remote <img> through the same-origin image proxy so emails
# render as intended while the sender's host never sees the client; "block" keeps CSP
# `img-src data:` so no remote image loads. See html_email.MAIL_REMOTE_IMAGES_CONFIG_KEY
# and the display hardening in html_email.build_display_document.

# Origins that host the Automailic plugin panel. These are the hosts that embed
# the taskpane iframe and make fetch/WebSocket calls to /api/plugin/*.
# The list is intentionally explicit — no wildcard — so CORS is not opened to
# arbitrary origins.  Callers can extend it via ApiSettings.cors_allow_origins.


logger = logging.getLogger(__name__)


# The browser carries the minted session token in this HttpOnly cookie (so SSE,
# the image proxy, and downloads — which can't set Authorization — are covered);
# programmatic clients may send it as an Authorization: Bearer token instead.

# /api/* prefixes that must stay reachable without a session even in enforced mode:
# the login routes themselves, the plugin surface (which carries its own bearer session
# auth), and provider push webhooks (authenticated by the provider's validation token,
# not our session — they can't carry our cookie). /health lives outside /api/.

# Double-submit CSRF: a non-HttpOnly cookie the first-party UI reads and echoes in a
# header. A cross-site page can't read our cookie, so it can't forge the matching
# header — and CORS preflight blocks the custom header cross-origin anyway. Required
# only on cookie-authenticated state-changing requests (Bearer clients aren't CSRF-able).


# --- Domain 10 T-E.1: Onboarding / invitation & shared-address mapping ---


async def _reconcile_rag_in_background(runtime: RuntimeServices) -> None:
    """Startup RAG backfill (Domain 09: "reconcile runs on startup"). Best-effort."""
    from automailic.bootstrap import reconcile_rag

    try:
        stats = await reconcile_rag(runtime)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - never affect the app
        logger.exception("rag: startup reconcile failed")
        return
    for tenant_id, counts in stats.items():
        if isinstance(counts, dict) and (counts.get("indexed") or counts.get("failed")):
            logger.info("rag: reconciled tenant %s: %s", tenant_id, counts)


async def _refresh_mcp_servers_in_background(runtime: RuntimeServices) -> None:
    """Startup MCP reconnect: discover live tools for every enabled server. Best-effort."""
    try:
        for tenant in await runtime.persistence.list_tenants():
            for server in await runtime.setup_service.list_mcp_servers(tenant.id):
                if not server.enabled:
                    continue
                try:
                    result = await runtime.setup_service.refresh_mcp_server(
                        tenant.id, server.id, actor="startup"
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.exception("mcp: startup refresh failed for %s/%s", tenant.id, server.id)
                    continue
                logger.info(
                    "mcp: %s/%s %s (%d tools)",
                    tenant.id, server.id,
                    "connected" if result.get("connected") else "not connected",
                    len(result.get("tool_ids", [])),
                )
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("mcp: startup refresh failed")


def create_app(
    runtime: RuntimeServices,
    settings: ApiSettings | None = None,
    *,
    identity_verifiers: dict[str, IdentityVerifier] | None = None,
    enforce_issuer_pin: bool | None = None,
) -> FastAPI:
    configure_logging()
    resolved_settings = settings or ApiSettings()
    async_persistence = ensure_async_persistence(runtime.persistence)
    async_driver_manager = ensure_async_driver_manager(runtime.driver_manager)
    # Session auth that inherits identity from the mail server (see automailic.auth).
    # `identity_verifiers` is injectable so tests can supply a fake provider; in
    # production we verify Microsoft sign-ins against Graph /me. Google slots in here.
    app_session_service = AppSessionService(async_persistence)
    resolved_verifiers: dict[str, IdentityVerifier] = identity_verifiers or {
        "microsoft": MicrosoftGraphVerifier(HttpxAsyncClient()),
        "google": GoogleIdentityVerifier(HttpxAsyncClient()),
    }
    # Microsoft sign-ins are pinned to this workspace's Entra app(s) + directory
    # (auth.check_microsoft_issuer). Always on with the real verifiers; tests that inject
    # fake verifiers opt in with enforce_issuer_pin=True.
    entra_sign_in_app = (
        TrustedMicrosoftApp(resolved_settings.entra_sign_in_client_id, resolved_settings.entra_sign_in_tenant_id)
        if resolved_settings.entra_sign_in_client_id
        else None
    )
    # The desktop app signs in with its own Entra registration (a native-app client, published
    # in /api/auth/descriptor), so its appid is trusted alongside the web sign-in's. Its
    # directory defaults to the web sign-in's; "common" admits personal accounts only.
    resolved_settings = resolved_settings.model_copy(
        update={
            "desktop_oauth": resolve_desktop_oauth(
                resolved_settings.desktop_oauth, web_sign_in_tenant_id=resolved_settings.entra_sign_in_tenant_id
            )
        }
    )
    desktop_microsoft = resolved_settings.desktop_oauth.get("microsoft")
    desktop_sign_in_app = (
        TrustedMicrosoftApp(desktop_microsoft.client_id, desktop_microsoft.tenant_id)
        if desktop_microsoft is not None and desktop_microsoft.client_id
        else None
    )

    async def _trusted_microsoft_apps(tenant_id: str) -> list[TrustedMicrosoftApp]:
        apps = [app for app in (entra_sign_in_app, desktop_sign_in_app) if app is not None]
        for mailbox in await async_persistence.list_mailboxes(tenant_id):
            if mailbox.provider in {"system", "gmail", "google", "local"} or mailbox.settings.get("system_mailbox"):
                continue
            # An app attached to a mailbox vouches for everyone who signs in here, so only the
            # host's own (or a shared) mailbox can bring one: a member naming their own
            # directory could otherwise sign in as anybody, the host included.
            if mailbox.user_id != SHARED_MAILBOX_OWNER_ID and not await is_workspace_manager(
                async_persistence, tenant_id, mailbox.user_id
            ):
                continue
            try:
                descriptor = await runtime.setup_service.sso_descriptor(tenant_id, mailbox.id)
            except Exception:  # noqa: BLE001 — a half-configured mailbox just isn't a sign-in app
                logger.debug("auth: no sign-in app for mailbox %s", mailbox.id, exc_info=True)
                continue
            if descriptor.get("ready") and descriptor.get("client_id"):
                apps.append(TrustedMicrosoftApp(str(descriptor["client_id"]), descriptor.get("tenant_id") or None))
        return apps

    pin_issuer = identity_verifiers is None if enforce_issuer_pin is None else enforce_issuer_pin
    issuer_resolver = _trusted_microsoft_apps if pin_issuer else None
    plugin_service = PluginApiService(
        async_persistence,
        runtime.conversation_manager,
        async_driver_manager,
        server_version=resolved_settings.version,
        identity_verifiers=resolved_verifiers,
        trusted_microsoft_apps=issuer_resolver,
    )
    # Signing in to Automailic itself with Google is pinned to the operator's own OAuth
    # clients: the web UI's (AUTOMAILIC_GOOGLE_CLIENT_ID, ID tokens) and the desktop app's
    # (AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID, access tokens). With neither, Google is refused.
    # The plugin path above keeps the access-token verifier: there the token comes from the
    # Gmail add-on host and is matched to a user who already has a session.
    login_verifiers = dict(resolved_verifiers)
    if identity_verifiers is None:
        desktop_google = resolved_settings.desktop_oauth.get("google")
        google_clients = [
            cid
            for cid in (
                resolved_settings.google_sign_in_client_id,
                desktop_google.client_id if desktop_google is not None else None,
            )
            if cid
        ]
        if google_clients:
            login_verifiers["google"] = GoogleSignInVerifier(HttpxAsyncClient(), google_clients)
        else:
            login_verifiers.pop("google", None)
    app_auth_service = AppAuthService(
        async_persistence, app_session_service, login_verifiers, trusted_microsoft_apps=issuer_resolver
    )
    # Connecting a mailbox by signing in to it, with the operator's own OAuth clients.
    from automailic.mailbox_connect import (  # noqa: PLC0415
        GOOGLE,
        MICROSOFT,
        MailboxConnectService,
        MailboxOAuthClient,
    )

    mailbox_clients: dict[str, MailboxOAuthClient] = {}
    if resolved_settings.google_sign_in_client_id and resolved_settings.google_client_secret:
        mailbox_clients[GOOGLE] = MailboxOAuthClient(
            resolved_settings.google_sign_in_client_id, resolved_settings.google_client_secret
        )
    if (
        resolved_settings.entra_sign_in_client_id
        and resolved_settings.entra_sign_in_tenant_id
        and resolved_settings.entra_client_secret
    ):
        mailbox_clients[MICROSOFT] = MailboxOAuthClient(
            resolved_settings.entra_sign_in_client_id,
            resolved_settings.entra_client_secret,
            resolved_settings.entra_sign_in_tenant_id,
        )

    async def _mailbox_connected(tenant_id: str, mailbox_id: str) -> None:
        # Drop the cached driver (it holds the old credential), then start watching its mail.
        from automailic.bootstrap import invalidate_tool_readiness  # noqa: PLC0415

        try:
            await async_driver_manager.close_mailbox(tenant_id, mailbox_id)
            if resolved_settings.mail_watch_enabled:
                await mail_watch_supervisor.restart_mailbox(tenant_id, mailbox_id)
        except Exception:  # noqa: BLE001 - the mailbox is connected; the watch can be retried
            logger.exception("mailbox-connect: starting the mail watch failed for %s/%s", tenant_id, mailbox_id)
        invalidate_tool_readiness(tenant_id)

    mailbox_connect_service = MailboxConnectService(
        async_persistence, HttpxAsyncClient(), mailbox_clients, on_connected=_mailbox_connected
    )
    # Remembered devices: long-lived phone/desktop/browser sign-ins (automailic.devices).
    from automailic.devices import DeviceService  # noqa: PLC0415

    async def _forget_device_push(tenant_id: str, device_id: str) -> None:
        # A signed-out device stops getting alert pushes. The push service is built by
        # register_push after this, so look it up when a device is signed out.
        push_service = getattr(app.state, "push_service", None)
        if push_service is not None:
            await push_service.remove_for_device(tenant_id, device_id)

    device_service = DeviceService(
        async_persistence, app_session_service, on_revoke=[_forget_device_push]
    )

    # Domain 13 — the process-wide cross-conversation alert store, publishing onto the shared
    # EventBus so the Attention stream is delivered regardless of which conversation is open.
    # Shared (via the singleton) with background producers like the conversation manager's
    # rule notify/escalate emission. Reset on construction so each app instance starts clean.
    alert_store = reset_alert_store()
    # The aggregate tier (Domain 13 P3): watches counts/ages across the alert population and
    # fires self-resolving breach alerts when a threshold is crossed.
    aggregate_monitor = AggregateMonitor(alert_store, async_persistence)

    watch_store = WatchStateStore(async_persistence)
    mail_watch_supervisor = MailWatchSupervisor(
        runtime,
        watch_store,
        notification_url=resolved_settings.mail_watch_notification_url,
        # config.json / env / `serve` flag mail_watch_poll_seconds; else the supervisor's default.
        **(
            {"poll_interval": resolved_settings.mail_watch_poll_seconds}
            if resolved_settings.mail_watch_poll_seconds is not None
            else {}
        ),
    )
    # --- connections: chat parity --- the assistant's mailbox Check now (connections.check)
    # restarts a stopped mail watch the way the Connections screen's does.
    from automailic.setup.connection_tools import attach_mail_watch

    attach_mail_watch(runtime, mail_watch_supervisor)
    # --- end connections: chat parity ---

    # T14.C1 — initialise the process-level audit writer once per app instance.
    _audit.init_audit()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await bootstrap_all_tenants(runtime)
        # A supervisor start failure must never crash app startup.
        if resolved_settings.mail_watch_enabled:
            try:
                await mail_watch_supervisor.start()
            except Exception:  # noqa: BLE001
                logger.exception("mail-watch: supervisor failed to start")
        # Backfill the vector index for whatever is already stored (no-op until an embedding
        # model is configured). Runs in the background so a large corpus never delays startup.
        reconcile_task: asyncio.Task[None] | None = None
        if runtime.rag_indexer is not None:
            reconcile_task = asyncio.create_task(_reconcile_rag_in_background(runtime), name="rag-reconcile")
        # Connect registered MCP servers so their tools are healthy (callable) before any
        # rule or skill needs them — otherwise they stay UNAVAILABLE until someone
        # remembers to run mcp.refresh.
        mcp_task = asyncio.create_task(_refresh_mcp_servers_in_background(runtime), name="mcp-refresh")
        # Programs' `later:` actions (automailic/delayed_actions.py): due ones run about once a minute.
        later_task: asyncio.Task[None] | None = None
        if resolved_settings.mail_watch_enabled and getattr(runtime, "delayed_action_service", None) is not None:
            later_task = asyncio.create_task(runtime.delayed_action_service.run_forever(), name="program-later")
        # --- mcp oauth --- periodic sign-in checks: refresh ahead of expiry, and raise the
        # Reconnect alert before customer work hits a dead connection (docs/mcp-oauth.md).
        mcp_oauth_checks = asyncio.create_task(
            runtime.setup_service.mcp_oauth.run_background_checks(), name="mcp-oauth-checks"
        )
        # --- end mcp oauth ---
        # Web Push (automailic/push): alerts reach subscribed devices while the app is closed.
        push_dispatcher = getattr(_.state, "push_dispatcher", None)
        if push_dispatcher is not None:
            try:
                await push_dispatcher.start()
            except Exception:  # noqa: BLE001 — push is best effort; never block startup
                logger.exception("push: dispatcher failed to start")
        try:
            yield
        finally:
            if push_dispatcher is not None:
                await push_dispatcher.stop()
            if reconcile_task is not None and not reconcile_task.done():
                reconcile_task.cancel()
            if not mcp_task.done():
                mcp_task.cancel()
            if later_task is not None and not later_task.done():
                later_task.cancel()
            if not mcp_oauth_checks.done():  # --- mcp oauth ---
                mcp_oauth_checks.cancel()
            # Stop warm MCP server processes / connections (the pool stays usable).
            await runtime.setup_service.close_mcp_sessions()
            if resolved_settings.mail_watch_enabled:
                try:
                    await mail_watch_supervisor.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("mail-watch: supervisor failed to stop cleanly")
            await runtime.driver_manager.close()

    app = FastAPI(
        title=resolved_settings.title,
        version=resolved_settings.version,
        docs_url="/docs" if resolved_settings.docs_enabled else None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.state.settings = resolved_settings
    app.state.mail_watch_supervisor = mail_watch_supervisor
    app.state.alert_store = alert_store
    mount_ui_assets(app)
    app.include_router(ui_router)
    app.include_router(well_known_router)

    # CORS is path-scoped: the operator's explicit origins apply everywhere, while the
    # well-known plugin embedding origins (Outlook, Gmail, local plugin dev servers) only
    # reach /api/plugin/* — the bearer-token surface they exist for. Giving them
    # credentialed reach into the whole API would let any page on those origins read it.
    _plugin_cors_origins = list(
        dict.fromkeys(
            [*resolved_settings.cors_allow_origins, *(PLUGIN_EMBED_ORIGINS if resolved_settings.plugin_cors_enabled else [])]
        )
    )
    _effective_cors_origins = _plugin_cors_origins  # exposed on deps (union of both policies)
    if _plugin_cors_origins or resolved_settings.cors_allow_origins:
        app.add_middleware(
            PathScopedCORS,
            plugin_origins=_plugin_cors_origins,
            general_origins=list(resolved_settings.cors_allow_origins),
        )

    @app.middleware("http")
    async def add_request_id(request: Request, call_next):  # type: ignore[no-untyped-def]
        request_id = uuid4().hex
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.middleware("http")
    async def session_gate(request: Request, call_next):  # type: ignore[no-untyped-def]
        """The single chokepoint for the session principal: (1) best-effort validate any
        token and stash the record on request.state — so get_tenant_id pins to the session
        tenant and require_principal/ownership guards see it, in either mode; (2) in
        enforced mode, 401 any guarded /api/* call without a valid session; (3) CSRF —
        require the double-submit header on cookie-authenticated state-changing requests.
        No-op for header-only callers (no cookie/token), so the trusted localhost posture
        and the existing suite are unaffected."""
        path = request.url.path
        guarded_api = path.startswith("/api/") and not path.startswith(_AUTH_EXEMPT_PREFIXES)
        token = _read_session_token(request)
        if token:
            try:
                request.state.session_record = await app_session_service.validate(token)
            except AppAuthError as exc:
                if resolved_settings.require_session and guarded_api:
                    return JSONResponse(
                        status_code=401,
                        content={"error": {"code": "unauthenticated", "message": str(exc)}},
                    )
        elif resolved_settings.require_session and guarded_api:
            return JSONResponse(
                status_code=401,
                content={"error": {"code": "unauthenticated", "message": "authentication required"}},
            )

        # CSRF: cookie-authenticated mutations to our API (the plugin surface uses bearer
        # tokens, which aren't CSRF-able, so it's excluded). Login carries no cookie yet,
        # so it's naturally exempt; logout and business mutations are protected.
        if (
            request.method in _MUTATING_METHODS
            and path.startswith("/api/")
            and not path.startswith("/api/plugin/")
            and request.cookies.get(SESSION_COOKIE_NAME)
        ):
            csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME)
            csrf_header = request.headers.get(CSRF_HEADER_NAME)
            if not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
                return JSONResponse(
                    status_code=403,
                    content={"error": {"code": "csrf_failed", "message": "CSRF token missing or invalid"}},
                )
        return await call_next(request)

    # T14.B1 — rate limiting + request-size caps.
    # Applied when require_session is True (non-loopback / server deployment).
    # The local single-operator dev loop (require_session=False) is unrestricted
    # so `automailic serve` on localhost keeps its frictionless posture.
    if resolved_settings.require_session:
        app.add_middleware(RateLimitMiddleware, **make_rate_limit_middleware_kwargs())

    @app.exception_handler(PersistenceNotFoundError)
    async def _handle_not_found(_: Request, exc: PersistenceNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"error": {"code": "not_found", "message": str(exc)}})

    @app.exception_handler(InvalidStateError)
    async def _handle_invalid_state(_: Request, exc: InvalidStateError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"error": {"code": "invalid_state", "message": str(exc)}})

    @app.exception_handler(EmailNotFoundError)
    async def _handle_email_not_found(_: Request, exc: EmailNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"error": {"code": "email_not_found", "message": str(exc)}})

    @app.exception_handler(AuthenticationError)
    async def _handle_email_authentication(_: Request, exc: AuthenticationError) -> JSONResponse:
        return JSONResponse(status_code=401, content={"error": {"code": "email_authentication_error", "message": str(exc)}})

    @app.exception_handler(AuthorizationError)
    async def _handle_email_authorization(_: Request, exc: AuthorizationError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"error": {"code": "email_authorization_error", "message": str(exc)}})

    @app.exception_handler(EmailDriverError)
    async def _handle_email_driver(_: Request, exc: EmailDriverError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"error": {"code": "email_driver_error", "message": str(exc)}})

    @app.exception_handler(ToolValidationError)
    async def _handle_validation(_: Request, exc: ToolValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"error": {"code": "validation_error", "message": str(exc)}})

    @app.exception_handler(ToolUnavailableError)
    async def _handle_unavailable(_: Request, exc: ToolUnavailableError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"error": {"code": "tool_unavailable", "message": str(exc)}})

    @app.exception_handler(PluginAuthenticationError)
    async def _handle_plugin_auth(_: Request, exc: PluginAuthenticationError) -> JSONResponse:
        return JSONResponse(status_code=401, content={"error": {"code": "plugin_authentication_error", "message": str(exc)}})

    @app.exception_handler(PluginAuthorizationError)
    async def _handle_plugin_authorization(_: Request, exc: PluginAuthorizationError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"error": {"code": "plugin_authorization_error", "message": str(exc)}})

    def diagnostics_payload(*, status: str, ready: bool, checks: dict[str, object]) -> dict[str, object]:
        return {
            "service": "automailic-api",
            "status": status,
            "ready": ready,
            "version": resolved_settings.version,
            "mode": "local" if resolved_settings.local_mode else "server",
            "checks": checks,
        }

    async def readiness_payload() -> tuple[int, dict[str, object]]:
        checks: dict[str, object] = {
            "rules_engine": {"status": "ok"},
            "tool_registry": {"status": "ok"},
        }
        overall_status = "ok"
        ready = True
        try:
            tenants = await async_persistence.list_tenants()
            checks["persistence"] = {"status": "ok", "tenant_count": len(tenants)}
        except Exception as exc:  # pragma: no cover - exercised via integration test monkeypatch
            checks["persistence"] = {"status": "unavailable", "error_type": type(exc).__name__}
            overall_status = "unavailable"
            ready = False

        agent_runtime_status = "ok" if runtime.agent_runtime is not None else "disabled"
        checks["agent_runtime"] = {"status": agent_runtime_status}
        if overall_status == "ok" and agent_runtime_status != "ok":
            overall_status = "degraded"

        status_code = 200 if ready else 503
        return status_code, diagnostics_payload(status=overall_status, ready=ready, checks=checks)


    # ---------------------------------------------------------------------- #
    # Outlook add-in shell routes                                             #
    # The manifest generated by manifest.py points SourceLocation at          #
    # /outlook/taskpane.html and icons at /static/outlook/icon-{size}.png.   #
    # Lane C will replace taskpane.html with the built bundle; icons fall     #
    # back to a dynamically-generated 1px placeholder so the manifest loads   #
    # without a 404 when the physical PNG files are absent.                   #
    # ---------------------------------------------------------------------- #

    _TASKPANE_HTML = Path(__file__).resolve().parent.parent / "web" / "static" / "outlook" / "taskpane.html"
    _OUTLOOK_STATIC = Path(__file__).resolve().parent.parent / "web" / "static" / "outlook"

    def _make_placeholder_png(size: int) -> bytes:
        """Generate a minimal, spec-valid single-colour PNG at the given square size.

        Used as a fallback when the physical icon file is absent so the Outlook
        manifest can load without returning 404 for icon URLs.
        The PNG is a solid Automailic-brand-blue square (hex #6478C8).
        """
        color = (100, 120, 200)  # #6478C8
        scanline = b"\x00" + bytes(color) * size
        raw = scanline * size

        def _chunk(tag: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(tag + data) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

        ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        idat = _chunk(b"IDAT", zlib.compress(raw))
        iend = _chunk(b"IEND", b"")
        return b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend


    def get_runtime(request: Request) -> RuntimeServices:
        return request.app.state.runtime  # type: ignore[return-value]

    async def get_tenant_id(
        request: Request,
        tenant_header: Annotated[str | None, Header(alias="X-Tenant-Id")] = None,
    ) -> str:
        # A session pins the tenant: the caller is whoever the mail provider verified, so
        # they may only act in their own workspace. This closes the cross-tenant hole —
        # a session for tenant A can no longer reach tenant B by sending X-Tenant-Id: B.
        # Applies to every route through this resolver, so the fix is workspace-wide.
        session = getattr(request.state, "session_record", None)
        if session is not None:
            if tenant_header and tenant_header != session.tenant_id:
                raise HTTPException(status_code=403, detail="tenant does not match the authenticated session")
            return session.tenant_id
        # Trusted mode (no session): self-asserted header or sole tenant, as before.
        if tenant_header:
            return tenant_header
        tenants = await async_persistence.list_tenants()
        if len(tenants) == 1:
            return tenants[0].id
        raise ToolValidationError("X-Tenant-Id header is required when multiple tenants exist")

    async def get_plugin_session(
        authorization_header: str | None,
        plugin_session_header: str | None,
    ) -> PluginSessionRecord:
        token = plugin_session_header
        if token is None and authorization_header:
            scheme, _, value = authorization_header.partition(" ")
            if scheme.lower() == "bearer" and value:
                token = value
        if token is None:
            raise PluginAuthenticationError("plugin session token is required")
        return await plugin_service.validate_session_token(token)

    def parse_event_types(type_filter: list[str] | None) -> list[EventType] | None:
        if not type_filter:
            return None
        return [EventType(item) for item in type_filter]

    def encode_cursor(last_activity_at, conversation_id: str) -> str:
        raw = json.dumps([last_activity_at.isoformat(), conversation_id])
        return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")

    def decode_cursor(cursor: str) -> tuple[datetime, str]:
        try:
            raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
            last_activity_iso, conversation_id = json.loads(raw)
            return datetime.fromisoformat(last_activity_iso), conversation_id
        except Exception as exc:  # pragma: no cover - defensive against malformed client cursors
            raise ToolValidationError("invalid cursor") from exc

    async def summarize_conversation(conversation: ConversationRecord) -> dict[str, object]:
        active_run = await async_persistence.get_active_run(conversation.tenant_id, conversation.id)
        agent_status: str = "idle"
        if active_run is not None:
            if active_run.state == AgentRunState.RUNNING:
                agent_status = "thinking"
            elif active_run.state == AgentRunState.WAITING_APPROVAL:
                agent_status = "waiting_approval"
            else:
                agent_status = active_run.state
        elif conversation.pending_approvals > 0:
            agent_status = "waiting_approval"
        is_mail = conversation.mailbox_id != SYSTEM_MAILBOX_ID
        mail_fields = (
            await runtime.conversation_manager.get_mail_summary_fields(conversation.tenant_id, conversation.id)
            if is_mail
            else None
        )
        return {
            "conversation_id": conversation.id,
            "conversation_state": conversation.state,
            "automation_mode": conversation.automation_mode,
            "initialization_policy": conversation.metadata.get("initialization_policy", "user_input"),
            "initialization_policy_rule_id": conversation.metadata.get("initialization_policy_rule_id"),
            "pending_approvals": conversation.pending_approvals,
            "agent_status": agent_status,
            "last_activity_at": conversation.last_activity_at,
            "mailbox_id": conversation.mailbox_id,
            "subject": conversation.subject,
            "participants": list(conversation.participants),
            # net-new (WS2 / WS0 §2)
            "is_mail": is_mail,
            "folder": mail_fields.folder if mail_fields is not None else None,
            "message_count": mail_fields.message_count if mail_fields is not None else conversation.message_count,
            "unread_count": mail_fields.unread_count if mail_fields is not None else 0,
            "agent_unread_count": mail_fields.agent_unread if mail_fields is not None else 0,
            "last_turn_actor": mail_fields.last_turn if mail_fields is not None else None,
            "flagged": mail_fields.flagged if mail_fields is not None else False,
            "important": mail_fields.important if mail_fields is not None else False,
            "primary_participant": mail_fields.primary_participant if mail_fields is not None else None,
            "snippet": mail_fields.snippet if mail_fields is not None else None,
            "summary": mail_fields.summary if mail_fields is not None else None,
            "brief": mail_fields.brief if mail_fields is not None else None,
            "cursor": encode_cursor(conversation.last_activity_at, conversation.id),
            "admin_mode": conversation.metadata.get("admin_mode"),
            "conversation_type": conversation.metadata.get("conversation_type"),
            # Domain 13 — security containment (jailbreak/prompt-injection freeze). When True the
            # thread is frozen to automation and the UI gates a new user turn behind a warning.
            "contained": conversation.contained,
            "contained_reason": conversation.metadata.get("contained_reason"),
        }

    async def ensure_pending_request(
        tenant_id: str, conversation_id: str, request_id: str
    ) -> dict[str, object]:
        pending = await runtime.conversation_manager.get_pending_approvals(tenant_id, conversation_id)
        for event in pending:
            payload = event.payload.model_dump(mode="json")
            if payload.get("request_id") == request_id:
                return payload
        raise PersistenceNotFoundError("PendingApprovalRequest")

    async def enforce_approval_permission(
        tenant_id: str, user_id: str, request_payload: dict[str, object]
    ) -> None:
        """A gated call may require a permission; only a user holding it may resolve it."""
        required = request_payload.get("required_permission")
        if not required:
            return
        user = await async_persistence.get_user(tenant_id, user_id)
        # org_admin is the config superuser — it satisfies any required_permission
        # (centralized in authz so the approval gate and scope-write gate agree).
        if not authz.permission_granted(list(user.roles or []), str(required)):
            raise HTTPException(
                status_code=403,
                detail=f"approving this action requires the '{required}' permission",
            )

    async def filter_conversations(
        tenant_id: str,
        *,
        state: str | None,
        mailbox_id: str | None,
        pending_approvals: bool | None,
        participant: str | None,
        label: str | None,
        search: str | None,
        folder: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
    ) -> list[ConversationRecord]:
        filters = ConversationFilters(
            state=ConversationState(state) if state is not None else None,
            mailbox_id=mailbox_id,
            has_pending_approvals=pending_approvals,
            participant=participant,
            label=label,
            folder=folder,
            kind=kind,
            limit=limit,
        )
        if search:
            conversations = await runtime.conversation_manager.search_conversations(tenant_id, search)
            if filters.state is not None:
                conversations = [row for row in conversations if row.state == filters.state]
            if filters.mailbox_id is not None:
                conversations = [row for row in conversations if row.mailbox_id == filters.mailbox_id]
            if filters.has_pending_approvals is not None:
                conversations = [
                    row
                    for row in conversations
                    if (row.pending_approvals > 0) == filters.has_pending_approvals
                ]
            if filters.participant is not None:
                conversations = [
                    row
                    for row in conversations
                    if filters.participant.lower() in {participant.lower() for participant in row.participants}
                ]
            if filters.label is not None:
                conversations = [row for row in conversations if filters.label in row.labels]
            if filters.kind is not None:
                wanted_mail = filters.kind == "mail"
                # Ephemeral search conversations are their own kind (docs/agentic-search.md):
                # excluded from both the `mail` and `chat` listings.
                conversations = [
                    row
                    for row in conversations
                    if not is_search_conversation(row)
                    and (row.mailbox_id != SYSTEM_MAILBOX_ID) == wanted_mail
                ]
            if filters.folder is not None:
                folder_matched: list[ConversationRecord] = []
                for row in conversations:
                    if row.mailbox_id == SYSTEM_MAILBOX_ID:
                        continue
                    row_folder = await runtime.conversation_manager.get_conversation_folder(tenant_id, row.id)
                    if row_folder == filters.folder:
                        folder_matched.append(row)
                conversations = folder_matched
            if filters.limit is not None:
                conversations = conversations[: filters.limit]
        else:
            conversations = await runtime.conversation_manager.list_conversations(tenant_id, filters)
        return conversations

    async def list_conversation_summaries(
        tenant_id: str,
        *,
        state: str | None,
        mailbox_id: str | None,
        pending_approvals: bool | None,
        participant: str | None,
        label: str | None,
        search: str | None,
        limit: int | None,
    ) -> list[dict[str, object]]:
        conversations = await filter_conversations(
            tenant_id,
            state=state,
            mailbox_id=mailbox_id,
            pending_approvals=pending_approvals,
            participant=participant,
            label=label,
            search=search,
            limit=limit,
        )
        return [await summarize_conversation(row) for row in conversations]

    async def list_conversation_page(
        tenant_id: str,
        *,
        state: str | None,
        mailbox_id: str | None,
        pending_approvals: bool | None,
        participant: str | None,
        label: str | None,
        search: str | None,
        folder: str | None,
        kind: str | None,
        cursor: str | None,
        since: str | None,
        limit: int,
        visible=None,  # Domain 14: async (rows) -> the rows the caller may see (api/visibility.py)
    ) -> dict[str, object]:
        """WS2 (US-UMT-F03): cursor-paginated / diff-polled conversation list (WS0 §4)."""
        now = datetime.now(timezone.utc)
        conversations = await filter_conversations(
            tenant_id,
            state=state,
            mailbox_id=mailbox_id,
            pending_approvals=pending_approvals,
            participant=participant,
            label=label,
            search=search,
            folder=folder,
            kind=kind,
            limit=None,
        )
        if visible is not None:  # Domain 14 — before paging: full pages, no cursor on a hidden row
            conversations = await visible(conversations)
        # Stable insert order: most-recently-active first, conversation id as tiebreak.
        conversations = sorted(conversations, key=lambda row: (row.last_activity_at, row.id), reverse=True)

        if since is not None:
            since_at = datetime.fromisoformat(since)
            delta = [row for row in conversations if row.last_activity_at > since_at]
            return {
                "conversations": [await summarize_conversation(row) for row in delta],
                "next_cursor": None,
                "since": now.isoformat(),
            }

        page = conversations
        if cursor is not None:
            cursor_last_activity_at, cursor_id = decode_cursor(cursor)
            page = [
                row
                for row in conversations
                if (row.last_activity_at, row.id) < (cursor_last_activity_at, cursor_id)
            ]
        page = page[:limit]
        next_cursor = (
            encode_cursor(page[-1].last_activity_at, page[-1].id) if len(page) == limit else None
        )
        return {
            "conversations": [await summarize_conversation(row) for row in page],
            "next_cursor": next_cursor,
            "since": now.isoformat(),
        }

    async def get_mailbox_driver(tenant_id: str, mailbox_id: str):
        await async_persistence.get_mailbox(tenant_id, mailbox_id)
        return await async_driver_manager.get_driver(tenant_id, mailbox_id)

    def internet_message_id(raw_message: RawMessage) -> str | None:
        if raw_message.message_id:
            return raw_message.message_id.strip().strip("<>")
        header_value = raw_message.raw_headers.get("Message-ID") or raw_message.raw_headers.get("Message-Id")
        if header_value is None:
            return None
        return header_value.strip().strip("<>")

    async def find_message_conversation(
        tenant_id: str,
        mailbox_id: str,
        provider_message_id: str,
        *,
        raw_message: RawMessage | None = None,
    ) -> ConversationRecord | None:
        mailbox = await async_persistence.get_mailbox(tenant_id, mailbox_id)
        conversation = await runtime.conversation_manager.get_conversation_by_provider_id(
            tenant_id,
            mailbox.provider,
            provider_message_id,
        )
        if conversation is None and raw_message is not None:
            message_id = internet_message_id(raw_message)
            if message_id is not None:
                conversation = await runtime.conversation_manager.get_conversation_by_message_id(tenant_id, message_id)
        return conversation

    async def get_or_materialize_conversation(
        tenant_id: str,
        mailbox_id: str,
        provider_message_id: str,
        *,
        raw_message: RawMessage | None = None,
    ) -> tuple[ConversationRecord, bool, bool]:
        """WS3 (US-UMT-F02): guarantee every email thread has a ConversationRecord.

        Looks up an existing conversation by provider/message id; if none exists, ingests the
        message to seed one (mirroring the existing inbound-mail ingest path). Materialization
        never triggers agentic work directly — `ingest_message` only flags `wake_requested`
        when a rule/initialization-policy opts in (default policy: no agent run until a user
        turn is added). Returns (conversation, created, wake_requested).
        """
        conversation = await find_message_conversation(
            tenant_id,
            mailbox_id,
            provider_message_id,
            raw_message=raw_message,
        )
        if conversation is not None:
            return conversation, False, False
        driver = await get_mailbox_driver(tenant_id, mailbox_id)
        message = raw_message or await driver.get_message(mailbox_id, provider_message_id)
        ingestion = await runtime.conversation_manager.ingest_message(
            mailbox_id,
            message,
            attachment_fetcher=_make_attachment_fetcher(driver, mailbox_id, message.provider_message_id),
            background_wake=True,  # opening a message never waits on an agent turn
            tenant_id=tenant_id,
        )
        stored = await runtime.conversation_manager.get_conversation(tenant_id, ingestion.conversation_id)
        return stored, ingestion.created, ingestion.wake_requested

    def _raw_message_sort_key(raw_message: RawMessage) -> datetime:
        """Best-effort send time for ordering a gathered thread oldest→newest."""
        header = raw_message.raw_headers.get("Date")
        if header:
            try:
                parsed = parsedate_to_datetime(header)
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                pass
        provider_date = raw_message.provider_metadata.get("date")
        if isinstance(provider_date, str):
            try:
                parsed = datetime.fromisoformat(provider_date)
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        return datetime.min.replace(tzinfo=timezone.utc)

    async def materialize_thread(
        tenant_id: str, mailbox_id: str, provider_message_id: str
    ) -> ConversationRecord:
        """Complete a thread from the mailserver, then return its conversation.

        On opening a message we may not have ingested its whole thread (we never sync
        the full mailbox). Gather the thread from the server — the true union of
        messages sharing the provider conversation id and messages whose Message-ID
        matches any reference of the opened message — and ingest them oldest-first so
        the conversation keys on the oldest message we hold (never a raw reference).
        Provider ids are used only to gather; the durable key is a Message-ID header.
        """
        driver = await get_mailbox_driver(tenant_id, mailbox_id)
        opened = await driver.get_message(mailbox_id, provider_message_id)
        threading = parse_threading_headers(opened.raw_headers)

        existing = await runtime.conversation_manager.get_conversation_by_message_id(
            tenant_id, threading.message_id
        )
        if existing is not None:
            return existing

        reference_ids = (*threading.references, *( (threading.in_reply_to,) if threading.in_reply_to else () ))
        provider_conversation_id = opened.provider_metadata.get("conversation_id")
        # Drivers that can't gather a thread (no thread_grouping) lack this method; we
        # then proceed with just the opened message (degrades to single-message ingest).
        candidates: list[RawMessage] = []
        if hasattr(driver, "list_thread_candidates"):
            candidates = await driver.list_thread_candidates(
                mailbox_id,
                provider_conversation_id=provider_conversation_id if isinstance(provider_conversation_id, str) else None,
                message_ids=reference_ids,
            )

        gathered: dict[str, RawMessage] = {opened.provider_message_id: opened}
        for candidate in candidates:
            gathered.setdefault(candidate.provider_message_id, candidate)

        for raw_message in sorted(gathered.values(), key=_raw_message_sort_key):
            await runtime.conversation_manager.ingest_message(
                mailbox_id,
                raw_message,
                attachment_fetcher=_make_attachment_fetcher(driver, mailbox_id, raw_message.provider_message_id),
                background_wake=True,  # opening a thread never waits on an agent turn
                tenant_id=tenant_id,
            )

        # The opened message now belongs to the keyed conversation; return that.
        conversation = await runtime.conversation_manager.get_conversation_by_message_id(
            tenant_id, threading.message_id
        )
        if conversation is None:  # pragma: no cover — ingest always stores the opened message
            conversation, _, _ = await get_or_materialize_conversation(
                tenant_id, mailbox_id, provider_message_id, raw_message=opened
            )
        return conversation

    async def summarize_message_list_item(tenant_id: str, mailbox_id: str, item) -> dict[str, object]:
        # The folder listing comes from the provider; the stored copy (when ingested)
        # carries the conversation and the model-written summary/brief.
        mailbox = await async_persistence.get_mailbox(tenant_id, mailbox_id)
        record = await runtime.conversation_manager.get_message_by_provider_id(
            tenant_id, mailbox.provider, item.provider_message_id
        )
        conversation = None
        if record is not None:
            try:
                conversation = await async_persistence.get_conversation(tenant_id, record.conversation_id)
            except PersistenceNotFoundError:
                conversation = None
        payload = item.model_dump(mode="json")
        payload["summary"] = record.summary if record is not None else None
        payload["brief"] = record.brief if record is not None else None
        tags = list(getattr(record, "tags", None) or []) if record is not None else []
        if not tags and conversation is not None:
            tags = [str(tag) for tag in conversation.metadata.get("tags") or []]
        payload["tags"] = tags
        payload["conversation"] = await summarize_conversation(conversation) if conversation is not None else None
        return payload

    async def remote_image_mode(tenant_id: str, mailbox_id: str) -> str:
        """Resolve the remote-image policy for a mailbox ("block" | "proxy"), falling back
        from mailbox scope to tenant scope. Defaults to DEFAULT_REMOTE_IMAGE_MODE ("proxy")
        so emails render with their images by default; admins can switch to "block" per
        tenant/mailbox via the `mail.set_remote_images` tool."""
        value = await async_persistence.get_config(
            tenant_id, MAIL_REMOTE_IMAGES_CONFIG_KEY, scope_type="mailbox", scope_id=mailbox_id
        )
        if value is None:
            value = await async_persistence.get_config(tenant_id, MAIL_REMOTE_IMAGES_CONFIG_KEY)
        if isinstance(value, dict):
            value = value.get("mode")
        return value if value in REMOTE_IMAGE_MODES else DEFAULT_REMOTE_IMAGE_MODE

    async def message_detail_payload(
        tenant_id: str,
        mailbox_id: str,
        provider_message_id: str,
        *,
        image_proxy_base: str | None = None,
    ) -> dict[str, object]:
        driver = await get_mailbox_driver(tenant_id, mailbox_id)
        raw_message = await driver.get_message(mailbox_id, provider_message_id)
        conversation = await find_message_conversation(
            tenant_id,
            mailbox_id,
            provider_message_id,
            raw_message=raw_message,
        )
        mailbox = await async_persistence.get_mailbox(tenant_id, mailbox_id)
        message_payload = raw_message.model_dump(mode="json")
        # The UI renders this body in a locked-down `sandbox=""` iframe. Sanitize +
        # CSP-wrap it here so the bytes carry no executable/loadable content (no scripts,
        # no remote tracking pixels) — the no-execute guarantee no longer rests solely on
        # the iframe attribute. Styling/layout is preserved. See html_email.build_display_document.
        if message_payload.get("html_body"):
            from automailic.html_email import build_display_document

            proxy_origin: str | None = None
            rewriter = None
            if image_proxy_base and await remote_image_mode(tenant_id, mailbox_id) == "proxy":
                proxy_origin = image_proxy_base

                def rewriter(url: str, _base: str = image_proxy_base) -> str:
                    query = urllib.parse.urlencode({"url": url, "tenant": tenant_id})
                    return f"{_base}/api/mail/{mailbox_id}/image-proxy?{query}"

            message_payload["html_body"] = build_display_document(
                message_payload["html_body"],
                image_proxy_origin=proxy_origin,
                image_url_rewriter=rewriter,
            )
        return {
            "mailbox": mailbox.model_dump(mode="json"),
            "message": message_payload,
            "headers": await driver.get_message_headers(mailbox_id, provider_message_id),
            "conversation": await summarize_conversation(conversation) if conversation is not None else None,
        }

    async def admin_overview_payload(tenant_id: str) -> dict[str, object]:
        setup_status = (await runtime.setup_service.get_status(tenant_id)).model_dump(mode="json")
        secure_requests = await runtime.setup_service.list_secure_input_request_summaries(tenant_id)
        pending_rows = await runtime.conversation_manager.get_pending_approvals_all(tenant_id)
        return {
            "tenant_id": tenant_id,
            "setup": setup_status,
            "secure_input_requests": secure_requests,
            "tools": runtime.setup_service.list_tools(tenant_id, include_health=True),
            "skills": await runtime.setup_service.list_skill_summaries(tenant_id),
            "pending_approvals": [
                {
                    "conversation": await summarize_conversation(conversation),
                    "event": event.model_dump(mode="json"),
                }
                for conversation, event in pending_rows
            ],
            "recent_conversations": await list_conversation_summaries(
                tenant_id,
                state=None,
                mailbox_id=None,
                pending_approvals=None,
                participant=None,
                label=None,
                search=None,
                limit=10,
            ),
            "frames": build_frame_urls(tenant_id),
        }


    # ---- Session auth (inherits identity from the mail server) ----------------- #

    async def require_principal(request: Request) -> Principal:
        """The single front door: resolve the caller from their session token, reading
        roles live so permission changes take effect without re-login. This is what the
        rest of the API will depend on instead of the self-asserted X-Tenant-Id header
        and the mailbox-owner derivation. Reuses the record the enforcement middleware
        already validated for this request when present."""
        try:
            record = getattr(request.state, "session_record", None)
            if record is None:
                record = await app_session_service.validate(_read_session_token(request))
            user = await async_persistence.get_user(record.tenant_id, record.user_id)
        except AppAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        return Principal(
            tenant_id=record.tenant_id,
            user_id=user.id,
            email=user.email,
            mailbox_ids=tuple(record.mailbox_ids),
            roles=tuple(user.roles or []),
            session_id=record.id,
            device_id=record.device_id,
        )

    def _set_session_cookie(response: Response, request: Request, token: str, record: AppSessionRecord) -> None:
        # A device session's cookie lives to its hard cap; the server enforces the idle window.
        cookie_expiry = record.absolute_expires_at or record.expires_at
        max_age = max(0, int((cookie_expiry - datetime.now(timezone.utc)).total_seconds()))
        secure = request.url.scheme == "https" or resolved_settings.force_secure_cookies
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=max_age,
            httponly=True,
            samesite="lax",
            secure=secure,
            path="/",
        )
        # Double-submit CSRF companion: readable by the first-party UI (NOT HttpOnly) so it
        # can echo the value in the X-CSRF-Token header on state-changing requests.
        response.set_cookie(
            CSRF_COOKIE_NAME,
            secrets.token_urlsafe(24),
            max_age=max_age,
            httponly=False,
            samesite="lax",
            secure=secure,
            path="/",
        )

    def _require_mailbox_access(request: Request, mailbox_id: str) -> None:
        """When a session is in force, confine the caller to mailboxes their session is
        bound to — so one user can't act on another user's mailbox within the same tenant.

        Two no-op cases preserve existing behavior: no session present (trusted localhost),
        and the shared ``__system__`` mailbox, which hosts tenant-level conversations
        (chat, config, search) that no individual user "owns" — those are scoped by tenant
        pinning + role gating, not per-user mailbox ownership."""
        if mailbox_id == SYSTEM_MAILBOX_ID:
            return
        session = getattr(request.state, "session_record", None)
        if session is not None and mailbox_id not in session.mailbox_ids:
            raise HTTPException(status_code=403, detail="mailbox is not accessible to this session")

    def _actor_id(request: Request, mailbox) -> str:
        """Who an action is attributed to (and permission-checked as): the authenticated
        session user when present, else the mailbox owner (trusted localhost). On shared or
        system conversations the caller may differ from the mailbox owner, so audit fields
        (granted_by, sent_by, …) and the approval role check must reflect the actual
        caller, not just the owner."""
        session = getattr(request.state, "session_record", None)
        return session.user_id if session is not None else mailbox.user_id

    async def _conversation_actor_id(request: Request, tenant_id: str, mailbox_id: str) -> str:
        """_actor_id for routes that haven't loaded the mailbox object; skips the owner
        lookup entirely when a session is present."""
        session = getattr(request.state, "session_record", None)
        if session is not None:
            return session.user_id
        return (await async_persistence.get_mailbox(tenant_id, mailbox_id)).user_id

    def _session_summary(record: AppSessionRecord) -> dict[str, object]:
        return {
            "user_id": record.user_id,
            "email": record.email,
            "mailbox_ids": list(record.mailbox_ids),
            "auth_source": record.auth_source,
            "expires_at": record.expires_at.isoformat(),
            "device_id": record.device_id,
        }


    # --- Domain 13: Alerts & Visibility ------------------------------------------------

    async def _reconcile_approval_alerts(tenant: str, *, conversation_ids: list[str] | None = None) -> None:
        """Project the live set of pending approvals into the alert store (T13.3).

        Idempotent: an approval that's still pending keeps (or gets) its alert; one that has
        been granted/denied/expired — and so has left the pending set — has its alert
        auto-resolved. This is the lifecycle's self-clearing path: granting an approval clears
        its alert with no manual dismissal, so a non-empty Attention always means real
        outstanding work.

        ``conversation_ids`` (approving from the queue) narrows the pass to those conversations:
        only their approvals are re-read and only their approval alerts can be resolved. It is
        the cheap form the approve/deny routes and the live alert stream use, so a decision or a
        new request reaches every Attention view without a tenant-wide scan.
        """
        # --- approval queue: targeted reconcile (docs/alerts-and-visibility.md §18) ---
        scope: set[str] | None = None
        if conversation_ids is None:
            rows = await runtime.conversation_manager.get_pending_approvals_all(tenant)
        else:
            scope = {cid for cid in conversation_ids if cid}
            rows = []
            for cid in sorted(scope):
                try:
                    scoped = await runtime.conversation_manager.get_conversation(tenant, cid)
                except PersistenceNotFoundError:
                    continue  # deleted: its approval alerts resolve below
                rows.extend(
                    (scoped, event) for event in await runtime.conversation_manager.get_pending_approvals(tenant, cid)
                )
        # --- end approval queue ---
        pending_event_ids: set[str] = set()
        for conversation, event in rows:
            pending_event_ids.add(event.id)
            payload = event.payload
            urgency = str(getattr(payload, "urgency", "") or "").lower()
            severity = (
                AlertSeverity.CRITICAL
                if urgency in {"high", "urgent", "critical"}
                else AlertSeverity.WARNING
            )
            action = str(getattr(payload, "action_type", "") or "action")
            description = str(getattr(payload, "description", "") or "")
            required_permission = getattr(payload, "required_permission", None)
            audience = (
                AudienceSpec(kind="role", ref=required_permission)
                if required_permission
                else AudienceSpec(kind="role", ref="operator")
            )
            title = f"{action}: {description}" if description else action
            alert_store.ensure_alert(
                tenant_id=tenant,
                audience=audience,
                severity=severity,
                category="approval",
                dedup_key=f"approval:{event.id}",
                source=AlertSource(
                    kind="approval", conversation_id=conversation.id, event_id=event.id
                ),
                title=title[:200],
                reason=description,
            )
        # Auto-resolve approval-sourced alerts no longer backed by a pending approval.
        for record in alert_store.list(tenant, include_terminal=False):
            if record.source.kind == "approval" and record.source.event_id not in pending_event_ids:
                if scope is not None and record.source.conversation_id not in scope:
                    continue  # approval queue: a targeted pass leaves other conversations alone
                alert_store.resolve(tenant, record.id)
        # Aggregate tier: recompute breaches over the (now reconciled) population — raises new
        # breaches and self-resolves ones whose queue drained back under the threshold.
        await aggregate_monitor.evaluate(tenant)


    # --- Domain 13: self-volunteered watches (USER-scope rules) -------------------------

    async def _acting_user_id(tenant: str) -> str:
        """The single operator: the system-mailbox owner (same as /api/me), falling back to the
        tenant's first user when no system mailbox has been provisioned yet."""
        try:
            mailbox = await async_persistence.get_mailbox(tenant, SYSTEM_MAILBOX_ID)
            return mailbox.user_id
        except PersistenceNotFoundError:
            users = await async_persistence.list_users(tenant)
            if users:
                return users[0].id
            raise HTTPException(status_code=400, detail="no operator user for this tenant")

    def _watch_summary(rule: RuleDefinition) -> dict[str, object]:
        mode = "every" if rule.effects.escalate is not None else "once"
        return {
            "id": rule.id,
            "label": rule.name,
            "mode": mode,
            "match": rule.match.model_dump(exclude_none=True),
            "expires_at": rule.expires_at.isoformat() if rule.expires_at else None,
            "one_shot": rule.one_shot,
        }


    # --- Domain 13: aggregate-tier rules -----------------------------------------------


    # Admin-mode entry now rides the standard tool-approval gate: the agent calls the
    # approval-gated `admin.enter` tool, which surfaces as a normal blocked-tool approval
    # and activates admin mode on approval. (`admin.exit` leaves it.) No bespoke endpoint.


    # ------------------------------------------------------------------ #
    # Agentic Inbox Search (docs/agentic-search.md) — ephemeral `search`  #
    # conversation kind + thin wrappers over the conversation plumbing.   #
    # ------------------------------------------------------------------ #

    async def _get_search_conversation(
        tenant_id: str, conversation_id: str
    ) -> ConversationRecord:
        """Fetch a conversation, 404-ing unless it is an ephemeral search conversation."""
        conversation = await runtime.conversation_manager.get_conversation(tenant_id, conversation_id)
        if not is_search_conversation(conversation):
            raise HTTPException(status_code=404, detail="search conversation not found")
        return conversation


    async def _append_manual_event(
        tenant_id: str,
        conversation: ConversationRecord,
        event_type: EventType,
        payload: object,
        identity: str,
    ) -> object:
        # WS4 (US-UMT-F04/08): user-authored sends emit straight into the thread
        # timeline with no agent wake (dispatch_wake=False) and no approval gate.
        event = create_event(
            conversation.id,
            event_type,
            EventSource(kind="user", identity=identity),
            payload,
        )
        await runtime.conversation_manager.append_event(
            tenant_id, conversation.id, event, dispatch_wake=False
        )
        return event


    # ------------------------------------------------------------------ #
    # Quick triage (T07.E3): chrome actions that bypass the agent — archive,  #
    # trash, flag/mark-read, move. Each performs the driver mutation directly  #
    # and emails the matching domain event into the message's conversation so  #
    # the timeline/inbox stay consistent with the agent's own email tools.     #
    # ------------------------------------------------------------------ #


    # ------------------------------------------------------------------ #
    # Drafts (Domain 07): user drafts persist to the mailserver (native   #
    # reply where available) + emit draft events; debounced autosave via  #
    # PUT. Agent drafts stay local (Phase 4) and reuse send below.        #
    # ------------------------------------------------------------------ #

    async def _require_draft(tenant_id: str, draft_id: str) -> ArtifactRecord:
        artifact = await async_persistence.get_artifact(tenant_id, draft_id)
        if artifact.type != "email_draft":
            raise HTTPException(status_code=404, detail="not an email draft")
        return artifact

    async def _create_draft_conversation(
        request: Request, tenant_id: str, mailbox, subject: str
    ) -> ConversationRecord:
        conversation_id = generate_event_id()
        conversation = ConversationRecord(
            id=conversation_id,
            tenant_id=tenant_id,
            mailbox_id=mailbox.id,
            state=ConversationState.CREATED,
            automation_mode=AutomationMode.MANUAL,
            root_message_id="",  # no message yet; set when the draft is sent
            subject=subject or "Draft",
            participants=[],
            labels=[],
            metadata={"conversation_type": "draft"},
        )
        await async_persistence.upsert_conversation(conversation)
        await runtime.conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.CONVERSATION_CREATED,
                EventSource(kind="user", identity=_actor_id(request, mailbox)),
                ConversationCreatedPayload(
                    conversation_type="draft",
                    initial_message_id="",
                    mailbox_id=mailbox.id,
                    automation_mode=conversation.automation_mode,
                ),
            ),
            dispatch_wake=False,
        )
        return conversation


    # --- Domain 10 T-E.1: Org management — invitations & shared-address mapping ---

    from automailic.identity import (
        InvitationExpiredError,
        InvitationAlreadyUsedError,
        InvitationNotFoundError,
        InsufficientPermissionsError,
        InvitationService,
    )

    def _get_invitation_service() -> InvitationService:
        # InvitationService uses synchronous persistence methods; unwrap
        # ThreadedAsyncPersistenceDriver to get the underlying sync driver when
        # available, otherwise fall back to async_persistence (which will work
        # in a sync context if it's already an async-native driver).
        from automailic.persistence.base import ThreadedAsyncPersistenceDriver

        if isinstance(async_persistence, ThreadedAsyncPersistenceDriver):
            return InvitationService(async_persistence.sync_driver)
        return InvitationService(async_persistence)

    async def _actor_roles_from_request(request: Request, tenant_id: str) -> list[str]:
        """The acting user's roles for an org-admin decision.

        With a session the roles are read live from the session user's record (an app
        token never carries role reach) and any ``X-Actor-Roles`` header is ignored — a
        signed-in member must not be able to claim org_admin by sending a header. Only the
        trusted local host (no session, where every route is already open to the caller)
        may state its roles with ``X-Actor-Roles``.
        """
        from automailic.visibility import live_roles  # noqa: PLC0415

        session = getattr(request.state, "session_record", None)
        if session is not None:
            if getattr(session, "app_id", None):
                return []
            return await live_roles(async_persistence, tenant_id, session.user_id)
        roles_header = request.headers.get("X-Actor-Roles", "")
        return [r.strip() for r in roles_header.split(",") if r.strip()]

    def _actor_user_id_from_request(request: Request, header_value: str) -> str:
        """The session user when signed in; the trusted host may name itself by header."""
        session = getattr(request.state, "session_record", None)
        return session.user_id if session is not None else header_value


    deps = SimpleNamespace(
        _OUTLOOK_STATIC=_OUTLOOK_STATIC,
        _TASKPANE_HTML=_TASKPANE_HTML,
        _acting_user_id=_acting_user_id,
        _actor_id=_actor_id,
        _actor_roles_from_request=_actor_roles_from_request,
        _actor_user_id_from_request=_actor_user_id_from_request,
        _append_manual_event=_append_manual_event,
        _conversation_actor_id=_conversation_actor_id,
        _create_draft_conversation=_create_draft_conversation,
        _effective_cors_origins=_effective_cors_origins,
        _get_invitation_service=_get_invitation_service,
        _get_search_conversation=_get_search_conversation,
        _handle_email_authentication=_handle_email_authentication,
        _handle_email_authorization=_handle_email_authorization,
        _handle_email_driver=_handle_email_driver,
        _handle_email_not_found=_handle_email_not_found,
        _handle_invalid_state=_handle_invalid_state,
        _handle_not_found=_handle_not_found,
        _handle_plugin_auth=_handle_plugin_auth,
        _handle_plugin_authorization=_handle_plugin_authorization,
        _handle_unavailable=_handle_unavailable,
        _handle_validation=_handle_validation,
        _make_placeholder_png=_make_placeholder_png,
        _raw_message_sort_key=_raw_message_sort_key,
        _reconcile_approval_alerts=_reconcile_approval_alerts,
        _require_draft=_require_draft,
        _require_mailbox_access=_require_mailbox_access,
        _session_summary=_session_summary,
        _set_session_cookie=_set_session_cookie,
        _watch_summary=_watch_summary,
        add_request_id=add_request_id,
        admin_overview_payload=admin_overview_payload,
        aggregate_monitor=aggregate_monitor,
        alert_store=alert_store,
        app_auth_service=app_auth_service,
        app_session_service=app_session_service,
        device_service=device_service,
        async_driver_manager=async_driver_manager,
        async_persistence=async_persistence,
        decode_cursor=decode_cursor,
        diagnostics_payload=diagnostics_payload,
        encode_cursor=encode_cursor,
        enforce_approval_permission=enforce_approval_permission,
        ensure_pending_request=ensure_pending_request,
        filter_conversations=filter_conversations,
        find_message_conversation=find_message_conversation,
        get_mailbox_driver=get_mailbox_driver,
        get_or_materialize_conversation=get_or_materialize_conversation,
        get_plugin_session=get_plugin_session,
        get_runtime=get_runtime,
        get_tenant_id=get_tenant_id,
        identity_verifiers=identity_verifiers,
        internet_message_id=internet_message_id,
        lifespan=lifespan,
        list_conversation_page=list_conversation_page,
        list_conversation_summaries=list_conversation_summaries,
        mail_watch_supervisor=mail_watch_supervisor,
        mailbox_connect_service=mailbox_connect_service,
        materialize_thread=materialize_thread,
        message_detail_payload=message_detail_payload,
        parse_event_types=parse_event_types,
        plugin_service=plugin_service,
        readiness_payload=readiness_payload,
        remote_image_mode=remote_image_mode,
        require_principal=require_principal,
        resolved_settings=resolved_settings,
        resolved_verifiers=resolved_verifiers,
        runtime=runtime,
        session_gate=session_gate,
        settings=settings,
        summarize_conversation=summarize_conversation,
        summarize_message_list_item=summarize_message_list_item,
        watch_store=watch_store,
    )
    register_system(app, deps)
    register_auth(app, deps)
    register_plugin(app, deps)
    register_conversations(app, deps)
    register_alerts(app, deps)
    register_watches(app, deps)
    register_config(app, deps)
    register_drafts(app, deps)
    register_search(app, deps)
    register_mail(app, deps)
    from automailic.api.routes.catalog import register as register_catalog  # noqa: PLC0415

    register_catalog(app, deps)
    from automailic.api.routes.mailbox_connect import register as register_mailbox_connect  # noqa: PLC0415

    register_mailbox_connect(app, deps)
    register_org(app, deps)
    from automailic.api.routes.push import register as register_push  # noqa: PLC0415

    register_push(app, deps)
    # Claude Code bridge (docs/claude-code-bridge.md): app registrations + scoped app tokens,
    # delegated tasks, and the app-token gate middleware.
    from automailic.api.routes.bridge import register as register_bridge

    register_bridge(app, deps)
    # --- mcp oauth --- hosted MCP server sign-in: start / callback / disconnect (docs/mcp-oauth.md)
    from automailic.api.routes.mcp_oauth import register as register_mcp_oauth

    register_mcp_oauth(app, deps)
    # --- end mcp oauth ---
    # --- connections --- the Connections screen's read model + Check now (docs/connections.md)
    from automailic.api.routes.connections import register as register_connections

    register_connections(app, deps)
    # --- end connections ---
    # --- platform --- hosted cells: operator confinement, /api/platform/*, /api/attestation
    # (docs/hosted-zero-operator-access.md §10)
    from automailic.api.routes.platform import register as register_platform

    register_platform(app, deps)
    # --- end platform ---

    # T14.C1 — audit export endpoint (additive; reads the process-level writer)
    @app.get("/api/audit")
    async def export_audit(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        # The export holds every user's decisions: org admins only (the trusted host keeps access).
        from automailic.api.visibility import ConversationVisibility  # noqa: PLC0415

        await ConversationVisibility(deps).require_org_admin(request, resolved_tenant_id)
        return {"records": _audit.get_writer().export(resolved_tenant_id)}

    # Outermost layer (added last so it wraps everything, WebSockets included): pin the
    # Host header to this machine on the trusted local host (DNS-rebinding defence) and
    # refuse cross-site unsafe requests in every mode. See automailic.api.host_guard.
    app.add_middleware(
        HostOriginGuard,
        enforce_host=not resolved_settings.require_session,
        allowed_hosts=list(resolved_settings.allowed_hosts),
        allowed_origins=list(resolved_settings.cors_allow_origins),
    )
    return app
