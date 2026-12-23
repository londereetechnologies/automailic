"""Request/response Pydantic models for the HTTP API (split out of app.py)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal

from automailic.domain import AutomationMode
from automailic.runtime_bootstrap import AgentRuntimeProvider, DecisionProvider, EmbeddingProvider
from automailic.setup_tools import McpServerManifest, ToolRegistrationManifest
from pydantic import BaseModel, ConfigDict, Field

class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

class DeviceRenameRequest(ApiModel):
    name: str


class DesktopOAuthClient(ApiModel):
    """A provider's native-app OAuth client for the desktop app (desktop/README.md).

    The desktop app signs in through the system browser with authorization code + PKCE and a
    loopback redirect (``http://127.0.0.1:<any port>``), then posts the provider's access token
    to ``/api/auth/oauth/{provider}``. The web UI's client can't be reused for that: providers
    only allow loopback redirects on clients registered as desktop / native apps.
    """

    client_id: str
    # Microsoft only: the directory the app is registered in, and the authority built from it.
    # Pin a directory ID for work/school accounts; "common" can only vouch for personal accounts
    # (a multi-tenant app can't stop another directory's admin from claiming your address).
    tenant_id: str | None = None
    authority: str | None = None
    scopes: list[str] = Field(default_factory=list)
    # Google only. Google's "Desktop app" clients need their client secret in the token
    # request, and Google treats it as public (it ships inside every installed app), so it is
    # safe to publish here. Never put a web or confidential client's secret in this field.
    client_secret: str | None = None

#: Scopes the server's sign-in check needs: Microsoft Graph /me, Google OpenID userinfo.
DESKTOP_MICROSOFT_SCOPES = ["openid", "profile", "email", "User.Read"]
DESKTOP_GOOGLE_SCOPES = ["openid", "email", "profile"]
MICROSOFT_LOGIN_HOST = "https://login.microsoftonline.com"

def desktop_oauth_from_env(environ: Mapping[str, str] | None = None) -> dict[str, DesktopOAuthClient]:
    """The desktop app's OAuth clients from the environment, keyed by provider.

    ``AUTOMAILIC_DESKTOP_MICROSOFT_CLIENT_ID`` with optional ``…_MICROSOFT_TENANT_ID`` (unset:
    ``resolve_desktop_oauth`` falls back to the web sign-in's directory), and
    ``AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID`` with ``…_GOOGLE_CLIENT_SECRET``. A provider with no
    client ID is left out, so the descriptor offers the desktop app nothing for it.

    ``…_GOOGLE_CLIENT_SECRET`` is published in the unauthenticated descriptor. That is only
    acceptable for a Google OAuth client of type "Desktop app", whose secret Google treats as
    public. Never set it to a Web application client's secret.
    """
    env = os.environ if environ is None else environ
    clients: dict[str, DesktopOAuthClient] = {}
    microsoft_id = env.get("AUTOMAILIC_DESKTOP_MICROSOFT_CLIENT_ID", "").strip()
    if microsoft_id:
        clients["microsoft"] = DesktopOAuthClient(
            client_id=microsoft_id,
            tenant_id=env.get("AUTOMAILIC_DESKTOP_MICROSOFT_TENANT_ID", "").strip() or None,
            scopes=list(DESKTOP_MICROSOFT_SCOPES),
        )
    google_id = env.get("AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID", "").strip()
    if google_id:
        clients["google"] = DesktopOAuthClient(
            client_id=google_id,
            scopes=list(DESKTOP_GOOGLE_SCOPES),
            client_secret=env.get("AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_SECRET", "").strip() or None,
        )
    return clients

def resolve_desktop_oauth(
    clients: Mapping[str, DesktopOAuthClient], *, web_sign_in_tenant_id: str | None
) -> dict[str, DesktopOAuthClient]:
    """Fill in the Microsoft directory and authority the desktop app signs in through.

    A directory set for the desktop client wins; otherwise it shares the web sign-in's Entra
    directory; otherwise ``common``. The sign-in allow-list (``auth.TrustedMicrosoftApp``) reads
    that value: a directory ID accepts work/school accounts from that directory only, while
    ``common`` accepts personal Microsoft accounts only and refuses every work account.
    """
    resolved = dict(clients)
    microsoft = resolved.get("microsoft")
    if microsoft is not None:
        tenant = (microsoft.tenant_id or "").strip() or (web_sign_in_tenant_id or "").strip() or "common"
        resolved["microsoft"] = microsoft.model_copy(
            update={"tenant_id": tenant, "authority": f"{MICROSOFT_LOGIN_HOST}/{tenant}"}
        )
    return resolved

class OAuthLoginRequest(ApiModel):
    """A provider access token captured by the browser sign-in (e.g. an MSAL popup).
    The server verifies it against the provider before minting a session — the token
    is proof, not the identity claim itself."""

    access_token: str
    # Remember this device (automailic.devices): a long-lived device session instead of the
    # 12 h default. ``device_platform`` labels it in the device list.
    remember_device: bool = False
    device_name: str | None = None
    device_platform: Literal["pwa", "desktop", "browser"] = "browser"
    # Native clients only (the desktop shell): also return the session token in the body so
    # it can be kept in the OS keychain. Refused for browser requests (they send Origin).
    return_token: bool = False

class ApiSettings(ApiModel):
    local_mode: bool = True
    docs_enabled: bool = True
    # When True, every /api/* request (outside the auth/health/plugin allowlist) must
    # carry a valid session token (see automailic.auth) — the chokepoint that gates the
    # whole API for remote deployment. Off by default so the localhost single-operator
    # flow and the test suite keep their "trust the host" posture; the CLI flips it on
    # automatically for any non-loopback bind.
    require_session: bool = False
    # The certificate automailic manages for a local (loopback) server, issued by the per-user
    # local certificate authority (automailic.tls). Set by the CLI; None for an operator's own
    # certificate, a non-loopback bind, or an app built without the CLI (tests).
    managed_tls_cert: str | None = None
    cors_allow_origins: list[str] = Field(default_factory=list)
    # Extra host names this server answers to on the trusted local host (loopback names
    # are always allowed). Requests whose Host header names anything else are refused, which
    # is what stops a DNS-rebinding page from reaching the unauthenticated local API.
    allowed_hosts: list[str] = Field(default_factory=list)
    # When True (the default), PLUGIN_EMBED_ORIGINS are automatically included
    # in the CORS allow-list for /api/plugin/* so the in-host shell can reach the
    # backend without callers having to enumerate those well-known origins manually.
    # Set to False only in deployments where explicit cors_allow_origins fully
    # controls every allowed origin.
    plugin_cors_enabled: bool = True
    title: str = "Automailic API"
    version: str = "0.1.0"
    # WS-MW: start the background MailWatchSupervisor on app startup. Off by
    # default so tests and unconfigured deployments don't spin poll loops; the
    # CLI `serve`/`launch_server` path opts in.
    mail_watch_enabled: bool = False
    # Public URL Graph/Gmail push subscriptions point at (…/api/mail/webhooks/graph).
    # When unset, webhook drivers are polled at the normal cadence (docs/mail-push.md).
    mail_watch_notification_url: str | None = None
    # Seconds between mail-watch polls (None: the supervisor's 30 s). A live push
    # subscription slows the poll to its safety-net cadence (docs/mail-push.md).
    mail_watch_poll_seconds: float | None = Field(default=None, ge=10)
    # TLS is terminated by a reverse proxy / cloud ingress that forwards plain HTTP: the
    # session + CSRF cookies are marked Secure regardless of the hop's scheme, so they never
    # depend on X-Forwarded-Proto being trusted correctly.
    force_secure_cookies: bool = False
    # An Entra app registration operators sign in with, independent of any mailbox (so a
    # fresh server-mode deployment has a first sign-in path). Sign-in is pinned to this one
    # directory (tenant) ID and application (client) ID.
    entra_sign_in_client_id: str | None = None
    entra_sign_in_tenant_id: str | None = None
    # The desktop app's own OAuth clients, published in /api/auth/descriptor under "desktop".
    # Read from AUTOMAILIC_DESKTOP_* environment variables by default (desktop_oauth_from_env).
    desktop_oauth: dict[str, DesktopOAuthClient] = Field(default_factory=desktop_oauth_from_env)
    # A Google OAuth client (type "Web application") operators sign in with. Sign-in accepts
    # only ID tokens issued to this client ID (auth.GoogleSignInVerifier); without it, or the
    # desktop app's Google client, the login refuses Google.
    google_sign_in_client_id: str | None = None
    # The same clients' secrets. With one set, people can connect that provider's mailbox by
    # signing in to it (automailic.mailbox_connect). Sign-in alone never needs them.
    google_client_secret: str | None = Field(default=None, repr=False)
    entra_client_secret: str | None = Field(default=None, repr=False)

class SecureInputProvisionRequest(ApiModel):
    value: str

class SecureInputBundleRequest(ApiModel):
    values: dict[str, str]

class SsoCallbackRequest(ApiModel):
    access_token: str
    expires_at: str | None = None
    account_username: str | None = None
    # The chat the user was onboarding in, so the agent can be woken to confirm/celebrate
    # once the mailbox connects (the sign-in itself finishes out-of-band in the browser).
    conversation_id: str | None = None

class ConfirmConnectionRequest(ApiModel):
    # The active onboarding chat to wake when the mailbox crosses into authorized.
    conversation_id: str | None = None

class ToolRegisterRequest(ApiModel):
    manifest: ToolRegistrationManifest

class McpServerRegisterRequest(ApiModel):
    server: McpServerManifest

class ToolScopeRequest(ApiModel):
    scope_type: str = "conversation"
    scope_id: str
    reason: str | None = None

class SkillCreateRequest(ApiModel):
    id: str
    name: str
    description: str | None = None
    instructions: str
    triggers: list[dict[str, object] | str] = Field(default_factory=list)
    steps: list[dict[str, object]] = Field(default_factory=list)
    enabled: bool = True
    metadata: dict[str, object] = Field(default_factory=dict)

class RuleCreateRequest(ApiModel):
    id: str
    name: str
    description: str | None = None
    enabled: bool = True
    match: dict[str, object] = Field(default_factory=dict)
    effects: dict[str, object]
    exceptions: list[dict[str, object]] = Field(default_factory=list)
    dry_run: bool = False
    tags: list[str] = Field(default_factory=list)

class RuleUpdateRequest(ApiModel):
    name: str | None = None
    description: str | None = None
    enabled: bool | None = None
    match: dict[str, object] | None = None
    effects: dict[str, object] | None = None
    exceptions: list[dict[str, object]] | None = None
    dry_run: bool | None = None
    tags: list[str] | None = None

class RuleTestRequest(ApiModel):
    context: dict[str, object]
    rule: dict[str, object] | None = None
    rule_id: str | None = None

class InviteUserRequest(ApiModel):
    """POST /api/org/invitations — invite a new user into the tenant."""

    email: str
    roles: list[str] = Field(default_factory=list)
    ttl_hours: int = 72
    metadata: dict[str, object] = Field(default_factory=dict)

class AcceptInvitationRequest(ApiModel):
    """POST /api/org/invitations/{invitation_id}/accept"""

    token: str
    user_id: str
    display_name: str | None = None

class RegisterSharedMailboxRequest(ApiModel):
    """POST /api/org/shared-mailboxes — register a shared address or DL."""

    mailbox_id: str
    address: str
    display_name: str | None = None
    viewer_user_ids: list[str] = Field(default_factory=list)
    default_responder_user_id: str | None = None
    default_author_name: str | None = None
    is_distribution_list: bool = False
    metadata: dict[str, object] = Field(default_factory=dict)

class MapUserToSharedMailboxRequest(ApiModel):
    """POST /api/org/shared-mailboxes/{mailbox_id}/viewers"""

    user_id: str

class SetDefaultResponderRequest(ApiModel):
    """PUT /api/org/shared-mailboxes/{mailbox_id}/default-responder"""

    responder_user_id: str | None = None
    author_name: str | None = None

class ConversationCreateRequest(ApiModel):
    subject: str = "Setup"
    mailbox_id: str = "__system__"
    text: str | None = None

class WatchCreateRequest(ApiModel):
    """A self-volunteered watch (Domain 13). Compiles to a USER-scope rule with a notify/escalate
    effect. ``mode``: "once" pings then self-retires; "every" escalates each match until expiry.
    ``about`` is a free-text topic (P0: a subject substring match; the classifier-backed intent
    watch rides the user-orchestration fork via agentic chat)."""

    sender: str | None = None
    sender_domain: str | None = None
    subject: str | None = None
    about: str | None = None
    mode: str = "once"  # "once" | "every"
    until: str | None = None  # ISO-8601 expiry
    label: str | None = None

class AggregateRuleRequest(ApiModel):
    """An aggregate-tier rule (Domain 13): fire one breach alert when a metric over an alert
    category crosses a threshold (and self-resolve when it drops back under)."""

    name: str
    category: str
    metric: str = "depth"  # "depth" | "oldest_age_seconds"
    threshold: float
    severity: str = "warning"
    audience_kind: str = "role"
    audience_ref: str = "operator"

class ConversationChatRequest(ApiModel):
    text: str
    quick_action: str | None = None
    # Client-generated idempotency key; a repeated submit with the same id is
    # deduplicated at the event store instead of creating a duplicate message.
    client_message_id: str | None = None
    # VFS refs of files the user attached to this message (already uploaded via
    # POST /api/conversations/{id}/files). Images inline as input items; others get a reference.
    file_refs: list[str] = Field(default_factory=list)

class ConversationFileUploadRequest(ApiModel):
    filename: str
    content_base64: str
    content_type: str | None = None

class BrandingUpdateRequest(ApiModel):
    app_name: str | None = None
    accent: str | None = None
    accent_contrast: str | None = None
    user_bubble: str | None = None
    user_bubble_text: str | None = None

class OutboundAttachmentInput(ApiModel):
    """A file attached to an outbound draft, carried as base64 in the send request."""

    filename: str
    mime_type: str = "application/octet-stream"
    content_base64: str

class MailSendRequest(ApiModel):
    to: list[str]
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str
    body: str
    body_html: str | None = None
    attachments: list[OutboundAttachmentInput] = Field(default_factory=list)

class MailReplyRequest(ApiModel):
    in_reply_to_message_id: str
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str | None = None
    body: str
    body_html: str | None = None
    attachments: list[OutboundAttachmentInput] = Field(default_factory=list)

class MailForwardRequest(ApiModel):
    original_message_id: str
    to: list[str]
    cc: list[str] = Field(default_factory=list)
    body_prepended: str | None = None
    attachments: list[OutboundAttachmentInput] = Field(default_factory=list)

class MailFlagsRequest(ApiModel):
    """Quick-triage flag patch (read/unread, starred, …) — chrome, bypasses the agent."""

    flags: dict[str, bool]

class MailMoveRequest(ApiModel):
    folder: str

class MailTrashRequest(ApiModel):
    permanent: bool = False

class DraftCreateRequest(ApiModel):
    """Create a user draft (Domain 07 drafts). A standalone draft with no conversation_id
    starts a new draft conversation; reply/forward target an existing message via reply_to."""

    mailbox_id: str
    conversation_id: str | None = None
    kind: str = "standalone"  # standalone | reply | forward
    reply_to: str | None = None  # provider message id of the original (reply/forward)
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = ""
    body: str = ""
    body_html: str | None = None
    attachments: list[OutboundAttachmentInput] = Field(default_factory=list)

class DraftAttachmentInput(ApiModel):
    """One entry of a draft update's FULL attachment set: either a reference to a file the
    draft already stores (``id`` — its exact bytes stay server-side, nothing is re-uploaded)
    or a new file (``filename`` + ``mime_type`` + ``content_base64``)."""

    id: str | None = None
    filename: str | None = None
    mime_type: str = "application/octet-stream"
    content_base64: str | None = None


class DraftUpdateRequest(ApiModel):
    """Autosave a user draft — full content snapshot.

    ``attachments`` omitted/null leaves the stored attachments untouched; a list is the
    complete desired set (``{"id"}`` keeps a stored file, anything unlisted is removed)."""

    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = ""
    body: str = ""
    body_html: str | None = None
    attachments: list[DraftAttachmentInput] | None = None

class ConversationApprovalRequest(ApiModel):
    request_id: str
    comment: str | None = None
    modifications: dict[str, object] = Field(default_factory=dict)

class ConversationDenyRequest(ApiModel):
    request_id: str
    reason: str | None = None

class ConversationPauseRequest(ApiModel):
    reason: str = "paused from API"

class ConversationCompleteRequest(ApiModel):
    reason: str = "completed from API"
    summary: str | None = None

class ConversationModeRequest(ApiModel):
    mode: AutomationMode
    reason: str | None = None

class DraftEditRequest(ApiModel):
    """T07.E2: one-shot AI edit of a compose draft (the 'edit with AI' strip)."""

    instruction: str
    subject: str = ""
    body_html: str = ""
    # "body" rewrites the whole draft; "selection" edits only the supplied snippet.
    scope: str = "body"

class ConversationStartRequest(ApiModel):
    reason: str | None = None

class ConversationViewRequest(ApiModel):
    host: str | None = None

class SearchCreateRequest(ApiModel):
    """Launch an ephemeral agentic-search conversation (docs/agentic-search.md §4.2)."""

    text: str
    # Where the user was before searching, so the agent prompt can say "you were viewing
    # folder X" and `scope_to_origin` queries work (US-AIS-11).
    origin_folder: str | None = None
    origin_mailbox_id: str | None = None
    origin_conversation_id: str | None = None

class SearchRequeryRequest(ApiModel):
    """Re-run a captured `search.query` filter without an agent turn, so an operator
    task queue can re-evaluate its membership on navigation (US-OTQ-F01)."""

    filter: dict[str, object]

class SearchChatRequest(ApiModel):
    text: str

class SearchApproveRequest(ApiModel):
    approval_request_id: str
    decision: str  # "approve" | "deny"
    comment: str | None = None
    reason: str | None = None

class AgentRuntimeBootstrapRequest(ApiModel):
    enabled: bool = True
    provider: AgentRuntimeProvider = AgentRuntimeProvider.OPENAI_COMPATIBLE
    model: str | None = None
    base_url: str | None = None

class EmbeddingBootstrapRequest(ApiModel):
    enabled: bool = True
    provider: EmbeddingProvider = EmbeddingProvider.OPENAI_COMPATIBLE
    model: str | None = None
    base_url: str | None = None
    dimensions: int | None = None
    input_type: str | None = None
    timeout_s: float | None = None

class EmbeddingSecretRequest(ApiModel):
    value: str

class DecisionBootstrapRequest(ApiModel):
    # Omitted values keep what is stored for the same provider (setup/decision_model.py).
    enabled: bool | None = None
    provider: DecisionProvider | None = None
    model: str | None = None
    base_url: str | None = None
    timeout_s: float | None = None

class DecisionSecretRequest(ApiModel):
    value: str

class BackupImportRequest(ApiModel):
    request_id: str
    file_base64: str
    passphrase: str
    filename: str | None = None

class BackupExportRequest(ApiModel):
    passphrase: str
    # "program" | "full" | "migration" (docs/migration.md).
    scope: str = "full"
    # Migration only: carry stored credentials in the encrypted bundle.
    include_secrets: bool = True
    # Migration only: stop processing mail here first (the importing deployment takes over).
    handoff: bool = False

class PluginQuickActionRequest(ApiModel):
    conversation_id: str
    action: str
    text: str | None = None
