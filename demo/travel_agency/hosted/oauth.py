"""The Content Hub's OAuth 2.1 authorization server — in memory, shaped like the real thing.

What a hosted SaaS authorization server does for an MCP resource (MCP Authorization spec):

* RFC 7591 dynamic client registration, or one pre-registered client;
* the authorization-code grant with PKCE S256 only (OAuth 2.1), exact redirect-URI
  matching with any port allowed for loopback redirects (RFC 8252 §7.3), RFC 8707
  resource indicators bound into every code and token, RFC 9207 ``iss`` on every
  redirect back to the client;
* single-use 60-second codes (a replayed code revokes the tokens it produced),
  refresh-token rotation with reuse detection (a rotated-out refresh token revokes its
  whole grant family), RFC 7009 revocation;
* the resource server's token check: known, unexpired, unrevoked, right audience;
* OpenID Connect on top, so a client can show *which* account is connected: the
  ``openid``/``email``/``profile`` scopes, an RS256 ``id_token`` (signed with a key
  generated at startup, published as a JWKS) and a UserInfo endpoint.

It knows nothing about HTTP — ``content_hub.py`` binds it to routes. State is in memory
and tokens are stored only as SHA-256 digests.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import unquote_plus, urlencode, urlsplit, urlunsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

log = logging.getLogger("content_hub.oauth")

RESOURCE_SCOPES: tuple[str, ...] = ("content.read", "content.write")  # what the MCP resource understands
IDENTITY_SCOPES: tuple[str, ...] = ("openid", "email", "profile")  # OpenID Connect
SCOPES: tuple[str, ...] = RESOURCE_SCOPES + IDENTITY_SCOPES
ID_TOKEN_CLAIMS: tuple[str, ...] = ("iss", "sub", "aud", "exp", "iat", "auth_time", "nonce", "email", "email_verified", "name")
DEFAULT_SCOPE = "content.read"
TOKEN_ENDPOINT_AUTH_METHODS: tuple[str, ...] = ("none", "client_secret_post", "client_secret_basic")
GRANT_TYPES: tuple[str, ...] = ("authorization_code", "refresh_token")
INTERNAL_CLIENT_ID = "content-hub-internal"

_PKCE_VALUE = re.compile(r"[A-Za-z0-9\-._~]{43,128}")

Params = Mapping[str, Sequence[str]]  # a parsed query string or form body: name -> values


# ----------------------------------------------------------------------- errors


class OAuthError(Exception):
    """An RFC 6749 §5.2-style JSON error (token, revocation and registration endpoints)."""

    def __init__(self, error: str, description: str, *, status: int = 400, headers: Mapping[str, str] | None = None) -> None:
        super().__init__(f"{error}: {description}")
        self.error = error
        self.description = description
        self.status = status
        self.headers = dict(headers or {})

    def body(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


class AuthorizationPageError(Exception):
    """An /authorize failure shown to the user and never redirected (RFC 6749 §4.1.2.1):
    the client or its redirect URI can't be trusted, so there is nowhere safe to send it."""

    def __init__(self, title: str, detail: str) -> None:
        super().__init__(detail)
        self.title = title
        self.detail = detail


class AuthorizationRedirectError(Exception):
    """An /authorize failure reported to the client through its (validated) redirect URI."""

    def __init__(self, error: str, description: str, redirect_uri: str, state: str | None) -> None:
        super().__init__(f"{error}: {description}")
        self.error = error
        self.description = description
        self.redirect_uri = redirect_uri
        self.state = state


# ---------------------------------------------------------------------- helpers


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def pkce_challenge(verifier: str) -> str:
    """The S256 code_challenge for a code_verifier (RFC 7636 §4.2)."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def normalize_scope(scopes: Sequence[str]) -> tuple[str, ...]:
    """Supported scopes in canonical order; publishing implies reading."""
    wanted = set(scopes)
    if "content.write" in wanted:
        wanted.add("content.read")
    return tuple(scope for scope in SCOPES if scope in wanted)


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    host = host.strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def canonical_uri(uri: str) -> str:
    """Lower-case scheme and host and drop a default port (RFC 3986 §6.2.3); the rest is kept verbatim,
    so a trailing slash, a query or a fragment still makes it a different resource."""
    try:
        parts = urlsplit(uri.strip())
        port = parts.port
    except (ValueError, AttributeError):
        return uri
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None or port == {"http": 80, "https": 443}.get(scheme) else f"{host}:{port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))


def redirect_uri_problem(uri: object) -> str | None:
    """Why a redirect URI can't be registered, or None. MCP: https, or http on a loopback host."""
    if not isinstance(uri, str) or not uri.strip():
        return "must be a non-empty string"
    if "#" in uri:
        return "must not contain a fragment"
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018 - validates the port
    except ValueError:
        return "is not a valid URI"
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return f"unsupported scheme {parts.scheme or '(none)'!r}: use https, or http on a loopback host"
    if not parts.hostname:
        return "must be an absolute URI with a host"
    if scheme == "http" and not is_loopback_host(parts.hostname):
        return "http is only allowed for loopback hosts (127.0.0.1, [::1], localhost); use https"
    return None


def redirect_uri_matches(registered: str, candidate: str) -> bool:
    """Exact string match, except that a loopback redirect may use any port (RFC 8252 §7.3)."""
    if candidate == registered:
        return True
    if "#" in candidate:
        return False
    try:
        reg, cand = urlsplit(registered), urlsplit(candidate)
        reg.port, cand.port  # noqa: B018 - validates both ports
    except ValueError:
        return False
    if not is_loopback_host(reg.hostname):
        return False
    return (
        cand.scheme == reg.scheme
        and cand.hostname == reg.hostname
        and cand.path == reg.path
        and cand.query == reg.query
        and cand.username is None
        and cand.password is None
    )


def add_query(uri: str, params: Mapping[str, str | None]) -> str:
    """Append parameters to a redirect URI, keeping any query it already has (RFC 6749 §3.1.2)."""
    parts = urlsplit(uri)
    extra = urlencode([(key, value) for key, value in params.items() if value is not None])
    return urlunsplit(parts._replace(query=f"{parts.query}&{extra}" if parts.query else extra))


def _single(params: Params, name: str) -> str | None:
    values = params.get(name) or ()
    if len(values) > 1:
        raise OAuthError("invalid_request", f"{name} must not be repeated")
    return values[0] if values else None


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_uint(value: int) -> str:
    return _b64url(value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big"))


def _compact_json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------- OpenID Connect


@dataclass(frozen=True)
class Identity:
    """The (single) signed-in user of this demo tenant."""

    email: str
    name: str

    @property
    def subject(self) -> str:
        """A stable, opaque OIDC ``sub`` — the same across restarts."""
        return "usr_" + hashlib.sha256(self.email.lower().encode("utf-8")).hexdigest()[:24]

    def claims(self, scope: Sequence[str]) -> dict[str, Any]:
        """The identity claims a granted scope releases (OIDC Core §5.4)."""
        claims: dict[str, Any] = {"sub": self.subject}
        if "email" in scope:
            claims["email"] = self.email
            claims["email_verified"] = True
        if "profile" in scope:
            claims["name"] = self.name
        return claims


class SigningKey:
    """An RSA key generated at startup: signs id_tokens (RS256), public half served as a JWKS."""

    def __init__(self) -> None:
        self._private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = self._private_key.public_key().public_numbers()
        self._public = {"kty": "RSA", "n": _b64url_uint(numbers.n), "e": _b64url_uint(numbers.e)}
        thumbprint = json.dumps({"e": self._public["e"], "kty": "RSA", "n": self._public["n"]}, separators=(",", ":"))
        self.kid = _b64url(hashlib.sha256(thumbprint.encode("ascii")).digest())  # RFC 7638 JWK thumbprint

    def jwk(self) -> dict[str, str]:
        return {**self._public, "use": "sig", "alg": "RS256", "kid": self.kid}

    def sign(self, claims: Mapping[str, Any]) -> str:
        """A compact JWS (RFC 7515) over the claims: RSASSA-PKCS1-v1_5 with SHA-256."""
        header = {"alg": "RS256", "typ": "JWT", "kid": self.kid}
        signing_input = f"{_b64url(_compact_json(header))}.{_b64url(_compact_json(dict(claims)))}"
        signature = self._private_key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{_b64url(signature)}"


# ----------------------------------------------------------------------- models


@dataclass
class Client:
    client_id: str
    token_endpoint_auth_method: str
    redirect_uris: list[str]
    grant_types: list[str]
    response_types: list[str]
    issued_at: int
    client_secret: str | None = None
    client_name: str | None = None
    scope: str | None = None  # registered default scope (not a ceiling: MCP step-up asks for more later)
    extra_metadata: dict[str, Any] = field(default_factory=dict)
    accepted_auth_methods: tuple[str, ...] = ()
    any_loopback_redirect: bool = False  # pre-registered client started without --redirect-uri
    source: str = "dynamic"  # "dynamic" | "preregistered" | "internal"

    @property
    def display_name(self) -> str:
        return self.client_name or "An unnamed application"

    def allows_redirect(self, uri: str) -> bool:
        if self.any_loopback_redirect:
            try:
                parts = urlsplit(uri)
            except ValueError:
                return False
            return parts.scheme in ("http", "https") and is_loopback_host(parts.hostname) and "#" not in uri
        return any(redirect_uri_matches(registered, uri) for registered in self.redirect_uris)

    def registration_response(self) -> dict[str, Any]:
        """RFC 7591 §3.2.1: the credentials plus every registered metadata value."""
        body: dict[str, Any] = {"client_id": self.client_id, "client_id_issued_at": self.issued_at}
        if self.client_secret is not None:
            body["client_secret"] = self.client_secret
            body["client_secret_expires_at"] = 0  # never expires
        body.update(
            redirect_uris=list(self.redirect_uris),
            token_endpoint_auth_method=self.token_endpoint_auth_method,
            grant_types=list(self.grant_types),
            response_types=list(self.response_types),
        )
        if self.client_name is not None:
            body["client_name"] = self.client_name
        if self.scope is not None:
            body["scope"] = self.scope
        body.update(self.extra_metadata)
        return body


@dataclass(frozen=True)
class AuthorizationRequest:
    client_id: str
    redirect_uri: str
    redirect_uri_given: bool  # False when omitted and the single registered URI was used
    scope: tuple[str, ...]
    state: str | None
    code_challenge: str
    resource: str
    nonce: str | None = None  # OIDC: echoed in the id_token of the code exchange


@dataclass
class _Code:
    request: AuthorizationRequest
    expires_at: float
    auth_time: float  # when the user approved
    used: bool = False
    grant_id: str | None = None


@dataclass
class Grant:
    """One consented authorization and every token descended from it (the "family")."""

    grant_id: str
    client_id: str
    scope: tuple[str, ...]
    resource: str
    created_at: float
    auth_time: float  # when the user approved (the id_token's auth_time, also after refreshes)
    revoked: bool = False
    revoked_reason: str | None = None


@dataclass
class TokenRecord:
    kind: str  # "access" | "refresh"
    grant_id: str
    client_id: str
    scope: tuple[str, ...]
    resource: str  # audience
    issued_at: float
    expires_at: float | None
    revoked: bool = False
    rotated: bool = False  # refresh token already exchanged


# ------------------------------------------------------------------------ server


class AuthorizationServer:
    def __init__(
        self,
        *,
        issuer: str,
        resource: str,
        realm: str = "Content Hub",
        access_token_ttl: int = 3600,
        refresh_token_ttl: int = 30 * 24 * 3600,
        code_ttl: int = 60,
        consent_ttl: int = 600,
        rotate_refresh_tokens: bool = True,
        identity: Identity | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.issuer = canonical_uri(issuer).rstrip("/")
        self.resource = canonical_uri(resource)
        self.realm = realm
        self.identity = identity or Identity(email="alex@castleandcompass.example", name="Alex Rivera")
        self.signing_key = SigningKey()  # generated at startup; never persisted
        self.access_token_ttl = int(access_token_ttl)
        self.refresh_token_ttl = int(refresh_token_ttl)
        self.code_ttl = int(code_ttl)
        self.consent_ttl = int(consent_ttl)
        self.rotate_refresh_tokens = rotate_refresh_tokens
        self._clock = clock
        self._lock = threading.RLock()
        self._clients: dict[str, Client] = {}
        self._pending: dict[str, tuple[AuthorizationRequest, float]] = {}
        self._codes: dict[str, _Code] = {}
        self._grants: dict[str, Grant] = {}
        self._access: dict[str, TokenRecord] = {}
        self._refresh: dict[str, TokenRecord] = {}

    def _now(self) -> float:
        return float(self._clock())

    # ------------------------------------------------------------------ clients

    def register_client(self, metadata: Any) -> Client:
        """RFC 7591 dynamic registration. Raises OAuthError(invalid_redirect_uri | invalid_client_metadata)."""
        if not isinstance(metadata, dict):
            raise OAuthError("invalid_client_metadata", "The registration request must be a JSON object")
        uris = metadata.get("redirect_uris")
        if not isinstance(uris, list) or not uris:
            raise OAuthError("invalid_redirect_uri", "redirect_uris is required: a non-empty array of redirect URIs")
        for uri in uris:
            problem = redirect_uri_problem(uri)
            if problem:
                raise OAuthError("invalid_redirect_uri", f"Redirect URI {uri!r} {problem}")
        method = metadata.get("token_endpoint_auth_method", "client_secret_basic")  # RFC 7591 §2 default
        if method not in TOKEN_ENDPOINT_AUTH_METHODS:
            raise OAuthError(
                "invalid_client_metadata",
                f"token_endpoint_auth_method must be one of {', '.join(TOKEN_ENDPOINT_AUTH_METHODS)}",
            )
        grant_types = metadata.get("grant_types", list(GRANT_TYPES))
        if not _string_list(grant_types) or not grant_types or any(g not in GRANT_TYPES for g in grant_types):
            raise OAuthError("invalid_client_metadata", "grant_types may only contain authorization_code and refresh_token")
        if "authorization_code" not in grant_types:
            raise OAuthError("invalid_client_metadata", "grant_types must include authorization_code")
        response_types = metadata.get("response_types", ["code"])
        if not _string_list(response_types) or not response_types or any(r != "code" for r in response_types):
            raise OAuthError("invalid_client_metadata", "response_types may only contain code")
        scope = metadata.get("scope")
        if scope is not None and (
            not isinstance(scope, str) or not scope.split() or any(s not in SCOPES for s in scope.split())
        ):
            raise OAuthError("invalid_client_metadata", f"scope may only contain: {' '.join(SCOPES)}")
        client_name = metadata.get("client_name")
        if client_name is not None and not isinstance(client_name, str):
            raise OAuthError("invalid_client_metadata", "client_name must be a string")
        extra: dict[str, Any] = {}
        for key in ("client_uri", "logo_uri", "tos_uri", "policy_uri", "software_id", "software_version"):
            value = metadata.get(key)
            if value in (None, ""):
                continue
            if not isinstance(value, str):
                raise OAuthError("invalid_client_metadata", f"{key} must be a string")
            extra[key] = value
        if metadata.get("contacts") is not None:
            if not _string_list(metadata["contacts"]):
                raise OAuthError("invalid_client_metadata", "contacts must be an array of strings")
            extra["contacts"] = list(metadata["contacts"])
        client = Client(
            client_id=f"cch_client_{secrets.token_hex(8)}",
            client_secret=None if method == "none" else f"cch_secret_{secrets.token_urlsafe(32)}",
            token_endpoint_auth_method=method,
            accepted_auth_methods=(method,),
            redirect_uris=list(uris),
            grant_types=list(dict.fromkeys(grant_types)),
            response_types=list(dict.fromkeys(response_types)),
            client_name=client_name[:200] if client_name else None,
            scope=" ".join(normalize_scope(scope.split())) if scope else None,
            extra_metadata=extra,
            issued_at=int(self._now()),
        )
        with self._lock:
            self._clients[client.client_id] = client
        log.info("registered client %s (%s, %s)", client.client_id, client.display_name, method)
        return client

    def add_client(
        self,
        client_id: str,
        *,
        client_secret: str | None = None,
        redirect_uris: Sequence[str] = (),
        client_name: str | None = None,
    ) -> Client:
        """A pre-registered client (what a provider's developer console hands out).

        With a secret it is confidential and may authenticate with client_secret_basic or
        client_secret_post; without one it is public ("none"). With no redirect URIs, any
        loopback redirect URI is accepted (a local-development convenience)."""
        for uri in redirect_uris:
            problem = redirect_uri_problem(uri)
            if problem:
                raise ValueError(f"redirect URI {uri!r} {problem}")
        methods = ("client_secret_basic", "client_secret_post") if client_secret else ("none",)
        client = Client(
            client_id=client_id,
            client_secret=client_secret or None,
            token_endpoint_auth_method=methods[0],
            accepted_auth_methods=methods,
            redirect_uris=list(redirect_uris),
            grant_types=list(GRANT_TYPES),
            response_types=["code"],
            client_name=client_name or f"Pre-registered app ({client_id})",
            issued_at=int(self._now()),
            any_loopback_redirect=not redirect_uris,
            source="preregistered",
        )
        with self._lock:
            self._clients[client_id] = client
        return client

    def get_client(self, client_id: str) -> Client | None:
        with self._lock:
            return self._clients.get(client_id)

    # -------------------------------------------------------------- /authorize

    def validate_authorization_request(self, params: Params) -> AuthorizationRequest:
        """Check an authorization request (RFC 6749 §4.1.1 + PKCE + RFC 8707).

        Raises AuthorizationPageError when the client or redirect URI is unknown (never
        redirect there), AuthorizationRedirectError for everything reported back to the client.
        """
        client_ids = params.get("client_id") or ()
        if len(client_ids) != 1 or not client_ids[0]:
            raise AuthorizationPageError(
                "This sign-in link is incomplete", "The request must include exactly one client_id."
            )
        client = self.get_client(client_ids[0])
        if client is None:
            raise AuthorizationPageError(
                "Unknown application",
                f"No application is registered with client_id {client_ids[0]!r}. The app may need to register again.",
            )
        redirect_uris = params.get("redirect_uri") or ()
        if len(redirect_uris) > 1:
            raise AuthorizationPageError("This sign-in link is invalid", "redirect_uri must not be repeated.")
        if redirect_uris:
            redirect_uri, given = redirect_uris[0], True
            if not client.allows_redirect(redirect_uri):
                raise AuthorizationPageError(
                    "Redirect address not registered",
                    f"{client.display_name} asked to return to {redirect_uri!r}, which is not one of its registered redirect URIs.",
                )
        elif len(client.redirect_uris) == 1 and not client.any_loopback_redirect:
            redirect_uri, given = client.redirect_uris[0], False
        else:
            raise AuthorizationPageError(
                "This sign-in link is incomplete", "redirect_uri is required for this application."
            )

        states = params.get("state") or ()
        state = states[0] if len(states) == 1 else None

        def fail(error: str, description: str) -> AuthorizationRedirectError:
            return AuthorizationRedirectError(error, description, redirect_uri, state)

        for name in ("response_type", "scope", "state", "code_challenge", "code_challenge_method", "nonce"):
            if len(params.get(name) or ()) > 1:
                raise fail("invalid_request", f"{name} must not be repeated")
        response_type = (params.get("response_type") or [None])[0]
        if not response_type:
            raise fail("invalid_request", "response_type is required")
        if response_type != "code":
            raise fail("unsupported_response_type", "Only response_type=code is supported")
        challenge = (params.get("code_challenge") or [None])[0]
        method = (params.get("code_challenge_method") or [None])[0]
        if not challenge:
            raise fail("invalid_request", "code_challenge is required (PKCE with S256)")
        if method != "S256":
            raise fail("invalid_request", "code_challenge_method must be S256" + (f" ({method!r} is not supported)" if method else ""))
        if not _PKCE_VALUE.fullmatch(challenge):
            raise fail("invalid_request", "code_challenge must be 43-128 characters of A-Z a-z 0-9 - . _ ~")
        raw_scope = (params.get("scope") or [None])[0]
        requested = raw_scope.split() if raw_scope else (client.scope or DEFAULT_SCOPE).split()
        unknown = [scope for scope in requested if scope not in SCOPES]
        if unknown or not requested:
            raise fail("invalid_scope", f"Unknown scope {' '.join(unknown)!r}; supported: {' '.join(SCOPES)}")
        resources = params.get("resource") or ()
        if not resources:
            raise fail("invalid_target", f"resource is required (RFC 8707); this server issues tokens for {self.resource}")
        for resource in resources:
            if canonical_uri(resource) != self.resource:
                raise fail("invalid_target", f"Unknown resource {resource!r}; this server issues tokens for {self.resource}")
        return AuthorizationRequest(
            client_id=client.client_id,
            redirect_uri=redirect_uri,
            redirect_uri_given=given,
            scope=normalize_scope(requested),
            state=state,
            code_challenge=challenge,
            resource=self.resource,
            nonce=(params.get("nonce") or [None])[0] or None,
        )

    def begin_consent(self, request: AuthorizationRequest) -> str:
        """Park a validated request behind a single-use nonce for the consent form."""
        nonce = secrets.token_urlsafe(24)
        with self._lock:
            self._purge()
            self._pending[nonce] = (request, self._now() + self.consent_ttl)
        return nonce

    def complete_consent(self, nonce: str) -> AuthorizationRequest | None:
        """Take the parked request (single use); None when unknown, used or expired."""
        with self._lock:
            entry = self._pending.pop(nonce, None)
        if entry is None or self._now() >= entry[1]:
            return None
        return entry[0]

    def issue_code(self, request: AuthorizationRequest) -> str:
        code = f"cch_code_{secrets.token_urlsafe(32)}"
        with self._lock:
            self._purge()
            now = self._now()
            self._codes[_digest(code)] = _Code(request=request, expires_at=now + self.code_ttl, auth_time=now)
        log.info("authorization code issued to %s (scope %s)", request.client_id, " ".join(request.scope))
        return code

    def success_redirect(self, request: AuthorizationRequest, code: str) -> str:
        return add_query(request.redirect_uri, {"code": code, "state": request.state, "iss": self.issuer})

    def error_redirect(self, redirect_uri: str, error: str, description: str, state: str | None) -> str:
        return add_query(
            redirect_uri, {"error": error, "error_description": description, "state": state, "iss": self.issuer}
        )

    # ----------------------------------------------------------------- /token

    def authenticate_client(self, params: Params, authorization: str | None) -> Client:
        """RFC 6749 §2.3: exactly one method, and it must be one the client registered for."""
        challenge = {"WWW-Authenticate": f'Basic realm="{self.realm}"'}

        def denied(description: str) -> OAuthError:
            return OAuthError("invalid_client", description, status=401, headers=challenge)

        basic: tuple[str, str] | None = None
        scheme, _, credentials = (authorization or "").strip().partition(" ")
        if scheme.lower() == "basic":
            try:
                raw_id, sep, raw_secret = base64.b64decode(credentials.strip(), validate=True).decode("utf-8").partition(":")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                raise denied("Malformed HTTP Basic client credentials") from None
            if not sep:
                raise denied("Malformed HTTP Basic client credentials")
            basic = (unquote_plus(raw_id), unquote_plus(raw_secret))
        form_id = _single(params, "client_id")
        form_secret = _single(params, "client_secret") or None
        if basic and form_secret:
            raise OAuthError("invalid_request", "Use only one client authentication method per request")
        if basic:
            client_id, secret, method = basic[0], basic[1], "client_secret_basic"
            if form_id and form_id != client_id:
                raise denied("client_id does not match the HTTP Basic credentials")
        elif form_secret:
            client_id, secret, method = form_id, form_secret, "client_secret_post"
        else:
            client_id, secret, method = form_id, None, "none"
        if not client_id:
            raise denied("Client authentication failed: no client_id or client credentials")
        client = self.get_client(client_id)
        if client is None:
            raise denied(f"Unknown client {client_id!r}")
        if method not in client.accepted_auth_methods:
            raise denied(
                f"This client authenticates with {client.token_endpoint_auth_method}, not {method}"
                if client.token_endpoint_auth_method != "none"
                else f"This is a public client (token_endpoint_auth_method none); it must not send a secret ({method})"
            )
        if method != "none" and not hmac.compare_digest((secret or "").encode(), (client.client_secret or "").encode()):
            raise denied("Invalid client secret")
        return client

    def token(self, params: Params, authorization: str | None) -> dict[str, Any]:
        """The token endpoint. Returns the JSON response body or raises OAuthError."""
        grant_type = _single(params, "grant_type")
        if not grant_type:
            raise OAuthError("invalid_request", "grant_type is required")
        if grant_type not in GRANT_TYPES:
            raise OAuthError("unsupported_grant_type", f"grant_type {grant_type!r} is not supported")
        client = self.authenticate_client(params, authorization)
        if grant_type not in client.grant_types:
            raise OAuthError("unauthorized_client", f"This client is not registered for the {grant_type} grant")
        with self._lock:
            if grant_type == "authorization_code":
                return self._authorization_code_grant(client, params)
            return self._refresh_token_grant(client, params)

    def _authorization_code_grant(self, client: Client, params: Params) -> dict[str, Any]:
        code = _single(params, "code")
        if not code:
            raise OAuthError("invalid_request", "code is required")
        redirect_uri = _single(params, "redirect_uri")
        verifier = _single(params, "code_verifier")
        record = self._codes.get(_digest(code))
        if record is None:
            raise OAuthError("invalid_grant", "The authorization code is invalid")
        if record.used:
            revoked = self._revoke_grant(record.grant_id, "authorization code replayed") if record.grant_id else False
            raise OAuthError(
                "invalid_grant",
                "The authorization code was already used" + ("; the tokens issued for it have been revoked" if revoked else ""),
            )
        record.used = True  # single use: any redemption attempt consumes the code
        request = record.request
        if self._now() >= record.expires_at:
            raise OAuthError("invalid_grant", f"The authorization code expired (codes are valid for {self.code_ttl} seconds)")
        if request.client_id != client.client_id:
            raise OAuthError("invalid_grant", "The authorization code was issued to a different client")
        if (request.redirect_uri_given or redirect_uri is not None) and redirect_uri != request.redirect_uri:
            raise OAuthError("invalid_grant", "redirect_uri does not match the one in the authorization request")
        if not verifier:
            raise OAuthError("invalid_request", "code_verifier is required (PKCE)")
        if not _PKCE_VALUE.fullmatch(verifier) or not hmac.compare_digest(pkce_challenge(verifier), request.code_challenge):
            raise OAuthError("invalid_grant", "PKCE verification failed: code_verifier does not match the code_challenge")
        self._check_resource(params.get("resource") or (), request.resource, required=True)
        grant = self._new_grant(client.client_id, request.scope, request.resource, auth_time=record.auth_time)
        record.grant_id = grant.grant_id
        log.info("tokens issued to %s (scope %s, grant %s)", client.client_id, " ".join(grant.scope), grant.grant_id)
        return self._issue(grant, grant.scope, with_refresh="refresh_token" in client.grant_types, nonce=request.nonce)

    def _refresh_token_grant(self, client: Client, params: Params) -> dict[str, Any]:
        value = _single(params, "refresh_token")
        if not value:
            raise OAuthError("invalid_request", "refresh_token is required")
        record = self._refresh.get(_digest(value))
        if record is None:
            raise OAuthError("invalid_grant", "The refresh token is invalid")
        if record.client_id != client.client_id:
            raise OAuthError("invalid_grant", "The refresh token was issued to a different client")
        grant = self._grants[record.grant_id]
        if grant.revoked or record.revoked:
            raise OAuthError("invalid_grant", "The refresh token has been revoked")
        if record.rotated:
            self._revoke_grant(grant.grant_id, "refresh token reuse detected")
            raise OAuthError(
                "invalid_grant",
                "Refresh token reuse detected: this token was already exchanged, so the whole grant has been revoked",
            )
        if record.expires_at is not None and self._now() >= record.expires_at:
            raise OAuthError("invalid_grant", "The refresh token expired")
        self._check_resource(params.get("resource") or (), grant.resource, required=False)
        scope = grant.scope
        requested = _single(params, "scope")
        if requested is not None:
            asked = requested.split()
            if not asked or any(s not in grant.scope for s in asked):
                raise OAuthError("invalid_scope", f"scope may only narrow the original grant ({' '.join(grant.scope)})")
            scope = normalize_scope(asked)
        if self.rotate_refresh_tokens:
            record.rotated = True
            log.info("refresh token rotated for %s (grant %s)", client.client_id, grant.grant_id)
            return self._issue(grant, scope, with_refresh=True)
        body = self._issue(grant, scope, with_refresh=False)
        body["refresh_token"] = value  # rotation off: the same refresh token stays valid
        return body

    def _check_resource(self, values: Sequence[str], expected: str, *, required: bool) -> None:
        if not values:
            if required:
                raise OAuthError("invalid_target", f"resource is required (RFC 8707); use {expected}")
            return
        for value in values:
            if canonical_uri(value) != expected:
                raise OAuthError("invalid_target", f"This grant is for {expected}; {value!r} is not an accepted resource")

    def _new_grant(self, client_id: str, scope: tuple[str, ...], resource: str, *, auth_time: float | None = None) -> Grant:
        now = self._now()
        grant = Grant(f"grant_{secrets.token_hex(8)}", client_id, scope, resource, now, auth_time if auth_time is not None else now)
        self._grants[grant.grant_id] = grant
        return grant

    def _issue(self, grant: Grant, scope: tuple[str, ...], *, with_refresh: bool, nonce: str | None = None) -> dict[str, Any]:
        """A token response; with ``openid`` in the scope it also carries an id_token."""
        now = self._now()
        access = f"cch_at_{secrets.token_urlsafe(32)}"
        self._access[_digest(access)] = TokenRecord(
            "access", grant.grant_id, grant.client_id, scope, grant.resource, now, now + self.access_token_ttl
        )
        body: dict[str, Any] = {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": self.access_token_ttl,
            "scope": " ".join(scope),
        }
        if with_refresh:
            refresh = f"cch_rt_{secrets.token_urlsafe(32)}"
            expires = now + self.refresh_token_ttl if self.refresh_token_ttl > 0 else None
            self._refresh[_digest(refresh)] = TokenRecord(
                "refresh", grant.grant_id, grant.client_id, grant.scope, grant.resource, now, expires
            )
            body["refresh_token"] = refresh
        if "openid" in scope:
            body["id_token"] = self._id_token(grant, scope, nonce)
        return body

    def _id_token(self, grant: Grant, scope: Sequence[str], nonce: str | None) -> str:
        """An OIDC ID Token (Core §2). From a refresh (§12.2): the same iss, sub and aud, a new iat,
        the original auth_time, and no nonce (only the code exchange echoes the authorize nonce)."""
        now = int(self._now())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "sub": self.identity.subject,
            "aud": grant.client_id,
            "iat": now,
            "exp": now + self.access_token_ttl,
            "auth_time": int(grant.auth_time),
        }
        if nonce is not None:
            claims["nonce"] = nonce
        claims.update(self.identity.claims(scope))  # email/email_verified with "email", name with "profile"
        return self.signing_key.sign(claims)

    def _revoke_grant(self, grant_id: str | None, reason: str) -> bool:
        grant = self._grants.get(grant_id or "")
        if grant is None or grant.revoked:
            return False
        grant.revoked, grant.revoked_reason = True, reason
        log.warning("revoked grant %s of %s: %s", grant.grant_id, grant.client_id, reason)
        return True

    # ---------------------------------------------------------------- /revoke

    def revoke(self, params: Params, authorization: str | None) -> None:
        """RFC 7009. Unknown tokens succeed silently; a refresh token takes its whole grant with it."""
        client = self.authenticate_client(params, authorization)
        token = _single(params, "token")
        if not token:
            raise OAuthError("invalid_request", "token is required")
        hint = _single(params, "token_type_hint")
        key = _digest(token)
        with self._lock:
            stores = (self._refresh, self._access) if hint == "refresh_token" else (self._access, self._refresh)
            record = stores[0].get(key) or stores[1].get(key)
            if record is None:
                return
            if record.client_id != client.client_id:
                raise OAuthError("unauthorized_client", "The token was issued to a different client")
            if record.kind == "refresh":
                self._revoke_grant(record.grant_id, "refresh token revoked by the client")
            else:
                record.revoked = True

    # -------------------------------------------------------- resource server

    def _live_access_token(self, token: str) -> tuple[TokenRecord | None, str | None]:
        """(record, None) for an access token this server issued that is unexpired and unrevoked."""
        with self._lock:
            record = self._access.get(_digest(token))
            if record is None:
                return None, "The access token is not recognized"
            grant = self._grants.get(record.grant_id)
            if record.revoked or grant is None or grant.revoked:
                return None, "The access token has been revoked"
            if record.expires_at is not None and self._now() >= record.expires_at:
                return None, "The access token expired"
            return record, None

    def check_access_token(self, token: str) -> tuple[TokenRecord | None, str | None]:
        """(record, None) for a token the MCP resource may accept (right audience too), else (None, why not)."""
        record, problem = self._live_access_token(token)
        if record is not None and record.resource != self.resource:
            return None, f"The access token was issued for {record.resource}, not {self.resource}"
        return record, problem

    # ---------------------------------------------------------- OpenID Connect

    def jwks(self) -> dict[str, Any]:
        return {"keys": [self.signing_key.jwk()]}

    def userinfo(self, authorization: str | None) -> dict[str, Any]:
        """OIDC UserInfo (Core §5.3): the identity claims released to an access token carrying ``openid``.

        The AS's own endpoint accepts any live token it issued — like hosted providers that add
        their userinfo audience to tokens requested with openid. Errors follow RFC 6750 §3.
        """

        def challenge(**params: str) -> dict[str, str]:
            attributes = [f'realm="{self.realm}"', *(f'{key}="{value}"' for key, value in params.items())]
            return {"WWW-Authenticate": "Bearer " + ", ".join(attributes)}

        scheme, _, token = (authorization or "").strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise OAuthError("unauthorized", "A bearer access token is required", status=401, headers=challenge())
        record, problem = self._live_access_token(token)
        if record is None:
            description = problem or "Invalid access token"
            raise OAuthError(
                "invalid_token", description, status=401,
                headers=challenge(error="invalid_token", error_description=description),
            )
        if "openid" not in record.scope:
            raise OAuthError(
                "insufficient_scope", "The access token was not granted the openid scope", status=403,
                headers=challenge(error="insufficient_scope", scope="openid"),
            )
        return self.identity.claims(record.scope)

    def mint_tokens(
        self,
        *,
        scope: str = DEFAULT_SCOPE,
        client_id: str | None = None,
        resource: str | None = None,
        with_refresh: bool = True,
        nonce: str | None = None,
    ) -> dict[str, Any]:
        """Issue tokens directly, as if an authorization had just completed (tests and scripts).
        With ``openid`` in the scope the response carries an id_token (aud = the client)."""
        requested = scope.split()
        if not requested or any(s not in SCOPES for s in requested):
            raise ValueError(f"scope must be drawn from: {' '.join(SCOPES)}")
        with self._lock:
            if client_id is None:
                client = self._clients.get(INTERNAL_CLIENT_ID) or self._add_internal_client()
            elif client_id in self._clients:
                client = self._clients[client_id]
            else:
                raise ValueError(f"unknown client {client_id!r}")
            grant = self._new_grant(
                client.client_id, normalize_scope(requested), canonical_uri(resource) if resource else self.resource
            )
            return self._issue(grant, grant.scope, with_refresh=with_refresh, nonce=nonce)

    def _add_internal_client(self) -> Client:
        client = Client(
            client_id=INTERNAL_CLIENT_ID,
            token_endpoint_auth_method="none",
            accepted_auth_methods=("none",),
            redirect_uris=[],
            grant_types=list(GRANT_TYPES),
            response_types=["code"],
            client_name="Content Hub test tokens",
            issued_at=int(self._now()),
            source="internal",
        )
        self._clients[client.client_id] = client
        return client

    def _purge(self) -> None:
        """Drop expired consent nonces, and codes long past expiry (kept a while for replay detection)."""
        now = self._now()
        for nonce in [n for n, (_req, expires) in self._pending.items() if now >= expires]:
            del self._pending[nonce]
        for key in [k for k, code in self._codes.items() if now >= code.expires_at + 600]:
            del self._codes[key]
