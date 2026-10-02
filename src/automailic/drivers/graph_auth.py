"""Microsoft Graph OAuth token acquisition.

The Graph driver is a pure resource-server consumer — it puts a bearer token on
every request but does not know how to obtain one. This module is the missing
piece: it turns a stored credential bundle into a live access token, supporting
two modes on the same mailbox:

- **application** (client credentials): ``tenant_id`` + ``client_id`` +
  ``client_secret`` → an app-only token (addresses ``/users/{email}``). Preferred
  for unattended background sync; cached in-memory until it nears expiry.
- **delegated** (user sign-in): an ``access_token`` (+ optional ``refresh_token``
  and ``expires_at``) obtained from a browser MSAL popup whose authorization code
  was redeemed server-side with ``offline_access``. Refreshed server-side via the
  rotating refresh token so it lasts as long as possible.

A flat ``{"access_token": ...}`` bundle (no group) is treated as a static
delegated token with no refresh — this preserves the original driver behaviour.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlencode

from automailic.drivers.rest import AsyncHttpClient, HttpResponse, HttpxAsyncClient
from automailic.email import AuthenticationError, AuthorizationError, ProviderError, utc_now

GRAPH_DEFAULT_SCOPE = "https://graph.microsoft.com/.default"
# Delegated scopes requested at user sign-in — must match the delegated permissions
# granted on the Azure app registration, or Entra issues a token missing them (the
# scopes Graph then 403s on). User.Read is needed for /me (profile + healthcheck);
# MailboxFolder.Read is needed for /me/mailFolders (the folder tree). offline_access
# yields the refresh token. (Application-type permissions can't be requested here —
# they're acquired app-only via client credentials, not delegated sign-in.)
DELEGATED_SCOPES = (
    "User.Read "
    "Mail.ReadWrite Mail.ReadWrite.Shared "
    "Mail.Send Mail.Send.Shared "
    "MailboxFolder.Read MailboxFolder.ReadWrite "
    "offline_access"
)
AUTHORITY_TOKEN_TEMPLATE = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
# Refresh a little before the real expiry so an in-flight request never races it.
_EXPIRY_SKEW_SECONDS = 120

# A writeback persists a partial credential update (e.g. {"delegated": {...}}) so a
# rotated refresh token survives process restarts and is shared across drivers.
CredentialWriteback = Callable[[dict[str, Any]], None]


@dataclass(slots=True)
class GraphToken:
    access_token: str
    mode: str  # "application" | "delegated"


class GraphTokenSource:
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
        self._app_token: str | None = None
        self._app_expires_at: datetime | None = None

    @property
    def mode(self) -> str:
        """Resolve the credential mode without any network call.

        The driver needs this on every request to choose ``/me`` vs ``/users/{email}``.
        Mirrors ``get_token``'s precedence: a usable delegated token wins, so the
        request stays on ``/me`` and matches the identity the user signed in with.
        """
        delegated = self._delegated_values()
        if delegated is not None and self._delegated_usable(delegated):
            return "delegated"
        if self._application_values() is not None:
            return "application"
        return "delegated"

    async def get_token(self) -> GraphToken:
        # Prefer the delegated user token whenever one is present and still usable: it
        # is the identity the user interactively signed in with and consented for, and
        # it addresses ``/me`` directly. App-only (client-credentials) mail access also
        # requires an Exchange application-access-policy granting the app rights to the
        # mailbox, so silently preferring it when a client secret is on file 403s the
        # very calls the delegated token would serve. Fall back to the application token
        # only for unattended use or once the delegated token has expired with no
        # refresh token on file.
        delegated = self._delegated_values()
        if delegated is not None and self._delegated_usable(delegated):
            return GraphToken(await self._delegated_token(delegated), "delegated")
        application = self._application_values()
        if application is not None:
            return GraphToken(await self._application_token(application), "application")
        if delegated is not None:
            # No application fallback — surface the delegated token's own error
            # (expired with no refresh token) rather than a generic "no credentials".
            return GraphToken(await self._delegated_token(delegated), "delegated")
        raise AuthenticationError("no Microsoft Graph credentials configured")

    def _delegated_usable(self, delegated: dict[str, Any]) -> bool:
        """Whether a delegated token can produce a live access token without a popup.

        True if a refresh token is on file (we can mint a new one) or the stored
        access token is non-expiring (static) or not yet within the expiry skew.
        """
        if delegated.get("refresh_token"):
            return True
        if not delegated.get("access_token"):
            return False
        expires_at = _parse_timestamp(delegated.get("expires_at"))
        if expires_at is None:
            return True
        return self._clock() < expires_at - timedelta(seconds=_EXPIRY_SKEW_SECONDS)

    # -- credential shape helpers -------------------------------------------------

    def _application_values(self) -> dict[str, Any] | None:
        group = self._values.get("application")
        candidate = group if isinstance(group, dict) else self._values
        if all(isinstance(candidate.get(key), str) and candidate.get(key) for key in ("tenant_id", "client_id", "client_secret")):
            return {key: candidate[key] for key in ("tenant_id", "client_id", "client_secret")}
        return None

    def _delegated_values(self) -> dict[str, Any] | None:
        group = self._values.get("delegated")
        if isinstance(group, dict) and group.get("access_token"):
            return group
        # Legacy / static: a flat access token with no group and no app credentials.
        if isinstance(self._values.get("access_token"), str) and self._values["access_token"]:
            return {key: value for key, value in self._values.items() if key != "application"}
        return None

    # -- token acquisition --------------------------------------------------------

    async def _application_token(self, application: dict[str, Any]) -> str:
        now = self._clock()
        if self._app_token is not None and self._app_expires_at is not None and now < self._app_expires_at:
            return self._app_token
        data = await self._post_token(
            application["tenant_id"],
            {
                "grant_type": "client_credentials",
                "client_id": application["client_id"],
                "client_secret": application["client_secret"],
                "scope": GRAPH_DEFAULT_SCOPE,
            },
        )
        self._app_token = str(data["access_token"])
        self._app_expires_at = now + timedelta(seconds=int(data.get("expires_in", 3600)) - _EXPIRY_SKEW_SECONDS)
        return self._app_token

    async def _delegated_token(self, delegated: dict[str, Any]) -> str:
        now = self._clock()
        access_token = delegated.get("access_token")
        expires_at = _parse_timestamp(delegated.get("expires_at"))
        if access_token and (expires_at is None or now < expires_at - timedelta(seconds=_EXPIRY_SKEW_SECONDS)):
            return str(access_token)

        # Past here the token is expired (or absent) and must be refreshed. A static
        # token with no expiry already returned above, so reaching here with no
        # refresh token means we genuinely cannot produce a usable token.
        refresh_token = delegated.get("refresh_token")
        if not refresh_token:
            raise AuthenticationError("delegated Microsoft Graph token expired and no refresh token is available")

        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": delegated.get("client_id"),
            "scope": DELEGATED_SCOPES,
        }
        client_secret = delegated.get("client_secret")
        if client_secret:
            payload["client_secret"] = client_secret
        data = await self._post_token(delegated.get("tenant_id") or "common", payload)

        refreshed = {
            **delegated,
            "access_token": str(data["access_token"]),
            # Refresh tokens rotate; fall back to the prior one if the server omits it.
            "refresh_token": data.get("refresh_token") or refresh_token,
            "expires_at": (now + timedelta(seconds=int(data.get("expires_in", 3600)))).isoformat(),
        }
        self._values["delegated"] = refreshed
        if self._writeback is not None:
            self._writeback({"delegated": refreshed})
        return refreshed["access_token"]

    async def _post_token(self, tenant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await post_token(self._http, tenant_id, payload)


async def post_token(http: AsyncHttpClient, tenant_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = AUTHORITY_TOKEN_TEMPLATE.format(tenant_id=tenant_id)
    body = urlencode({key: value for key, value in payload.items() if value is not None}).encode("utf-8")
    response = await http.request(
        "POST",
        url,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        data=body,
    )
    if 200 <= response.status_code < 300 and isinstance(response.json_body, dict) and response.json_body.get("access_token"):
        return response.json_body
    raise _map_token_error(response)


def _map_token_error(response: HttpResponse) -> Exception:
    payload = response.json_body if isinstance(response.json_body, dict) else {}
    description = str(payload.get("error_description") or payload.get("error") or response.text or "token request failed")
    if response.status_code in (400, 401):
        return AuthenticationError(description)
    if response.status_code == 403:
        return AuthorizationError(description)
    return ProviderError(description)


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
