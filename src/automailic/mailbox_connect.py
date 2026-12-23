"""Connect a mailbox by signing in to it: "Add Gmail" / "Add Outlook" (docs/container-deployment.md §2b).

The person approves mail access at Google or Microsoft; the server redeems the authorization
code itself (PKCE + the operator's client secret) and stores a refresh token, so the mailbox
keeps working unattended. The browser never sees a mail token.

* The address connected is the one the provider verified, never one typed in.
* The pending sign-in is single-use, short-lived and bound to the person who started it.
* How many mailboxes a person may connect is the host's decision (``MailboxAllowance``).
  Reconnecting a mailbox they already have is always allowed.

Once connected, the mailbox's own login also opens the account: sign-in matches a verified
address to the owner of the mailbox with that address (``auth.AppAuthService``).
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel

from automailic.auth import (
    GOOGLE_ID_TOKEN_ISSUERS,
    AppAuthError,
    MicrosoftGraphVerifier,
    TrustedMicrosoftApp,
    check_microsoft_issuer,
    jwt_claims,
)
from automailic.domain import Mailbox, utc_now
from automailic.drivers import gmail_auth, graph_auth
from automailic.drivers.rest import AsyncHttpClient
from automailic.email import CredentialBundle, EmailDriverError
from automailic.visibility import SYSTEM_MAILBOX_ID, is_workspace_manager

CALLBACK_PATH = "/auth/mailbox/callback"
STATE_TTL = timedelta(minutes=10)
# ".secret.": encrypted at rest (security/classification.py); it holds the PKCE verifier.
_STATE_PREFIX = "mailbox_connect.secret.state."
_ALLOWANCE_PREFIX = "mailbox_connect.allowance."
# Set on a mailbox connected this way: it reconnects through this flow, not the browser one.
SERVER_SIGN_IN_SETTING = "server_sign_in"
MAX_ALLOWANCE = 50

GOOGLE = "google"
MICROSOFT = "microsoft"
DRIVER_PROVIDER = {GOOGLE: "gmail_api", MICROSOFT: "microsoft_graph"}
GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
MICROSOFT_AUTHORIZE_URL = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize"


class MailboxConnectError(Exception):
    """The connection was refused or failed; the message is shown to the person."""


class MailboxAllowanceError(MailboxConnectError):
    """The host hasn't allowed this person (another) mailbox."""


@dataclass(frozen=True, slots=True)
class MailboxOAuthClient:
    """The operator's own OAuth client. ``tenant_id``: the Entra directory (Microsoft only)."""

    client_id: str
    client_secret: str
    tenant_id: str | None = None

    def __repr__(self) -> str:  # never print the secret
        return f"MailboxOAuthClient(client_id={self.client_id!r})"


class _PendingConnect(BaseModel):
    tenant_id: str
    user_id: str
    provider: str
    redirect_uri: str
    code_verifier: str
    nonce: str
    expires_at: datetime


def _is_real(mailbox: Mailbox) -> bool:
    return mailbox.id != SYSTEM_MAILBOX_ID and not mailbox.settings.get("system_mailbox")


def _same_address(left: str | None, right: str | None) -> bool:
    return (left or "").strip().lower() == (right or "").strip().lower()


def is_connected_mailbox(mailbox: Mailbox) -> bool:
    """A real mailbox with a connection set up (an invited person's placeholder has none)."""
    return _is_real(mailbox) and bool(mailbox.connection_config_ref or mailbox.settings.get("connection"))


class MailboxAllowance:
    """How many mailboxes each person may connect. Set by a workspace manager (the host).

    Unset means one for a manager (what every workspace had before) and none for anyone else."""

    def __init__(self, persistence: Any) -> None:
        self._persistence = persistence

    async def limit(self, tenant_id: str, user_id: str) -> int:
        raw = await self._persistence.get_config(tenant_id, _ALLOWANCE_PREFIX + user_id)
        if isinstance(raw, int) and not isinstance(raw, bool):
            return max(0, min(raw, MAX_ALLOWANCE))
        return 1 if await is_workspace_manager(self._persistence, tenant_id, user_id) else 0

    async def set_limit(self, tenant_id: str, user_id: str, limit: int) -> None:
        if not 0 <= limit <= MAX_ALLOWANCE:
            raise MailboxConnectError(f"the mailbox allowance must be between 0 and {MAX_ALLOWANCE}")
        await self._persistence.get_user(tenant_id, user_id)  # must exist
        await self._persistence.set_config(tenant_id, _ALLOWANCE_PREFIX + user_id, limit)

    async def used(self, tenant_id: str, user_id: str) -> int:
        mailboxes = await self._persistence.list_mailboxes(tenant_id, user_id=user_id)
        return sum(1 for mailbox in mailboxes if is_connected_mailbox(mailbox))

    async def require_room(self, tenant_id: str, user_id: str) -> None:
        limit = await self.limit(tenant_id, user_id)
        if await self.used(tenant_id, user_id) < limit:
            return
        if limit == 0:
            raise MailboxAllowanceError("this account isn't allowed to connect a mailbox yet: ask the host to allow it")
        noun = "mailbox" if limit == 1 else "mailboxes"
        raise MailboxAllowanceError(f"this account may connect {limit} {noun}, and already has: ask the host to allow more")


class MailboxConnectService:
    def __init__(
        self,
        persistence: Any,
        http: AsyncHttpClient,
        clients: dict[str, MailboxOAuthClient],
        *,
        clock: Callable[[], datetime] = utc_now,
        on_connected: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        self._persistence = persistence
        self._http = http
        self._clients = dict(clients)
        self._clock = clock
        self._on_connected = on_connected
        self.allowance = MailboxAllowance(persistence)

    @property
    def providers(self) -> list[str]:
        return [name for name in (GOOGLE, MICROSOFT) if name in self._clients]

    def _client(self, provider: str) -> MailboxOAuthClient:
        client = self._clients.get(provider)
        if client is None:
            raise MailboxConnectError("connecting this kind of mailbox isn't set up on this server")
        return client

    @staticmethod
    def _state_key(state: str) -> str:
        return _STATE_PREFIX + hashlib.sha256(state.encode("utf-8")).hexdigest()

    # -- start --------------------------------------------------------------------------

    async def start(
        self, tenant_id: str, user_id: str, provider: str, *, origin: str, login_hint: str | None = None
    ) -> str:
        """The provider page to send the browser to."""
        client = self._client(provider)
        owned = await self._persistence.list_mailboxes(tenant_id, user_id=user_id)
        reconnecting = bool(login_hint) and any(
            is_connected_mailbox(mailbox) and _same_address(mailbox.address, login_hint) for mailbox in owned
        )
        if not reconnecting:
            await self.allowance.require_room(tenant_id, user_id)
        state = f"{tenant_id}.{secrets.token_urlsafe(32)}"
        verifier = secrets.token_urlsafe(64)
        pending = _PendingConnect(
            tenant_id=tenant_id,
            user_id=user_id,
            provider=provider,
            redirect_uri=origin.rstrip("/") + CALLBACK_PATH,
            code_verifier=verifier,
            nonce=secrets.token_urlsafe(24),
            expires_at=self._clock() + STATE_TTL,
        )
        await self._drop_expired_states(tenant_id)
        await self._persistence.set_config(tenant_id, self._state_key(state), pending.model_dump(mode="json"))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")
        params = {
            "client_id": client.client_id,
            "redirect_uri": pending.redirect_uri,
            "response_type": "code",
            "state": state,
            "nonce": pending.nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if login_hint:
            params["login_hint"] = login_hint
        if provider == GOOGLE:
            # offline + consent: Google returns a refresh token only when consent is shown.
            params |= {
                "scope": " ".join(("openid", "email", *gmail_auth.GMAIL_DEFAULT_SCOPES)),
                "access_type": "offline",
                "prompt": "consent" if login_hint else "select_account consent",
            }
            return f"{GOOGLE_AUTHORIZE_URL}?{urlencode(params)}"
        params["scope"] = f"openid profile email {graph_auth.DELEGATED_SCOPES}"
        if not login_hint:
            params["prompt"] = "select_account"
        return f"{MICROSOFT_AUTHORIZE_URL.format(tenant_id=client.tenant_id)}?{urlencode(params)}"

    async def _drop_expired_states(self, tenant_id: str) -> None:
        for key in await self._persistence.list_config_keys(tenant_id, prefix=_STATE_PREFIX):
            raw = await self._persistence.get_config(tenant_id, key)
            if raw is None or _PendingConnect.model_validate(raw).expires_at <= self._clock():
                await self._persistence.delete_config(tenant_id, key)

    # -- finish -------------------------------------------------------------------------

    async def _take_pending(self, state: str, session_user: tuple[str, str] | None) -> _PendingConnect:
        tenant_id, _, rest = state.partition(".")
        key = self._state_key(state)
        raw = await self._persistence.get_config(tenant_id, key) if tenant_id and rest else None
        if raw is None:
            raise MailboxConnectError("this mailbox sign-in was already used or has expired: start again")
        pending = _PendingConnect.model_validate(raw)
        # Someone else's browser can't finish (or use up) this sign-in: otherwise a sent link
        # could attach the sender's mailbox to the receiver's account.
        if session_user is not None and session_user != (pending.tenant_id, pending.user_id):
            raise MailboxConnectError("this mailbox sign-in was started by someone else: start again")
        await self._persistence.delete_config(tenant_id, key)
        if pending.expires_at <= self._clock():
            raise MailboxConnectError("this mailbox sign-in was already used or has expired: start again")
        return pending

    async def finish(
        self, *, state: str, code: str | None, error: str | None, session_user: tuple[str, str] | None
    ) -> Mailbox:
        """Redeem the provider's redirect and connect the mailbox. ``session_user``: the signed-in
        (tenant, user), or None on the trusted local host."""
        pending = await self._take_pending(state, session_user)
        if error or not code:
            raise MailboxConnectError(
                "mailbox access was declined" if error == "access_denied" else "the provider didn't complete the sign-in"
            )
        client = self._client(pending.provider)
        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending.redirect_uri,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
            "code_verifier": pending.code_verifier,
        }
        try:
            if pending.provider == GOOGLE:
                tokens = await gmail_auth.post_token(self._http, gmail_auth.GOOGLE_TOKEN_URI, payload)
            else:
                tokens = await graph_auth.post_token(self._http, client.tenant_id or "", payload)
        except EmailDriverError as exc:
            raise MailboxConnectError("the provider didn't accept the sign-in: start again") from exc
        if not tokens.get("refresh_token"):
            raise MailboxConnectError("the provider didn't grant lasting access to the mailbox: try again")
        address = (
            self._google_address(tokens, client, pending)
            if pending.provider == GOOGLE
            else await self._microsoft_address(tokens, client, pending)
        )
        mailbox = await self._save(pending, client, tokens, address)
        if self._on_connected is not None:
            await self._on_connected(pending.tenant_id, mailbox.id)
        return mailbox

    @staticmethod
    def _id_claims(tokens: dict[str, Any], client: MailboxOAuthClient, pending: _PendingConnect) -> dict[str, Any]:
        """The ID token's claims. It came straight from the provider's token endpoint over TLS,
        which authenticates it (OpenID Connect Core §3.1.3.7); audience and nonce are checked."""
        claims = jwt_claims(str(tokens.get("id_token") or "")) or {}
        if claims.get("aud") != client.client_id or claims.get("nonce") != pending.nonce:
            raise MailboxConnectError("the sign-in could not be matched to this request: start again")
        return claims

    def _google_address(self, tokens: dict[str, Any], client: MailboxOAuthClient, pending: _PendingConnect) -> str:
        claims = self._id_claims(tokens, client, pending)
        if claims.get("iss") not in GOOGLE_ID_TOKEN_ISSUERS:
            raise MailboxConnectError("the sign-in has an unexpected issuer")
        # Google lets people untick individual permissions.
        if not set(gmail_auth.GMAIL_DEFAULT_SCOPES) <= set(str(tokens.get("scope") or "").split()):
            raise MailboxConnectError("Gmail access wasn't ticked on Google's page: try again and allow it")
        email = claims.get("email")
        if not isinstance(email, str) or "@" not in email or claims.get("email_verified") not in (True, "true"):
            raise MailboxConnectError("Google didn't confirm this account's address")
        return email

    async def _microsoft_address(
        self, tokens: dict[str, Any], client: MailboxOAuthClient, pending: _PendingConnect
    ) -> str:
        self._id_claims(tokens, client, pending)
        try:
            identity = await MicrosoftGraphVerifier(self._http).verify(str(tokens["access_token"]))
            check_microsoft_issuer(identity, [TrustedMicrosoftApp(client.client_id, client.tenant_id)])
        except AppAuthError as exc:
            raise MailboxConnectError(str(exc)) from exc
        return identity.email

    async def _save(
        self, pending: _PendingConnect, client: MailboxOAuthClient, tokens: dict[str, Any], address: str
    ) -> Mailbox:
        tenant_id, user_id = pending.tenant_id, pending.user_id
        provider = DRIVER_PROVIDER[pending.provider]
        everyone = [mailbox for mailbox in await self._persistence.list_mailboxes(tenant_id) if _is_real(mailbox)]
        existing = next((mailbox for mailbox in everyone if _same_address(mailbox.address, address)), None)
        if existing is not None and existing.user_id != user_id:
            raise MailboxConnectError(f"{address} is already connected by someone else in this workspace")
        if existing is not None and is_connected_mailbox(existing) and existing.provider != provider:
            # Same mail through another protocol has different message ids: switching would
            # duplicate everything already stored.
            raise MailboxConnectError(f"{address} is already connected another way (for example with an app password)")
        if existing is None or not is_connected_mailbox(existing):
            await self.allowance.require_room(tenant_id, user_id)
        mailbox_id = existing.id if existing is not None else f"mbx_{secrets.token_hex(6)}"
        credential_ref = f"email.credentials.{mailbox_id}"
        connection_ref = f"email.connection.{mailbox_id}"
        delegated: dict[str, Any] = {
            "access_token": str(tokens["access_token"]),
            "refresh_token": str(tokens["refresh_token"]),
            "expires_at": (self._clock() + timedelta(seconds=int(tokens.get("expires_in", 3600)))).isoformat(),
            "client_id": client.client_id,
            "client_secret": client.client_secret,
            "account_username": address,
        }
        if client.tenant_id:
            delegated["tenant_id"] = client.tenant_id
        await self._persistence.set_config(
            tenant_id,
            credential_ref,
            CredentialBundle(kind=provider, values={"delegated": delegated}).model_dump(mode="json"),
        )
        await self._persistence.set_config(
            tenant_id,
            connection_ref,
            {"provider": provider, "driver_config": {"email_address": address}, "credential_ref": credential_ref},
        )
        base = existing or Mailbox(
            id=mailbox_id, tenant_id=tenant_id, user_id=user_id, provider=provider, address=address
        )
        return await self._persistence.upsert_mailbox(
            base.model_copy(
                update={
                    "provider": provider,
                    "connection_config_ref": connection_ref,
                    "settings": {
                        **base.settings,
                        "credential_ref": credential_ref,
                        SERVER_SIGN_IN_SETTING: pending.provider,
                    },
                    "updated_at": utc_now(),
                }
            )
        )
