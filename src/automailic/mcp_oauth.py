"""Hosted MCP servers: the MCP OAuth sign-in flow, run server-side (docs/mcp-oauth.md).

Hosted MCP servers (Figma, Canva, Google Drive, Notion, HubSpot, most hosted CRMs/CMSs) use
the MCP authorization flow — OAuth 2.1 authorization code + PKCE, with discovery (RFC 9728
protected-resource metadata → RFC 8414 / OIDC authorization-server metadata), dynamic client
registration (RFC 7591) and resource indicators (RFC 8707). Automailic runs it as a
*server-side web flow* for a non-technical operator:

1. :meth:`McpOAuthManager.start_authorization` discovers the server's authorization server,
   registers (or reuses) an OAuth client for our callback URL and returns an authorization
   URL bound to a single-use ``state`` (256-bit, 10-minute TTL, PKCE S256; bound to the
   tenant, server, acting user, conversation, exact redirect URI and app origin). The UI
   opens it in a popup.
2. The provider redirects to ``/api/mcp/oauth/callback``;
   :meth:`McpOAuthManager.complete_authorization` consumes the state, checks ``iss``
   (RFC 9207), exchanges the code with the same redirect URI, stores the tokens encrypted,
   rediscovers the server's tools and wakes the agent that asked (``mcp.oauth_connected``).
3. :class:`McpOAuthHttpAuth` (an ``httpx.Auth`` on the MCP transport) attaches the current
   access token to every request — read from the store, so a pooled session never needs
   re-keying — refreshes ahead of expiry and once on a 401 (per-server lock, refresh-token
   rotation) and raises :class:`McpSignInRequired` when there is no usable token. A 403
   ``insufficient_scope`` records the scopes the server asked for so re-consent requests the
   union. The tool call then fails cleanly for the model and the operator gets a Sign in
   card (and, for a connection that can no longer be refreshed, a "Reconnect" alert).

Storage, per tenant: ``mcp.secret.oauth.<server_id>.tokens`` / ``.clients`` and
``mcp.secret.oauth_state.<sha256(state)>`` are secret-classified (``mcp.secret.*`` is
encrypted at rest by the vault); ``mcp.oauth.<server_id>`` is the non-secret status +
discovery read model. Access/refresh tokens, codes, PKCE verifiers and client secrets never
appear in events, tool results, API responses, logs or plaintext config.

Connections are workspace-level (one per tenant + server) unless the server's manifest says
``connection: "per_user"``: then every person signs in with their own account and a tool call
always uses the sign-in of the person who owns the conversation (:meth:`McpOAuthManager.
subject_for_call`, the one place that decides). Per-user tokens live at
``mcp.secret.oauth.<server_id>.user.<user_id>.tokens`` and their non-secret status at
``mcp.oauth.<server_id>.user.<user_id>``; server-level facts (discovery, the server's name)
stay in ``mcp.oauth.<server_id>``. See docs/mcp-oauth.md "Per-user connections".
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import random
import re
import secrets
import socket
import time
import weakref
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mcp.client.auth.oauth2 import PKCEParameters
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
)
from mcp.shared.auth import OAuthClientMetadata, OAuthMetadata, OAuthToken, ProtectedResourceMetadata
from mcp.shared.auth_utils import check_resource_allowed, resource_url_from_server_url
from mcp.types import LATEST_PROTOCOL_VERSION

from automailic.tool_framework import ToolFrameworkError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WORKSPACE_SUBJECT = "workspace"
CALLBACK_PATH = "/api/mcp/oauth/callback"
CLIENT_NAME = "Automailic"
#: A started sign-in must complete within this many seconds.
STATE_TTL_S = 600
#: Refresh this many seconds before the access token expires.
REFRESH_SKEW_S = 60
#: Pending sign-ins kept per server (oldest dropped first).
MAX_PENDING_PER_SERVER = 10
#: Dynamic client registrations kept per server (one per issuer + redirect URI).
MAX_CLIENTS_PER_SERVER = 8
#: Conversations remembered as waiting for a connection (woken on connect).
MAX_WAITING_CONVERSATIONS = 20
MAX_METADATA_BYTES = 256 * 1024
MAX_TOKEN_RESPONSE_BYTES = 64 * 1024
MAX_REDIRECTS = 3
HTTP_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
#: In-process token cache lifetime (a refresh in another process is picked up after this).
TOKEN_CACHE_TTL_S = 30.0
#: Background connection checks: first pass after startup, then every interval (jittered).
CHECK_INTERVAL_ENV = "AUTOMAILIC_MCP_OAUTH_CHECK_INTERVAL_SECONDS"
DEFAULT_CHECK_INTERVAL_S = 21600.0
FIRST_CHECK_DELAY_S = 60.0
CHECK_JITTER = 0.1
#: A token expiring before the next check plus this margin is refreshed by the check.
CHECK_MARGIN_S = 900.0
#: Read-only "who am I" tools the account heuristic may call once after a sign-in.
WHOAMI_TOOL_NAMES = ("whoami", "get_me", "me", "get_current_user", "current_user")
#: OIDC scopes requested for an account label when the server advertises them.
OIDC_IDENTITY_SCOPES = ("openid", "email", "profile")
#: Short words shown upper-case in a prettified server id ("my-crm" → "My CRM").
_ACRONYMS = frozenset({"ai", "api", "aws", "cms", "crm", "erp", "ftp", "gcp", "hr", "id", "mcp", "pdf", "sql", "sso", "ui"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MCP_PROTOCOL_HEADER = "MCP-Protocol-Version"

STATUS_KEY_PREFIX = "mcp.oauth."
SECRET_KEY_PREFIX = "mcp.secret.oauth."
STATE_KEY_PREFIX = "mcp.secret.oauth_state."
# One started sign-in's result, so a client whose sign-in window can't message it back (a
# desktop app or installed web app that opened it in the system browser) can ask for it.
ATTEMPT_KEY_PREFIX = "mcp.oauth_attempt."

#: What people are told when the provider rejects our OAuth client (``invalid_client``).
CLIENT_FORGOTTEN_MESSAGE = "The tool no longer recognises this app — sign in again"
CLIENT_REJECTED_MESSAGE = "The app registration was rejected — ask an admin to check the tool's client ID"

AuthStatus = Literal["connected", "needs_sign_in", "expired", "error"]
SignInReason = Literal["not_connected", "expired", "insufficient_scope"]
ConnectionMode = Literal["workspace", "per_user"]
CONNECTION_WORKSPACE: ConnectionMode = "workspace"
CONNECTION_PER_USER: ConnectionMode = "per_user"
#: What a per-user subject (an Automailic user id) may look like. Anything else — and the
#: reserved ``"workspace"`` — resolves to "nobody", so a call fails closed (sign-in needed).
_USER_SUBJECT_RE = re.compile(r"[A-Za-z0-9_@+:-][A-Za-z0-9_.@+:-]{0,199}")
_USER_KEY_INFIX = ".user."
_TOKENS_SUFFIX = ".tokens"


def status_key(server_id: str) -> str:
    """Non-secret status + discovery read model (plaintext config)."""
    return f"{STATUS_KEY_PREFIX}{server_id}"


def tokens_key(server_id: str, subject: str = WORKSPACE_SUBJECT) -> str:
    """Encrypted token set: the workspace connection, or one person's (``.user.<id>``)."""
    if subject == WORKSPACE_SUBJECT:
        return f"{SECRET_KEY_PREFIX}{server_id}.tokens"
    return f"{SECRET_KEY_PREFIX}{server_id}{_USER_KEY_INFIX}{subject}{_TOKENS_SUFFIX}"


def user_tokens_prefix(server_id: str) -> str:
    """Prefix of every per-user token record of one server (enumerates who is connected)."""
    return f"{SECRET_KEY_PREFIX}{server_id}{_USER_KEY_INFIX}"


def subject_status_key(server_id: str, subject: str = WORKSPACE_SUBJECT) -> str:
    """Non-secret connection status: the workspace doc, or one person's (``.user.<id>``)."""
    if subject == WORKSPACE_SUBJECT:
        return status_key(server_id)
    return f"{STATUS_KEY_PREFIX}{server_id}{_USER_KEY_INFIX}{subject}"


def user_status_prefix(server_id: str) -> str:
    return f"{STATUS_KEY_PREFIX}{server_id}{_USER_KEY_INFIX}"


def oauth_server_id_ok(server_id: Any) -> bool:
    """Token/status keys are only unambiguous for dot-free server ids: ``hub.user.x`` would
    otherwise name user ``x``'s token of server ``hub``. Registration refuses dotted ids;
    this guards the storage layer for anything older."""
    return isinstance(server_id, str) and bool(server_id) and "." not in server_id


def valid_user_subject(user_id: Any) -> str | None:
    """``user_id`` as a per-user subject, or None when it can't be one (fail closed): the
    reserved ``"workspace"``, system placeholders such as a shared mailbox's ``__shared__``
    owner (nobody can sign in as them), and anything that isn't a plain id."""
    if not isinstance(user_id, str) or user_id == WORKSPACE_SUBJECT or user_id.startswith("__"):
        return None
    return user_id if _USER_SUBJECT_RE.fullmatch(user_id) else None


def connection_mode(manifest: Any) -> ConnectionMode:
    """``"per_user"`` when the manifest says so, else ``"workspace"`` (the default)."""
    return CONNECTION_PER_USER if getattr(manifest, "connection", None) == CONNECTION_PER_USER else CONNECTION_WORKSPACE


def is_per_user_manifest(manifest: Any) -> bool:
    return connection_mode(manifest) == CONNECTION_PER_USER


def pool_identity(tenant_id: str, server_id: str, subject: str = WORKSPACE_SUBJECT) -> str:
    """Who a pooled MCP session acts as (McpConnectionPool keys sessions by it, so two
    people's sessions to one server are never shared). Never a token."""
    return f"oauth:{tenant_id}:{server_id}:{subject}"


def alert_dedup_key(server_id: str, subject: str = WORKSPACE_SUBJECT) -> str:
    """One sign-in alert per workspace connection, and one per (server, person)."""
    if subject == WORKSPACE_SUBJECT:
        return f"mcp_oauth:{server_id}"
    return f"mcp_oauth:{server_id}:user:{subject}"


def clients_key(server_id: str) -> str:
    """Encrypted OAuth client registrations (DCR), keyed by client_id."""
    return f"{SECRET_KEY_PREFIX}{server_id}.clients"


def state_key(state_hash: str) -> str:
    return f"{STATE_KEY_PREFIX}{state_hash}"


def attempt_key(attempt_id: str) -> str:
    return f"{ATTEMPT_KEY_PREFIX}{attempt_id}"


def hash_state(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _split_scopes(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items: Iterable[Any] = value.split()
    elif isinstance(value, (list, tuple, set)):
        items = [token for item in value for token in str(item).split()]
    else:
        return []
    return list(dict.fromkeys(str(item) for item in items if str(item)))


def _union(*groups: Iterable[str] | None) -> list[str]:
    merged: list[str] = []
    for group in groups:
        for item in group or []:
            if item and item not in merged:
                merged.append(item)
    return merged


def _clip(text: Any, limit: int = 300) -> str:
    """Single-line, control-character-free, bounded — safe for events, pages and logs."""
    flat = " ".join(str(text or "").split())
    flat = re.sub(r"[\x00-\x1f\x7f]", "", flat)
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _who(subject: str) -> str:
    """Log suffix naming a per-user connection (never a token)."""
    return "" if subject == WORKSPACE_SUBJECT else f" (user {subject})"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class McpOAuthError(Exception):
    """Base for sign-in flow failures. ``str()`` is safe to show: never carries secrets."""


class McpOAuthNotFoundError(McpOAuthError):
    """The MCP server is not registered for this tenant."""


class McpOAuthConfigError(McpOAuthError):
    """Discovery / registration / configuration problem (status ``error``)."""


class UnsafeEndpointError(McpOAuthConfigError):
    """A discovered endpoint is not an allowed https (or loopback http) URL."""


class McpOAuthTransientError(McpOAuthError):
    """The authorization server could not be reached or answered 5xx/429."""


class TokenEndpointError(McpOAuthError):
    """The token endpoint rejected a request (RFC 6749 §5.2 error)."""

    def __init__(self, status: int, error: str | None, description: str | None = None) -> None:
        self.status = status
        self.error = error
        self.description = description
        detail = f": {_clip(description, 200)}" if description else ""
        super().__init__(f"the authorization server refused the request ({status} {error or 'error'}){detail}")


class McpSignInRequired(McpOAuthError):
    """No usable access token: the operator must sign in (again / with more scopes)."""

    def __init__(
        self,
        server_id: str,
        reason: SignInReason,
        *,
        scopes: list[str] | None = None,
        missing: list[str] | None = None,
        detail: str | None = None,
        subject: str = WORKSPACE_SUBJECT,
    ) -> None:
        self.server_id = server_id
        self.reason = reason
        # Whose sign-in is missing: the workspace connection, or one person's (per_user).
        self.subject = subject
        # What re-consent should ask for (granted ∪ required); ``missing`` = what the server
        # asked for that the current token lacks (for the model-facing message).
        self.scopes = list(scopes or [])
        self.missing = list(missing or [])
        text = {
            "not_connected": f"MCP server {server_id!r} needs the operator to sign in",
            "expired": f"the sign-in to MCP server {server_id!r} expired",
            "insufficient_scope": f"MCP server {server_id!r} needs extra permission",
        }[reason]
        super().__init__(text + (f" ({detail})" if detail else ""))


class McpSignInRequiredError(ToolFrameworkError):
    """Raised by an MCP tool executor so the model sees a clean 'sign-in needed' failure."""


def iter_exception_chain(exc: BaseException | None, *, limit: int = 64) -> Iterable[BaseException]:
    """``exc`` plus its causes/contexts and exception-group members (breadth-first)."""
    seen: set[int] = set()
    queue: list[BaseException] = [exc] if exc is not None else []
    while queue and len(seen) < limit:
        current = queue.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            queue.extend(current.exceptions)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                queue.append(linked)


def find_sign_in_required(exc: BaseException | None) -> McpSignInRequired | None:
    for item in iter_exception_chain(exc):
        if isinstance(item, McpSignInRequired):
            return item
    return None


def find_oauth_error(exc: BaseException | None) -> McpOAuthError | None:
    for item in iter_exception_chain(exc):
        if isinstance(item, McpOAuthError):
            return item
    return None


# ---------------------------------------------------------------------------
# WWW-Authenticate (RFC 7235 / RFC 6750)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


def parse_www_authenticate(header: str | None) -> list[tuple[str, dict[str, str]]]:
    """Challenges in a ``WWW-Authenticate`` value as ``[(scheme, {param: value})]``.

    Param names are lower-cased; values may be tokens or quoted-strings (``\\"`` escapes).
    Tolerant: garbage is skipped rather than raising.
    """
    challenges: list[tuple[str, dict[str, str]]] = []
    if not header:
        return challenges
    text = str(header)
    index, length = 0, len(text)
    current: dict[str, str] | None = None
    while index < length:
        while index < length and text[index] in " \t,":
            index += 1
        if index >= length:
            break
        match = _TOKEN_RE.match(text, index)
        if match is None:
            index += 1
            continue
        name = match.group(0)
        cursor = match.end()
        probe = cursor
        while probe < length and text[probe] in " \t":
            probe += 1
        is_param = current is not None and probe < length and text[probe] == "=" and not (
            probe + 1 < length and text[probe + 1] in "=,"
        )
        if not is_param:
            current = {}
            challenges.append((name, current))
            index = cursor
            continue
        probe += 1
        while probe < length and text[probe] in " \t":
            probe += 1
        if probe < length and text[probe] == '"':
            probe += 1
            value_chars: list[str] = []
            while probe < length and text[probe] != '"':
                if text[probe] == "\\" and probe + 1 < length:
                    probe += 1
                value_chars.append(text[probe])
                probe += 1
            value = "".join(value_chars)
            probe += 1  # closing quote
        else:
            end = probe
            while end < length and text[end] not in ", \t":
                end += 1
            value = text[probe:end]
            probe = end
        assert current is not None
        current[name.lower()] = value
        index = probe
    return challenges


def parse_bearer_challenge(header: str | None) -> dict[str, str] | None:
    """The Bearer challenge's params (``resource_metadata``, ``scope``, ``error``…), or None."""
    for scheme, params in parse_www_authenticate(header):
        if scheme.lower() == "bearer":
            return params
    return None


# ---------------------------------------------------------------------------
# Endpoint URL safety (SSRF)
# ---------------------------------------------------------------------------

Resolver = Callable[[str, int], Awaitable[list[ipaddress.IPv4Address | ipaddress.IPv6Address]]]
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


async def _default_resolver(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    addresses = []
    for info in infos:
        try:
            addresses.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
        except ValueError:
            continue
    return addresses


def _address_refused(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool) -> bool:
    if ip.is_loopback:
        return not allow_loopback
    if isinstance(ip, ipaddress.IPv6Address):
        embedded: list[ipaddress.IPv4Address] = []
        if ip.ipv4_mapped is not None:
            embedded.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            embedded.append(ip.sixtofour)
        if ip.teredo is not None:
            embedded.extend(ip.teredo)
        if ip in _NAT64:
            embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if any(_address_refused(v4, allow_loopback=allow_loopback) for v4 in embedded):
            return True
    return (
        ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def _host_is_loopback_name(host: str) -> bool:
    host = host.lower().rstrip(".")
    return host == "localhost" or host.endswith(".localhost")


def url_is_loopback(url: str | None) -> bool:
    """True when *url*'s host is ``localhost`` or a loopback IP literal."""
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if _host_is_loopback_name(host):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


async def check_endpoint_url(
    url: Any,
    *,
    allow_loopback: bool,
    resolve: bool,
    resolver: Resolver | None = None,
    label: str = "endpoint",
) -> str:
    """Refuse endpoints the server must not talk to (or hand to the browser).

    https only — http is allowed for loopback hosts, and loopback hosts only when
    *allow_loopback* (the MCP server itself is on loopback: local dev/tests). No userinfo,
    no fragment; IP literals and (with *resolve*) every DNS answer must be public.
    """
    if not isinstance(url, str) or not url.strip():
        raise UnsafeEndpointError(f"the authorization server's {label} is missing")
    url = url.strip()
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise UnsafeEndpointError(f"the {label} URL contains whitespace or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeEndpointError(f"the {label} URL is malformed") from exc
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("https", "http") or not host:
        raise UnsafeEndpointError(f"the {label} must be an https URL (got {_clip(url, 120)!r})")
    if "@" in parts.netloc:
        raise UnsafeEndpointError(f"the {label} URL must not embed credentials")
    if parts.fragment:
        raise UnsafeEndpointError(f"the {label} URL must not contain a fragment")
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        literal = ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
    except ValueError:
        literal = None
    loopback = _host_is_loopback_name(host) or (literal is not None and literal.is_loopback)
    if scheme == "http" and not loopback:
        raise UnsafeEndpointError(f"the {label} must use https (got {_clip(url, 120)!r})")
    if loopback and not allow_loopback:
        raise UnsafeEndpointError(f"refusing a loopback {label} for a remote MCP server ({_clip(url, 120)!r})")
    if literal is not None:
        if _address_refused(literal, allow_loopback=allow_loopback):
            raise UnsafeEndpointError(f"refusing a private/non-public {label} ({_clip(url, 120)!r})")
        return url
    if loopback or not resolve:
        return url
    try:
        addresses = await (resolver or _default_resolver)(host, port or (443 if scheme == "https" else 80))
    except (OSError, UnicodeError) as exc:
        raise McpOAuthTransientError(f"could not resolve {host}: {type(exc).__name__}") from exc
    if not addresses:
        raise McpOAuthTransientError(f"could not resolve {host}")
    for address in addresses:
        if _address_refused(address, allow_loopback=allow_loopback):
            raise UnsafeEndpointError(f"refusing {label} host {host}: it resolves to a private/non-public address")
    return url


def _normalize_issuer(value: str) -> str:
    parts = urlsplit(str(value).strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        host = f"{host}:{port}"
    return urlunsplit((scheme, host, parts.path.rstrip("/"), "", ""))


def same_issuer(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    try:
        return _normalize_issuer(a) == _normalize_issuer(b)
    except ValueError:
        return False


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _append_query(url: str, params: dict[str, str]) -> str:
    parts = urlsplit(url)
    kept = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key not in params]
    query = urlencode([*kept, *params.items()], quote_via=quote)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def mcp_server_url(manifest: Any) -> str:
    """The HTTP(S) URL the MCP transport talks to (ws(s):// normalised like mcp_runtime)."""
    url = str(getattr(manifest, "url", "") or "")
    if url.startswith("wss://"):
        return "https://" + url[len("wss://"):]
    if url.startswith("ws://"):
        return "http://" + url[len("ws://"):]
    return url


def is_oauth_manifest(manifest: Any) -> bool:
    auth = getattr(manifest, "auth", None)
    return auth is not None and getattr(auth, "type", None) == "oauth"


def prettify_server_id(server_id: str) -> str:
    """``cms`` → ``CMS``; ``google-drive`` → ``Google Drive``; ``my-crm`` → ``My CRM``."""
    parts = [part for part in re.split(r"[-_.\s]+", str(server_id or "").strip()) if part]
    if not parts:
        return "MCP server"
    if len(parts) == 1 and len(parts[0]) <= 3:
        return parts[0].upper()
    return " ".join(part.upper() if part.lower() in _ACRONYMS else part[:1].upper() + part[1:] for part in parts)


def explicit_display_name(manifest: Any) -> str | None:
    """The operator's own label: ``display_name``, or a ``name`` a person formatted (not
    just the id / a lower-case slug like an import key ``"hub"``)."""
    display = getattr(manifest, "display_name", None)
    if isinstance(display, str) and display.strip():
        return _clip(display, 80)
    name = str(getattr(manifest, "name", "") or "").strip()
    if not name or name == getattr(manifest, "id", None):
        return None
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return None if slug == name else _clip(name, 80)


def display_name_for(manifest: Any, doc: dict[str, Any] | None = None) -> str:
    """What people see for a server: explicit label → the server's own name (RFC 9728
    ``resource_name``, persisted at discovery) → the prettified id."""
    explicit = explicit_display_name(manifest)
    if explicit:
        return explicit
    discovered = (doc or {}).get("resource_name")
    if isinstance(discovered, str) and discovered.strip():
        return _clip(discovered, 80)
    return prettify_server_id(getattr(manifest, "id", ""))


def host_port(url: str | None) -> str | None:
    """``host[:port]`` of a URL (port only when not the scheme default)."""
    try:
        parts = urlsplit(url or "")
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    default = {"https": 443, "http": 80}.get(parts.scheme.lower())
    return host if port is None or port == default else f"{host}:{port}"


# ---------------------------------------------------------------------------
# Stored records
# ---------------------------------------------------------------------------


class _Record(BaseModel):
    model_config = ConfigDict(extra="ignore")


class DiscoveryResult(_Record):
    """What discovery found — non-secret, cached in the status doc."""

    server_url: str
    resource: str
    resource_metadata_url: str | None = None
    challenge_scopes: list[str] = Field(default_factory=list)
    prm_scopes: list[str] = Field(default_factory=list)
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    revocation_endpoint: str | None = None
    scopes_supported: list[str] = Field(default_factory=list)
    token_endpoint_auth_methods_supported: list[str] | None = None
    iss_parameter_supported: bool = False
    legacy: bool = False
    allow_loopback: bool = False
    discovered_at: float = 0.0
    # --- UX: the server's own name (RFC 9728) and OIDC account endpoints
    resource_name: str | None = None
    userinfo_endpoint: str | None = None
    jwks_uri: str | None = None


class ClientRecord(_Record):
    """An OAuth client for one issuer + redirect URI (secret-classified storage)."""

    client_id: str
    client_secret: str | None = None
    token_endpoint_auth_method: str = "none"
    client_secret_expires_at: int | None = None
    registered_scopes: list[str] | None = None
    issuer: str | None = None
    redirect_uri: str | None = None
    source: Literal["dcr", "manifest"] = "dcr"
    registered_at: float = 0.0
    # The client_name registered (tenant branding); a branding change re-registers.
    client_name: str | None = None


class PendingAuthorization(_Record):
    """A started sign-in, keyed by sha256(state) — single use, short-lived, encrypted."""

    version: int = 1
    tenant_id: str
    server_id: str
    subject: str = WORKSPACE_SUBJECT
    actor_user_id: str | None = None
    conversation_id: str | None = None
    redirect_uri: str
    app_origin: str | None = None
    code_verifier: str
    client_id: str
    client_source: Literal["dcr", "manifest"] = "dcr"
    issuer: str
    iss_required: bool = False
    token_endpoint: str
    revocation_endpoint: str | None = None
    resource: str
    scopes: list[str] = Field(default_factory=list)
    allow_loopback: bool = False
    created_at: float
    expires_at: float
    # OIDC nonce (sent when openid is requested): the exchanged id_token must echo it.
    nonce: str | None = None
    # The result is recorded under this id for the app to ask about (see attempt_result).
    attempt_id: str | None = None
    # Opened in the system browser rather than a popup: the callback page can't reach the
    # app, so it says "return to Automailic" instead of loading the app in that browser.
    opened_outside: bool = False


class StoredTokens(_Record):
    """The token set for one connection (secret-classified storage)."""

    version: int = 1
    subject: str = WORKSPACE_SUBJECT
    access_token: str
    token_type: str = "Bearer"
    refresh_token: str | None = None
    expires_at: float | None = None
    scopes: list[str] = Field(default_factory=list)
    obtained_at: float = 0.0
    client_id: str
    client_source: Literal["dcr", "manifest"] = "dcr"
    redirect_uri: str
    issuer: str
    token_endpoint: str
    revocation_endpoint: str | None = None
    resource: str
    allow_loopback: bool = False
    account: str | None = None


@dataclass(slots=True)
class CallbackOutcome:
    """What the callback page shows / posts back to the app. Never carries secrets."""

    status: Literal["connected", "failed"]
    server_id: str | None = None
    server_name: str | None = None
    app_origin: str | None = None
    error: str | None = None
    message: str = ""
    account: str | None = None
    tools: int = 0
    scopes: list[str] = field(default_factory=list)
    # The Automailic session behind the callback was missing / expired / someone else's:
    # the page tells the operator to sign in to Automailic again (no auto-close/redirect).
    session_problem: bool = False
    # The sign-in was opened in the system browser (PendingAuthorization.opened_outside).
    opened_outside: bool = False


# Asymmetric signatures an id_token can be checked against the provider's JWKS with.
_ID_TOKEN_ALGS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"})


def _jwt_parts(token: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(header, claims) of a JWT, decoded WITHOUT verification (display use only)."""
    if not isinstance(token, str) or token.count(".") != 2 or len(token) > 16384:
        return None
    try:
        header_b64, claims_b64, _ = token.split(".")
        header = json.loads(base64.urlsafe_b64decode(header_b64 + "=" * (-len(header_b64) % 4)))
        claims = json.loads(base64.urlsafe_b64decode(claims_b64 + "=" * (-len(claims_b64) % 4)))
    except (ValueError, TypeError):
        return None
    return (header, claims) if isinstance(header, dict) and isinstance(claims, dict) else None


def _account_from_claims(claims: dict[str, Any]) -> str | None:
    """OIDC id_token claims: email → preferred_username → name."""
    for key in ("email", "preferred_username", "name"):
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            return _clip(value, 200)
    return None


def _account_from_token_fields(payload: dict[str, Any]) -> str | None:
    """Account fields some non-OIDC providers put in the token response (Notion's
    workspace_name, Slack's team…)."""
    for key in ("email", "user_email", "username", "account", "workspace_name", "team_name"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return _clip(value, 200)
    for key in ("user", "team", "owner"):
        value = payload.get(key)
        if isinstance(value, dict):
            for inner in ("email", "name"):
                if isinstance(value.get(inner), str) and value[inner].strip():
                    return _clip(value[inner], 200)
    return None


def account_from_profile(value: Any, *, depth: int = 0) -> str | None:
    """A userinfo document or a whoami tool result: email → name → login (also inside a
    ``user`` / ``me`` / ``account`` / ``profile`` / ``data`` object)."""
    if not isinstance(value, dict) or depth > 2:
        return None
    for key in ("email", "name", "login", "preferred_username", "username", "display_name"):
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            return _clip(item, 200)
    for key in ("user", "me", "account", "profile", "data", "result"):
        found = account_from_profile(value.get(key), depth=depth + 1)
        if found:
            return found
    return None


def _client_auth(data: dict[str, str], client: ClientRecord) -> tuple[dict[str, str], dict[str, str]]:
    """RFC 6749 §2.3 client authentication for token/revocation requests."""
    headers: dict[str, str] = {}
    data = {**data, "client_id": client.client_id}
    method = client.token_endpoint_auth_method or "none"
    if method == "client_secret_basic" and client.client_secret:
        credentials = f"{quote(client.client_id, safe='')}:{quote(client.client_secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode()
    elif method == "client_secret_post" and client.client_secret:
        data["client_secret"] = client.client_secret
    return data, headers


def _pick_secret_method(has_secret: bool, supported: list[str] | None) -> str:
    if not has_secret:
        return "none"
    if supported and "client_secret_basic" not in supported and "client_secret_post" in supported:
        return "client_secret_post"
    return "client_secret_basic"


async def _read_limited(response: httpx.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > limit:
            raise McpOAuthConfigError("the authorization server's response is too large")
        chunks.append(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# httpx.Auth for the MCP transports
# ---------------------------------------------------------------------------


class McpOAuthHttpAuth(httpx.Auth):
    """Attaches the stored access token to every MCP request.

    Refreshes ahead of expiry, refreshes once and retries on a 401, and raises
    :class:`McpSignInRequired` when no usable token remains. A 403 with
    ``error="insufficient_scope"`` records the scopes the server asked for (so re-consent
    requests the union) and raises :class:`McpSignInRequired` (``insufficient_scope``).
    The token is read per request, so pooled sessions survive refreshes and rotations.
    """

    requires_request_body = False
    requires_response_body = False

    def __init__(self, manager: McpOAuthManager, tenant_id: str, server_id: str, *, subject: str = WORKSPACE_SUBJECT) -> None:
        self._manager = manager
        self._tenant_id = tenant_id
        self._server_id = server_id
        self._subject = subject
        # Pool identity (McpConnectionPool fingerprint) — who the session acts as, never a token.
        self.pool_identity = pool_identity(tenant_id, server_id, subject)

    def sync_auth_flow(self, request: httpx.Request):  # pragma: no cover - MCP transports are async
        raise RuntimeError("McpOAuthHttpAuth only supports async httpx clients")

    @property
    def subject(self) -> str:
        return self._subject

    async def async_auth_flow(self, request: httpx.Request):
        token = await self._manager.get_access_token(self._tenant_id, self._server_id, subject=self._subject)
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            token = await self._manager.refresh_after_rejection(
                self._tenant_id, self._server_id, token, subject=self._subject
            )
            request.headers["Authorization"] = f"Bearer {token}"
            response = yield request
            if response.status_code == 401:
                await self._manager.mark_expired(
                    self._tenant_id,
                    self._server_id,
                    "the server rejected a freshly refreshed access token",
                    subject=self._subject,
                )
                raise McpSignInRequired(self._server_id, "expired", subject=self._subject)
        if response.status_code == 403:
            challenge = parse_bearer_challenge(response.headers.get("www-authenticate"))
            if challenge is not None and challenge.get("error") == "insufficient_scope":
                scopes = _split_scopes(challenge.get("scope"))
                granted = await self._manager.granted_scopes(self._tenant_id, self._server_id, subject=self._subject)
                required = await self._manager.record_insufficient_scope(
                    self._tenant_id, self._server_id, scopes, subject=self._subject
                )
                raise McpSignInRequired(
                    self._server_id,
                    "insufficient_scope",
                    scopes=required,
                    missing=[scope for scope in scopes if scope not in granted],
                    subject=self._subject,
                )


# ---------------------------------------------------------------------------
# The manager
# ---------------------------------------------------------------------------


class McpOAuthManager:
    """Owns the OAuth state for a runtime's MCP servers (one per ``SetupService``)."""

    def __init__(
        self,
        persistence: Any,
        conversation_manager: Any,
        *,
        setup_service: Any | None = None,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        resolver: Resolver | None = None,
        clock: Callable[[], float] | None = None,
        alert_store: Any | None = None,
    ) -> None:
        self._persistence = persistence
        self._conversation_manager = conversation_manager
        self._setup_service = setup_service
        self._http_client_factory = http_client_factory
        self._resolver = resolver
        self._clock = clock or time.time
        self._alert_store = alert_store
        self._status_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._token_cache: dict[tuple[str, str, str], tuple[float, StoredTokens | None]] = {}
        self._state_index: dict[str, str] = {}
        self._prompted: set[tuple[str, str, str, str, int] | tuple[str, str, str, str, int, str]] = set()
        # Per-user servers whose "Finish connecting" alert was raised because a person's
        # conversation needed them (tenant, server, user) — once per process until they connect.
        self._needed_alerted: set[tuple[str, str, str]] = set()
        # Per (tenant, server, subject) refresh locks, per event loop (CLI/tests run many loops).
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str, str], asyncio.Lock]] = (
            weakref.WeakKeyDictionary()
        )

    # --- plumbing -------------------------------------------------------------------

    def configure(
        self,
        *,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        resolver: Resolver | None = None,
        clock: Callable[[], float] | None = None,
        alert_store: Any | None = None,
    ) -> None:
        """Swap collaborators (tests / embedding hosts)."""
        if http_client_factory is not None:
            self._http_client_factory = http_client_factory
        if resolver is not None:
            self._resolver = resolver
        if clock is not None:
            self._clock = clock
        if alert_store is not None:
            self._alert_store = alert_store

    def _http(self) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        return httpx.AsyncClient(
            timeout=HTTP_TIMEOUT,
            follow_redirects=False,
            headers={"User-Agent": "automailic-mcp-oauth/1"},
        )

    def _alerts(self) -> Any:
        if self._alert_store is not None:
            return self._alert_store
        from automailic.alerts import get_alert_store  # noqa: PLC0415

        return get_alert_store()

    def _lock(self, tenant_id: str, server_id: str, subject: str = WORKSPACE_SUBJECT) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        locks = self._locks.get(loop)
        if locks is None:
            locks = {}
            self._locks[loop] = locks
        return locks.setdefault((tenant_id, server_id, subject), asyncio.Lock())

    def http_auth(self, tenant_id: str, manifest: Any, *, subject: str = WORKSPACE_SUBJECT) -> McpOAuthHttpAuth | None:
        """The transport auth for an OAuth manifest (None for any other server).

        *subject* comes from :meth:`subject_for_call` (never from a caller-supplied value): a
        per-user server refuses the workspace subject and a workspace server refuses a user's,
        so one mode can never read the other's token."""
        if not is_oauth_manifest(manifest):
            return None
        if is_per_user_manifest(manifest):
            if valid_user_subject(subject) is None:
                raise McpSignInRequired(manifest.id, "not_connected", detail="no person to act for", subject=str(subject))
        elif subject != WORKSPACE_SUBJECT:
            raise McpOAuthConfigError(f"{manifest.id!r} is shared with the workspace; it has no per-person sign-in")
        return McpOAuthHttpAuth(self, tenant_id, manifest.id, subject=subject)

    # --- who a connection acts as (per-user connections) --------------------------------

    async def workspace_owner_id(self, tenant_id: str) -> str | None:
        """The workspace owner (``automailic.visibility.workspace_owner_id``): the system
        mailbox's owner (the operator) — or, before a system mailbox exists, the tenant's
        only user."""
        from automailic.visibility import workspace_owner_id  # noqa: PLC0415

        return await workspace_owner_id(self._persistence, tenant_id)

    async def is_connection_manager(self, tenant_id: str, user_id: str | None) -> bool:
        """May *user_id* connect / disconnect the workspace's shared sign-ins (and remove every
        person's sign-in to a server)? The workspace-manager rule —
        ``automailic.visibility.is_workspace_manager``: org_admin or the workspace owner."""
        from automailic.visibility import is_workspace_manager  # noqa: PLC0415

        return await is_workspace_manager(self._persistence, tenant_id, user_id)

    async def conversation_owner(self, tenant_id: str, conversation_id: str | None = None, *, conversation: Any = None) -> str | None:
        """The person a conversation belongs to: a mail thread's mailbox owner (automated
        on-arrival runs included), a tenant-level chat's owner stamp (else the operator).
        None when there is no such conversation or owner."""
        from automailic.visibility import SYSTEM_MAILBOX_ID, conversation_owner_id  # noqa: PLC0415

        try:
            if conversation is None:
                if not conversation_id:
                    return None
                conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            if conversation.tenant_id != tenant_id:
                return None
            if conversation.mailbox_id == SYSTEM_MAILBOX_ID:
                return await conversation_owner_id(self._persistence, conversation)
            mailbox = await self._persistence.get_mailbox(tenant_id, conversation.mailbox_id)
            return mailbox.user_id or None
        except Exception:  # noqa: BLE001 - missing conversation/mailbox → nobody (fail closed)
            return None

    async def subject_for_call(
        self, tenant_id: str, manifest: Any, *, conversation_id: str | None = None, conversation: Any = None
    ) -> str | None:
        """THE rule for whose sign-in a call to *manifest* uses (docs/mcp-oauth.md).

        A workspace server: the workspace connection. A per-user server: the person who owns
        the conversation the call runs in — the mailbox owner for a mail thread (also on an
        automated on-arrival run with no human present), the owner of a chat. Never the
        approver, never an org_admin reading someone else's thread, never a bridge app: they
        all act *in* a conversation and the conversation decides. None → nobody may be used
        (the call fails closed as "needs sign-in")."""
        if not is_per_user_manifest(manifest):
            return WORKSPACE_SUBJECT
        return valid_user_subject(await self.conversation_owner(tenant_id, conversation_id, conversation=conversation))

    async def _check(self, url: Any, *, allow_loopback: bool, resolve: bool = True, label: str = "endpoint") -> str:
        return await check_endpoint_url(
            url, allow_loopback=allow_loopback, resolve=resolve, resolver=self._resolver, label=label
        )

    async def load_manifest(self, tenant_id: str, server_id: str) -> Any:
        """The registered manifest; :class:`McpOAuthNotFoundError` when there is none."""
        return await self._load_manifest(tenant_id, server_id)

    async def _load_manifest(self, tenant_id: str, server_id: str) -> Any:
        from automailic.setup.models import McpServerManifest  # noqa: PLC0415 - avoid an import cycle

        raw = await self._persistence.get_config(tenant_id, f"mcp.server.{server_id}")
        if raw is None:
            raise McpOAuthNotFoundError(f"MCP server {server_id!r} is not registered")
        return McpServerManifest.model_validate(raw)

    # --- status read model ------------------------------------------------------------

    async def get_status(self, tenant_id: str, server_id: str) -> dict[str, Any]:
        raw = await self._persistence.get_config(tenant_id, status_key(server_id))
        doc = dict(raw) if isinstance(raw, dict) else {}
        self._status_cache[(tenant_id, server_id)] = doc
        return doc

    def cached_status(self, tenant_id: str, server_id: str) -> dict[str, Any] | None:
        """Last status doc seen by this process (sync; for tools.list)."""
        return self._status_cache.get((tenant_id, server_id))

    async def get_subject_status(self, tenant_id: str, server_id: str, subject: str = WORKSPACE_SUBJECT) -> dict[str, Any]:
        """A connection's status: the workspace doc, or one person's own doc (per_user)."""
        if subject == WORKSPACE_SUBJECT:
            return await self.get_status(tenant_id, server_id)
        raw = await self._persistence.get_config(tenant_id, subject_status_key(server_id, subject))
        return dict(raw) if isinstance(raw, dict) else {}

    async def _update_status(
        self, tenant_id: str, server_id: str, *, subject: str = WORKSPACE_SUBJECT, **changes: Any
    ) -> dict[str, Any]:
        """Merge *changes* into a connection's status doc. Server-level facts (discovery, the
        server's own name) always go to the workspace doc (``subject`` left at its default)."""
        if subject != WORKSPACE_SUBJECT and valid_user_subject(subject) is None:
            raise McpOAuthError("refusing to record a sign-in status for an invalid user")
        doc = await self.get_subject_status(tenant_id, server_id, subject)
        doc.update(changes)
        doc["updated_at"] = _iso(self._clock())
        await self._persistence.set_config(tenant_id, subject_status_key(server_id, subject), doc)
        if subject == WORKSPACE_SUBJECT:
            self._status_cache[(tenant_id, server_id)] = doc
        return doc

    async def auth_summary(self, tenant_id: str, manifest: Any, *, subject: str | None = None) -> dict[str, Any]:
        """The ``auth`` block of ``GET /api/mcp/servers`` (never carries a secret).

        A per-user server without *subject* gets a workspace-level roll-up (``connected``: at
        least one person is signed in; ``needs_sign_in``: nobody yet; ``error``: a server-level
        problem) and never anyone's account or scopes; with *subject* it is that person's own."""
        from automailic.setup.models import McpTransport, is_sensitive_header  # noqa: PLC0415

        if manifest.transport == McpTransport.STDIO:
            return {"type": "none", "status": "not_applicable"}
        if not is_oauth_manifest(manifest):
            static = any(
                spec.secret_ref is not None or spec.secure_field is not None or is_sensitive_header(name)
                for name, spec in manifest.headers.items()
            ) or any(spec.secret_ref for name, spec in manifest.env.items() if name == "MCP_AUTH_HEADER")
            return {"type": "headers" if static else "none", "status": "not_applicable"}
        if is_per_user_manifest(manifest):
            if subject is None or valid_user_subject(subject) is None:
                return await self._per_user_rollup(tenant_id, manifest)
            summary = await self._connection_summary(tenant_id, manifest, valid_user_subject(subject) or "")
            return {**summary, "connection": CONNECTION_PER_USER}
        return await self._connection_summary(tenant_id, manifest, WORKSPACE_SUBJECT)

    async def _per_user_rollup(self, tenant_id: str, manifest: Any) -> dict[str, Any]:
        doc = await self.get_status(tenant_id, manifest.id)
        connected = 0
        for user in await self.token_subjects(tenant_id, manifest.id):
            if await self.subject_has_usable_token(tenant_id, manifest.id, user):
                connected += 1
        server_error = doc.get("status") == "error" and doc.get("error")
        status = "connected" if connected else ("error" if server_error else "needs_sign_in")
        summary: dict[str, Any] = {"type": "oauth", "connection": CONNECTION_PER_USER, "status": status}
        issuer = (doc.get("discovery") or {}).get("issuer") or (manifest.auth.authorization_server if manifest.auth else None)
        if issuer:
            summary["authorization_server"] = issuer
        provider = self.provider_host_for(doc, manifest) or host_port(issuer)
        if provider:
            summary["provider_host"] = provider
        if server_error:
            summary["error"] = _clip(doc["error"], 300)
        return summary

    async def _connection_summary(self, tenant_id: str, manifest: Any, subject: str) -> dict[str, Any]:
        # Built from the non-secret status and token facts — no token is read (decrypted), so
        # status pages don't fill the audit log with "secret decrypted" entries.
        server_doc = await self.get_status(tenant_id, manifest.id)
        doc = server_doc if subject == WORKSPACE_SUBJECT else await self.get_subject_status(tenant_id, manifest.id, subject)
        tokens = await self.token_facts(tenant_id, manifest.id, subject, doc=doc)
        stored = doc.get("status")
        if subject != WORKSPACE_SUBJECT and not stored and server_doc.get("status") == "error":
            stored = "error"  # a server-level problem (discovery/registration) blocks everyone
        if tokens is None:
            status: str = stored if stored in ("expired", "error") else "needs_sign_in"
        elif stored in ("needs_sign_in", "expired", "error"):
            # Tokens exist: a needs_sign_in here is a step-up (insufficient scope) request.
            status = stored if stored == "needs_sign_in" else "connected"
        else:
            status = "connected"
        expires_at = tokens.get("expires_at") if tokens else None
        if (
            tokens is not None
            and status == "connected"
            and not tokens.get("renewable")
            and isinstance(expires_at, (int, float))
            and expires_at <= self._clock()
        ):
            status = "expired"
        summary: dict[str, Any] = {"type": "oauth", "status": status}
        # The label lives in the non-secret status (tokens keep a copy).
        account = (doc.get("account") or tokens.get("account")) if tokens else None
        if account:
            summary["account"] = account
        scopes = list(tokens.get("scopes") or []) if tokens else []
        if scopes:
            summary["scopes"] = scopes
        if isinstance(expires_at, (int, float)):
            summary["expires_at"] = _iso(expires_at)
        issuer = (tokens.get("issuer") if tokens else None) or (server_doc.get("discovery") or {}).get("issuer") or (
            manifest.auth.authorization_server if manifest.auth else None
        )
        if issuer:
            summary["authorization_server"] = issuer
        provider = self.provider_host_for(server_doc, manifest) or host_port(issuer)
        if provider:
            summary["provider_host"] = provider
        for key in ("last_checked_at", "next_check_at"):
            if doc.get(key) and tokens is not None:
                summary[key] = doc[key]
        error = doc.get("error") or (
            server_doc.get("error") if subject != WORKSPACE_SUBJECT and server_doc.get("status") == "error" else None
        )
        if error:
            summary["error"] = _clip(error, 300)
        return summary

    # --- the Connections screen (secret-free) -------------------------------------------

    async def describe_connection(self, tenant_id: str, server_id: str, *, user_id: str | None) -> dict[str, Any]:
        """One server's connection as the Connections screen shows it to *user_id*. Never
        carries a token, code, client secret or anyone else's account.

        ``{"connection": "workspace"|"per_user", "auth": "none"|"token"|"oauth",
        "state": "connected"|"needs_sign_in"|"expired"|"error"|"not_applicable",
        "account": str|None, "checked_at": ISO-8601|None, "error": str|None,
        "can_manage": bool, "connected_users": int|None}``

        * per_user: ``state``/``account``/``checked_at``/``error`` are *user_id*'s own;
          ``connected_users`` (people holding a sign-in) only for an org_admin or the workspace
          owner, else None; ``can_manage``: any real user manages their own sign-in.
        * workspace: the shared connection; ``can_manage`` only for an org_admin or the
          workspace owner.
        * Not OAuth: ``auth`` ``"token"`` (a shared key/credential header) or ``"none"``;
          ``state`` from the server's tool health (``connected`` when its tools are live,
          ``error`` when a key it needs hasn't been provided, else ``not_applicable``).

        ``user_id=None`` is the trusted local caller (no sessions): treated as the workspace
        owner. :class:`McpOAuthNotFoundError` when the server isn't registered."""
        from automailic.setup.models import McpTransport, is_sensitive_header  # noqa: PLC0415

        manifest = await self._load_manifest(tenant_id, server_id)
        mode = connection_mode(manifest)
        viewer = user_id if user_id is not None else await self.workspace_owner_id(tenant_id)
        trusted_local = user_id is None
        manager = trusted_local or await self.is_connection_manager(tenant_id, viewer)
        result: dict[str, Any] = {
            "connection": mode,
            "auth": "none",
            "state": "not_applicable",
            "account": None,
            "checked_at": None,
            "error": None,
            # A shared server of any kind (OAuth, key or none): whoever manages the workspace's
            # connections may sign in, check and fix it. A per-user server: its person (below).
            "can_manage": bool(manager),
            "connected_users": None,
        }
        # Nothing here reads (decrypts) a secret: token facts and key presence only, so the
        # Connections screen leaves no "secret decrypted" audit entries behind.
        if manifest.transport != McpTransport.STDIO and is_oauth_manifest(manifest):
            result["auth"] = "oauth"
            if mode == CONNECTION_PER_USER:
                person = valid_user_subject(viewer)
                result["can_manage"] = person is not None
                if manager:
                    connected = 0
                    for holder in await self.token_subjects(tenant_id, manifest.id):
                        if await self.subject_has_usable_token(tenant_id, manifest.id, holder):
                            connected += 1
                    result["connected_users"] = connected
                if person is None:
                    result["state"] = "needs_sign_in"
                    return result
                subject = person
            else:
                subject = WORKSPACE_SUBJECT
            summary = await self._connection_summary(tenant_id, manifest, subject)
            doc = await self.get_subject_status(tenant_id, manifest.id, subject)
            state = summary.get("status")
            result["state"] = state if state in ("connected", "needs_sign_in", "expired", "error") else "error"
            result["account"] = summary.get("account") or None
            if await self.token_present(tenant_id, manifest.id, subject):
                # When it was last known to work: the last check, else when it connected —
                # never after a sign-out (no sign-in, nothing checked).
                checked = doc.get("last_checked_at") or doc.get("connected_at")
                result["checked_at"] = checked if isinstance(checked, str) and checked else None
            error = summary.get("error")
            if error and "invalid_client" in str(error):
                error = CLIENT_REJECTED_MESSAGE if (manifest.auth and manifest.auth.client_id) else CLIENT_FORGOTTEN_MESSAGE
            result["error"] = _clip(error, 200) if error and result["state"] != "connected" else None
            return result
        # Not signed in with OAuth: a shared key/credential, or nothing at all.
        static = any(
            spec.secret_ref is not None or spec.secure_field is not None
            for spec in [*manifest.env.values(), *manifest.headers.values()]
        ) or any(is_sensitive_header(name) for name in manifest.headers)
        result["auth"] = "token" if static else "none"
        missing_key = False
        for spec in [*manifest.env.values(), *manifest.headers.values()]:
            if spec.secret_ref and not await self._config_present(tenant_id, spec.secret_ref):
                missing_key = True
                break
        live = False
        registry = getattr(self._setup_service, "_tool_registry", None)
        if registry is not None:
            try:
                live = any(
                    str(getattr(definition.health, "value", definition.health)) == "healthy"
                    and not definition.id.startswith("managed_")
                    for definition in registry.list_tools(tenant_id, tags=[f"mcp_server:{manifest.id}"])
                )
            except Exception:  # noqa: BLE001 - health is best effort
                live = False
        if missing_key:
            result["state"] = "error"
            result["error"] = "Its key hasn't been provided yet."
        elif live:
            result["state"] = "connected"
        return result

    async def _config_present(self, tenant_id: str, key: str) -> bool:
        """Is *key* set (in config or, for a secret, its env override)? Checked without reading
        the value, so a secret is never decrypted just to see that it exists."""
        from automailic.security.classification import secret_env_value  # noqa: PLC0415

        if secret_env_value(key) is not None:
            return True
        return key in await self._persistence.list_config_keys(tenant_id, prefix=key)

    # --- token storage ---------------------------------------------------------------

    async def load_tokens(
        self, tenant_id: str, server_id: str, *, subject: str = WORKSPACE_SUBJECT, fresh: bool = False
    ) -> StoredTokens | None:
        if not oauth_server_id_ok(server_id) or (subject != WORKSPACE_SUBJECT and valid_user_subject(subject) is None):
            return None  # an ambiguous key could name someone else's token: never read it
        cache_key = (tenant_id, server_id, subject)
        now = self._clock()
        cached = self._token_cache.get(cache_key)
        if not fresh and cached is not None and now - cached[0] < TOKEN_CACHE_TTL_S:
            return cached[1]
        raw = await self._persistence.get_config(tenant_id, tokens_key(server_id, subject))
        tokens: StoredTokens | None = None
        if isinstance(raw, dict):
            try:
                tokens = StoredTokens.model_validate(raw)
            except ValidationError:
                logger.warning("mcp oauth: unreadable token record for %s/%s; treating as signed out", tenant_id, server_id)
            if tokens is not None and tokens.subject != subject:
                logger.warning("mcp oauth: a token record for %s/%s names another subject; ignoring it", tenant_id, server_id)
                tokens = None
        self._token_cache[cache_key] = (now, tokens)
        return tokens

    async def has_tokens(self, tenant_id: str, server_id: str, *, subject: str = WORKSPACE_SUBJECT) -> bool:
        return await self.load_tokens(tenant_id, server_id, subject=subject) is not None

    async def subject_has_usable_token(self, tenant_id: str, server_id: str, subject: str) -> bool:
        """A stored sign-in that can still be used: unexpired, or renewable (refresh token).
        Answered from the non-secret token facts — the token itself isn't read."""
        facts = await self.token_facts(tenant_id, server_id, subject)
        if facts is None:
            return False
        expires_at = facts.get("expires_at")
        return bool(facts.get("renewable")) or not isinstance(expires_at, (int, float)) or expires_at > self._clock()

    async def token_present(self, tenant_id: str, server_id: str, subject: str = WORKSPACE_SUBJECT) -> bool:
        """Is a sign-in stored for *subject*? Checked by key (and env override) — never by
        reading, so no secret is decrypted (and no decrypt is audited)."""
        if not oauth_server_id_ok(server_id) or (subject != WORKSPACE_SUBJECT and valid_user_subject(subject) is None):
            return False
        from automailic.security.classification import secret_env_value  # noqa: PLC0415

        key = tokens_key(server_id, subject)
        if secret_env_value(key) is not None:
            return True
        return key in await self._persistence.list_config_keys(tenant_id, prefix=key)

    @staticmethod
    def _facts_of(tokens: StoredTokens) -> dict[str, Any]:
        """What status pages may know about a stored sign-in — never a token."""
        return {
            "expires_at": tokens.expires_at,
            "renewable": tokens.refresh_token is not None,
            "scopes": list(tokens.scopes),
            "issuer": tokens.issuer,
            "account": tokens.account,
            "saved_at": _iso(tokens.obtained_at or None),
        }

    async def token_facts(
        self, tenant_id: str, server_id: str, subject: str = WORKSPACE_SUBJECT, *, doc: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Non-secret facts about *subject*'s stored sign-in (expiry, renewable, scopes,
        issuer, account), kept in its status doc by ``_save_tokens``; None when no sign-in is
        stored. A sign-in saved before facts were recorded is read once to record them."""
        if not await self.token_present(tenant_id, server_id, subject):
            return None
        if doc is None:
            doc = await self.get_subject_status(tenant_id, server_id, subject)
        facts = doc.get("token")
        if isinstance(facts, dict):
            return facts
        tokens = await self.load_tokens(tenant_id, server_id, subject=subject)
        if tokens is None:
            return None
        facts = self._facts_of(tokens)
        await self._update_status(tenant_id, server_id, subject=subject, token=facts)
        return facts

    async def token_subjects(self, tenant_id: str, server_id: str) -> list[str]:
        """The people holding a stored sign-in to *server_id* (per-user token records)."""
        if not oauth_server_id_ok(server_id):
            return []
        prefix = user_tokens_prefix(server_id)
        subjects: list[str] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix=prefix):
            if not key.startswith(prefix) or not key.endswith(_TOKENS_SUFFIX):
                continue
            user = valid_user_subject(key[len(prefix):-len(_TOKENS_SUFFIX)])
            if user is not None and user not in subjects:
                subjects.append(user)
        return sorted(subjects)

    async def _save_tokens(self, tenant_id: str, server_id: str, tokens: StoredTokens) -> None:
        if not oauth_server_id_ok(server_id) or (
            tokens.subject != WORKSPACE_SUBJECT and valid_user_subject(tokens.subject) is None
        ):
            raise McpOAuthConfigError("refusing to store a sign-in under an ambiguous server id or user")
        await self._persistence.set_config(tenant_id, tokens_key(server_id, tokens.subject), tokens.model_dump(mode="json"))
        self._token_cache[(tenant_id, server_id, tokens.subject)] = (self._clock(), tokens)
        await self._update_status(tenant_id, server_id, subject=tokens.subject, token=self._facts_of(tokens))

    async def _delete_tokens(self, tenant_id: str, server_id: str, subject: str = WORKSPACE_SUBJECT) -> None:
        await self._persistence.delete_config(tenant_id, tokens_key(server_id, subject))
        self._token_cache[(tenant_id, server_id, subject)] = (self._clock(), None)
        if subject == WORKSPACE_SUBJECT or valid_user_subject(subject) is not None:
            await self._update_status(tenant_id, server_id, subject=subject, token=None)

    async def _load_clients(self, tenant_id: str, server_id: str) -> dict[str, dict[str, Any]]:
        raw = await self._persistence.get_config(tenant_id, clients_key(server_id))
        return dict(raw) if isinstance(raw, dict) else {}

    async def _resolve_client_secret(self, tenant_id: str, manifest: Any) -> str | None:
        spec = manifest.auth.client_secret if manifest.auth else None
        if spec is None:
            return None
        if spec.value is not None:
            return spec.value
        if spec.secret_ref:
            value = await self._persistence.get_config(tenant_id, spec.secret_ref)
            return value if isinstance(value, str) and value else None
        return None

    def _needs_refresh(self, tokens: StoredTokens) -> bool:
        return tokens.expires_at is not None and tokens.expires_at - REFRESH_SKEW_S <= self._clock()

    # --- access tokens (called from the httpx.Auth) ----------------------------------

    async def missing_reason(self, tenant_id: str, server_id: str, *, subject: str = WORKSPACE_SUBJECT) -> SignInReason:
        doc = await self.get_subject_status(tenant_id, server_id, subject)
        return "expired" if doc.get("status") == "expired" else "not_connected"

    async def get_access_token(self, tenant_id: str, server_id: str, *, subject: str = WORKSPACE_SUBJECT) -> str:
        tokens = await self.load_tokens(tenant_id, server_id, subject=subject)
        if tokens is None:
            raise McpSignInRequired(server_id, await self.missing_reason(tenant_id, server_id, subject=subject), subject=subject)
        if tokens.refresh_token and self._needs_refresh(tokens):
            return await self._refresh(tenant_id, server_id, subject=subject)
        return tokens.access_token

    async def refresh_after_rejection(
        self, tenant_id: str, server_id: str, rejected_token: str, *, subject: str = WORKSPACE_SUBJECT
    ) -> str:
        """The resource server answered 401 to *rejected_token*: refresh once (or pick up a
        token another caller already refreshed)."""
        return await self._refresh(tenant_id, server_id, subject=subject, rejected_token=rejected_token)

    async def _refresh(
        self,
        tenant_id: str,
        server_id: str,
        *,
        subject: str = WORKSPACE_SUBJECT,
        rejected_token: str | None = None,
        refresh_before: float | None = None,
    ) -> str:
        """Refresh under the per-connection lock. *refresh_before* (the background check): only
        if the stored token expires before that time — it may have been renewed meanwhile."""
        async with self._lock(tenant_id, server_id, subject):
            tokens = await self.load_tokens(tenant_id, server_id, subject=subject, fresh=True)
            if tokens is None:
                raise McpSignInRequired(
                    server_id, await self.missing_reason(tenant_id, server_id, subject=subject), subject=subject
                )
            if rejected_token is not None:
                if tokens.access_token != rejected_token:
                    return tokens.access_token  # already refreshed by someone else
            elif refresh_before is not None:
                if tokens.expires_at is None or tokens.expires_at > refresh_before:
                    return tokens.access_token
            elif not self._needs_refresh(tokens):
                return tokens.access_token  # refreshed while we waited for the lock
            if not tokens.refresh_token:
                await self.mark_expired(
                    tenant_id, server_id, "the access token expired and there is no refresh token", subject=subject
                )
                raise McpSignInRequired(server_id, "expired", subject=subject)
            client = await self._client_for_tokens(tenant_id, server_id, tokens)
            if client is None:
                await self.mark_expired(tenant_id, server_id, CLIENT_FORGOTTEN_MESSAGE, subject=subject)
                raise McpSignInRequired(server_id, "expired", subject=subject)
            data = {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token, "resource": tokens.resource}
            try:
                token, payload = await self._token_request(
                    tokens.token_endpoint, data, client, allow_loopback=tokens.allow_loopback
                )
            except TokenEndpointError as exc:
                # invalid_grant (revoked / expired refresh token), invalid_client, … — the
                # connection can't be renewed without the operator. A provider that no longer
                # knows our (dynamically registered) client: forget it so a Reconnect registers
                # afresh instead of sending people to an "unknown application" page.
                detail = str(exc)
                if exc.error == "invalid_client":
                    detail = await self._client_rejected(tenant_id, server_id, tokens)
                await self.mark_expired(tenant_id, server_id, detail, subject=subject)
                raise McpSignInRequired(server_id, "expired", subject=subject) from None
            except UnsafeEndpointError as exc:
                await self.mark_expired(tenant_id, server_id, str(exc), subject=subject)
                raise McpSignInRequired(server_id, "expired", subject=subject) from None
            except (McpOAuthTransientError, McpOAuthConfigError) as exc:
                # The provider is down / answered oddly: keep the tokens, try again next call.
                await self._update_status(
                    tenant_id, server_id, subject=subject, error=f"could not refresh the sign-in: {exc}"
                )
                raise
            now = self._clock()
            refreshed = tokens.model_copy(
                update={
                    "access_token": token.access_token,
                    # Refresh-token rotation: a new one replaces the old; otherwise keep it.
                    "refresh_token": token.refresh_token or tokens.refresh_token,
                    "expires_at": now + int(token.expires_in) if token.expires_in is not None else None,
                    "scopes": _split_scopes(token.scope) or tokens.scopes,
                    "obtained_at": now,
                }
            )
            status_changes: dict[str, Any] = {}
            if isinstance(payload.get("id_token"), str):
                # A fresh id_token may carry a changed email/name: keep the label current.
                account, source = await self._account_from_id_token(
                    payload["id_token"], issuer=tokens.issuer, client_id=tokens.client_id, tenant_id=tenant_id,
                    server_id=server_id, allow_loopback=tokens.allow_loopback,
                )
                if account and account != tokens.account:
                    refreshed = refreshed.model_copy(update={"account": account})
                    status_changes.update(account=account, account_source=source)
            await self._save_tokens(tenant_id, server_id, refreshed)
            doc = await self.get_subject_status(tenant_id, server_id, subject)
            if doc.get("status") == "expired" or doc.get("error"):
                status_changes.update(status="connected", reason=None, error=None)
            if status_changes:
                await self._update_status(tenant_id, server_id, subject=subject, **status_changes)
            logger.info("mcp oauth: refreshed the access token for %s/%s%s", tenant_id, server_id, _who(subject))
            return refreshed.access_token

    async def mark_expired(self, tenant_id: str, server_id: str, detail: str, *, subject: str = WORKSPACE_SUBJECT) -> None:
        """The connection can no longer be renewed: drop the tokens, status ``expired``."""
        await self._delete_tokens(tenant_id, server_id, subject)
        await self._update_status(
            tenant_id, server_id, subject=subject, status="expired", reason="expired", error=_clip(detail, 300)
        )
        logger.warning(
            "mcp oauth: the sign-in for %s/%s%s expired (%s)", tenant_id, server_id, _who(subject), _clip(detail, 200)
        )

    async def granted_scopes(self, tenant_id: str, server_id: str, *, subject: str = WORKSPACE_SUBJECT) -> list[str]:
        tokens = await self.load_tokens(tenant_id, server_id, subject=subject)
        return list(tokens.scopes) if tokens else []

    async def record_insufficient_scope(
        self, tenant_id: str, server_id: str, scopes: list[str], *, subject: str = WORKSPACE_SUBJECT
    ) -> list[str]:
        """A 403 insufficient_scope: remember what to ask for on re-consent (granted ∪ asked)."""
        tokens = await self.load_tokens(tenant_id, server_id, subject=subject)
        doc = await self.get_subject_status(tenant_id, server_id, subject)
        required = _union(tokens.scopes if tokens else [], doc.get("required_scopes"), scopes)
        await self._update_status(
            tenant_id, server_id, subject=subject,
            status="needs_sign_in", reason="insufficient_scope", required_scopes=required,
        )
        return required

    # --- discovery -------------------------------------------------------------------

    async def _get_json(self, client: httpx.AsyncClient, url: str, *, allow_loopback: bool) -> tuple[int, dict[str, Any] | None]:
        for _ in range(MAX_REDIRECTS + 1):
            await self._check(url, allow_loopback=allow_loopback, label="metadata URL")
            try:
                async with client.stream(
                    "GET", url, headers={"Accept": "application/json", _MCP_PROTOCOL_HEADER: LATEST_PROTOCOL_VERSION}
                ) as response:
                    location = response.headers.get("location")
                    if response.status_code in _REDIRECT_STATUSES and location:
                        url = urljoin(url, location)
                        continue
                    status = response.status_code
                    body = await _read_limited(response, MAX_METADATA_BYTES) if status == 200 else b""
            except httpx.HTTPError as exc:
                raise McpOAuthTransientError(f"could not reach {_origin(url)} ({type(exc).__name__})") from exc
            if status != 200:
                return status, None
            try:
                data = json.loads(body)
            except ValueError:
                return status, None
            return status, data if isinstance(data, dict) else None
        raise McpOAuthConfigError("too many redirects while fetching the authorization server's metadata")

    async def _probe(self, client: httpx.AsyncClient, url: str, transport: str) -> tuple[int, dict[str, str] | None]:
        """One unauthenticated request to the MCP endpoint → ``(status, bearer challenge
        params or None)``: an OAuth-protected server answers 401 + ``WWW-Authenticate: Bearer``."""
        if str(transport) == "sse":
            request = client.build_request("GET", url, headers={"Accept": "text/event-stream"})
        else:
            body = {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "automailic", "version": "1"},
                },
            }
            request = client.build_request(
                "POST",
                url,
                headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
                content=json.dumps(body).encode(),
            )
        try:
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise McpOAuthTransientError(f"could not reach the MCP server ({type(exc).__name__})") from exc
        try:
            status = response.status_code
            challenge = parse_bearer_challenge(response.headers.get("www-authenticate"))
            session_id = response.headers.get("mcp-session-id")
        finally:
            await response.aclose()
        if session_id and 200 <= status < 300:
            try:  # don't leave an anonymous session open on the server
                await client.delete(url, headers={"mcp-session-id": session_id})
            except httpx.HTTPError:
                pass
        return status, challenge

    async def discover(self, tenant_id: str, manifest: Any) -> DiscoveryResult:
        """RFC 9728 → RFC 8414/OIDC discovery for *manifest* (cached in the status doc)."""
        from automailic.setup.models import McpAuthConfig  # noqa: PLC0415

        url = mcp_server_url(manifest)
        if not url.startswith(("http://", "https://")):
            raise McpOAuthConfigError("sign-in only applies to http/sse MCP servers")
        allow_loopback = url_is_loopback(url)
        config = manifest.auth or McpAuthConfig()
        server_resource = resource_url_from_server_url(url)
        async with self._http() as client:
            probe_status: int | None = None
            challenge: dict[str, str] = {}
            if not config.authorization_server:
                probe_status, probed = await self._probe(client, url, manifest.transport)
                challenge = probed or {}
            resource_metadata_url = challenge.get("resource_metadata")
            prm: ProtectedResourceMetadata | None = None
            prm_resource_raw: str | None = None
            prm_resource_name: str | None = None
            auth_server = config.authorization_server
            if auth_server is None:
                for candidate in build_protected_resource_metadata_discovery_urls(resource_metadata_url, url):
                    try:
                        status, document = await self._get_json(client, candidate, allow_loopback=allow_loopback)
                    except UnsafeEndpointError:
                        if candidate == resource_metadata_url:
                            raise
                        continue
                    if status != 200 or document is None:
                        continue
                    try:
                        prm = ProtectedResourceMetadata.model_validate(document)
                    except ValidationError:
                        continue
                    if not check_resource_allowed(requested_resource=server_resource, configured_resource=str(prm.resource)):
                        raise McpOAuthConfigError(
                            f"the server's protected-resource metadata describes {_clip(prm.resource, 120)!r}, "
                            f"not {server_resource!r}"
                        )
                    raw_servers = document.get("authorization_servers") or []
                    auth_server = str(raw_servers[0]) if raw_servers else str(prm.authorization_servers[0])
                    # Keep the exact string: AnyHttpUrl would add a trailing slash to a bare
                    # host, and authorization servers compare resource indicators exactly.
                    prm_resource_raw = str(document.get("resource") or prm.resource)
                    name = document.get("resource_name")
                    prm_resource_name = _clip(name, 80) if isinstance(name, str) and name.strip() else None
                    break
            metadata: OAuthMetadata | None = None
            raw_metadata: dict[str, Any] = {}
            for candidate in build_oauth_authorization_server_metadata_discovery_urls(auth_server, url):
                status, document = await self._get_json(client, candidate, allow_loopback=allow_loopback)
                if status == 200 and document is not None:
                    try:
                        metadata = OAuthMetadata.model_validate(document)
                    except ValidationError:
                        continue
                    raw_metadata = document
                    break
                if status >= 500:
                    break
        now = self._clock()
        prm_scopes = list(prm.scopes_supported or []) if prm is not None else []
        if metadata is None:
            if auth_server is not None or not (probe_status == 401 or is_oauth_manifest(manifest)):
                raise McpOAuthConfigError(
                    "couldn't find this server's sign-in (OAuth authorization server) metadata"
                    + (f" at {_clip(auth_server, 120)}" if auth_server else "")
                )
            # 2025-03-26 servers without metadata: default endpoints under the server origin.
            base = _origin(url)
            result = DiscoveryResult(
                server_url=url,
                resource=config.resource or server_resource,
                resource_metadata_url=resource_metadata_url,
                challenge_scopes=_split_scopes(challenge.get("scope")),
                prm_scopes=prm_scopes,
                issuer=base,
                authorization_endpoint=f"{base}/authorize",
                token_endpoint=f"{base}/token",
                registration_endpoint=f"{base}/register",
                legacy=True,
                allow_loopback=allow_loopback,
                discovered_at=now,
                resource_name=prm_resource_name,
            )
        else:
            issuer = str(raw_metadata.get("issuer") or metadata.issuer)
            expected = auth_server or _origin(url)
            if not same_issuer(issuer, expected):
                # RFC 8414 §3.3: metadata whose issuer differs from where it was found must
                # not be used (mix-up defence).
                raise McpOAuthConfigError(
                    f"the authorization server metadata names issuer {_clip(issuer, 120)!r} but was "
                    f"discovered for {_clip(expected, 120)!r}; refusing to sign in"
                )
            methods = raw_metadata.get("code_challenge_methods_supported")
            if isinstance(methods, list) and methods and "S256" not in methods:
                raise McpOAuthConfigError("the authorization server doesn't support PKCE S256; refusing to sign in")

            def _raw(name: str) -> str | None:
                value = raw_metadata.get(name)
                if isinstance(value, str) and value.strip():
                    return value.strip()
                parsed = getattr(metadata, name, None)
                return str(parsed) if parsed is not None else None

            # RFC 8707: the canonical server URI, or the PRM resource when it is a parent of it.
            resource = config.resource or server_resource
            if not config.resource and prm_resource_raw:
                if check_resource_allowed(requested_resource=server_resource, configured_resource=prm_resource_raw):
                    resource = prm_resource_raw
            auth_methods = raw_metadata.get("token_endpoint_auth_methods_supported")
            result = DiscoveryResult(
                server_url=url,
                resource=resource,
                resource_metadata_url=resource_metadata_url,
                challenge_scopes=_split_scopes(challenge.get("scope")),
                prm_scopes=prm_scopes,
                issuer=issuer,
                authorization_endpoint=_raw("authorization_endpoint") or "",
                token_endpoint=_raw("token_endpoint") or "",
                registration_endpoint=_raw("registration_endpoint"),
                revocation_endpoint=_raw("revocation_endpoint"),
                scopes_supported=[str(s) for s in raw_metadata.get("scopes_supported") or [] if isinstance(s, str)],
                token_endpoint_auth_methods_supported=[str(m) for m in auth_methods] if isinstance(auth_methods, list) else None,
                iss_parameter_supported=raw_metadata.get("authorization_response_iss_parameter_supported") is True,
                allow_loopback=allow_loopback,
                discovered_at=now,
                resource_name=prm_resource_name,
                userinfo_endpoint=_raw("userinfo_endpoint"),
                jwks_uri=_raw("jwks_uri"),
            )
        # The browser opens the authorization endpoint (no DNS check: we never fetch it);
        # we POST to the token/registration endpoints (full check at use time too).
        await self._check(result.authorization_endpoint, allow_loopback=allow_loopback, resolve=False, label="authorization endpoint")
        await self._check(result.token_endpoint, allow_loopback=allow_loopback, label="token endpoint")
        if result.registration_endpoint:
            try:
                await self._check(result.registration_endpoint, allow_loopback=allow_loopback, label="registration endpoint")
            except UnsafeEndpointError:
                result = result.model_copy(update={"registration_endpoint": None})
        if result.revocation_endpoint:
            try:
                await self._check(result.revocation_endpoint, allow_loopback=allow_loopback, resolve=False, label="revocation endpoint")
            except UnsafeEndpointError:
                result = result.model_copy(update={"revocation_endpoint": None})
        # OIDC account endpoints: our access token only ever goes to the authorization
        # server's own hosts (userinfo); the JWKS is fetched like any other metadata.
        as_hosts = {host_port(result.issuer), host_port(result.token_endpoint), host_port(result.authorization_endpoint)}
        for name in ("userinfo_endpoint", "jwks_uri"):
            value = getattr(result, name)
            if not value:
                continue
            try:
                await self._check(value, allow_loopback=allow_loopback, resolve=False, label=name.replace("_", " "))
            except UnsafeEndpointError:
                result = result.model_copy(update={name: None})
                continue
            if name == "userinfo_endpoint" and host_port(value) not in as_hosts:
                result = result.model_copy(update={name: None})
        changes: dict[str, Any] = {"discovery": result.model_dump(mode="json")}
        if result.resource_name:
            changes["resource_name"] = result.resource_name  # persisted display name source
        await self._update_status(tenant_id, manifest.id, **changes)
        return result

    async def discover_quietly(self, tenant_id: str, manifest: Any) -> DiscoveryResult | None:
        """Best-effort discovery (e.g. right after a 401 marked a server OAuth) so status and
        Sign in cards can name the authorization server; problems surface at sign-in."""
        try:
            return await self.discover(tenant_id, manifest)
        except McpOAuthError as exc:
            logger.info("mcp oauth: discovery for %s/%s deferred (%s)", tenant_id, manifest.id, _clip(exc, 200))
            return None

    # --- client registration ------------------------------------------------------------

    def _requested_scopes(self, manifest: Any, doc: dict[str, Any], discovery: DiscoveryResult) -> list[str]:
        auth = manifest.auth
        pinned = bool(auth and auth.scopes)
        base = (auth.scopes if pinned else None) or discovery.challenge_scopes or discovery.prm_scopes
        scopes = _union(base, doc.get("required_scopes"))
        if not pinned:
            # An account label (id_token / userinfo) — only what the server advertises.
            scopes = _union(scopes, [s for s in OIDC_IDENTITY_SCOPES if s in discovery.scopes_supported])
        if scopes and "offline_access" in discovery.scopes_supported and "offline_access" not in scopes:
            scopes.append("offline_access")  # many IdPs only issue refresh tokens for it
        return scopes

    async def _ensure_client(
        self,
        tenant_id: str,
        manifest: Any,
        discovery: DiscoveryResult,
        redirect_uri: str,
        scopes: list[str],
        client: httpx.AsyncClient,
    ) -> ClientRecord:
        """The OAuth client for this issuer + redirect URI: the manifest's pre-registered
        client, a stored dynamic registration that covers *scopes*, or a fresh one (RFC 7591)."""
        auth = manifest.auth
        if auth is not None and auth.client_id:
            secret = await self._resolve_client_secret(tenant_id, manifest)
            if auth.client_secret is not None and secret is None:
                raise McpOAuthConfigError(
                    f"the OAuth client secret for {manifest.name!r} hasn't been provided yet (secure input pending)"
                )
            method = _pick_secret_method(bool(secret), discovery.token_endpoint_auth_methods_supported)
            return ClientRecord(
                client_id=auth.client_id,
                client_secret=secret,
                token_endpoint_auth_method=method,
                issuer=discovery.issuer,
                redirect_uri=redirect_uri,
                source="manifest",
            )
        clients = await self._load_clients(tenant_id, manifest.id)
        now = self._clock()
        client_name = await self.client_name_for(tenant_id)
        best: ClientRecord | None = None
        registered_before: list[str] = []
        for raw in clients.values():
            try:
                record = ClientRecord.model_validate(raw)
            except ValidationError:
                continue
            if record.redirect_uri != redirect_uri or not same_issuer(record.issuer, discovery.issuer):
                continue
            if record.client_name != client_name:
                # Branding changed: the consent screen should show the new name → re-register.
                registered_before = _union(registered_before, record.registered_scopes)
                continue
            if record.client_secret_expires_at not in (None, 0) and record.client_secret_expires_at <= now + 60:
                continue
            if record.registered_scopes is not None and not set(scopes) <= set(record.registered_scopes):
                registered_before = _union(registered_before, record.registered_scopes)
                continue
            if best is None or record.registered_at > best.registered_at:
                best = record
        if best is not None:
            return best
        if not discovery.registration_endpoint:
            raise McpOAuthConfigError(
                f"{manifest.name} doesn't support automatic app registration. Create an OAuth app in the "
                f"provider's developer settings (redirect URL: {redirect_uri}) and add its client ID (and "
                "client secret, if it has one) to this server's sign-in settings."
            )
        # Register for everything the server advertises (so a later step-up doesn't need a new
        # client on servers that treat the registered scope as a ceiling), plus what we ask now.
        record = await self._register_client(
            client, discovery, redirect_uri, _union(registered_before, discovery.prm_scopes, scopes), client_name=client_name
        )
        clients[record.client_id] = record.model_dump(mode="json")
        if len(clients) > MAX_CLIENTS_PER_SERVER:
            # Keep every registration a stored sign-in still refreshes through — the
            # workspace's and each person's (per_user).
            in_use: set[str] = set()
            for holder in [WORKSPACE_SUBJECT, *await self.token_subjects(tenant_id, manifest.id)]:
                held = await self.load_tokens(tenant_id, manifest.id, subject=holder, fresh=True)
                if held is not None:
                    in_use.add(held.client_id)
            removable = sorted(
                (cid for cid in clients if cid not in in_use and cid != record.client_id),
                key=lambda cid: float((clients[cid] or {}).get("registered_at") or 0),
            )
            for stale in removable[: len(clients) - MAX_CLIENTS_PER_SERVER]:
                clients.pop(stale, None)
        await self._persistence.set_config(tenant_id, clients_key(manifest.id), clients)
        return record

    async def client_name_for(self, tenant_id: str) -> str:
        """The name the provider's consent screen shows: the tenant's branding app name
        (``config.set_branding``), else ``"<tenant name> via Automailic"``."""
        from automailic.branding import BRANDING_CONFIG_KEY, DEFAULT_BRANDING, sanitize_branding_update  # noqa: PLC0415

        stored = await self._persistence.get_config(tenant_id, BRANDING_CONFIG_KEY)
        app_name = sanitize_branding_update(stored).get("app_name")
        if app_name and app_name != DEFAULT_BRANDING["app_name"]:
            return _clip(app_name, 64)
        try:
            tenant_name = str((await self._persistence.get_tenant(tenant_id)).name or "").strip()
        except Exception:  # noqa: BLE001 - a missing tenant row just means no name
            tenant_name = ""
        return f"{_clip(tenant_name, 48)} via {CLIENT_NAME}" if tenant_name else CLIENT_NAME

    async def _register_client(
        self,
        client: httpx.AsyncClient,
        discovery: DiscoveryResult,
        redirect_uri: str,
        scopes: list[str],
        *,
        client_name: str = CLIENT_NAME,
    ) -> ClientRecord:
        supported = discovery.token_endpoint_auth_methods_supported
        if supported is None or "none" in supported:
            method = "none"  # a public client: nothing secret to keep
        elif "client_secret_basic" in supported:
            method = "client_secret_basic"
        elif "client_secret_post" in supported:
            method = "client_secret_post"
        else:
            raise McpOAuthConfigError(
                "the authorization server only supports client authentication methods Automailic "
                f"can't use ({', '.join(supported)})"
            )
        metadata = OAuthClientMetadata.model_validate(
            {
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": method,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_name": client_name,
                "scope": " ".join(scopes) if scopes else None,
            }
        )
        body = metadata.model_dump(mode="json", exclude_none=True)
        body["redirect_uris"] = [redirect_uri]  # exactly as used later (no URL normalisation)
        endpoint = await self._check(discovery.registration_endpoint, allow_loopback=discovery.allow_loopback, label="registration endpoint")
        try:
            async with client.stream(
                "POST", endpoint, json=body, headers={"Accept": "application/json"}
            ) as response:
                status = response.status_code
                raw = await _read_limited(response, MAX_TOKEN_RESPONSE_BYTES)
        except httpx.HTTPError as exc:
            raise McpOAuthTransientError(f"could not reach the authorization server ({type(exc).__name__})") from exc
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {}
        if status >= 500 or status == 429:
            raise McpOAuthTransientError(f"the authorization server is unavailable ({status})")
        if status not in (200, 201) or not isinstance(payload, dict) or not isinstance(payload.get("client_id"), str):
            error = payload.get("error_description") or payload.get("error") if isinstance(payload, dict) else None
            raise McpOAuthConfigError(
                f"the authorization server refused to register Automailic as an app ({status}"
                + (f": {_clip(error, 200)}" if error else "")
                + ")"
            )
        expires_at = payload.get("client_secret_expires_at")
        return ClientRecord(
            client_id=payload["client_id"],
            client_secret=payload.get("client_secret") if isinstance(payload.get("client_secret"), str) else None,
            token_endpoint_auth_method=str(payload.get("token_endpoint_auth_method") or method),
            client_secret_expires_at=int(expires_at) if isinstance(expires_at, (int, float)) else None,
            registered_scopes=scopes or None,
            issuer=discovery.issuer,
            redirect_uri=redirect_uri,
            source="dcr",
            registered_at=self._clock(),
            client_name=client_name,
        )

    async def _client_rejected(self, tenant_id: str, server_id: str, record: StoredTokens | PendingAuthorization) -> str:
        """The token endpoint answered ``invalid_client``. A dynamically registered client is
        dropped — every stored registration with that provider (it evidently forgot them, e.g.
        after a restart) — so the next sign-in registers afresh; a pre-registered client (the
        manifest's ``auth.client_id``) is the admin's to fix. Returns what to tell people."""
        if record.client_source == "manifest":
            logger.warning("mcp oauth: %s/%s: the provider rejected the pre-registered OAuth client", tenant_id, server_id)
            return CLIENT_REJECTED_MESSAGE
        clients = await self._load_clients(tenant_id, server_id)
        kept = {
            client_id: raw
            for client_id, raw in clients.items()
            if client_id != record.client_id
            and not (isinstance(raw, dict) and same_issuer(raw.get("issuer"), record.issuer))
        }
        if len(kept) != len(clients):
            if kept:
                await self._persistence.set_config(tenant_id, clients_key(server_id), kept)
            else:
                await self._persistence.delete_config(tenant_id, clients_key(server_id))
            logger.warning(
                "mcp oauth: %s/%s: the provider no longer knows our app; dropped %d registration(s)",
                tenant_id, server_id, len(clients) - len(kept),
            )
        return CLIENT_FORGOTTEN_MESSAGE

    async def _client_for_tokens(self, tenant_id: str, server_id: str, tokens: StoredTokens | PendingAuthorization) -> ClientRecord | None:
        if tokens.client_source == "manifest":
            try:
                manifest = await self._load_manifest(tenant_id, server_id)
            except McpOAuthNotFoundError:
                return None
            auth = manifest.auth
            if auth is None or auth.client_id != tokens.client_id:
                return None
            secret = await self._resolve_client_secret(tenant_id, manifest)
            supported = None
            doc = await self.get_status(tenant_id, server_id)
            discovery = doc.get("discovery")
            if isinstance(discovery, dict):
                supported = discovery.get("token_endpoint_auth_methods_supported")
            return ClientRecord(
                client_id=auth.client_id,
                client_secret=secret,
                token_endpoint_auth_method=_pick_secret_method(bool(secret), supported),
                source="manifest",
            )
        clients = await self._load_clients(tenant_id, server_id)
        raw = clients.get(tokens.client_id)
        if not isinstance(raw, dict):
            return None
        try:
            record = ClientRecord.model_validate(raw)
        except ValidationError:
            return None
        return record if record.client_id == tokens.client_id else None

    # --- token endpoint ----------------------------------------------------------------

    async def _token_request(
        self,
        endpoint: str,
        data: dict[str, str],
        client_record: ClientRecord,
        *,
        allow_loopback: bool,
    ) -> tuple[OAuthToken, dict[str, Any]]:
        url = await self._check(endpoint, allow_loopback=allow_loopback, label="token endpoint")
        form, headers = _client_auth({k: v for k, v in data.items() if v is not None}, client_record)
        try:
            async with self._http() as client:
                async with client.stream(
                    "POST", url, data=form, headers={"Accept": "application/json", **headers}
                ) as response:
                    status = response.status_code
                    raw = await _read_limited(response, MAX_TOKEN_RESPONSE_BYTES)
        except httpx.HTTPError as exc:
            raise McpOAuthTransientError(f"could not reach the authorization server ({type(exc).__name__})") from exc
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if status == 200 and isinstance(payload.get("access_token"), str):
            try:
                return OAuthToken.model_validate(payload), payload
            except ValidationError as exc:
                raise McpOAuthConfigError("the authorization server returned an unusable token (not a Bearer token)") from exc
        if status >= 500 or status == 429:
            raise McpOAuthTransientError(f"the authorization server is unavailable ({status})")
        error = payload.get("error") if isinstance(payload.get("error"), str) else None
        description = payload.get("error_description") if isinstance(payload.get("error_description"), str) else None
        raise TokenEndpointError(status, error, description)

    # --- the web flow --------------------------------------------------------------------

    async def mark_oauth(self, tenant_id: str, manifest: Any, challenge: dict[str, str] | None = None) -> Any:
        """Persist ``auth.type = "oauth"`` on a server that answered 401 + Bearer."""
        from automailic.setup.models import McpAuthConfig  # noqa: PLC0415

        if is_oauth_manifest(manifest):
            return manifest
        updated = manifest.model_copy(update={"auth": McpAuthConfig()})
        await self._persistence.set_config(tenant_id, f"mcp.server.{manifest.id}", updated.model_dump(mode="json"))
        changes: dict[str, Any] = {}
        doc = await self.get_status(tenant_id, manifest.id)
        if not doc.get("status"):
            changes.update(status="needs_sign_in", reason="not_connected")
        if challenge:
            changes["challenge"] = {
                "resource_metadata": challenge.get("resource_metadata"),
                "scope": challenge.get("scope"),
            }
        if changes:
            await self._update_status(tenant_id, manifest.id, **changes)
        logger.info("mcp oauth: %s/%s requires sign-in (401 Bearer); marked auth.type=oauth", tenant_id, manifest.id)
        return updated

    async def start_authorization(
        self,
        tenant_id: str,
        server_id: str,
        *,
        redirect_uri: str,
        app_origin: str | None,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
        subject: str | None = None,
        opened_outside: bool = False,
    ) -> dict[str, Any]:
        """Begin a sign-in: ``{"authorization_url", "expires_at", "attempt_id"}`` (open it in a
        popup, or in the system browser with *opened_outside*; ``attempt_result`` reports how
        it ended).

        Whose sign-in it becomes: the workspace connection, or — for a per-user server — the
        person starting it (*actor_user_id*; the callback stores the tokens under them)."""
        from automailic.setup.models import McpTransport  # noqa: PLC0415

        manifest = await self._load_manifest(tenant_id, server_id)
        if manifest.transport == McpTransport.STDIO:
            raise McpOAuthConfigError("sign-in only applies to http/sse MCP servers")
        subject = self.sign_in_subject(manifest, actor_user_id=actor_user_id, subject=subject)
        try:
            discovery = await self.discover(tenant_id, manifest)
            if not is_oauth_manifest(manifest):
                manifest = await self.mark_oauth(tenant_id, manifest)
            doc = await self.get_subject_status(tenant_id, server_id, subject)
            scopes = self._requested_scopes(manifest, doc, discovery)
            async with self._http() as client:
                client_record = await self._ensure_client(tenant_id, manifest, discovery, redirect_uri, scopes, client)
        except McpOAuthConfigError as exc:
            await self._record_error(tenant_id, server_id, str(exc))
            raise
        if doc.get("signed_out"):
            await self._update_status(tenant_id, server_id, subject=subject, signed_out=False)
        pkce = PKCEParameters.generate()
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(16) if "openid" in scopes else None
        attempt_id = secrets.token_urlsafe(16)
        now = self._clock()
        pending = PendingAuthorization(
            tenant_id=tenant_id,
            server_id=server_id,
            subject=subject,
            actor_user_id=actor_user_id,
            conversation_id=conversation_id,
            redirect_uri=redirect_uri,
            app_origin=app_origin,
            code_verifier=pkce.code_verifier,
            client_id=client_record.client_id,
            client_source=client_record.source,
            issuer=discovery.issuer,
            iss_required=discovery.iss_parameter_supported,
            token_endpoint=discovery.token_endpoint,
            revocation_endpoint=discovery.revocation_endpoint,
            resource=discovery.resource,
            scopes=scopes,
            allow_loopback=discovery.allow_loopback,
            created_at=now,
            expires_at=now + STATE_TTL_S,
            nonce=nonce,
            attempt_id=attempt_id,
            opened_outside=opened_outside,
        )
        await self._purge_pending(tenant_id, server_id=server_id, subject=subject, keep=MAX_PENDING_PER_SERVER - 1)
        await self._purge_attempts(tenant_id)
        await self._persistence.set_config(
            tenant_id,
            attempt_key(attempt_id),
            {
                "server_id": server_id,
                "actor_user_id": actor_user_id,
                "status": "pending",
                "expires_at": pending.expires_at,
            },
        )
        digest = hash_state(state)
        await self._persistence.set_config(tenant_id, state_key(digest), pending.model_dump(mode="json"))
        self._state_index[digest] = tenant_id
        params = {
            "response_type": "code",
            "client_id": client_record.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": pkce.code_challenge,
            "code_challenge_method": "S256",
            "resource": discovery.resource,
        }
        if scopes:
            params["scope"] = " ".join(scopes)
        if nonce:
            params["nonce"] = nonce
        logger.info("mcp oauth: started a sign-in for %s/%s%s", tenant_id, server_id, _who(subject))
        return {
            "authorization_url": _append_query(discovery.authorization_endpoint, params),
            "expires_at": _iso(pending.expires_at),
            "attempt_id": attempt_id,
        }

    async def _record_attempt(self, tenant_id: str, pending: PendingAuthorization, outcome: CallbackOutcome) -> CallbackOutcome:
        """Keep how a sign-in ended for ``attempt_result`` (status and error code only), for
        as long as a sign-in may take, and mark the outcome for the callback page."""
        outcome.opened_outside = pending.opened_outside
        if pending.attempt_id:
            result: dict[str, Any] = {
                "server_id": pending.server_id,
                "actor_user_id": pending.actor_user_id,
                "status": outcome.status,
                "expires_at": self._clock() + STATE_TTL_S,
            }
            if outcome.status != "connected":
                result["error"] = outcome.error or "sign_in_failed"
            await self._persistence.set_config(tenant_id, attempt_key(pending.attempt_id), result)
        return outcome

    async def attempt_result(self, tenant_id: str, attempt_id: str, *, caller: str | None) -> dict[str, Any] | None:
        """How a started sign-in stands: ``{"status": "pending"|"connected"|"failed",
        "server_id", "error"?}``, or None when there is no such attempt (unknown, expired, or
        started by someone else: a per-person sign-in is only ever its owner's to ask about)."""
        if not attempt_id or len(attempt_id) > 64:
            return None
        raw = await self._persistence.get_config(tenant_id, attempt_key(attempt_id))
        if not isinstance(raw, dict):
            return None
        if float(raw.get("expires_at") or 0) <= self._clock():
            await self._persistence.delete_config(tenant_id, attempt_key(attempt_id))
            return None
        actor = raw.get("actor_user_id")
        if actor is not None and caller is not None and caller != actor:
            return None
        result: dict[str, Any] = {"status": raw.get("status") or "pending", "server_id": raw.get("server_id")}
        if raw.get("error"):
            result["error"] = raw["error"]
        return result

    async def _purge_attempts(self, tenant_id: str) -> None:
        now = self._clock()
        for key in await self._persistence.list_config_keys(tenant_id, prefix=ATTEMPT_KEY_PREFIX):
            raw = await self._persistence.get_config(tenant_id, key)
            if not isinstance(raw, dict) or float(raw.get("expires_at") or 0) <= now:
                await self._persistence.delete_config(tenant_id, key)

    @staticmethod
    def sign_in_subject(manifest: Any, *, actor_user_id: str | None, subject: str | None = None) -> str:
        """Whose sign-in a new sign-in becomes: the workspace connection, or — per_user — the
        person signing in. Refuses anything else (an explicit *subject* must agree)."""
        if is_per_user_manifest(manifest):
            person = valid_user_subject(actor_user_id)
            if person is None:
                raise McpOAuthError(
                    "each person signs in to this tool with their own account — sign in to Automailic first"
                )
            if subject is not None and subject != person:
                raise McpOAuthError("a person can only sign in with their own account")
            return person
        if subject not in (None, WORKSPACE_SUBJECT):
            raise McpOAuthConfigError("this tool is shared with the workspace; it has no per-person sign-in")
        return WORKSPACE_SUBJECT

    async def _record_error(self, tenant_id: str, server_id: str, message: str, *, subject: str = WORKSPACE_SUBJECT) -> None:
        changes: dict[str, Any] = {"error": _clip(message, 300)}
        if not await self.has_tokens(tenant_id, server_id, subject=subject):
            changes["status"] = "error"
        await self._update_status(tenant_id, server_id, subject=subject, **changes)

    async def _purge_pending(
        self,
        tenant_id: str,
        *,
        server_id: str | None = None,
        subject: str | None = None,
        keep: int | None = None,
        drop_all: bool = False,
    ) -> None:
        """Drop expired pending sign-ins (and, per server + subject, all but the newest *keep*;
        with *drop_all*, every pending sign-in of *server_id*)."""
        now = self._clock()
        live: list[tuple[float, str]] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix=STATE_KEY_PREFIX):
            raw = await self._persistence.get_config(tenant_id, key)
            if not isinstance(raw, dict) or float(raw.get("expires_at") or 0) <= now:
                await self._persistence.delete_config(tenant_id, key)
                continue
            if server_id is not None and raw.get("server_id") == server_id:
                if drop_all:
                    await self._persistence.delete_config(tenant_id, key)
                    continue
                if subject is None or (raw.get("subject") or WORKSPACE_SUBJECT) == subject:
                    live.append((float(raw.get("created_at") or 0), key))
        if keep is not None and len(live) > keep:
            for _, key in sorted(live)[: len(live) - keep]:
                await self._persistence.delete_config(tenant_id, key)

    async def _find_pending(self, digest: str) -> str | None:
        """The tenant holding a pending sign-in (the state never names its tenant)."""
        tenant = self._state_index.get(digest)
        if tenant is not None:
            if await self._persistence.get_config(tenant, state_key(digest)) is not None:
                return tenant
        for candidate in await self._persistence.list_tenants():
            if await self._persistence.get_config(candidate.id, state_key(digest)) is not None:
                return candidate.id
        return None

    async def complete_authorization(
        self,
        *,
        state: str | None,
        code: str | None,
        iss: str | None = None,
        error: str | None = None,
        error_description: str | None = None,
        session_user_id: str | None = None,
        session_tenant_id: str | None = None,
        require_session: bool = False,
    ) -> CallbackOutcome:
        """Finish a sign-in from the provider's redirect. Always returns an outcome (the
        callback page renders it); never raises for provider/state problems."""
        expired_message = "This sign-in link has expired or was already used. Start the sign-in again from Automailic."
        if not state or len(state) > 512:
            return CallbackOutcome(status="failed", error="invalid_state", message=expired_message)
        digest = hash_state(state)
        tenant_id = await self._find_pending(digest)
        if tenant_id is None:
            return CallbackOutcome(status="failed", error="invalid_state", message=expired_message)
        raw = await self._persistence.get_config(tenant_id, state_key(digest))
        # Single use: consumed before anything else can happen with it.
        await self._persistence.delete_config(tenant_id, state_key(digest))
        self._state_index.pop(digest, None)
        try:
            pending = PendingAuthorization.model_validate(raw)
        except ValidationError:
            return CallbackOutcome(status="failed", error="invalid_state", message=expired_message)
        if pending.tenant_id != tenant_id:
            return CallbackOutcome(status="failed", error="invalid_state", message=expired_message)
        try:
            manifest = await self._load_manifest(tenant_id, pending.server_id)
        except McpOAuthNotFoundError:
            return await self._record_attempt(
                tenant_id,
                pending,
                CallbackOutcome(
                    status="failed",
                    server_id=pending.server_id,
                    app_origin=pending.app_origin,
                    error="server_removed",
                    message="This MCP server was removed from Automailic while you were signing in.",
                ),
            )
        name = await self.display_name(tenant_id, manifest)
        outcome_base = {"server_id": manifest.id, "server_name": name, "app_origin": pending.app_origin}
        if pending.expires_at <= self._clock():
            return await self._fail(tenant_id, manifest, pending, "expired_state", "the sign-in took longer than 10 minutes", outcome_base)
        # The popup's session must be the user who started the sign-in (when sessions exist;
        # with sessions enforced, one is required). The state is already consumed either way.
        if require_session and session_user_id is None:
            return await self._fail(
                tenant_id, manifest, pending, "session_expired", "your Automailic session expired", outcome_base, session=True,
            )
        if session_user_id is not None and (
            session_tenant_id != pending.tenant_id
            or (pending.actor_user_id is not None and session_user_id != pending.actor_user_id)
        ):
            return await self._fail(
                tenant_id, manifest, pending, "session_mismatch",
                "the sign-in was started by a different Automailic user", outcome_base, session=True,
            )
        # Whose sign-in this is must still fit the server: a sign-in started before a switch
        # between shared and per-person connections lands nowhere (never in the other mode),
        # and a per-person sign-in only ever stores tokens for the person who started it.
        per_user = is_per_user_manifest(manifest)
        if per_user != (pending.subject != WORKSPACE_SUBJECT) or (
            per_user and (valid_user_subject(pending.subject) is None or pending.subject != pending.actor_user_id)
        ):
            return await self._fail(
                tenant_id, manifest, pending, "connection_changed",
                "this tool's sign-in settings changed while you were signing in", outcome_base, quiet=True,
            )
        if error:
            return await self._fail(tenant_id, manifest, pending, _clip(error, 80), error_description, outcome_base, provider=True)
        if not code or len(code) > 4096:
            return await self._fail(tenant_id, manifest, pending, "missing_code", "the provider didn't return an authorization code", outcome_base)
        # RFC 9207: the response must come from the issuer we sent the user to.
        if (iss is not None and not same_issuer(iss, pending.issuer)) or (iss is None and pending.iss_required):
            return await self._fail(
                tenant_id, manifest, pending, "issuer_mismatch",
                "the sign-in response came from an unexpected authorization server", outcome_base,
            )
        client_record = await self._client_for_tokens(tenant_id, manifest.id, pending)
        if client_record is None:
            return await self._fail(tenant_id, manifest, pending, "client_missing", CLIENT_FORGOTTEN_MESSAGE, outcome_base)
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending.redirect_uri,  # exactly the one used to authorize
            "code_verifier": pending.code_verifier,
            "resource": pending.resource,
        }
        try:
            token, payload = await self._token_request(
                pending.token_endpoint, data, client_record, allow_loopback=pending.allow_loopback
            )
        except TokenEndpointError as exc:
            if exc.error == "invalid_client":
                message = await self._client_rejected(tenant_id, manifest.id, pending)
                return await self._fail(tenant_id, manifest, pending, "invalid_client", message, outcome_base)
            return await self._fail(tenant_id, manifest, pending, exc.error or "token_error", exc.description or str(exc), outcome_base)
        except McpOAuthError as exc:
            return await self._fail(tenant_id, manifest, pending, "token_exchange_failed", str(exc), outcome_base)
        now = self._clock()
        account, account_source = await self._account_after_exchange(tenant_id, manifest.id, token, payload, pending, client_record)
        tokens = StoredTokens(
            subject=pending.subject,
            access_token=token.access_token,
            token_type=token.token_type,
            refresh_token=token.refresh_token,
            expires_at=now + int(token.expires_in) if token.expires_in is not None else None,
            scopes=_split_scopes(token.scope) or list(pending.scopes),
            obtained_at=now,
            client_id=client_record.client_id,
            client_source=pending.client_source,
            redirect_uri=pending.redirect_uri,
            issuer=pending.issuer,
            token_endpoint=pending.token_endpoint,
            revocation_endpoint=pending.revocation_endpoint,
            resource=pending.resource,
            allow_loopback=pending.allow_loopback,
            account=account,
        )
        await self._save_tokens(tenant_id, manifest.id, tokens)
        return await self._on_connected(tenant_id, manifest, tokens, pending, account_source=account_source)

    async def _fail(
        self,
        tenant_id: str,
        manifest: Any,
        pending: PendingAuthorization,
        error: str,
        description: str | None,
        base: dict[str, Any],
        *,
        provider: bool = False,
        session: bool = False,
        quiet: bool = False,
    ) -> CallbackOutcome:
        error = _clip(error, 80) or "sign_in_failed"
        description = _clip(description, 300) if description else None
        name = base.get("server_name") or manifest.id
        subject = pending.subject if pending.subject == WORKSPACE_SUBJECT or valid_user_subject(pending.subject) else None
        if session:
            # Not the server's fault: leave its status alone.
            message = (
                f"Your session expired — sign in again, then click Sign in to {name} again."
                if error == "session_expired"
                else f"You're signed in to Automailic as a different user than the one who started this — sign in as "
                f"that user, then click Sign in to {name} again."
            )
        elif quiet or subject is None:
            message = f"Signing in to {name} didn't complete: {description or error}. Start the sign-in again."
        elif provider and error == "access_denied":
            # The operator (or the provider) declined: keep the current status, note it.
            await self._update_status(tenant_id, manifest.id, subject=subject, error="sign-in was cancelled or declined")
            message = f"Signing in to {name} was cancelled."
        else:
            await self._record_error(
                tenant_id, manifest.id, f"sign-in failed: {error}" + (f" — {description}" if description else ""),
                subject=subject,
            )
            message = f"Signing in to {name} didn't complete: {description or error}."
        if pending.conversation_id:
            await self._append_event(
                tenant_id,
                pending.conversation_id,
                "mcp.oauth_failed",
                {"server_id": manifest.id, "server_name": name, "error": error, "error_description": description},
                wake=False,
            )
        logger.info("mcp oauth: sign-in for %s/%s failed (%s)", tenant_id, manifest.id, error)
        return await self._record_attempt(
            tenant_id, pending, CallbackOutcome(status="failed", error=error, message=message, session_problem=session, **base)
        )

    async def _on_connected(
        self,
        tenant_id: str,
        manifest: Any,
        tokens: StoredTokens,
        pending: PendingAuthorization | None,
        *,
        account_source: str | None = None,
    ) -> CallbackOutcome:
        subject = tokens.subject
        doc = await self.get_subject_status(tenant_id, manifest.id, subject)
        waiting = [conv for conv in doc.get("waiting") or [] if isinstance(conv, str)]
        generation = int(doc.get("generation") or 0) + 1
        doc = await self._update_status(
            tenant_id,
            manifest.id,
            subject=subject,
            status="connected",
            reason=None,
            error=None,
            signed_out=False,
            account=tokens.account,
            account_source=account_source if tokens.account else None,
            scopes=list(tokens.scopes),
            required_scopes=[],
            authorization_server=tokens.issuer,
            connected_at=_iso(self._clock()),
            generation=generation,
            waiting=[],
        )
        self.resolve_sign_in_alert(tenant_id, manifest.id, subject=subject)
        self._needed_alerted.discard((tenant_id, manifest.id, subject))
        if subject != WORKSPACE_SUBJECT:
            # A person connected: whatever server-level problem was recorded (discovery,
            # registration) is evidently gone for everyone.
            server_doc = await self.get_status(tenant_id, manifest.id)
            if server_doc.get("status") == "error" or server_doc.get("error"):
                await self._update_status(tenant_id, manifest.id, status=None, error=None)
        tool_count = 0
        refresh_error: str | None = None
        if self._setup_service is not None:
            try:
                # Discovery with the sign-in that just completed (tool schemas only).
                refresh_kwargs: dict[str, Any] = {} if subject == WORKSPACE_SUBJECT else {"subject": subject}
                refreshed = await self._setup_service.refresh_mcp_server(
                    tenant_id, manifest.id, actor="mcp.oauth", **refresh_kwargs
                )
                tool_count = len(refreshed.get("tool_ids") or [])
                if not refreshed.get("connected"):
                    refresh_error = str(refreshed.get("error") or refreshed.get("message") or "")
            except Exception as exc:  # noqa: BLE001 - the sign-in itself succeeded
                refresh_error = f"{type(exc).__name__}: {_clip(exc, 200)}"
                logger.warning("mcp oauth: tool discovery after sign-in failed for %s/%s", tenant_id, manifest.id)
        if refresh_error:
            await self._update_status(
                tenant_id, manifest.id, subject=subject,
                error=_clip(f"signed in, but listing tools failed: {refresh_error}", 300),
            )
        elif tokens.account is None and tool_count:
            # (c) no id_token / userinfo label: a read-only "who am I" tool, called once — as
            # the person who just signed in (their own account; stored in their status only).
            account = await self._whoami_account(tenant_id, manifest, subject=subject)
            if account:
                tokens = tokens.model_copy(update={"account": account})
                await self._save_tokens(tenant_id, manifest.id, tokens)
                await self._update_status(tenant_id, manifest.id, subject=subject, account=account, account_source="whoami")
        name = display_name_for(manifest, await self.get_status(tenant_id, manifest.id))
        conversations = list(dict.fromkeys([c for c in [pending.conversation_id if pending else None, *waiting] if c]))
        payload = {
            "server_id": manifest.id,
            "server_name": name,
            "account": tokens.account,
            "scopes": list(tokens.scopes),
            "tools": tool_count,
        }
        for conversation_id in conversations:
            if tool_count and self._setup_service is not None:
                await self._activate_server_skill(tenant_id, conversation_id, manifest.id)
            await self._append_event(tenant_id, conversation_id, "mcp.oauth_connected", payload, wake=True)
        logger.info("mcp oauth: %s/%s%s connected (%d tools)", tenant_id, manifest.id, _who(subject), tool_count)
        outcome = CallbackOutcome(
            status="connected",
            server_id=manifest.id,
            server_name=name,
            app_origin=pending.app_origin if pending else None,
            message=f"You're signed in to {name}" + (f" as {tokens.account}." if tokens.account else "."),
            account=tokens.account,
            tools=tool_count,
            scopes=list(tokens.scopes),
        )
        return await self._record_attempt(tenant_id, pending, outcome) if pending is not None else outcome

    # --- account identity (display only; never used for a decision) ---------------------

    async def _account_after_exchange(
        self,
        tenant_id: str,
        server_id: str,
        token: OAuthToken,
        payload: dict[str, Any],
        pending: PendingAuthorization,
        client_record: ClientRecord,
    ) -> tuple[str | None, str | None]:
        """(a) the token response (id_token claims, then provider account fields) →
        (b) the OIDC userinfo endpoint with the new access token. (c) — a whoami tool —
        runs after tool discovery (``_on_connected``)."""
        if isinstance(payload.get("id_token"), str):
            account, source = await self._account_from_id_token(
                payload["id_token"], issuer=pending.issuer, client_id=client_record.client_id,
                tenant_id=tenant_id, server_id=server_id, allow_loopback=pending.allow_loopback,
                expected_nonce=pending.nonce,
            )
            if account:
                return account, source
        account = _account_from_token_fields(payload)
        if account:
            return account, "token_response"
        doc = await self.get_status(tenant_id, server_id)
        discovery = doc.get("discovery") if isinstance(doc.get("discovery"), dict) else {}
        userinfo = discovery.get("userinfo_endpoint")
        if isinstance(userinfo, str) and userinfo:
            account = await self._userinfo_account(token.access_token, userinfo, allow_loopback=pending.allow_loopback)
            if account:
                return account, "userinfo"
        return None, None

    async def _account_from_id_token(
        self,
        id_token: str,
        *,
        issuer: str,
        client_id: str,
        tenant_id: str,
        server_id: str,
        allow_loopback: bool,
        expected_nonce: str | None = None,
    ) -> tuple[str | None, str | None]:
        parts = _jwt_parts(id_token)
        if parts is None:
            return None, None
        header, claims = parts
        if expected_nonce is not None and claims.get("nonce") != expected_nonce:
            logger.warning("mcp oauth: ignoring an id_token for %s/%s without the sign-in's nonce", tenant_id, server_id)
            return None, None
        doc = await self.get_status(tenant_id, server_id)
        discovery = doc.get("discovery") if isinstance(doc.get("discovery"), dict) else {}
        verified = await self._verify_id_token(
            id_token, header, issuer=issuer, client_id=client_id,
            jwks_uri=discovery.get("jwks_uri"), allow_loopback=allow_loopback,
        )
        if verified is False:
            logger.warning("mcp oauth: ignoring an id_token for %s/%s that failed verification", tenant_id, server_id)
            return None, None
        account = _account_from_claims(claims)
        return account, ("id_token_verified" if verified else "id_token") if account else None

    async def _verify_id_token(
        self,
        id_token: str,
        header: dict[str, Any],
        *,
        issuer: str,
        client_id: str,
        jwks_uri: Any,
        allow_loopback: bool,
    ) -> bool | None:
        """True: signature (provider JWKS), iss, aud and exp check out. False: it was
        checked and failed. None: can't check (no jwks_uri / PyJWT / a symmetric alg)."""
        alg = header.get("alg")
        if not isinstance(jwks_uri, str) or not jwks_uri or alg not in _ID_TOKEN_ALGS:
            return None
        try:
            import jwt  # noqa: PLC0415 - PyJWT (optional): the label works without it
        except ImportError:  # pragma: no cover
            return None
        try:
            async with self._http() as client:
                status, jwks = await self._get_json(client, jwks_uri, allow_loopback=allow_loopback)
        except McpOAuthError:
            return None
        keys = jwks.get("keys") if status == 200 and isinstance(jwks, dict) else None
        if not isinstance(keys, list):
            return None
        kid = header.get("kid")
        candidates = [key for key in keys if isinstance(key, dict) and (kid is None or key.get("kid") == kid)]
        if not candidates:
            return None
        for jwk in candidates:
            try:
                key = jwt.PyJWK(jwk, algorithm=alg).key
                claims = jwt.decode(
                    id_token, key=key, algorithms=[alg], audience=client_id, leeway=300,
                    options={"verify_iss": False, "require": ["exp", "iss", "aud"]},
                )
            except Exception:  # noqa: BLE001 - PyJWT errors, unusable keys: try the next key
                continue
            return same_issuer(str(claims.get("iss") or ""), issuer)
        return False

    async def _userinfo_account(self, access_token: str, url: str, *, allow_loopback: bool) -> str | None:
        """(b) OIDC userinfo (the endpoint is on the authorization server's own host)."""
        try:
            checked = await self._check(url, allow_loopback=allow_loopback, label="userinfo endpoint")
            async with self._http() as client:
                async with client.stream(
                    "GET", checked, headers={"Accept": "application/json", "Authorization": f"Bearer {access_token}"}
                ) as response:
                    if response.status_code != 200:
                        return None
                    body = await _read_limited(response, MAX_METADATA_BYTES)
            return account_from_profile(json.loads(body))
        except (McpOAuthError, httpx.HTTPError, ValueError):
            return None

    async def _whoami_account(self, tenant_id: str, manifest: Any, *, subject: str = WORKSPACE_SUBJECT) -> str | None:
        """(c) Call a READ-ONLY whoami / get_me / me / get_current_user / current_user tool
        that takes no required arguments — once, with *subject*'s own sign-in — and read
        email / name / login."""
        registry = getattr(self._setup_service, "_tool_registry", None)
        if registry is None:
            return None
        candidates = {definition.name.split(".", 1)[-1]: definition for definition in registry.list_tools(tenant_id)
                      if f"mcp_server:{manifest.id}" in definition.tags}
        tool = next((candidates[name] for name in WHOAMI_TOOL_NAMES if name in candidates), None)
        if tool is None or tool.annotations.get("readOnlyHint") is not True:
            return None
        if (tool.parameters or {}).get("required"):
            return None
        mcp_tool = next((tag.split(":", 1)[1] for tag in tool.tags if tag.startswith("mcp_tool:")), None)
        if not mcp_tool:
            return None
        from automailic.mcp_runtime import call_session_tool, extract_tool_output, open_mcp_session  # noqa: PLC0415

        try:
            secrets_map = await self._setup_service._resolve_mcp_secrets(tenant_id, manifest)
            auth = self.http_auth(tenant_id, manifest, subject=subject)
            async with open_mcp_session(
                manifest, secret_resolver=secrets_map.get, **({"auth": auth} if auth is not None else {})
            ) as session:
                result = await call_session_tool(session, mcp_tool, {}, timeout=15)
            output = await extract_tool_output(result, tool_name=mcp_tool)
        except Exception:  # noqa: BLE001 - a best-effort label
            logger.info("mcp oauth: the %s tool of %s/%s gave no account label", mcp_tool, tenant_id, manifest.id)
            return None
        if output.is_error:
            return None
        return account_from_profile(output.content)

    async def _activate_server_skill(self, tenant_id: str, conversation_id: str, server_id: str) -> None:
        skill_id = f"mcp.{server_id}"
        try:
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            if skill_id in (conversation.active_skills or []):
                return
            await self._setup_service.activate_skill(tenant_id, conversation_id, skill_id, actor="mcp.oauth")
        except Exception:  # noqa: BLE001 - the agent can still activate it itself
            logger.debug("mcp oauth: could not activate %s in %s", skill_id, conversation_id, exc_info=True)

    async def _append_event(
        self, tenant_id: str, conversation_id: str, event_type: str, payload: dict[str, Any], *, wake: bool
    ) -> bool:
        from automailic.events import EventSource, EventType, create_event  # noqa: PLC0415

        try:
            await self._persistence.get_conversation(tenant_id, conversation_id)
            await self._conversation_manager.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType(event_type),
                    EventSource(kind="system", identity="mcp.oauth"),
                    payload,
                ),
                dispatch_wake=wake,
            )
            return True
        except Exception:  # noqa: BLE001 - a missing/archived conversation must not break the flow
            logger.warning("mcp oauth: could not append %s to %s/%s", event_type, tenant_id, conversation_id, exc_info=True)
            return False

    # --- sign-in required (tool calls, refresh, the agent tool) -------------------------

    # --- names shown to people (docs/mcp-oauth.md "Friendly names") --------------------

    async def display_name(self, tenant_id: str, manifest: Any) -> str:
        return display_name_for(manifest, await self.get_status(tenant_id, manifest.id))

    def cached_display_name(self, tenant_id: str, manifest: Any) -> str:
        """Sync variant (tools.list): the last status doc this process saw."""
        return display_name_for(manifest, self._status_cache.get((tenant_id, manifest.id)))

    @staticmethod
    def provider_host_for(doc: dict[str, Any] | None, manifest: Any = None) -> str | None:
        """Where the operator approves access: the authorization endpoint's host[:port]."""
        doc = doc or {}
        discovery = doc.get("discovery") if isinstance(doc.get("discovery"), dict) else {}
        configured = manifest.auth.authorization_server if manifest is not None and getattr(manifest, "auth", None) else None
        for url in (discovery.get("authorization_endpoint"), discovery.get("issuer"), doc.get("authorization_server"), configured):
            host = host_port(url) if isinstance(url, str) else None
            if host:
                return host
        return None

    # --- sign-in required (tool calls, refresh, the agent tool) -------------------------

    def sign_in_message(self, manifest: Any, exc: McpSignInRequired, *, conversation: bool, name: str | None = None) -> str:
        name = name or self.cached_display_name(getattr(manifest, "tenant_id", "") or "", manifest)
        where = " in this conversation" if conversation else ""
        wait = " You'll be woken when it's connected — tell the user and don't retry until then."
        if exc.subject != WORKSPACE_SUBJECT or is_per_user_manifest(manifest):
            # Per-person connection: only the person this conversation belongs to can fix it.
            if valid_user_subject(exc.subject) is None:
                return (
                    f"{name} works with each person's own sign-in, and this conversation doesn't belong to "
                    "anyone who can sign in (for example a shared mailbox), so its tools can't be used here. "
                    "Tell the user and carry on without it."
                )
            if exc.reason == "insufficient_scope":
                scopes = ", ".join(exc.missing or exc.scopes) or "more permissions"
                what = f"{name} needs extra permission for this ({scopes}): the person this conversation belongs to has to sign in again with their own account and grant it"
            elif exc.reason == "expired":
                what = f"The sign-in to {name} for the person this conversation belongs to expired: they have to sign in again with their own account"
            else:
                what = f"{name} isn't connected for the person this conversation belongs to: they have to sign in with their own account"
            return f"{what} (a 'Sign in to {name}' prompt is shown{where}).{wait}"
        if exc.reason == "insufficient_scope":
            scopes = ", ".join(exc.missing or exc.scopes) or "more permissions"
            return (
                f"{name} needs extra permission for this ({scopes}). I've asked the operator to sign in "
                f"again and grant it (a 'Sign in to {name}' prompt is shown{where}).{wait}"
            )
        if exc.reason == "expired":
            return (
                f"{name} needs you to sign in again — the connection expired and couldn't be renewed. "
                f"I've asked the operator to reconnect it (a 'Sign in to {name}' prompt is shown{where}).{wait}"
            )
        return (
            f"{name} isn't connected yet — the operator needs to sign in to it. I've asked them to "
            f"(a 'Sign in to {name}' prompt is shown{where}).{wait}"
        )

    async def handle_sign_in_required(
        self,
        tenant_id: str,
        manifest: Any,
        exc: McpSignInRequired,
        *,
        conversation_id: str | None = None,
        prompt: bool = True,
    ) -> str:
        """Surface a sign-in need: a Domain 13 alert (``Finish connecting <name>``, or
        ``Reconnect <name>`` when it expired) and — with *prompt* — a Sign in card
        (``mcp.oauth_required``) in the conversation that hit it. Returns the model's message.

        A per-user connection (``exc.subject`` is a person) alerts only that person and puts
        the card up for them; with no person to act for (a shared mailbox) nothing is raised."""
        subject = exc.subject
        server_doc = await self.get_status(tenant_id, manifest.id)
        name = display_name_for(manifest, server_doc)
        per_user = subject != WORKSPACE_SUBJECT or is_per_user_manifest(manifest)
        if per_user and valid_user_subject(subject) is None:
            return self.sign_in_message(manifest, exc, conversation=False, name=name)
        doc = await self.get_subject_status(tenant_id, manifest.id, subject)
        if not (exc.reason == "not_connected" and doc.get("signed_out")):
            # (A connection someone deliberately signed out of doesn't nag until asked.)
            self.ensure_sign_in_alert(
                tenant_id, manifest, exc.reason, name=name,
                provider_host=self.provider_host_for(server_doc, manifest), conversation_id=conversation_id,
                subject=subject,
            )
        if conversation_id and prompt:
            await self.prompt_sign_in(tenant_id, manifest, conversation_id, exc.reason, scopes=exc.scopes, subject=subject)
        return self.sign_in_message(manifest, exc, conversation=bool(conversation_id and prompt), name=name)

    async def prompt_sign_in(
        self,
        tenant_id: str,
        manifest: Any,
        conversation_id: str,
        reason: SignInReason,
        *,
        scopes: list[str] | None = None,
        force: bool = False,
        group_id: str | None = None,
        subject: str = WORKSPACE_SUBJECT,
    ) -> bool:
        """Append ``mcp.oauth_required`` (once per conversation/reason/connection unless
        *force*) and remember the conversation so it is woken when the connection completes.
        Cards requested together by one ``mcp.sign_in`` call share a ``group_id``. A per-user
        card names whose sign-in it is (``connection``/``user_id``): only they can finish it."""
        server_doc = await self.get_status(tenant_id, manifest.id)
        doc = await self.get_subject_status(tenant_id, manifest.id, subject)
        generation = int(doc.get("generation") or 0)
        marker: tuple[str, str, str, str, int] | tuple[str, str, str, str, int, str] = (
            (tenant_id, conversation_id, manifest.id, reason, generation)
            if subject == WORKSPACE_SUBJECT
            else (tenant_id, conversation_id, manifest.id, reason, generation, subject)
        )
        waiting = [conv for conv in doc.get("waiting") or [] if isinstance(conv, str)]
        if conversation_id not in waiting:
            waiting = [*waiting, conversation_id][-MAX_WAITING_CONVERSATIONS:]
            doc = await self._update_status(tenant_id, manifest.id, subject=subject, waiting=waiting)
            if subject == WORKSPACE_SUBJECT:
                server_doc = doc
        if marker in self._prompted and not force:
            return False
        discovery = server_doc.get("discovery") if isinstance(server_doc.get("discovery"), dict) else {}
        authorization_server = discovery.get("issuer") or (manifest.auth.authorization_server if manifest.auth else None)
        payload: dict[str, Any] = {
            "server_id": manifest.id,
            "server_name": display_name_for(manifest, server_doc),
            "reason": reason,
            "scopes": list(scopes) if scopes else (list(doc.get("required_scopes") or []) or None),
            "authorization_server": authorization_server,
            "provider_host": self.provider_host_for(server_doc, manifest),
            "group_id": group_id,
        }
        if subject != WORKSPACE_SUBJECT:
            payload.update(connection=CONNECTION_PER_USER, user_id=subject)
        appended = await self._append_event(tenant_id, conversation_id, "mcp.oauth_required", payload, wake=False)
        if appended:
            self._prompted.add(marker)
        return appended

    def ensure_sign_in_alert(
        self,
        tenant_id: str,
        manifest: Any,
        reason: SignInReason,
        *,
        name: str,
        provider_host: str | None = None,
        conversation_id: str | None = None,
        subject: str = WORKSPACE_SUBJECT,
    ) -> None:
        """One sign-in alert per workspace connection (dedup ``mcp_oauth:<server_id>``, to the
        operators) and one per person for a per-user connection (dedup
        ``mcp_oauth:<server_id>:user:<user_id>``, to that person only): ``Finish connecting
        <name>`` (info) while it waits for a sign-in, ``Reconnect <name>`` (warning) when an
        existing connection can't be renewed. Resolved on connect, sign-out or unregister."""
        try:
            from automailic.alerts import AlertSeverity, AlertSource, AudienceSpec  # noqa: PLC0415

            per_user = subject != WORKSPACE_SUBJECT
            if per_user and valid_user_subject(subject) is None:
                return
            expired = reason == "expired"
            own = " with your own account" if per_user else ""
            if expired:
                why = f"Your sign-in to {name} expired and couldn't be renewed. Sign in again{own} to keep its tools working." if per_user else (
                    f"The sign-in to {name} expired and couldn't be renewed. Sign in again to keep its tools working."
                )
            elif reason == "insufficient_scope":
                why = f"{name} needs more access for what was asked. Sign in again{own} to grant it."
            elif per_user:
                why = f"Your assistant needed {name}, but you haven't connected it yet. Sign in{own} to start using its tools."
            else:
                why = f"{name} is added but not signed in yet. Sign in to start using its tools."
            action: dict[str, Any] = {"kind": "mcp_sign_in", "server_id": manifest.id, "server_name": name}
            if provider_host:
                action["provider_host"] = provider_host
            if per_user:
                action["connection"] = CONNECTION_PER_USER
            self._alerts().ensure_alert(
                tenant_id=tenant_id,
                dedup_key=alert_dedup_key(manifest.id, subject),
                audience=AudienceSpec(kind="user", ref=subject) if per_user else AudienceSpec(kind="role", ref="operator"),
                severity=AlertSeverity.WARNING if expired else AlertSeverity.INFO,
                category="connection",
                source=AlertSource(kind="mcp_oauth", conversation_id=conversation_id),
                title=(f"Reconnect {name}" if expired else f"Finish connecting {name}")[:200],
                reason=why,
                metadata={"action": action},
            )
        except Exception:  # noqa: BLE001 - alerting must never break a tool call
            logger.warning("mcp oauth: could not raise the sign-in alert for %s/%s", tenant_id, manifest.id, exc_info=True)

    def ensure_reconnect_alert(self, tenant_id: str, manifest: Any, *, conversation_id: str | None = None) -> None:
        """Back-compat: the expired-connection alert."""
        self.ensure_sign_in_alert(
            tenant_id, manifest, "expired",
            name=display_name_for(manifest, self._status_cache.get((tenant_id, manifest.id))),
            provider_host=self.provider_host_for(self._status_cache.get((tenant_id, manifest.id)), manifest),
            conversation_id=conversation_id,
        )

    def resolve_reconnect_alert(self, tenant_id: str, server_id: str, *, subject: str | None = WORKSPACE_SUBJECT) -> None:
        """Resolve a sign-in alert (Finish connecting / Reconnect): the workspace one, one
        person's (*subject*), or — ``subject=None`` — every alert of the server."""
        try:
            store = self._alerts()
            workspace_key = alert_dedup_key(server_id)
            user_prefix = f"{workspace_key}:user:"
            for record in store.list(tenant_id):
                key = record.dedup_key or ""
                if subject is None:
                    hit = key == workspace_key or key.startswith(user_prefix)
                else:
                    hit = key == alert_dedup_key(server_id, subject)
                if hit:
                    store.resolve(tenant_id, record.id)
        except Exception:  # noqa: BLE001
            logger.debug("mcp oauth: could not resolve the sign-in alert", exc_info=True)

    def resolve_sign_in_alert(self, tenant_id: str, server_id: str, *, subject: str | None = WORKSPACE_SUBJECT) -> None:
        self.resolve_reconnect_alert(tenant_id, server_id, subject=subject)

    async def note_needed(
        self, tenant_id: str, manifest: Any, subject: str | None, *, conversation_id: str | None = None
    ) -> bool:
        """A person's conversation wanted a per-user server they can't use (its tools were
        hidden from that run): raise *their* alert — "Finish connecting", or "Reconnect" when
        their sign-in expired — once per process until they connect, and never after they
        deliberately signed out. Nobody else hears about it. Returns whether it was raised."""
        person = valid_user_subject(subject)
        if person is None or not is_per_user_manifest(manifest):
            return False
        marker = (tenant_id, manifest.id, person)
        if marker in self._needed_alerted:
            return False
        doc = await self.get_subject_status(tenant_id, manifest.id, person)
        if doc.get("signed_out"):
            return False
        self._needed_alerted.add(marker)
        tokens = await self.load_tokens(tenant_id, manifest.id, subject=person)
        reason: SignInReason = "expired" if doc.get("status") == "expired" or tokens is not None else "not_connected"
        server_doc = await self.get_status(tenant_id, manifest.id)
        self.ensure_sign_in_alert(
            tenant_id, manifest, reason,
            name=display_name_for(manifest, server_doc), provider_host=self.provider_host_for(server_doc, manifest),
            conversation_id=conversation_id, subject=person,
        )
        return True

    async def request_sign_in(
        self,
        tenant_id: str,
        server_id: str,
        conversation_id: str | None,
        *,
        force: bool = False,
        group_id: str | None = None,
    ) -> dict[str, Any]:
        """The ``mcp.sign_in`` tool, for one server: a Sign in card in the conversation (and
        the connection's sign-in alert). Returns ``{status, server_id, server_name, …}``.

        For a per-user server the card is for the person who owns the conversation."""
        manifest = await self._load_manifest(tenant_id, server_id)
        if not is_oauth_manifest(manifest):
            from automailic.setup.models import McpTransport  # noqa: PLC0415

            if manifest.transport == McpTransport.STDIO:
                return {
                    "status": "not_applicable",
                    "server_id": manifest.id,
                    "server_name": await self.display_name(tenant_id, manifest),
                    "message": "This server runs locally and has no sign-in.",
                }
            # Not known to use OAuth yet: only ask for a sign-in if it actually demands one.
            challenge = await self.detect_challenge(manifest)
            if challenge is None:
                return {
                    "status": "not_applicable",
                    "server_id": manifest.id,
                    "server_name": await self.display_name(tenant_id, manifest),
                    "message": "This server didn't ask for a sign-in (no 401 + WWW-Authenticate: Bearer); use mcp.refresh.",
                }
            manifest = await self.mark_oauth(tenant_id, manifest, challenge)
            await self.discover_quietly(tenant_id, manifest)
        subject = await self.subject_for_call(tenant_id, manifest, conversation_id=conversation_id)
        server_doc = await self.get_status(tenant_id, server_id)
        name = display_name_for(manifest, server_doc)
        provider = self.provider_host_for(server_doc, manifest)
        if subject is None:
            return {
                "status": "not_applicable",
                "server_id": manifest.id,
                "server_name": name,
                "connection": CONNECTION_PER_USER,
                "message": (
                    f"{name} works with each person's own sign-in, and this conversation doesn't belong to "
                    "anyone who can sign in (for example a shared mailbox)."
                ),
            }
        summary = await self.auth_summary(tenant_id, manifest, subject=subject)
        doc = await self.get_subject_status(tenant_id, server_id, subject)
        per_user = subject != WORKSPACE_SUBJECT
        extra: dict[str, Any] = {"connection": CONNECTION_PER_USER} if per_user else {}
        if summary.get("status") == "connected" and not force:
            return {
                "status": "already_connected",
                "server_id": manifest.id,
                "server_name": name,
                "account": summary.get("account"),
                **extra,
                "message": "Already connected — no sign-in needed. Pass force=true to sign in again (e.g. another account).",
            }
        if summary.get("status") == "expired":
            reason: SignInReason = "expired"
        elif doc.get("reason") == "insufficient_scope" and summary.get("status") == "needs_sign_in":
            reason = "insufficient_scope"
        else:
            reason = "not_connected"
        if doc.get("signed_out"):
            await self._update_status(tenant_id, server_id, subject=subject, signed_out=False)  # asked for again
        if summary.get("status") != "connected":
            self.ensure_sign_in_alert(
                tenant_id, manifest, reason, name=name, provider_host=provider,
                conversation_id=conversation_id, subject=subject,
            )
        if conversation_id:
            await self.prompt_sign_in(
                tenant_id, manifest, conversation_id, reason, force=True, group_id=group_id, subject=subject
            )
        result: dict[str, Any] = {
            "status": "sign_in_requested", "server_id": manifest.id, "server_name": name, "reason": reason, **extra
        }
        if provider:
            result["provider_host"] = provider
        return result

    async def pending_sign_in_ids(self, tenant_id: str, *, subject: str | None = None) -> list[str]:
        """The tenant's OAuth servers waiting for a sign-in (needs_sign_in / expired), except
        ones deliberately signed out of. Per-user servers count only for *subject* (the person
        a conversation belongs to) — never "everyone"."""
        if self._setup_service is None:
            return []
        person = valid_user_subject(subject)
        pending: list[str] = []
        for manifest in await self._setup_service.list_mcp_servers(tenant_id):
            if not (is_oauth_manifest(manifest) and manifest.enabled):
                continue
            if is_per_user_manifest(manifest):
                if person is None:
                    continue
                status = (await self.auth_summary(tenant_id, manifest, subject=person)).get("status")
                doc = await self.get_subject_status(tenant_id, manifest.id, person)
            else:
                status = (await self.auth_summary(tenant_id, manifest)).get("status")
                doc = await self.get_status(tenant_id, manifest.id)
            if status in ("needs_sign_in", "expired") and not doc.get("signed_out"):
                pending.append(manifest.id)
        return pending

    # --- disconnect / forget -------------------------------------------------------------

    async def _revoke(self, tenant_id: str, server_id: str, tokens: StoredTokens) -> bool:
        """RFC 7009, best effort: refresh token first (kills the grant), then the access token."""
        if not tokens.revocation_endpoint:
            return False
        client = await self._client_for_tokens(tenant_id, server_id, tokens)
        if client is None:
            return False
        revoked = False
        for value, hint in ((tokens.refresh_token, "refresh_token"), (tokens.access_token, "access_token")):
            if not value:
                continue
            try:
                url = await self._check(tokens.revocation_endpoint, allow_loopback=tokens.allow_loopback, label="revocation endpoint")
                form, headers = _client_auth({"token": value, "token_type_hint": hint}, client)
                async with self._http() as http:
                    response = await http.post(url, data=form, headers={"Accept": "application/json", **headers})
                revoked = revoked or response.status_code == 200
            except Exception:  # noqa: BLE001 - best effort
                logger.info("mcp oauth: token revocation for %s/%s failed", tenant_id, server_id)
        return revoked

    async def disconnect(
        self, tenant_id: str, server_id: str, *, subject: str = WORKSPACE_SUBJECT, deliberate: bool = True
    ) -> dict[str, Any]:
        """Sign out: revoke (best effort) and delete the tokens → ``{"status": "needs_sign_in"}``.

        *subject*: the workspace connection, or one person's own connection to a per-user
        server (nobody else's is touched). *deliberate* (the person themself signed out): no
        "Finish connecting" nag until they ask again; an admin removing someone's sign-in
        passes False, so that person is still told when their assistant needs it."""
        per_user = subject != WORKSPACE_SUBJECT
        if per_user and valid_user_subject(subject) is None:
            raise McpOAuthError("no such person to sign out")
        tokens = await self.load_tokens(tenant_id, server_id, subject=subject, fresh=True)
        revoked = False
        if tokens is not None:
            revoked = await self._revoke(tenant_id, server_id, tokens)
        await self._delete_tokens(tenant_id, server_id, subject)
        await self._update_status(
            tenant_id,
            server_id,
            subject=subject,
            status="needs_sign_in",
            reason="not_connected",
            account=None,
            account_source=None,
            scopes=[],
            required_scopes=[],
            error=None,
            waiting=[],
            signed_out=deliberate,  # deliberate: no "Finish connecting" nag until asked again
            connected_at=None,
            last_checked_at=None,
            next_check_at=None,
        )
        self.resolve_sign_in_alert(tenant_id, server_id, subject=subject)
        self._needed_alerted.discard((tenant_id, server_id, subject))
        if self._setup_service is not None:
            if per_user:
                # Only this person's warm sessions; everyone else keeps theirs (and the tools).
                await self._setup_service.close_mcp_sessions(tenant_id, server_id, subject=subject)
            else:
                await self._setup_service.close_mcp_sessions(tenant_id, server_id)
                await self._setup_service.set_mcp_tools_available(tenant_id, server_id, False)
        logger.info("mcp oauth: signed out of %s/%s%s (revoked=%s)", tenant_id, server_id, _who(subject), revoked)
        return {"status": "needs_sign_in"}

    async def disconnect_all_users(self, tenant_id: str, server_id: str) -> int:
        """Remove every person's sign-in to a per-user server (e.g. an advisor left): revoke
        (best effort) and delete each one. Returns how many were removed."""
        removed = 0
        for person in await self.token_subjects(tenant_id, server_id):
            await self.disconnect(tenant_id, server_id, subject=person, deliberate=False)
            removed += 1
        # People who never signed in keep no nag either: their alerts go too.
        self.resolve_sign_in_alert(tenant_id, server_id, subject=None)
        self._needed_alerted = {m for m in self._needed_alerted if not (m[0] == tenant_id and m[1] == server_id)}
        return removed

    async def switch_connection_mode(self, tenant_id: str, server_id: str, new_mode: ConnectionMode) -> dict[str, Any]:
        """Token hygiene for a switch between shared and per-person connections (the manifest
        change itself is the setup service's). Never moves a token between modes:

        * workspace → per_user: the shared sign-in is revoked (best effort) and deleted — it
          was one person's account acting for everyone; each person now signs in themselves.
        * per_user → workspace: every person's sign-in is revoked and deleted; a person's
          token never becomes the shared one. Someone who may manage shared connections signs
          in again for the workspace.

        Sign-ins still in progress are cancelled (the callback also refuses a mode mismatch).
        Returns ``{"revoked_workspace": bool, "removed_user_connections": int}``."""
        removed_users = 0
        revoked_workspace = False
        if new_mode == CONNECTION_PER_USER:
            tokens = await self.load_tokens(tenant_id, server_id, fresh=True)
            if tokens is not None:
                await self._revoke(tenant_id, server_id, tokens)
                revoked_workspace = True
            await self._delete_tokens(tenant_id, server_id)
            doc = await self.get_status(tenant_id, server_id)
            # The shared connection's own state goes; server facts (discovery, name) stay.
            for key in ("status", "reason", "error", "account", "account_source", "scopes", "required_scopes",
                        "authorization_server", "connected_at", "waiting", "signed_out", "last_checked_at",
                        "next_check_at", "token"):
                doc.pop(key, None)
            doc["updated_at"] = _iso(self._clock())
            await self._persistence.set_config(tenant_id, status_key(server_id), doc)
            self._status_cache[(tenant_id, server_id)] = doc
            self.resolve_sign_in_alert(tenant_id, server_id)
        else:
            for person in await self.token_subjects(tenant_id, server_id):
                tokens = await self.load_tokens(tenant_id, server_id, subject=person, fresh=True)
                if tokens is not None:
                    await self._revoke(tenant_id, server_id, tokens)
                await self._delete_tokens(tenant_id, server_id, person)
                removed_users += 1
            for key in await self._persistence.list_config_keys(tenant_id, prefix=user_status_prefix(server_id)):
                await self._persistence.delete_config(tenant_id, key)
            self.resolve_sign_in_alert(tenant_id, server_id, subject=None)
            self._needed_alerted = {m for m in self._needed_alerted if not (m[0] == tenant_id and m[1] == server_id)}
            doc = await self.get_status(tenant_id, server_id)
            if not await self.has_tokens(tenant_id, server_id) and doc.get("status") != "error":
                await self._update_status(tenant_id, server_id, status="needs_sign_in", reason="not_connected")
        await self._purge_pending(tenant_id, server_id=server_id, drop_all=True)
        for cache_key in [k for k in self._token_cache if k[0] == tenant_id and k[1] == server_id]:
            self._token_cache.pop(cache_key, None)
        logger.info(
            "mcp oauth: %s/%s is now %s (shared sign-in revoked=%s, personal sign-ins removed=%d)",
            tenant_id, server_id, new_mode, revoked_workspace, removed_users,
        )
        return {"revoked_workspace": revoked_workspace, "removed_user_connections": removed_users}

    async def forget_server(self, tenant_id: str, server_id: str, *, revoke: bool = True) -> None:
        """Server unregistered: revoke and delete every OAuth record it had (the workspace
        connection and every person's)."""
        if revoke:
            for holder in [WORKSPACE_SUBJECT, *await self.token_subjects(tenant_id, server_id)]:
                tokens = await self.load_tokens(tenant_id, server_id, subject=holder, fresh=True)
                if tokens is not None:
                    await self._revoke(tenant_id, server_id, tokens)
        for key in await self._persistence.list_config_keys(tenant_id, prefix=f"{SECRET_KEY_PREFIX}{server_id}."):
            await self._persistence.delete_config(tenant_id, key)
        await self._persistence.delete_config(tenant_id, status_key(server_id))
        for key in await self._persistence.list_config_keys(tenant_id, prefix=user_status_prefix(server_id)):
            await self._persistence.delete_config(tenant_id, key)
        for key in await self._persistence.list_config_keys(tenant_id, prefix=STATE_KEY_PREFIX):
            raw = await self._persistence.get_config(tenant_id, key)
            if not isinstance(raw, dict) or raw.get("server_id") == server_id:
                await self._persistence.delete_config(tenant_id, key)
        self._status_cache.pop((tenant_id, server_id), None)
        for cache_key in [k for k in self._token_cache if k[0] == tenant_id and k[1] == server_id]:
            self._token_cache.pop(cache_key, None)
        self._needed_alerted = {m for m in self._needed_alerted if not (m[0] == tenant_id and m[1] == server_id)}
        self.resolve_sign_in_alert(tenant_id, server_id, subject=None)

    # --- background connection checks (app lifespan) -------------------------------------

    @staticmethod
    def check_interval_s() -> float:
        """``AUTOMAILIC_MCP_OAUTH_CHECK_INTERVAL_SECONDS`` (default 6 h; ≤ 0 disables)."""
        raw = os.environ.get(CHECK_INTERVAL_ENV)
        try:
            return float(raw) if raw not in (None, "") else DEFAULT_CHECK_INTERVAL_S
        except ValueError:
            return DEFAULT_CHECK_INTERVAL_S

    async def check_server(
        self, tenant_id: str, manifest: Any, *, next_check_in: float, subject: str = WORKSPACE_SUBJECT
    ) -> str:
        """Check one connection (the workspace's, or one person's): refresh now if the access
        token would expire before the next check (+ margin). A dead grant → the expired path
        (Reconnect alert — to that person only, for a per-user connection) before work hits
        it; a provider hiccup → error recorded, tokens kept, retried next time. Returns
        ``ok`` | ``refreshed`` | ``expired`` | ``error`` | ``not_connected``."""
        now = self._clock()
        next_check = now + next_check_in
        tokens = await self.load_tokens(tenant_id, manifest.id, subject=subject, fresh=True)
        if tokens is None:
            return "not_connected"
        outcome = "ok"
        horizon = next_check + CHECK_MARGIN_S
        if tokens.expires_at is not None and tokens.expires_at <= horizon:
            if tokens.refresh_token:
                try:
                    await self._refresh(tenant_id, manifest.id, subject=subject, refresh_before=horizon)
                    outcome = "refreshed"
                except McpSignInRequired as exc:
                    await self.handle_sign_in_required(tenant_id, manifest, exc)
                    outcome = "expired"
                except McpOAuthError:
                    outcome = "error"  # _refresh recorded it; the tokens are kept
            elif tokens.expires_at <= now:
                await self.mark_expired(
                    tenant_id, manifest.id, "the access token expired and there is no refresh token", subject=subject
                )
                await self.handle_sign_in_required(
                    tenant_id, manifest, McpSignInRequired(manifest.id, "expired", subject=subject)
                )
                outcome = "expired"
        await self._update_status(
            tenant_id,
            manifest.id,
            subject=subject,
            last_checked_at=_iso(now),
            next_check_at=None if outcome == "expired" else _iso(next_check),
        )
        return outcome

    async def check_connections(self, *, next_check_in: float | None = None) -> dict[str, dict[str, str]]:
        """One pass over every tenant's OAuth servers → ``{tenant: {server_id: outcome}}``
        (a per-user server's people as ``{"<server_id>@<user_id>": outcome}``: every person
        holding a stored sign-in is checked)."""
        interval = next_check_in if next_check_in is not None else self.check_interval_s()
        results: dict[str, dict[str, str]] = {}
        if self._setup_service is None:
            return results
        for tenant in await self._persistence.list_tenants():
            for manifest in await self._setup_service.list_mcp_servers(tenant.id):
                if not is_oauth_manifest(manifest) or not manifest.enabled:
                    continue
                if is_per_user_manifest(manifest):
                    try:
                        holders = await self.token_subjects(tenant.id, manifest.id)
                    except Exception:  # noqa: BLE001 - one server must not stop the pass
                        logger.exception("mcp oauth: listing sign-ins of %s/%s failed", tenant.id, manifest.id)
                        continue
                else:
                    holders = [WORKSPACE_SUBJECT]
                for holder in holders:
                    try:
                        outcome = await self.check_server(tenant.id, manifest, next_check_in=interval, subject=holder)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - one connection must not stop the pass
                        logger.exception("mcp oauth: checking %s/%s%s failed", tenant.id, manifest.id, _who(holder))
                        outcome = "error"
                    key = manifest.id if holder == WORKSPACE_SUBJECT else f"{manifest.id}@{holder}"
                    results.setdefault(tenant.id, {})[key] = outcome
        return results

    async def run_background_checks(
        self,
        *,
        interval_s: float | None = None,
        first_delay_s: float = FIRST_CHECK_DELAY_S,
        jitter: float = CHECK_JITTER,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        max_passes: int | None = None,
    ) -> None:
        """The app-lifespan loop: a first pass ~60 s after startup, then one every interval
        (± jitter). Cancel it at shutdown; *sleep* / *rng* / *max_passes* are for tests."""
        interval = interval_s if interval_s is not None else self.check_interval_s()
        if interval <= 0:
            return
        await sleep(first_delay_s)
        passes = 0
        while True:
            delay = max(1.0, interval * (1.0 + jitter * (2.0 * rng() - 1.0)))
            try:
                results = await self.check_connections(next_check_in=delay)
                checked = sum(len(servers) for servers in results.values())
                if checked:
                    logger.info("mcp oauth: checked %d connection(s): %s", checked, results)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must survive a bad pass
                logger.exception("mcp oauth: background connection check failed")
            passes += 1
            if max_passes is not None and passes >= max_passes:
                return
            await sleep(delay)

    # --- 401 detection for servers not yet marked OAuth ----------------------------------

    async def detect_challenge(
        self, manifest: Any, exc: BaseException | None = None, *, probe: bool = True
    ) -> dict[str, str] | None:
        """If connecting failed with 401 + ``WWW-Authenticate: Bearer`` (from the error
        chain, else — with *probe* — one unauthenticated request), return the challenge."""
        for item in iter_exception_chain(exc):
            response = getattr(item, "response", None)
            if isinstance(response, httpx.Response) and response.status_code == 401:
                challenge = parse_bearer_challenge(response.headers.get("www-authenticate"))
                if challenge is not None:
                    return challenge
        if not probe:
            return None
        url = mcp_server_url(manifest)
        if not url.startswith(("http://", "https://")):
            return None
        try:
            async with self._http() as client:
                status, challenge = await self._probe(client, url, manifest.transport)
        except McpOAuthError:
            return None
        return challenge if status == 401 else None


# ---------------------------------------------------------------------------
# CLI sign-in (RFC 8252: loopback redirect on 127.0.0.1:<random port>)
# ---------------------------------------------------------------------------

_LOOPBACK_PAGE = (
    "<!doctype html><html><head><meta charset=\"utf-8\"><title>Automailic sign-in</title></head>"
    "<body style=\"font:15px system-ui,sans-serif;margin:3em\"><h1>Sign-in received</h1>"
    "<p>You can close this tab and return to your terminal.</p></body></html>"
).encode()


async def run_loopback_sign_in(
    manager: McpOAuthManager,
    tenant_id: str,
    server_id: str,
    *,
    open_browser: bool = True,
    timeout: float = 300.0,
    echo: Callable[[str], None] = print,
    host: str = "127.0.0.1",
    user_id: str | None = None,
) -> dict[str, Any]:
    """Sign in from a terminal: listen on a loopback port, open the browser at the
    authorization URL, wait for the redirect, then complete the sign-in (``automailic mcp
    login``). For a per-user server the sign-in becomes *user_id*'s own (the CLI passes the
    operator unless told otherwise)."""
    loop = asyncio.get_running_loop()
    received: asyncio.Future[dict[str, str]] = loop.create_future()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), 10)
            while True:  # drain the headers
                line = await asyncio.wait_for(reader.readline(), 10)
                if line in (b"\r\n", b"\n", b""):
                    break
            parts = request_line.decode("latin-1").split()
            target = urlsplit(parts[1] if len(parts) >= 2 else "/")
            if target.path != "/callback":
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            else:
                if not received.done():
                    received.set_result(dict(parse_qsl(target.query, keep_blank_values=True)))
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\n"
                    b"Referrer-Policy: no-referrer\r\nConnection: close\r\nContent-Length: "
                    + str(len(_LOOPBACK_PAGE)).encode()
                    + b"\r\n\r\n"
                    + _LOOPBACK_PAGE
                )
            await writer.drain()
        except (asyncio.TimeoutError, OSError, UnicodeError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, host, 0)
    port = server.sockets[0].getsockname()[1]
    try:
        started = await manager.start_authorization(
            tenant_id, server_id, redirect_uri=f"http://{host}:{port}/callback", app_origin=None, actor_user_id=user_id
        )
        url = started["authorization_url"]
        echo(f"Sign in to continue. If your browser doesn't open, visit:\n{url}")
        if open_browser:
            import webbrowser  # noqa: PLC0415

            await asyncio.to_thread(webbrowser.open, url)
        try:
            params = await asyncio.wait_for(received, timeout)
        except asyncio.TimeoutError as exc:
            raise McpOAuthError(f"the sign-in didn't finish within {int(timeout)} seconds") from exc
    finally:
        server.close()
        await server.wait_closed()
    outcome = await manager.complete_authorization(
        state=params.get("state"),
        code=params.get("code"),
        iss=params.get("iss"),
        error=params.get("error"),
        error_description=params.get("error_description"),
    )
    manifest = await manager.load_manifest(tenant_id, server_id)
    subject = valid_user_subject(user_id) if is_per_user_manifest(manifest) else None
    return {
        "server_id": server_id,
        "status": outcome.status,
        "message": outcome.message,
        **({"error": outcome.error} if outcome.error else {}),
        "tools": outcome.tools,
        "auth": await manager.auth_summary(tenant_id, manifest, subject=subject),
    }
