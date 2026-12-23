"""Session auth that inherits identity from the mail server.

The mail server is the identity provider. A user proves who they are by signing in
to their mailbox — OAuth to Microsoft/Google here, a direct IMAP login later — and
on success we mint *our own* opaque session token, bound to the verified user and
the mailboxes they may act on, handed back as an HttpOnly cookie. Every subsequent
request carries that token; it — not a self-asserted ``X-Tenant-Id`` header — is the
principal.

This is the OAuth-first slice:

* ``AppSessionService`` — mint / validate / revoke our session tokens (hashed at rest).
* ``IdentityVerifier`` / ``MicrosoftGraphVerifier`` / ``GoogleIdentityVerifier`` — turn a
  provider access token into a *provider-verified* identity by calling Graph ``/me`` /
  Google ``userinfo`` server-side. We never trust the client's claimed account.
* ``AppAuthService`` — verified identity → resolved user → minted session.
* ``check_microsoft_issuer`` — a Graph token proves *some* Entra user signed in to *some*
  app; it is only proof of identity once the token's directory (``tid``) and application
  (``appid``) are ones this workspace trusts. Without that pin, an admin of any other Entra
  tenant could set a user's ``mail`` to one of our users' addresses and sign in as them
  (the "nOAuth" pattern), or replay a Graph token issued to an unrelated app.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from urllib.parse import urlencode

from pydantic import BaseModel, Field

from automailic.domain import User, utc_now
from automailic.drivers.rest import AsyncHttpClient
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError
from automailic.visibility import is_workspace_manager

GRAPH_ME_URL = "https://graph.microsoft.com/v1.0/me"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
DEFAULT_SESSION_TTL = timedelta(hours=12)
# Device sessions (automailic.devices): a remembered phone, desktop app or browser stays signed
# in while it's used — the idle window slides forward on use — up to a hard cap, then signs in
# again. Renewal is written at most once per DEVICE_SESSION_RENEW_EVERY to keep reads cheap.
DEVICE_SESSION_IDLE_TTL = timedelta(days=30)
DEVICE_SESSION_MAX_TTL = timedelta(days=90)
DEVICE_SESSION_RENEW_EVERY = timedelta(hours=1)
# Sessions live in the tenant-scoped config KV under the hash of their token, so a
# database read never yields a usable token.
_SESSION_KEY_PREFIX = "appsession."


class AppAuthError(Exception):
    """Authentication failed: missing/expired/unknown token, an identity the provider
    won't verify, or a verified identity that maps to no user in the workspace."""


@dataclass(slots=True, frozen=True)
class VerifiedIdentity:
    """An identity the mail provider authenticated for us — never self-asserted."""

    email: str
    provider: str
    display_name: str | None = None
    # Microsoft: the directory (``tid``) and application (``appid``/``azp``) the access token
    # was issued for, read from the token after Graph accepted it. None for an opaque
    # (personal Microsoft account) token, whose claims are not readable.
    issuer_tenant_id: str | None = None
    client_id: str | None = None


# --------------------------------------------------------------------------- #
# Issuer pinning (Microsoft)
# --------------------------------------------------------------------------- #

#: The fixed directory every personal Microsoft account (outlook.com, live.com) signs in to.
MSA_CONSUMER_TENANT_ID = "9188040d-6c67-4c5b-b112-36a304b66dad"
#: Authorities that are not one directory: apps registered this way accept many tenants.
MULTI_TENANT_AUTHORITIES = frozenset({"", "common", "organizations", "consumers"})


@dataclass(slots=True, frozen=True)
class TrustedMicrosoftApp:
    """An Entra app registration this workspace signs users in with: its application
    (client) ID and the directory (tenant) ID it is pinned to (None/common = unpinned)."""

    client_id: str
    tenant_id: str | None = None

    @property
    def pinned_tenant(self) -> str | None:
        tenant = (self.tenant_id or "").strip().lower()
        return None if tenant in MULTI_TENANT_AUTHORITIES else tenant

    @property
    def allows_personal_accounts(self) -> bool:
        tenant = (self.tenant_id or "").strip().lower()
        return tenant in {"", "common", "consumers"} or tenant == MSA_CONSUMER_TENANT_ID


def jwt_claims(token: str) -> dict[str, object] | None:
    """The (unverified) payload of a JWT, or None for an opaque token.

    Only safe to use on a token the issuing resource server has just accepted: Graph's
    acceptance is what makes the claims authentic, not this decode."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeError):
        return None
    return claims if isinstance(claims, dict) else None


def check_microsoft_issuer(identity: VerifiedIdentity, trusted: Iterable[TrustedMicrosoftApp]) -> None:
    """Refuse a Microsoft identity unless its token came from a trusted app + directory.

    * Work/school token: ``appid`` must be a trusted app, and ``tid`` that app's pinned
      directory. An app registered as multi-tenant (``common``/``organizations``) cannot
      vouch for work/school accounts — any tenant admin controls their users' ``mail``.
    * Personal account (``tid`` = the consumer directory, or an opaque token): accepted
      only through an app that allows personal accounts; those addresses are owned by
      Microsoft's consumer directory and cannot be claimed by another tenant.
    Non-Microsoft identities pass through unchanged.
    """
    if identity.provider != "microsoft":
        return
    apps = list(trusted)
    if not apps:
        raise AppAuthError(
            "Microsoft sign-in is not set up for this workspace: configure an Entra app "
            "registration (application and directory ID) first"
        )
    if identity.client_id is None or identity.issuer_tenant_id is None:
        # Opaque Graph tokens are issued only to personal Microsoft accounts.
        if any(app.allows_personal_accounts for app in apps):
            return
        raise AppAuthError("this Microsoft sign-in could not be tied to this workspace's Entra app")
    client_id = identity.client_id.strip().lower()
    tid = identity.issuer_tenant_id.strip().lower()
    for app in apps:
        if app.client_id.strip().lower() != client_id:
            continue
        if app.pinned_tenant is not None and app.pinned_tenant == tid:
            return
        if tid == MSA_CONSUMER_TENANT_ID and app.allows_personal_accounts:
            return
    raise AppAuthError(
        "this Microsoft sign-in is from a directory or app this workspace does not trust "
        "(set the Entra directory (tenant) ID — a GUID — on the app registration you sign in with)"
    )


#: Resolves the trusted Microsoft apps of one workspace (tenant) at sign-in time.
TrustedAppsResolver = Callable[[str], Awaitable[list[TrustedMicrosoftApp]]]


async def enforce_identity_issuer(
    resolver: TrustedAppsResolver | None, tenant_id: str, identity: VerifiedIdentity
) -> None:
    """Apply the issuer pin for ``tenant_id`` (no resolver = no pin; tests with fake verifiers)."""
    if resolver is None or identity.provider != "microsoft":
        return
    check_microsoft_issuer(identity, await resolver(tenant_id))


@dataclass(slots=True, frozen=True)
class Principal:
    """The authenticated caller resolved from a session token, injected into routes."""

    tenant_id: str
    user_id: str
    email: str
    mailbox_ids: tuple[str, ...]
    roles: tuple[str, ...]
    session_id: str
    # The remembered device this session belongs to (automailic.devices), else None.
    device_id: str | None = None


class AppSessionRecord(BaseModel):
    id: str
    tenant_id: str
    user_id: str
    email: str
    mailbox_ids: list[str] = Field(default_factory=list)
    auth_source: str  # "microsoft" | "google" | "imap"
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    last_validated_at: datetime | None = None
    # Claude Code bridge (docs/claude-code-bridge.md): a session minted for a registered
    # external app carries its ``app_id`` and ``scopes`` and is confined to the scope-mapped
    # route allowlist (automailic.bridge.scopes). Both None = an ordinary user session.
    app_id: str | None = None
    scopes: list[str] | None = None
    # Device session (automailic.devices): the device it belongs to, and the hard cap the
    # sliding ``expires_at`` can never pass. Both None = an ordinary fixed-length session.
    device_id: str | None = None
    absolute_expires_at: datetime | None = None


# Bridge app tokens are recognisable on sight (``<tenant>.acapp_<random>``), like other
# vendors' personal-access-token prefixes, so the bridge gate only re-checks those.
APP_TOKEN_MARKER = "acapp_"


def is_app_token(token: str | None) -> bool:
    """True for a token minted for a registered app (``AppSessionService.mint(app_id=…)``)."""
    if not token or "." not in token:
        return False
    return token.split(".", 1)[1].startswith(APP_TOKEN_MARKER)


class IdentityVerifier(Protocol):
    """Turns a provider access token into a provider-verified identity."""

    async def verify(self, access_token: str) -> VerifiedIdentity: ...


class MicrosoftGraphVerifier:
    """Verify a delegated access token by calling Graph ``/me`` server-side.

    We never trust the client's claimed ``account_username`` — the token is presented to
    Graph and the identity is whatever ``/me`` returns for it. A bad or expired token
    yields a non-2xx and is rejected.
    """

    provider = "microsoft"

    def __init__(self, http: AsyncHttpClient) -> None:
        self._http = http

    async def verify(self, access_token: str) -> VerifiedIdentity:
        response = await self._http.request(
            "GET",
            GRAPH_ME_URL,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        if not (200 <= response.status_code < 300) or not isinstance(response.json_body, dict):
            raise AppAuthError("Microsoft did not accept the sign-in token")
        body = response.json_body
        email = body.get("mail") or body.get("userPrincipalName")
        if not isinstance(email, str) or "@" not in email:
            raise AppAuthError("Microsoft profile has no usable email")
        display = body.get("displayName")
        # Graph accepted this exact token, so its claims are authentic: record which
        # directory and app it was issued for (check_microsoft_issuer pins both).
        claims = jwt_claims(access_token) or {}
        tid = claims.get("tid")
        app_id = claims.get("appid") or claims.get("azp")
        return VerifiedIdentity(
            email=email,
            provider=self.provider,
            display_name=display if isinstance(display, str) else None,
            issuer_tenant_id=tid if isinstance(tid, str) else None,
            client_id=app_id if isinstance(app_id, str) else None,
        )


class GoogleIdentityVerifier:
    """Verify a Google access token by calling the OpenID userinfo endpoint.

    Same contract as the Microsoft verifier: the token is presented to Google and the
    identity is whatever userinfo returns. We additionally require ``email_verified`` so
    we never inherit an unverified Google address.
    """

    provider = "google"

    def __init__(self, http: AsyncHttpClient) -> None:
        self._http = http

    async def verify(self, access_token: str) -> VerifiedIdentity:
        response = await self._http.request(
            "GET",
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        if not (200 <= response.status_code < 300) or not isinstance(response.json_body, dict):
            raise AppAuthError("Google did not accept the sign-in token")
        body = response.json_body
        email = body.get("email")
        if not isinstance(email, str) or "@" not in email:
            raise AppAuthError("Google profile has no usable email")
        # email_verified may arrive as a bool or the string "true" depending on the path.
        verified = body.get("email_verified")
        if verified not in (True, "true"):
            raise AppAuthError("Google email is not verified")
        name = body.get("name")
        return VerifiedIdentity(
            email=email,
            provider=self.provider,
            display_name=name if isinstance(name, str) else None,
        )


GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
GOOGLE_ID_TOKEN_ISSUERS = frozenset({"accounts.google.com", "https://accounts.google.com"})


class GoogleSignInVerifier:
    """Verify a Google sign-in issued to one of this deployment's own OAuth clients.

    This is the Google counterpart of the Entra issuer pin. A bare access token proves only
    that *some* app got the user's consent, so without a pin any site the user ever pressed
    "Sign in with Google" on could replay its token into our login. Google's tokeninfo
    endpoint says which client a token was issued to, and we accept it only for a trusted one:

    * an **ID token** (a JWT: the web UI's redirect) must have ``aud`` = a trusted client ID
      and a Google issuer;
    * an **access token** (the desktop app's authorization-code + PKCE flow) must have
      ``azp`` = a trusted client ID.

    Either way it must be unexpired and carry a verified email. Tokeninfo checks the
    signature and expiry; we re-check what it returns.
    """

    provider = "google"

    def __init__(
        self, http: AsyncHttpClient, client_ids: Iterable[str], *, clock: Callable[[], datetime] = utc_now
    ) -> None:
        self._client_ids = tuple(sorted({cid.strip() for cid in client_ids if cid and cid.strip()}))
        if not self._client_ids:
            raise ValueError("at least one Google OAuth client ID is required")
        self._http = http
        self._clock = clock

    def _trusted(self, client_id: object) -> str | None:
        value = str(client_id or "")
        for trusted in self._client_ids:
            if hmac.compare_digest(value, trusted):
                return trusted
        return None

    async def verify(self, access_token: str) -> VerifiedIdentity:
        is_id_token = jwt_claims(access_token) is not None
        # POSTed as a form, not put in the URL, so the token never lands in a request log.
        response = await self._http.request(
            "POST",
            GOOGLE_TOKENINFO_URL,
            headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
            data=urlencode({"id_token" if is_id_token else "access_token": access_token}).encode("ascii"),
        )
        if not (200 <= response.status_code < 300) or not isinstance(response.json_body, dict):
            raise AppAuthError("Google did not accept the sign-in token")
        body = response.json_body
        client_id = self._trusted(body.get("aud") if is_id_token else body.get("azp"))
        if client_id is None:
            raise AppAuthError("this Google sign-in was issued to a different app")
        if is_id_token and str(body.get("iss") or "") not in GOOGLE_ID_TOKEN_ISSUERS:
            raise AppAuthError("this Google sign-in has an unexpected issuer")
        try:
            expires = int(str(body.get("exp")))
        except ValueError:
            raise AppAuthError("this Google sign-in has no expiry") from None
        if expires <= int(self._clock().timestamp()):
            raise AppAuthError("this Google sign-in has expired")
        email = body.get("email")
        if not isinstance(email, str) or "@" not in email:
            raise AppAuthError("Google profile has no usable email")
        if body.get("email_verified") not in (True, "true"):
            raise AppAuthError("Google email is not verified")
        name = body.get("name")
        return VerifiedIdentity(
            email=email,
            provider=self.provider,
            display_name=name if isinstance(name, str) else None,
            client_id=client_id,
        )


class AppSessionService:
    """Mint / validate / revoke our own opaque session tokens.

    Tokens are ``{tenant_id}.{random}``; only their SHA-256 hash is persisted, so a
    database read never yields a usable token. Validation is constant-time on the tenant
    prefix (no prefix-oracle via timing) and self-expiring.
    """

    def __init__(self, persistence: AsyncPersistenceDriver) -> None:
        self._persistence = persistence

    @staticmethod
    def _session_key(token: str) -> str:
        return _SESSION_KEY_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def session_key(token: str) -> str:
        """The config key a token's record is stored under (its hash; never the token)."""
        return AppSessionService._session_key(token)

    async def save(self, token: str, record: AppSessionRecord) -> None:
        """Rewrite a session's record (e.g. when it becomes a device session)."""
        await self._persistence.set_config(record.tenant_id, self._session_key(token), record.model_dump(mode="json"))

    async def mint(
        self,
        *,
        tenant_id: str,
        user_id: str,
        email: str,
        mailbox_ids: list[str],
        auth_source: str,
        ttl: timedelta = DEFAULT_SESSION_TTL,
        app_id: str | None = None,
        scopes: list[str] | None = None,
    ) -> tuple[str, AppSessionRecord]:
        if app_id is not None:
            # Bridge app token: scope-restricted, marked so the bridge gate can spot it.
            token = f"{tenant_id}.{APP_TOKEN_MARKER}{secrets.token_urlsafe(32)}"
        else:
            token = f"{tenant_id}.{secrets.token_urlsafe(24)}"
        record = AppSessionRecord(
            id=secrets.token_hex(8),
            tenant_id=tenant_id,
            user_id=user_id,
            email=email,
            mailbox_ids=list(mailbox_ids),
            auth_source=auth_source,
            expires_at=utc_now() + ttl,
            app_id=app_id,
            scopes=list(scopes) if scopes is not None else None,
        )
        await self._persistence.set_config(tenant_id, self._session_key(token), record.model_dump(mode="json"))
        return token, record

    async def validate(self, token: str | None) -> AppSessionRecord:
        if not token or "." not in token:
            raise AppAuthError("session token missing or malformed")
        tenant_id, _ = token.split(".", 1)
        if not tenant_id:
            raise AppAuthError("session token missing tenant")
        key = self._session_key(token)
        try:
            raw = await self._persistence.get_config(tenant_id, key)
        except PersistenceNotFoundError:
            raw = None
        if raw is None:
            raise AppAuthError("session not found")
        record = AppSessionRecord.model_validate(raw)
        # Constant-time tenant compare so the token prefix can't be probed via timing.
        if not hmac.compare_digest(
            hashlib.sha256(tenant_id.encode("utf-8")).digest(),
            hashlib.sha256(record.tenant_id.encode("utf-8")).digest(),
        ):
            raise AppAuthError("session not found")
        now = utc_now()
        if record.expires_at <= now or (record.absolute_expires_at is not None and record.absolute_expires_at <= now):
            await self._persistence.delete_config(tenant_id, key)
            raise AppAuthError("session expired")
        if record.device_id is not None:
            record = await self._renew_device_session(key, record, now)
        return record

    async def _renew_device_session(self, key: str, record: AppSessionRecord, now: datetime) -> AppSessionRecord:
        """Slide a device session's idle window forward on use, never past its hard cap."""
        if record.last_validated_at is not None and now - record.last_validated_at < DEVICE_SESSION_RENEW_EVERY:
            return record
        expires_at = now + DEVICE_SESSION_IDLE_TTL
        if record.absolute_expires_at is not None:
            expires_at = min(expires_at, record.absolute_expires_at)
        renewed = record.model_copy(update={"expires_at": expires_at, "last_validated_at": now})
        await self._persistence.set_config(record.tenant_id, key, renewed.model_dump(mode="json"))
        return renewed

    async def revoke(self, token: str | None) -> None:
        if not token or "." not in token:
            return
        tenant_id, _ = token.split(".", 1)
        try:
            await self._persistence.delete_config(tenant_id, self._session_key(token))
        except PersistenceNotFoundError:
            pass


class AppAuthService:
    """Login orchestration: provider-verified identity → resolved user → minted session."""

    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        sessions: AppSessionService,
        verifiers: dict[str, IdentityVerifier],
        *,
        trusted_microsoft_apps: TrustedAppsResolver | None = None,
    ) -> None:
        self._persistence = persistence
        self._sessions = sessions
        self._verifiers = verifiers
        self._trusted_microsoft_apps = trusted_microsoft_apps

    async def login_oauth(
        self,
        tenant_id: str,
        provider: str,
        access_token: str,
        *,
        ttl: timedelta = DEFAULT_SESSION_TTL,
    ) -> tuple[str, AppSessionRecord]:
        verifier = self._verifiers.get(provider)
        if verifier is None:
            raise AppAuthError(f"unsupported sign-in provider: {provider!r}")
        identity = await verifier.verify(access_token)
        await enforce_identity_issuer(self._trusted_microsoft_apps, tenant_id, identity)
        user = await self._resolve_user(tenant_id, identity.email)
        mailboxes = await self._persistence.list_mailboxes(tenant_id, user_id=user.id)
        return await self._sessions.mint(
            tenant_id=tenant_id,
            user_id=user.id,
            email=user.email,
            mailbox_ids=[mailbox.id for mailbox in mailboxes],
            auth_source=provider,
            ttl=ttl,
        )

    async def _resolve_user(self, tenant_id: str, email: str) -> User:
        """Inherit the user from the mail server: the verified email must already map to
        a known user — directly, or via a mailbox they own. No silent account creation in
        this slice; provisioning policy is a separate decision."""
        target = email.strip().lower()
        for user in await self._persistence.list_users(tenant_id):
            if user.email.strip().lower() == target:
                return user
        # Fall back to mailbox ownership: a connected mailbox whose address is this email. The
        # host's own first, so nobody can capture the host's login by naming a mailbox after it.
        owners = [
            mailbox.user_id
            for mailbox in await self._persistence.list_mailboxes(tenant_id)
            if (mailbox.address or "").strip().lower() == target
        ]
        for user_id in owners:
            if await is_workspace_manager(self._persistence, tenant_id, user_id):
                return await self._persistence.get_user(tenant_id, user_id)
        if owners:
            return await self._persistence.get_user(tenant_id, owners[0])
        raise AppAuthError(f"no account in this workspace for {email}")
