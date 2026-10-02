"""Google OAuth token acquisition for the Gmail driver.

The Gmail driver is a pure resource-server consumer — it puts a bearer token on
every request but does not know how to obtain one. This module is the missing
piece (the Google counterpart of :mod:`automailic.drivers.graph_auth`): it turns a
stored credential bundle into a live access token, supporting two modes on the
same mailbox, resolved from *which credentials are present*:

- **delegated** (single user): a long-lived ``refresh_token`` (plus the OAuth
  ``client_id`` + ``client_secret`` it was issued for) obtained from a user
  sign-in, exchanged at Google's token endpoint for a short-lived access token.
  A flat ``{"access_token": ...}`` bundle (no group) is treated as a static
  delegated token with no refresh — this preserves the original driver behaviour
  and the existing test fixtures. This is the mode a single-user install uses.

- **service_account** (organization-wide / domain-wide delegation): a Google
  Workspace service account that impersonates a mailbox via the JWT-bearer grant
  (RFC 7523). The service account's key signs a short-lived assertion whose
  ``sub`` is the mailbox to act as; Google returns an access token scoped to that
  user. This is the Gmail analog of Graph's app-only mode and the path an
  org-wide rollout uses. Enabling it for a customer additionally requires their
  Workspace super-admin to authorize the service account's client id + scopes in
  the Admin Console (Security → API controls → Domain-wide delegation) — that is
  a console action, not code.

Mode selection mirrors :class:`~automailic.drivers.graph_auth.GraphTokenSource`: a
usable delegated (user) token always wins so requests act as the signed-in user;
the service account is the fallback for unattended/org-wide use. Because both
modes are resolved here, turning on org-wide support is a credential change, not
a refactor of the driver.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlencode

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from automailic.drivers.rest import AsyncHttpClient, HttpResponse, HttpxAsyncClient
from automailic.email import AuthenticationError, AuthorizationError, ProviderError, utc_now

# Google's OAuth 2.0 token endpoint — the same endpoint serves the refresh-token
# grant (delegated) and the JWT-bearer grant (service account).
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
# Default scope a service-account assertion requests. Matches the driver's
# read/write/send footprint (the delegated path inherits whatever the user
# consented to at sign-in, so it does not send a scope on refresh).
GMAIL_DEFAULT_SCOPES = ("https://www.googleapis.com/auth/gmail.modify",)
# Refresh a little before the real expiry so an in-flight request never races it.
_EXPIRY_SKEW_SECONDS = 120

# A writeback persists a partial credential update (e.g. {"delegated": {...}}) so a
# refreshed access token / rotated refresh token survives process restarts and is
# shared across drivers. Identical contract to graph_auth.CredentialWriteback.
CredentialWriteback = Callable[[dict[str, Any]], None]


@dataclass(slots=True)
class GmailToken:
    access_token: str
    mode: str  # "delegated" | "service_account"


class GmailTokenSource:
    def __init__(
        self,
        values: dict[str, Any] | None,
        *,
        http_client: AsyncHttpClient | None = None,
        writeback: CredentialWriteback | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._values = dict(values or {})
        self._http = http_client or HttpxAsyncClient()
        self._writeback = writeback
        self._clock = clock
        # In-memory cache for the service-account access token (mirrors the app
        # token cache in GraphTokenSource — minted on demand, reused until expiry).
        self._sa_token: str | None = None
        self._sa_expires_at: datetime | None = None

    @property
    def mode(self) -> str:
        """Resolve the credential mode without any network call.

        Mirrors ``get_token``'s precedence: a usable delegated (user) token wins,
        so the request acts as the identity the user signed in with; otherwise a
        service account (org-wide) is used if configured.
        """
        delegated = self._delegated_values()
        if delegated is not None and self._delegated_usable(delegated):
            return "delegated"
        if self._service_account_values() is not None:
            return "service_account"
        return "delegated"

    async def get_token(self) -> GmailToken:
        # Prefer the delegated user token whenever one is present and still usable:
        # it is the identity the user interactively signed in with and consented
        # for. Fall back to the service-account (domain-wide delegation) token only
        # for unattended/org-wide use or once the delegated token can no longer be
        # produced (expired with no refresh credentials on file).
        delegated = self._delegated_values()
        if delegated is not None and self._delegated_usable(delegated):
            return GmailToken(await self._delegated_token(delegated), "delegated")
        service_account = self._service_account_values()
        if service_account is not None:
            return GmailToken(await self._service_account_token(service_account), "service_account")
        if delegated is not None:
            # No service-account fallback — surface the delegated token's own error
            # (expired with no refresh credentials) rather than a generic message.
            return GmailToken(await self._delegated_token(delegated), "delegated")
        raise AuthenticationError("no Google credentials configured")

    # -- credential shape helpers -------------------------------------------------

    def _delegated_values(self) -> dict[str, Any] | None:
        group = self._values.get("delegated")
        # A delegated group is usable with either a live access token or a refresh
        # token (the common Google case is a refresh token with no stored access
        # token — the access token is short-lived and minted on demand).
        if isinstance(group, dict) and (group.get("access_token") or group.get("refresh_token")):
            return group
        # Flat shape: credentials at the top level with no nested group. This is
        # what the secure-input setup flow produces (each secret field is written
        # at the top level of the bundle), and it preserves the original
        # static-access-token behaviour.
        flat = {
            key: value
            for key, value in self._values.items()
            if key not in ("service_account", "application", "delegated")
        }
        if flat.get("access_token") or flat.get("refresh_token"):
            return flat
        return None

    def _service_account_values(self) -> dict[str, Any] | None:
        group = self._values.get("service_account")
        if isinstance(group, dict) and group.get("client_email") and group.get("private_key"):
            return group
        # Flat shape (secure-input setup flow): service-account fields at top level.
        if self._values.get("client_email") and self._values.get("private_key"):
            return self._values
        return None

    def _can_refresh(self, delegated: dict[str, Any]) -> bool:
        # Google's refresh-token grant requires the OAuth client_id AND client_secret
        # the refresh token was issued for; without them we cannot mint a new token.
        return bool(
            delegated.get("refresh_token")
            and delegated.get("client_id")
            and delegated.get("client_secret")
        )

    def _delegated_usable(self, delegated: dict[str, Any]) -> bool:
        """Whether a delegated token can produce a live access token without a popup.

        True if we can refresh (refresh token + client credentials on file) or the
        stored access token is non-expiring (static) or not yet within the skew.
        """
        if self._can_refresh(delegated):
            return True
        access_token = delegated.get("access_token")
        if not access_token:
            return False
        expires_at = _parse_timestamp(delegated.get("expires_at"))
        if expires_at is None:
            return True
        return self._clock() < expires_at - timedelta(seconds=_EXPIRY_SKEW_SECONDS)

    # -- token acquisition --------------------------------------------------------

    async def _delegated_token(self, delegated: dict[str, Any]) -> str:
        now = self._clock()
        access_token = delegated.get("access_token")
        expires_at = _parse_timestamp(delegated.get("expires_at"))
        if access_token and (expires_at is None or now < expires_at - timedelta(seconds=_EXPIRY_SKEW_SECONDS)):
            return str(access_token)

        # Past here the token is expired (or absent) and must be refreshed. A static
        # token with no expiry already returned above, so reaching here without
        # refresh credentials means we genuinely cannot produce a usable token.
        if not self._can_refresh(delegated):
            raise AuthenticationError(
                "delegated Google token expired and cannot be refreshed "
                "(need refresh_token + client_id + client_secret)"
            )

        token_uri = delegated.get("token_uri") or GOOGLE_TOKEN_URI
        data = await post_token(
            self._http,
            token_uri,
            {
                "grant_type": "refresh_token",
                "refresh_token": delegated["refresh_token"],
                "client_id": delegated["client_id"],
                "client_secret": delegated["client_secret"],
            },
        )

        refreshed = {
            **delegated,
            "access_token": str(data["access_token"]),
            # Google usually does NOT return a new refresh token on refresh; keep the
            # existing one. (If it ever rotates, honour the new value.)
            "refresh_token": data.get("refresh_token") or delegated["refresh_token"],
            "expires_at": (now + timedelta(seconds=int(data.get("expires_in", 3600)))).isoformat(),
        }
        self._values["delegated"] = refreshed
        if self._writeback is not None:
            self._writeback({"delegated": refreshed})
        return refreshed["access_token"]

    async def _service_account_token(self, service_account: dict[str, Any]) -> str:
        now = self._clock()
        if self._sa_token is not None and self._sa_expires_at is not None and now < self._sa_expires_at:
            return self._sa_token

        subject = service_account.get("subject")
        if not subject:
            raise AuthenticationError(
                "service-account credentials require a 'subject' (the mailbox address to impersonate)"
            )
        token_uri = service_account.get("token_uri") or GOOGLE_TOKEN_URI
        assertion = _build_sa_assertion(
            service_account,
            subject=subject,
            token_uri=token_uri,
            scopes=_resolve_scopes(service_account),
            issued_at=now,
        )
        data = await post_token(self._http, token_uri, {"grant_type": JWT_BEARER_GRANT, "assertion": assertion})
        self._sa_token = str(data["access_token"])
        self._sa_expires_at = now + timedelta(seconds=int(data.get("expires_in", 3600)) - _EXPIRY_SKEW_SECONDS)
        return self._sa_token


def _resolve_scopes(service_account: dict[str, Any]) -> str:
    scopes = service_account.get("scopes") or GMAIL_DEFAULT_SCOPES
    if isinstance(scopes, str):
        return scopes
    return " ".join(scopes)


def _build_sa_assertion(
    service_account: dict[str, Any],
    *,
    subject: str,
    token_uri: str,
    scopes: str,
    issued_at: datetime,
) -> str:
    """Build and RS256-sign a Google service-account JWT assertion (RFC 7523).

    The ``sub`` claim is the user to impersonate (domain-wide delegation); the
    assertion is exchanged for an access token acting as that user.
    """
    iat = int(issued_at.timestamp())
    header: dict[str, Any] = {"alg": "RS256", "typ": "JWT"}
    if service_account.get("private_key_id"):
        header["kid"] = service_account["private_key_id"]
    claims = {
        "iss": service_account["client_email"],
        "sub": subject,
        "scope": scopes,
        "aud": token_uri,
        "iat": iat,
        "exp": iat + 3600,
    }
    signing_input = b".".join((_b64url(_json_bytes(header)), _b64url(_json_bytes(claims))))
    signature = _sign_rs256(signing_input, service_account["private_key"])
    return signing_input.decode("ascii") + "." + _b64url(signature).decode("ascii")


def _sign_rs256(signing_input: bytes, private_key_pem: str) -> bytes:
    # Tolerate keys stored with escaped newlines (common when round-tripped through
    # JSON / environment variables).
    pem = private_key_pem.replace("\\n", "\n")
    key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    return key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())


async def post_token(http: AsyncHttpClient, token_uri: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = urlencode({key: value for key, value in payload.items() if value is not None}).encode("utf-8")
    response = await http.request(
        "POST",
        token_uri,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        data=body,
    )
    if 200 <= response.status_code < 300 and isinstance(response.json_body, dict) and response.json_body.get("access_token"):
        return response.json_body
    raise _map_token_error(response)


def _map_token_error(response: HttpResponse) -> Exception:
    payload = response.json_body if isinstance(response.json_body, dict) else {}
    description = str(payload.get("error_description") or payload.get("error") or response.text or "token request failed")
    # Google returns 400 invalid_grant for a revoked/expired refresh token — an
    # authentication failure the caller surfaces as "needs re-consent".
    if response.status_code in (400, 401):
        return AuthenticationError(description)
    if response.status_code == 403:
        return AuthorizationError(description)
    return ProviderError(description)


def _json_bytes(value: dict[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=False).encode("utf-8")


def _b64url(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None
