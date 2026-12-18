"""Unit tests for the MCP OAuth sign-in (src/automailic/mcp_oauth.py) against a fake
provider on ``httpx.MockTransport``: WWW-Authenticate parsing, SSRF refusals, RFC 9728 →
RFC 8414 / OIDC discovery, dynamic client registration, PKCE, single-use bound state, code
exchange, refresh (ahead of expiry, rotation, one refresh under concurrency, revoked →
expired), the httpx.Auth (401 retry, 403 step-up), revocation, and that no token, code,
verifier or client secret ever lands in events, results or plaintext config.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import sqlite3
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

pytest.importorskip("mcp")

from automailic.alerts import AlertStore  # noqa: E402
from automailic.events import EventType  # noqa: E402
from automailic.mcp_oauth import (  # noqa: E402
    STATE_KEY_PREFIX,
    McpOAuthConfigError,
    McpOAuthHttpAuth,
    McpOAuthTransientError,
    McpSignInRequired,
    UnsafeEndpointError,
    check_endpoint_url,
    clients_key,
    find_sign_in_required,
    hash_state,
    parse_bearer_challenge,
    parse_www_authenticate,
    same_issuer,
    state_key,
    status_key,
    tokens_key,
)
from automailic.security.classification import is_secret_key  # noqa: E402
from automailic.setup.models import McpServerManifest, ToolRegistrationManifest  # noqa: E402
from automailic.tool_framework import ToolValidationError  # noqa: E402

from tests.support_setup_runtime import seed_setup_runtime  # noqa: E402

TENANT = "tenant_a"
MCP_URL = "https://mcp.example.com/mcp"
ISSUER = "https://auth.example.com"
REDIRECT = "https://app.example.com/api/mcp/oauth/callback"
PUBLIC_IP = ipaddress.ip_address("93.184.216.34")


# ---------------------------------------------------------------------------
# WWW-Authenticate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (
            'Bearer resource_metadata="https://x/.well-known/oauth-protected-resource/mcp", scope="a b"',
            {"resource_metadata": "https://x/.well-known/oauth-protected-resource/mcp", "scope": "a b"},
        ),
        ('bearer realm="hub"', {"realm": "hub"}),
        ("Bearer error=invalid_token, scope=read", {"error": "invalid_token", "scope": "read"}),
        ('Bearer error_description="bad \\"token\\"", error="invalid_token"', {"error_description": 'bad "token"', "error": "invalid_token"}),
        ('Basic realm="x", Bearer scope="s"', {"scope": "s"}),
        ('Bearer scope="s", DPoP algs="ES256"', {"scope": "s"}),
        ("Bearer", {}),
        ('Bearer error="insufficient_scope", scope="content.read content.write"', {"error": "insufficient_scope", "scope": "content.read content.write"}),
        ('Bearer   Scope = "x" ,ERROR="invalid_token"', {"scope": "x", "error": "invalid_token"}),
    ],
)
def test_parse_bearer_challenge_variants(header: str, expected: dict[str, str]) -> None:
    assert parse_bearer_challenge(header) == expected


def test_parse_www_authenticate_edge_cases() -> None:
    assert parse_bearer_challenge(None) is None
    assert parse_bearer_challenge("") is None
    assert parse_bearer_challenge('Basic realm="x"') is None
    challenges = parse_www_authenticate('Basic realm="a", Bearer realm="b", error="x"')
    assert [scheme for scheme, _ in challenges] == ["Basic", "Bearer"]
    assert challenges[1][1] == {"realm": "b", "error": "x"}
    # garbage never raises
    assert parse_www_authenticate('Bearer ="=", ,,, "unterminated') is not None


def test_same_issuer_normalisation() -> None:
    assert same_issuer("https://Auth.Example.com/", "https://auth.example.com")
    assert same_issuer("https://auth.example.com:443/tenant/", "https://auth.example.com/tenant")
    assert not same_issuer("https://auth.example.com/a", "https://auth.example.com/b")
    assert not same_issuer("https://evil.example.com", "https://auth.example.com")
    assert not same_issuer(None, "https://auth.example.com")


# ---------------------------------------------------------------------------
# SSRF refusals
# ---------------------------------------------------------------------------


def _resolver(mapping: dict[str, str]):
    async def resolve(host: str, port: int):
        return [ipaddress.ip_address(mapping.get(host, str(PUBLIC_IP)))]

    return resolve


@pytest.mark.parametrize(
    ("url", "allow_loopback"),
    [
        ("http://auth.example.com/token", False),  # https only
        ("https://10.0.0.5/token", False),
        ("https://192.168.1.1/token", True),
        ("https://169.254.169.254/latest/meta-data", True),
        ("https://[fd00::1]/token", True),
        ("https://[::ffff:10.0.0.1]/token", True),
        ("https://[64:ff9b::a00:1]/token", True),  # NAT64-embedded 10.0.0.1
        ("https://127.0.0.1/token", False),  # loopback only for a loopback MCP server
        ("http://localhost:8000/token", False),
        ("https://user:pass@auth.example.com/token", False),
        ("https://auth.example.com/token#frag", False),
        ("javascript:alert(1)", True),
        ("ftp://auth.example.com/token", True),
        ("https://internal.example.com/token", True),  # resolves to a private address
        ("", True),
        ("https://auth.example.com/tok en", False),
    ],
)
def test_check_endpoint_url_refusals(url: str, allow_loopback: bool) -> None:
    resolver = _resolver({"internal.example.com": "10.1.2.3"})
    with pytest.raises(UnsafeEndpointError):
        asyncio.run(check_endpoint_url(url, allow_loopback=allow_loopback, resolve=True, resolver=resolver))


@pytest.mark.parametrize(
    ("url", "allow_loopback"),
    [
        ("https://auth.example.com/token", False),
        ("http://127.0.0.1:8765/token", True),
        ("http://localhost:8765/token", True),
        ("http://[::1]:8765/token", True),
        ("https://auth.example.com/authorize?prompt=consent", False),
    ],
)
def test_check_endpoint_url_allowed(url: str, allow_loopback: bool) -> None:
    assert asyncio.run(check_endpoint_url(url, allow_loopback=allow_loopback, resolve=True, resolver=_resolver({}))) == url


# ---------------------------------------------------------------------------
# A fake provider (MCP resource server + authorization server) on MockTransport
# ---------------------------------------------------------------------------


def _pkce(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class FakeProvider:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.registrations: list[dict[str, Any]] = []
        self.token_forms: list[dict[str, str]] = []
        self.revocations: list[dict[str, str]] = []
        self.codes: dict[str, dict[str, Any]] = {}
        self.access: dict[str, set[str]] = {}
        self.refresh: dict[str, set[str]] = {}
        self.counter = 0
        self.token_ttl = 3600
        self.rotate = True
        self.refresh_error: tuple[int, dict[str, Any]] | None = None
        self.token_delay = 0.0
        self.challenge = f'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp", scope="notes.read"'
        self.prm: dict[str, Any] | None = {
            "resource": MCP_URL,
            "authorization_servers": [ISSUER],
            "scopes_supported": ["notes.read", "notes.write"],
        }
        self.prm_paths = {"/.well-known/oauth-protected-resource/mcp"}
        self.as_metadata: dict[str, Any] | None = {
            "issuer": ISSUER,
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "registration_endpoint": f"{ISSUER}/register",
            "revocation_endpoint": f"{ISSUER}/revoke",
            "scopes_supported": ["notes.read", "notes.write"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_basic"],
            "authorization_response_iss_parameter_supported": True,
        }
        self.as_paths = {"/.well-known/oauth-authorization-server"}
        self.write_tool_needs = "notes.write"

    # --- the browser half: the authorization endpoint ---
    def authorize(self, authorization_url: str) -> dict[str, str]:
        query = {k: v[0] for k, v in parse_qs(urlsplit(authorization_url).query).items()}
        assert query["response_type"] == "code" and query["code_challenge_method"] == "S256"
        self.counter += 1
        code = f"code-{self.counter}"
        self.codes[code] = query
        return {"code": code, "state": query["state"], "iss": ISSUER}

    def _issue(self, scope: str) -> dict[str, Any]:
        self.counter += 1
        access, refresh = f"at-{self.counter}", f"rt-{self.counter}"
        self.access[access] = set(scope.split())
        self.refresh[refresh] = set(scope.split())
        return {"access_token": access, "token_type": "bearer", "expires_in": self.token_ttl, "scope": scope, "refresh_token": refresh}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = urlsplit(str(request.url))
        origin = f"{url.scheme}://{url.netloc}"
        if origin == "https://mcp.example.com":
            if url.path in self.prm_paths and request.method == "GET":
                return httpx.Response(200, json=self.prm) if self.prm is not None else httpx.Response(404)
            if url.path.startswith("/.well-known/"):
                return httpx.Response(404)
            token = (request.headers.get("authorization") or "").removeprefix("Bearer ")
            if token not in self.access:
                return httpx.Response(401, headers={"WWW-Authenticate": self.challenge}, json={"error": "unauthorized"})
            if b"write_note" in request.content and self.write_tool_needs not in self.access[token]:
                return httpx.Response(
                    403,
                    headers={"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="notes.read notes.write"'},
                )
            return httpx.Response(200, json={"ok": True, "token_scopes": sorted(self.access[token])})
        if origin == ISSUER:
            if url.path in self.as_paths and request.method == "GET":
                return httpx.Response(200, json=self.as_metadata) if self.as_metadata is not None else httpx.Response(404)
            if url.path.startswith("/.well-known/"):
                return httpx.Response(404)
            if url.path == "/register":
                body = json.loads(request.content)
                self.registrations.append(body)
                return httpx.Response(201, json={**body, "client_id": f"client-{len(self.registrations)}"})
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if url.path == "/token":
                self.token_forms.append(form)
                if form["grant_type"] == "authorization_code":
                    issued = self.codes.pop(form.get("code", ""), None)
                    if issued is None:
                        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "bad code"})
                    assert form["redirect_uri"] == issued["redirect_uri"]
                    assert form["client_id"] == issued["client_id"]
                    assert _pkce(form["code_verifier"]) == issued["code_challenge"]
                    assert form["resource"] == issued["resource"]
                    return httpx.Response(200, json=self._issue(issued.get("scope", "")))
                if form["grant_type"] == "refresh_token":
                    if self.token_delay:
                        time.sleep(self.token_delay)
                    if self.refresh_error is not None:
                        status, body = self.refresh_error
                        return httpx.Response(status, json=body)
                    scopes = self.refresh.get(form["refresh_token"])
                    if scopes is None:
                        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "revoked"})
                    body = self._issue(" ".join(sorted(scopes)))
                    if self.rotate:
                        self.refresh.pop(form["refresh_token"], None)
                    else:
                        body.pop("refresh_token")
                    return httpx.Response(200, json=body)
            if url.path == "/revoke":
                self.revocations.append(form)
                self.refresh.pop(form.get("token", ""), None)
                self.access.pop(form.get("token", ""), None)
                return httpx.Response(200)
        return httpx.Response(404)


class _Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def env(tmp_path):
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    provider = FakeProvider()
    clock = _Clock()
    alerts = AlertStore()
    manager = runtime.setup_service.mcp_oauth
    manager.configure(
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)),
        resolver=_resolver({}),
        clock=clock,
        alert_store=alerts,
    )

    async def register(auth: dict[str, Any] | None = None) -> None:
        server = {"id": "notes", "name": "Notes", "transport": "http", "url": MCP_URL}
        if auth is not None:
            server["auth"] = auth
        await runtime.setup_service.register_tool_manifest(
            TENANT, ToolRegistrationManifest.model_validate({"type": "mcp_server", "server": server}), actor="test"
        )

    asyncio.run(register({"type": "oauth"}))
    return {
        "runtime": runtime,
        "conversation_id": conversation_id,
        "provider": provider,
        "clock": clock,
        "alerts": alerts,
        "manager": manager,
        "register": register,
        "db": tmp_path / "setup.db",
    }


async def _start(env, **kwargs: Any) -> dict[str, Any]:
    params = {"redirect_uri": REDIRECT, "app_origin": "https://app.example.com", "conversation_id": env["conversation_id"]}
    params.update(kwargs)
    return await env["manager"].start_authorization(TENANT, "notes", **params)


async def _sign_in(env, **kwargs: Any):
    started = await _start(env, **kwargs)
    callback = env["provider"].authorize(started["authorization_url"])
    return await env["manager"].complete_authorization(**callback)


def _events(env, event_type: EventType) -> list[dict[str, Any]]:
    events = asyncio.run(env["runtime"].persistence.list_events(TENANT, env["conversation_id"]))
    return [event.payload.model_dump(mode="json") for event in events if event.type == event_type]


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_discovery_prm_then_as_metadata(env) -> None:
    manager, provider = env["manager"], env["provider"]
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    result = asyncio.run(manager.discover(TENANT, manifest))
    assert result.issuer == ISSUER
    assert result.authorization_endpoint == f"{ISSUER}/authorize"
    assert result.token_endpoint == f"{ISSUER}/token"
    assert result.registration_endpoint == f"{ISSUER}/register"
    assert result.resource == MCP_URL
    assert result.challenge_scopes == ["notes.read"]
    assert result.prm_scopes == ["notes.read", "notes.write"]
    assert result.iss_parameter_supported is True and result.legacy is False
    paths = [urlsplit(str(r.url)).path for r in provider.requests]
    assert paths[:3] == ["/mcp", "/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server"]
    # cached (non-secret) in the status doc
    doc = asyncio.run(env["runtime"].persistence.get_config(TENANT, status_key("notes")))
    assert doc["discovery"]["issuer"] == ISSUER


def test_discovery_root_prm_and_oidc_fallback(env) -> None:
    manager, provider = env["manager"], env["provider"]
    provider.challenge = "Bearer"  # no resource_metadata hint
    provider.prm_paths = {"/.well-known/oauth-protected-resource"}  # only the root well-known
    provider.as_metadata = {**provider.as_metadata, "issuer": f"{ISSUER}/tenant"}
    provider.prm = {**provider.prm, "authorization_servers": [f"{ISSUER}/tenant"]}
    provider.as_paths = {"/tenant/.well-known/openid-configuration"}  # OIDC, appended form
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    result = asyncio.run(manager.discover(TENANT, manifest))
    assert result.issuer == f"{ISSUER}/tenant"
    tried = [urlsplit(str(r.url)).path for r in provider.requests]
    assert "/.well-known/oauth-protected-resource/mcp" in tried  # path-based first
    assert "/.well-known/oauth-authorization-server/tenant" in tried  # RFC 8414 path-insert
    assert "/.well-known/openid-configuration/tenant" in tried  # OIDC path-insert
    assert tried[-1] == "/tenant/.well-known/openid-configuration"


def test_discovery_rejects_issuer_mismatch_and_prm_resource_mismatch(env) -> None:
    manager, provider = env["manager"], env["provider"]
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    provider.as_metadata = {**provider.as_metadata, "issuer": "https://evil.example.com"}
    with pytest.raises(McpOAuthConfigError, match="issuer"):
        asyncio.run(manager.discover(TENANT, manifest))
    provider.as_metadata = {**provider.as_metadata, "issuer": ISSUER}
    provider.prm = {**provider.prm, "resource": "https://other.example.com/mcp"}
    with pytest.raises(McpOAuthConfigError, match="protected-resource metadata"):
        asyncio.run(manager.discover(TENANT, manifest))


def test_discovery_refuses_ssrf_and_no_pkce(env) -> None:
    manager, provider = env["manager"], env["provider"]
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    provider.prm = {**provider.prm, "authorization_servers": ["http://169.254.169.254"]}
    with pytest.raises(UnsafeEndpointError):
        asyncio.run(manager.discover(TENANT, manifest))
    provider.prm = {**provider.prm, "authorization_servers": [ISSUER]}
    provider.as_metadata = {**provider.as_metadata, "token_endpoint": "https://10.0.0.8/token"}
    with pytest.raises(UnsafeEndpointError):
        asyncio.run(manager.discover(TENANT, manifest))
    provider.as_metadata = {**provider.as_metadata, "token_endpoint": f"{ISSUER}/token", "code_challenge_methods_supported": ["plain"]}
    with pytest.raises(McpOAuthConfigError, match="PKCE"):
        asyncio.run(manager.discover(TENANT, manifest))
    # A private host by DNS answer is refused too.
    manager.configure(resolver=_resolver({"auth.example.com": "10.9.9.9"}))
    provider.as_metadata = {**provider.as_metadata, "code_challenge_methods_supported": ["S256"]}
    with pytest.raises(UnsafeEndpointError):
        asyncio.run(manager.discover(TENANT, manifest))


def test_discovery_legacy_default_endpoints(env) -> None:
    manager, provider = env["manager"], env["provider"]
    provider.challenge = 'Bearer realm="notes"'
    provider.prm = None
    provider.as_metadata = None
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    result = asyncio.run(manager.discover(TENANT, manifest))
    assert result.legacy is True
    assert result.authorization_endpoint == "https://mcp.example.com/authorize"
    assert result.token_endpoint == "https://mcp.example.com/token"


# ---------------------------------------------------------------------------
# Start: DCR, PKCE, state
# ---------------------------------------------------------------------------


def test_start_registers_client_and_binds_state(env) -> None:
    manager, provider, clock = env["manager"], env["provider"], env["clock"]
    started = asyncio.run(_start(env))
    url = urlsplit(started["authorization_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/authorize"
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert query["client_id"] == "client-1"
    assert query["redirect_uri"] == REDIRECT
    assert query["code_challenge_method"] == "S256"
    assert query["resource"] == MCP_URL
    assert query["scope"] == "notes.read"
    assert len(query["state"]) >= 43  # ≥ 256 bits of randomness
    # Dynamic registration: public client, exact redirect URI, every advertised scope.
    (registration,) = provider.registrations
    assert registration["client_name"] == "Tenant A via Automailic"  # no branding app name set
    assert registration["token_endpoint_auth_method"] == "none"
    assert registration["redirect_uris"] == [REDIRECT]
    assert set(registration["scope"].split()) == {"notes.read", "notes.write"}
    # The pending sign-in is keyed by sha256(state), secret-classified, and bound.
    key = state_key(hash_state(query["state"]))
    assert key.startswith(STATE_KEY_PREFIX) and is_secret_key(key)
    pending = asyncio.run(env["runtime"].persistence.get_config(TENANT, key))
    assert pending["server_id"] == "notes" and pending["tenant_id"] == TENANT
    assert pending["conversation_id"] == env["conversation_id"]
    assert pending["redirect_uri"] == REDIRECT and pending["app_origin"] == "https://app.example.com"
    assert _pkce(pending["code_verifier"]) == query["code_challenge"]
    assert pending["expires_at"] == pytest.approx(clock.now + 600)
    # A second start reuses the registration (no second DCR call).
    asyncio.run(_start(env))
    assert len(provider.registrations) == 1


def test_start_without_dcr_or_client_id_is_a_clear_error(env) -> None:
    provider = env["provider"]
    provider.as_metadata = {k: v for k, v in provider.as_metadata.items() if k != "registration_endpoint"}
    with pytest.raises(McpOAuthConfigError, match="client ID"):
        asyncio.run(_start(env))
    summary = asyncio.run(env["runtime"].setup_service.list_mcp_server_summaries(TENANT))
    (notes,) = [s for s in summary if s["server_id"] == "notes"]
    assert notes["auth"]["status"] == "error" and "client ID" in notes["auth"]["error"]


def test_pre_registered_confidential_client_uses_basic_auth(env) -> None:
    provider = env["provider"]
    runtime = env["runtime"]
    asyncio.run(runtime.persistence.set_config(TENANT, "mcp.secret.notes.oauth_client_secret", "shh-client-secret"))
    asyncio.run(env["register"]({"type": "oauth", "client_id": "preconfigured", "client_secret": {"secret_ref": "mcp.secret.notes.oauth_client_secret"}, "scopes": ["notes.read"]}))
    outcome = asyncio.run(_sign_in(env))
    assert outcome.status == "connected", outcome
    assert provider.registrations == []  # no DCR
    exchange = provider.token_forms[-1]
    assert exchange["client_id"] == "preconfigured" and "client_secret" not in exchange
    basic = [r for r in provider.requests if urlsplit(str(r.url)).path == "/token"][-1].headers["authorization"]
    assert base64.b64decode(basic.split()[1]).decode() == "preconfigured:shh-client-secret"


def test_client_secret_literal_refused_and_secure_field_collected(env) -> None:
    runtime = env["runtime"]
    with pytest.raises(ToolValidationError, match="secure input"):
        asyncio.run(env["register"]({"type": "oauth", "client_id": "abc", "client_secret": {"value": "plain"}}))
    asyncio.run(env["register"]({"type": "oauth", "client_id": "abc", "client_secret": {"secure_field": {"name": "secret", "description": "d"}}}))
    stored = asyncio.run(runtime.persistence.get_config(TENANT, "mcp.server.notes"))
    assert stored["auth"]["client_secret"] == {"value": None, "secret_ref": "mcp.secret.notes.oauth_client_secret", "secure_field": None}
    with pytest.raises(McpOAuthConfigError, match="hasn't been provided"):
        asyncio.run(_start(env))


def test_manifest_auth_validation() -> None:
    with pytest.raises(ValueError):
        McpServerManifest.model_validate({"id": "x", "name": "x", "transport": "stdio", "command": "node", "auth": {"type": "oauth"}})
    manifest = McpServerManifest.model_validate(
        {"id": "x", "name": "x", "transport": "http", "url": MCP_URL, "auth": {"scopes": ["a b", "c", "a"]}}
    )
    assert manifest.auth.scopes == ["a", "b", "c"]
    with pytest.raises(ValueError):
        McpServerManifest.model_validate({"id": "x", "name": "x", "transport": "http", "url": MCP_URL, "auth": {"authorization_server": "javascript:x"}})


# ---------------------------------------------------------------------------
# Callback: exchange, single use, expiry, binding, iss, errors
# ---------------------------------------------------------------------------


def test_complete_exchanges_code_and_stores_encrypted_tokens(env) -> None:
    runtime, provider = env["runtime"], env["provider"]
    outcome = asyncio.run(_sign_in(env))
    assert outcome.status == "connected" and outcome.server_id == "notes"
    assert outcome.app_origin == "https://app.example.com"
    exchange = provider.token_forms[-1]
    assert exchange["grant_type"] == "authorization_code" and exchange["redirect_uri"] == REDIRECT
    tokens = asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes")))
    assert tokens["access_token"].startswith("at-") and tokens["refresh_token"].startswith("rt-")
    assert tokens["scopes"] == ["notes.read"]
    # Encrypted at rest: the raw SQLite rows never hold the token.
    with sqlite3.connect(env["db"]) as db:
        tables = [row[0] for row in db.execute("select name from sqlite_master where type='table'")]
        dump = "\n".join(str(row) for table in tables for row in db.execute(f"select * from {table}"))  # noqa: S608
    assert tokens["access_token"] not in dump and tokens["refresh_token"] not in dump
    summary = asyncio.run(runtime.setup_service.list_mcp_server_summaries(TENANT))
    (notes,) = [s for s in summary if s["server_id"] == "notes"]
    assert notes["auth"]["status"] == "connected" and notes["auth"]["scopes"] == ["notes.read"]
    assert notes["auth"]["authorization_server"] == ISSUER
    connected = _events(env, EventType.MCP_OAUTH_CONNECTED)
    assert connected[-1]["server_id"] == "notes" and connected[-1]["server_name"] == "Notes"


def test_state_is_single_use_and_expires(env) -> None:
    manager, provider, clock = env["manager"], env["provider"], env["clock"]
    started = asyncio.run(_start(env))
    callback = provider.authorize(started["authorization_url"])
    assert asyncio.run(manager.complete_authorization(**callback)).status == "connected"
    replay = asyncio.run(manager.complete_authorization(**callback))
    assert replay.status == "failed" and replay.error == "invalid_state" and replay.server_id is None
    # Expired (10-minute TTL)
    started = asyncio.run(_start(env))
    callback = provider.authorize(started["authorization_url"])
    clock.now += 601
    expired = asyncio.run(manager.complete_authorization(**callback))
    assert expired.status == "failed" and expired.error == "expired_state"
    assert _events(env, EventType.MCP_OAUTH_FAILED)[-1]["error"] == "expired_state"
    # Unknown / missing state
    assert asyncio.run(manager.complete_authorization(state="nope", code="x")).error == "invalid_state"
    assert asyncio.run(manager.complete_authorization(state=None, code="x")).error == "invalid_state"


def test_state_bound_to_session_user_and_tenant(env) -> None:
    manager, provider = env["manager"], env["provider"]
    started = asyncio.run(_start(env, actor_user_id="user_a"))
    callback = provider.authorize(started["authorization_url"])
    wrong = asyncio.run(manager.complete_authorization(**callback, session_user_id="user_b", session_tenant_id=TENANT))
    assert wrong.status == "failed" and wrong.error == "session_mismatch"
    started = asyncio.run(_start(env, actor_user_id="user_a"))
    callback = provider.authorize(started["authorization_url"])
    other_tenant = asyncio.run(manager.complete_authorization(**callback, session_user_id="user_a", session_tenant_id="tenant_b"))
    assert other_tenant.error == "session_mismatch"
    started = asyncio.run(_start(env, actor_user_id="user_a"))
    callback = provider.authorize(started["authorization_url"])
    no_session = asyncio.run(manager.complete_authorization(**callback, require_session=True))
    assert no_session.error == "session_expired" and no_session.session_problem is True
    started = asyncio.run(_start(env, actor_user_id="user_a"))
    callback = provider.authorize(started["authorization_url"])
    ok = asyncio.run(manager.complete_authorization(**callback, session_user_id="user_a", session_tenant_id=TENANT, require_session=True))
    assert ok.status == "connected"


def test_iss_is_validated(env) -> None:
    manager, provider = env["manager"], env["provider"]
    started = asyncio.run(_start(env))
    callback = {**provider.authorize(started["authorization_url"]), "iss": "https://evil.example.com"}
    assert asyncio.run(manager.complete_authorization(**callback)).error == "issuer_mismatch"
    started = asyncio.run(_start(env))
    callback = provider.authorize(started["authorization_url"])
    callback.pop("iss")  # the AS advertises RFC 9207 support, so iss is required
    assert asyncio.run(manager.complete_authorization(**callback)).error == "issuer_mismatch"


def test_provider_error_and_token_error(env) -> None:
    manager, provider = env["manager"], env["provider"]
    started = asyncio.run(_start(env))
    state = parse_qs(urlsplit(started["authorization_url"]).query)["state"][0]
    denied = asyncio.run(manager.complete_authorization(state=state, code=None, error="access_denied", error_description="nope", iss=ISSUER))
    assert denied.status == "failed" and denied.error == "access_denied" and "cancelled" in denied.message
    failed = _events(env, EventType.MCP_OAUTH_FAILED)[-1]
    assert failed == {"server_id": "notes", "server_name": "Notes", "error": "access_denied", "error_description": "nope"}
    started = asyncio.run(_start(env))
    state = parse_qs(urlsplit(started["authorization_url"]).query)["state"][0]
    bad_code = asyncio.run(manager.complete_authorization(state=state, code="forged", iss=ISSUER))
    assert bad_code.status == "failed" and bad_code.error == "invalid_grant"


# ---------------------------------------------------------------------------
# Refresh, rotation, concurrency, expiry
# ---------------------------------------------------------------------------


def test_refresh_ahead_of_expiry_with_rotation(env) -> None:
    manager, provider, clock, runtime = env["manager"], env["provider"], env["clock"], env["runtime"]
    asyncio.run(_sign_in(env))
    first = asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes")))
    assert asyncio.run(manager.get_access_token(TENANT, "notes")) == first["access_token"]
    clock.now += 3600 - 30  # inside the 60 s refresh window
    token = asyncio.run(manager.get_access_token(TENANT, "notes"))
    second = asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes")))
    assert token == second["access_token"] != first["access_token"]
    assert second["refresh_token"] != first["refresh_token"]  # rotated
    refresh_form = provider.token_forms[-1]
    assert refresh_form["grant_type"] == "refresh_token" and refresh_form["resource"] == MCP_URL
    # Without rotation the old refresh token is kept.
    provider.rotate = False
    clock.now += 3600
    asyncio.run(manager.get_access_token(TENANT, "notes"))
    third = asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes")))
    assert third["refresh_token"] == second["refresh_token"] and third["access_token"] != second["access_token"]


def test_concurrent_refresh_hits_the_token_endpoint_once(env) -> None:
    manager, provider, clock = env["manager"], env["provider"], env["clock"]
    asyncio.run(_sign_in(env))
    clock.now += 7200
    provider.token_delay = 0.05
    before = len(provider.token_forms)

    async def many() -> list[str]:
        return await asyncio.gather(*(manager.get_access_token(TENANT, "notes") for _ in range(8)))

    tokens = asyncio.run(many())
    assert len(set(tokens)) == 1
    assert len(provider.token_forms) - before == 1


def test_revoked_refresh_token_expires_the_connection(env) -> None:
    manager, provider, clock, runtime = env["manager"], env["provider"], env["clock"], env["runtime"]
    asyncio.run(_sign_in(env))
    provider.refresh_error = (400, {"error": "invalid_grant", "error_description": "revoked"})
    clock.now += 7200
    with pytest.raises(McpSignInRequired) as caught:
        asyncio.run(manager.get_access_token(TENANT, "notes"))
    assert caught.value.reason == "expired"
    assert asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes"))) is None
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    assert asyncio.run(manager.auth_summary(TENANT, manifest))["status"] == "expired"


def test_transient_refresh_failure_keeps_tokens(env) -> None:
    manager, provider, clock, runtime = env["manager"], env["provider"], env["clock"], env["runtime"]
    asyncio.run(_sign_in(env))
    provider.refresh_error = (503, {"error": "temporarily_unavailable"})
    clock.now += 7200
    with pytest.raises(McpOAuthTransientError):
        asyncio.run(manager.get_access_token(TENANT, "notes"))
    assert asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes"))) is not None


def test_refresh_after_rejection_reuses_a_newer_token(env) -> None:
    manager, provider = env["manager"], env["provider"]
    asyncio.run(_sign_in(env))
    current = asyncio.run(manager.get_access_token(TENANT, "notes"))
    before = len(provider.token_forms)
    assert asyncio.run(manager.refresh_after_rejection(TENANT, "notes", "an-older-token")) == current
    assert len(provider.token_forms) == before  # someone already refreshed: no network call


# ---------------------------------------------------------------------------
# The httpx.Auth
# ---------------------------------------------------------------------------


def _mcp_client(env) -> httpx.AsyncClient:
    auth = McpOAuthHttpAuth(env["manager"], TENANT, "notes")
    return httpx.AsyncClient(transport=httpx.MockTransport(env["provider"].handler), auth=auth)


def test_http_auth_attaches_token_and_retries_after_401(env) -> None:
    provider, manager = env["provider"], env["manager"]
    asyncio.run(_sign_in(env))

    async def call(body: bytes = b"{}") -> httpx.Response:
        async with _mcp_client(env) as client:
            return await client.post(MCP_URL, content=body)

    response = asyncio.run(call())
    assert response.status_code == 200
    # The server forgets our token (e.g. rotated keys): 401 → refresh once → retried.
    provider.access.clear()
    response = asyncio.run(call())
    assert response.status_code == 200
    assert provider.token_forms[-1]["grant_type"] == "refresh_token"
    # A token the server keeps rejecting: → expired + sign-in required.
    original = provider._issue

    def issue_unusable(scope: str) -> dict[str, Any]:
        body = original(scope)
        provider.access.pop(body["access_token"], None)
        return body

    provider._issue = issue_unusable  # type: ignore[method-assign]
    provider.access.clear()
    with pytest.raises(McpSignInRequired) as caught:
        asyncio.run(call())
    assert caught.value.reason == "expired"
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    assert asyncio.run(manager.auth_summary(TENANT, manifest))["status"] == "expired"


def test_http_auth_insufficient_scope_records_the_union(env) -> None:
    manager = env["manager"]
    asyncio.run(_sign_in(env))

    async def call() -> httpx.Response:
        async with _mcp_client(env) as client:
            return await client.post(MCP_URL, content=b'{"method":"tools/call","params":{"name":"write_note"}}')

    with pytest.raises(McpSignInRequired) as caught:
        asyncio.run(call())
    assert caught.value.reason == "insufficient_scope"
    assert caught.value.scopes == ["notes.read", "notes.write"]
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    assert asyncio.run(manager.auth_summary(TENANT, manifest))["status"] == "needs_sign_in"
    # Re-consent asks for the union, then the write goes through.
    started = asyncio.run(_start(env))
    assert parse_qs(urlsplit(started["authorization_url"]).query)["scope"] == ["notes.read notes.write"]
    callback = env["provider"].authorize(started["authorization_url"])
    assert asyncio.run(manager.complete_authorization(**callback)).status == "connected"
    assert asyncio.run(call()).status_code == 200


def test_http_auth_without_tokens_requires_sign_in(env) -> None:
    async def call() -> None:
        async with _mcp_client(env) as client:
            await client.post(MCP_URL, content=b"{}")

    with pytest.raises(McpSignInRequired) as caught:
        asyncio.run(call())
    assert caught.value.reason == "not_connected"
    wrapped = RuntimeError("Client failed to connect")
    wrapped.__cause__ = ExceptionGroup("group", [caught.value])
    assert find_sign_in_required(wrapped) is caught.value


# ---------------------------------------------------------------------------
# Sign-in prompts, alerts, disconnect, forget — and no secrets anywhere
# ---------------------------------------------------------------------------


def test_prompts_are_deduplicated_and_waiting_conversations_are_woken(env) -> None:
    manager, runtime = env["manager"], env["runtime"]
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    exc = McpSignInRequired("notes", "not_connected")
    message = asyncio.run(manager.handle_sign_in_required(TENANT, manifest, exc, conversation_id=env["conversation_id"]))
    assert "Sign in to Notes" in message
    asyncio.run(manager.handle_sign_in_required(TENANT, manifest, exc, conversation_id=env["conversation_id"]))
    required = _events(env, EventType.MCP_OAUTH_REQUIRED)
    assert len(required) == 1  # one card per conversation/reason/connection
    assert required[0] == {
        "server_id": "notes",
        "server_name": "Notes",
        "reason": "not_connected",
        "scopes": None,
        "authorization_server": None,
        "provider_host": None,
        "group_id": None,
    }
    # Signing in from elsewhere (no conversation) still wakes the waiting conversation.
    outcome = asyncio.run(_sign_in(env, conversation_id=None))
    assert outcome.status == "connected"
    assert _events(env, EventType.MCP_OAUTH_CONNECTED)[-1]["server_id"] == "notes"
    doc = asyncio.run(runtime.persistence.get_config(TENANT, status_key("notes")))
    assert doc["waiting"] == []


def test_expiry_raises_one_reconnect_alert_resolved_on_reconnect(env) -> None:
    manager, alerts = env["manager"], env["alerts"]
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    exc = McpSignInRequired("notes", "expired")
    for _ in range(3):
        asyncio.run(manager.handle_sign_in_required(TENANT, manifest, exc, conversation_id=env["conversation_id"]))
    (alert,) = alerts.list(TENANT)
    assert alert.category == "connection" and alert.title == "Reconnect Notes" and alert.count == 1
    assert alert.metadata == {"action": {"kind": "mcp_sign_in", "server_id": "notes", "server_name": "Notes"}}
    assert alert.severity.value == "warning"
    asyncio.run(_sign_in(env))
    assert alerts.list(TENANT) == []  # auto-resolved


def test_disconnect_revokes_and_forget_removes_everything(env) -> None:
    manager, provider, runtime = env["manager"], env["provider"], env["runtime"]
    asyncio.run(_sign_in(env))
    tokens = asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes")))
    assert asyncio.run(manager.disconnect(TENANT, "notes")) == {"status": "needs_sign_in"}
    assert [form["token_type_hint"] for form in provider.revocations] == ["refresh_token", "access_token"]
    assert provider.revocations[0]["token"] == tokens["refresh_token"]
    assert asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes"))) is None
    manifest = asyncio.run(manager.load_manifest(TENANT, "notes"))
    assert asyncio.run(manager.auth_summary(TENANT, manifest))["status"] == "needs_sign_in"
    # Unregistering the server forgets all of it: tokens, clients, status, pending states.
    asyncio.run(_sign_in(env))
    asyncio.run(_start(env))
    asyncio.run(runtime.setup_service.unregister_tooling(TENANT, "notes", actor="test"))
    keys = asyncio.run(runtime.persistence.list_config_keys(TENANT))
    assert not [k for k in keys if k.startswith(("mcp.secret.oauth", "mcp.oauth.")) or k == clients_key("notes")]


def test_no_secret_reaches_events_results_or_plaintext_config(env) -> None:
    manager, provider, runtime = env["manager"], env["provider"], env["runtime"]
    started = asyncio.run(_start(env))
    callback = provider.authorize(started["authorization_url"])
    state = callback["state"]
    code = callback["code"]
    pending = asyncio.run(runtime.persistence.get_config(TENANT, state_key(hash_state(state))))
    verifier = pending["code_verifier"]
    outcome = asyncio.run(manager.complete_authorization(**callback))
    tokens = asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("notes")))
    secrets_seen = [tokens["access_token"], tokens["refresh_token"], code, verifier, state]
    # plaintext (non-secret-classified) config
    for key in asyncio.run(runtime.persistence.list_config_keys(TENANT)):
        if is_secret_key(key):
            continue
        dumped = json.dumps(asyncio.run(runtime.persistence.get_config(TENANT, key)), default=str)
        for secret in secrets_seen:
            assert secret not in dumped, key
    # events, the callback outcome, and the API summary
    events = asyncio.run(runtime.persistence.list_events(TENANT, env["conversation_id"]))
    blob = json.dumps([e.model_dump(mode="json") for e in events]) + repr(outcome)
    blob += json.dumps(asyncio.run(runtime.setup_service.list_mcp_server_summaries(TENANT)), default=str)
    for secret in secrets_seen:
        assert secret not in blob


def test_resource_indicator_uses_the_exact_prm_parent_resource(env) -> None:
    provider = env["provider"]
    provider.prm = {**provider.prm, "resource": "https://mcp.example.com"}  # a parent of /mcp, bare host
    started = asyncio.run(_start(env))
    query = parse_qs(urlsplit(started["authorization_url"]).query)
    assert query["resource"] == ["https://mcp.example.com"]  # not "https://mcp.example.com/"
    callback = provider.authorize(started["authorization_url"])
    assert asyncio.run(env["manager"].complete_authorization(**callback)).status == "connected"
    assert provider.token_forms[-1]["resource"] == "https://mcp.example.com"


def test_config_import_oauth_block_never_stores_the_client_secret() -> None:
    from automailic.mcp_config_import import plan_mcp_import

    document = {
        "mcpServers": {
            "Figma": {"type": "http", "url": "https://mcp.figma.example/mcp", "oauth": {"clientId": "fig-app", "clientSecret": "literal-secret", "scopes": "files:read"}},
            "Plain": {"type": "http", "url": "https://mcp.plain.example/mcp"},
            "Ours": {"type": "sse", "url": "https://x.example/sse", "auth": {"type": "oauth", "scopes": ["a", "b"], "authorization_server": "https://auth.x.example"}},
        }
    }
    figma, plain, ours = plan_mcp_import(document, environ={})
    assert figma.manifest.auth.client_id == "fig-app" and figma.manifest.auth.scopes == ["files:read"]
    assert figma.manifest.auth.client_secret.secure_field is not None  # collected via secure input
    assert "literal-secret" not in figma.manifest.model_dump_json()
    assert any("not stored" in warning for warning in figma.warnings)
    assert plain.manifest.auth is None  # detected from the 401 challenge at connect time
    assert ours.manifest.auth.authorization_server == "https://auth.x.example" and ours.manifest.auth.scopes == ["a", "b"]


def test_each_sign_in_reports_its_result_by_attempt_id(env) -> None:
    """A client its sign-in window can't message (the desktop app's system browser, a popup
    whose provider severed window.opener) asks GET /api/mcp/oauth/attempts/{id} instead."""
    manager, provider, clock = env["manager"], env["provider"], env["clock"]
    started = asyncio.run(_start(env))
    attempt = started["attempt_id"]
    assert asyncio.run(manager.attempt_result(TENANT, attempt, caller=None)) == {"status": "pending", "server_id": "notes"}
    outcome = asyncio.run(manager.complete_authorization(**provider.authorize(started["authorization_url"])))
    assert outcome.status == "connected" and outcome.opened_outside is False
    assert asyncio.run(manager.attempt_result(TENANT, attempt, caller=None)) == {"status": "connected", "server_id": "notes"}

    # A failure carries its error code (never the provider's description).
    started = asyncio.run(_start(env))
    callback = provider.authorize(started["authorization_url"])
    callback["code"] = None
    asyncio.run(manager.complete_authorization(**callback, error="access_denied", error_description="nope <b>"))
    assert asyncio.run(manager.attempt_result(TENANT, started["attempt_id"], caller=None)) == {
        "status": "failed",
        "server_id": "notes",
        "error": "access_denied",
    }

    # Unknown, oversized, other tenant: nothing. Results expire with the sign-in window.
    assert asyncio.run(manager.attempt_result(TENANT, "nope", caller=None)) is None
    assert asyncio.run(manager.attempt_result(TENANT, "x" * 65, caller=None)) is None
    assert asyncio.run(manager.attempt_result("tenant_b", attempt, caller=None)) is None
    clock.now += 601
    assert asyncio.run(manager.attempt_result(TENANT, attempt, caller=None)) is None


def test_an_attempt_is_only_its_starters_to_ask_about(env) -> None:
    manager = env["manager"]
    started = asyncio.run(_start(env, actor_user_id="user_a"))
    attempt = started["attempt_id"]
    assert asyncio.run(manager.attempt_result(TENANT, attempt, caller="user_b")) is None
    assert asyncio.run(manager.attempt_result(TENANT, attempt, caller="user_a"))["status"] == "pending"


def test_a_sign_in_opened_outside_is_marked_for_the_callback_page(env) -> None:
    manager, provider = env["manager"], env["provider"]
    started = asyncio.run(_start(env, opened_outside=True))
    outcome = asyncio.run(manager.complete_authorization(**provider.authorize(started["authorization_url"])))
    assert outcome.status == "connected" and outcome.opened_outside is True
