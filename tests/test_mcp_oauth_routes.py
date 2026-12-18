"""HTTP surface of the MCP OAuth sign-in (src/automailic/api/routes/mcp_oauth.py) and the
agent tools (src/automailic/setup/mcp_oauth_tools.py): tenant isolation, session binding of
the callback, the redirect/app origin rules, request validation, the callback page's
lockdown, access-log redaction, and mcp.sign_in / mcp.auth_status / mcp.sign_out.
"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

pytest.importorskip("mcp")

from fastapi.testclient import TestClient  # noqa: E402

from automailic.alerts import AlertStore  # noqa: E402
from automailic.api import ApiSettings, create_app  # noqa: E402
from automailic.api.routes.mcp_oauth import (  # noqa: E402
    _CallbackQueryRedactor,
    _install_access_log_redaction,
    render_callback_page,
)
from automailic.auth import VerifiedIdentity  # noqa: E402
from automailic.events import EventType  # noqa: E402
from automailic.mcp_oauth import CallbackOutcome, tokens_key  # noqa: E402
from automailic.setup.models import ToolRegistrationManifest  # noqa: E402
from automailic.tool_framework import ToolInvocationStatus  # noqa: E402

from tests.support_setup_runtime import seed_setup_runtime  # noqa: E402
from tests.test_mcp_oauth import ISSUER, MCP_URL, FakeProvider, _resolver  # noqa: E402
from tests.test_tenant_isolation_routes import (  # noqa: E402
    _FakeVerifier,
    _mint_session_cookie,
    _seed_two_tenant_runtime,
)


def _wire(runtime, provider: FakeProvider) -> None:
    runtime.setup_service.mcp_oauth.configure(
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)),
        resolver=_resolver({}),
        alert_store=AlertStore(),
    )


def _register(runtime, tenant_id: str, server_id: str = "notes") -> None:
    manifest = ToolRegistrationManifest.model_validate(
        {
            "type": "mcp_server",
            "server": {"id": server_id, "name": "Notes", "transport": "http", "url": MCP_URL, "auth": {"type": "oauth"}},
        }
    )
    asyncio.run(runtime.setup_service.register_tool_manifest(tenant_id, manifest, actor="test"))


def _session_app(runtime, *, require_session: bool = False):
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    return create_app(
        runtime, ApiSettings(docs_enabled=False, require_session=require_session), identity_verifiers={"microsoft": verifier}
    )


# ---------------------------------------------------------------------------
# Tenant isolation / sessions
# ---------------------------------------------------------------------------


def test_start_and_disconnect_are_pinned_to_the_session_tenant(tmp_path) -> None:
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    provider = FakeProvider()
    _wire(runtime, provider)
    _register(runtime, "tenant_a")
    _register(runtime, "tenant_b")
    app = _session_app(runtime)
    with TestClient(app) as client:
        csrf = _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        headers = {"X-CSRF-Token": csrf, "X-Tenant-Id": "tenant_b"}
        assert client.post("/api/mcp/servers/notes/oauth/start", json={}, headers=headers).status_code == 403
        assert client.post("/api/mcp/servers/notes/oauth/disconnect", headers=headers).status_code == 403
        # Its own tenant works, and the session user is bound into the pending state.
        started = client.post("/api/mcp/servers/notes/oauth/start", json={}, headers={"X-CSRF-Token": csrf})
        assert started.status_code == 200, started.text
        assert client.post("/api/mcp/servers/nope/oauth/start", json={}, headers={"X-CSRF-Token": csrf}).status_code == 404
        callback = provider.authorize(started.json()["authorization_url"])
        page = client.get("/api/mcp/oauth/callback", params=callback)
        assert page.status_code == 200 and '"status": "connected"' in page.text
    assert asyncio.run(runtime.persistence.get_config("tenant_a", tokens_key("notes"))) is not None
    assert asyncio.run(runtime.persistence.get_config("tenant_b", tokens_key("notes"))) is None


def test_callback_refuses_a_state_started_in_another_tenant(tmp_path) -> None:
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    provider = FakeProvider()
    _wire(runtime, provider)
    _register(runtime, "tenant_b")
    started = asyncio.run(
        runtime.setup_service.mcp_oauth.start_authorization(
            "tenant_b",
            "notes",
            redirect_uri="http://127.0.0.1:5173/api/mcp/oauth/callback",
            app_origin="http://127.0.0.1:5173",
            actor_user_id="user_b",
        )
    )
    app = _session_app(runtime)
    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        page = client.get("/api/mcp/oauth/callback", params=provider.authorize(started["authorization_url"]))
    assert page.status_code == 401  # the friendly "signed in as someone else" page
    assert '"error": "session_mismatch"' in page.text and "as a different user" in page.text
    assert asyncio.run(runtime.persistence.get_config("tenant_b", tokens_key("notes"))) is None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/mcp/servers/notes/oauth/start"),
        ("POST", "/api/mcp/servers/notes/oauth/disconnect"),
    ],
)
def test_enforced_mode_requires_a_session(tmp_path, method: str, path: str) -> None:
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.request(method, path, json={} if method == "POST" else None)
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Origins, validation, errors
# ---------------------------------------------------------------------------


@pytest.fixture()
def app_env(tmp_path):
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    provider = FakeProvider()
    _wire(runtime, provider)
    _register(runtime, "tenant_a")
    return runtime, provider, conversation_id


def _redirect_uri(response) -> str:
    assert response.status_code == 200, response.text
    return parse_qs(urlsplit(response.json()["authorization_url"]).query)["redirect_uri"][0]


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Origin": "http://127.0.0.1:5173"}, "http://127.0.0.1:5173/api/mcp/oauth/callback"),  # Vite dev proxy
        ({"Origin": "http://localhost:3000"}, "http://localhost:3000/api/mcp/oauth/callback"),
        ({"Origin": "http://testserver"}, "http://testserver/api/mcp/oauth/callback"),  # the public origin
        ({}, "http://testserver/api/mcp/oauth/callback"),
        ({"X-Forwarded-Proto": "https", "X-Forwarded-Host": "app.example.com"}, "https://app.example.com/api/mcp/oauth/callback"),
    ],
)
def test_redirect_uri_follows_the_app_origin(app_env, headers: dict[str, str], expected: str) -> None:
    runtime, _, _ = app_env
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        response = client.post("/api/mcp/servers/notes/oauth/start", json={}, headers=headers)
    assert _redirect_uri(response) == expected


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
def test_cross_site_oauth_start_is_refused(app_env, origin: str) -> None:
    """A foreign page can't start a connect flow at all (HostOriginGuard)."""
    runtime, _, _ = app_env
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        response = client.post("/api/mcp/servers/notes/oauth/start", json={}, headers={"Origin": origin})
    assert response.status_code == 403 and response.json()["error"]["code"] == "origin_not_allowed"


def test_start_request_validation_and_errors(app_env, tmp_path) -> None:
    runtime, provider, conversation_id = app_env
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        assert client.post("/api/mcp/servers/notes/oauth/start").status_code == 200  # no body
        assert client.post("/api/mcp/servers/notes/oauth/start", json={}).status_code == 200
        ok = client.post("/api/mcp/servers/notes/oauth/start", json={"conversation_id": conversation_id})
        assert ok.status_code == 200 and set(ok.json()) == {"authorization_url", "expires_at", "attempt_id"}
        assert ok.json()["authorization_url"].startswith("https://")
        extra = client.post("/api/mcp/servers/notes/oauth/start", json={"conversation_id": conversation_id, "x": 1})
        assert extra.status_code == 422
        unknown_conversation = client.post("/api/mcp/servers/notes/oauth/start", json={"conversation_id": "nope"})
        assert unknown_conversation.status_code == 404
        # A stored registration is reused even if the server stops offering DCR…
        provider.as_metadata = {k: v for k, v in provider.as_metadata.items() if k != "registration_endpoint"}
        assert client.post("/api/mcp/servers/notes/oauth/start", json={}).status_code == 200
        # …but a server with neither DCR nor a configured client id is a clear 422.
        _register(runtime, "tenant_a", "other")
        broken = client.post("/api/mcp/servers/other/oauth/start", json={})
        assert broken.status_code == 422
        assert broken.json()["error"]["code"] == "mcp_oauth_config" and "client ID" in broken.json()["error"]["message"]
        servers = client.get("/api/mcp/servers").json()["servers"]
        (other,) = [s for s in servers if s["server_id"] == "other"]
        assert other["auth"]["status"] == "error"
        # stdio / unknown servers
        assert client.post("/api/mcp/servers/nope/oauth/disconnect").status_code == 404


def test_callback_without_a_valid_state_renders_a_failure_page(app_env) -> None:
    runtime, _, _ = app_env
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        page = client.get("/api/mcp/oauth/callback", params={"code": "x", "state": "forged"})
        assert page.status_code == 400
        assert "expired or was already used" in page.text
        assert "var t=null" in page.text  # no postMessage target without a known state
        denied = client.get("/api/mcp/oauth/callback", params={"error": "access_denied"})
        assert denied.status_code == 400


# ---------------------------------------------------------------------------
# The callback page and the access log
# ---------------------------------------------------------------------------


def test_callback_page_is_locked_down_and_escapes_provider_text() -> None:
    hostile = '</script><script>alert(1)</script>\u2028"'
    response = render_callback_page(
        CallbackOutcome(
            status="failed",
            server_id="notes",
            server_name=hostile,
            app_origin="http://127.0.0.1:5173",
            error=hostile,
            message=f"Signing in didn't complete: {hostile}",
        )
    )
    body = response.body.decode()
    csp = response.headers["content-security-policy"]
    nonce = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)
    assert body.count(f'nonce="{nonce}"') == 2  # one <style>, one <script>
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "base-uri 'none'" in csp
    assert body.count("<script") == 1 and "alert(1)</script>" not in body
    script = body.split(f'<script nonce="{nonce}">', 1)[1].split("</script>", 1)[0]
    assert "\u2028" not in script and "</" not in script  # JSON-escaped for a <script> context
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert 'o.postMessage(m,t)' in body and 'var t="http://127.0.0.1:5173"' in body
    assert "automailic.mcp_oauth.pending" in body and 'location.replace(d)' in body


def test_access_log_redacts_the_callback_query() -> None:
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", "/api/mcp/oauth/callback?code=secret-code&state=secret-state", "1.1", 200), None,
    )
    assert _CallbackQueryRedactor().filter(record) is True
    message = record.getMessage()
    assert "secret-code" not in message and "secret-state" not in message
    assert "/api/mcp/oauth/callback?<redacted>" in message
    # Installed on uvicorn's access logger when the routes register (idempotently).
    _install_access_log_redaction()
    _install_access_log_redaction()
    installed = [f for f in logging.getLogger("uvicorn.access").filters if isinstance(f, _CallbackQueryRedactor)]
    assert len(installed) == 1


# ---------------------------------------------------------------------------
# Agent tools
# ---------------------------------------------------------------------------


def _call(runtime, conversation_id: str, tool: str, args: dict) -> object:
    return asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", tool, args))


def test_agent_tools_sign_in_status_and_sign_out(app_env) -> None:
    runtime, provider, conversation_id = app_env
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test"))
    status = _call(runtime, conversation_id, "mcp.auth_status", {"server_id": "notes"})
    assert status.status == ToolInvocationStatus.COMPLETED
    assert status.result.data["servers"][0]["auth"] == {"type": "oauth", "status": "needs_sign_in"}

    requested = _call(runtime, conversation_id, "mcp.sign_in", {"server_id": "notes"})
    assert requested.status == ToolInvocationStatus.COMPLETED  # no approval: side-effect-free
    data = requested.result.data
    assert data["status"] == "sign_in_requested" and data["server_id"] == "notes" and data["server_name"] == "Notes"
    assert "STOP" in data["instructions"]
    events = asyncio.run(runtime.persistence.list_events("tenant_a", conversation_id))
    cards = [e.payload.model_dump() for e in events if e.type == EventType.MCP_OAUTH_REQUIRED]
    assert cards[-1]["reason"] == "not_connected" and cards[-1]["server_id"] == "notes"

    # Complete a sign-in out of band, then the tool reports it.
    manager = runtime.setup_service.mcp_oauth
    started = asyncio.run(
        manager.start_authorization(
            "tenant_a", "notes", redirect_uri="https://app.example.com/api/mcp/oauth/callback", app_origin=None
        )
    )
    assert asyncio.run(manager.complete_authorization(**provider.authorize(started["authorization_url"]))).status == "connected"
    again = _call(runtime, conversation_id, "mcp.sign_in", {"server_id": "notes"})
    assert again.result.data["status"] == "already_connected"
    status = _call(runtime, conversation_id, "mcp.auth_status", {})
    (notes,) = [s for s in status.result.data["servers"] if s["server_id"] == "notes"]
    assert notes["auth"]["status"] == "connected" and notes["auth"]["authorization_server"] == ISSUER

    # sign_out has side effects → approval-gated.
    gated = _call(runtime, conversation_id, "mcp.sign_out", {"server_id": "notes"})
    assert gated.status == ToolInvocationStatus.PENDING_APPROVAL
    assert _call(runtime, conversation_id, "mcp.sign_in", {"server_id": "missing"}).result.data["status"] == "error"


def test_sign_in_probes_servers_not_yet_known_to_use_oauth(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    provider = FakeProvider()
    _wire(runtime, provider)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test"))
    for server_id, url in (("open", "https://open.example.com/mcp"), ("locked", MCP_URL)):
        manifest = ToolRegistrationManifest.model_validate(
            {"type": "mcp_server", "server": {"id": server_id, "name": server_id.title(), "transport": "http", "url": url}}
        )
        asyncio.run(runtime.setup_service.register_tool_manifest("tenant_a", manifest, actor="test"))
    original = provider.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "open.example.com":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 0, "result": {}})
        return original(request)

    runtime.setup_service.mcp_oauth.configure(
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    open_result = _call(runtime, conversation_id, "mcp.sign_in", {"server_id": "open"}).result.data
    assert open_result["status"] == "not_applicable"
    locked = _call(runtime, conversation_id, "mcp.sign_in", {"server_id": "locked"}).result.data
    assert locked["status"] == "sign_in_requested"
    stored = asyncio.run(runtime.persistence.get_config("tenant_a", "mcp.server.locked"))
    assert stored["auth"]["type"] == "oauth"
    events = asyncio.run(runtime.persistence.list_events("tenant_a", conversation_id))
    card = [e.payload.model_dump() for e in events if e.type == EventType.MCP_OAUTH_REQUIRED][-1]
    assert card["server_id"] == "locked" and card["authorization_server"] == ISSUER


def test_start_refuses_a_conversation_the_session_cannot_see(tmp_path) -> None:
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    provider = FakeProvider()
    _wire(runtime, provider)
    _register(runtime, "tenant_a")
    # A tenant_a conversation on a mailbox the session isn't bound to.
    from automailic.domain import Mailbox, User

    asyncio.run(runtime.persistence.upsert_user(User(id="user_other", tenant_id="tenant_a", email="x@example.com")))
    asyncio.run(
        runtime.persistence.upsert_mailbox(
            Mailbox(id="mailbox_other", tenant_id="tenant_a", user_id="user_other", provider="fake", address="x@example.com")
        )
    )
    from tests.support_setup_runtime import make_raw_message

    other = asyncio.run(runtime.conversation_manager.ingest_message("mailbox_other", make_raw_message()))
    app = _session_app(runtime)
    with TestClient(app) as client:
        csrf = _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        response = client.post(
            "/api/mcp/servers/notes/oauth/start", json={"conversation_id": other.conversation_id}, headers={"X-CSRF-Token": csrf}
        )
    assert response.status_code == 403


def test_callback_page_for_a_sign_in_opened_in_the_system_browser() -> None:
    """The desktop app learns the result itself: send the user back to it, and never load
    the app in a browser that may not even be signed in to it."""
    for status in ("connected", "failed"):
        response = render_callback_page(
            CallbackOutcome(status=status, server_id="notes", server_name="Notes", app_origin=None, opened_outside=True)
        )
        body = response.body.decode()
        assert "Return to the Automailic app" in body
        assert "location.replace" not in body and "postMessage" not in body
        assert "window.close()" in body
    # A session problem still says so (the user has to sign in to Automailic first).
    response = render_callback_page(
        CallbackOutcome(status="failed", error="session_expired", server_id="notes", session_problem=True, opened_outside=True)
    )
    assert "Return to the Automailic app" not in response.body.decode()
    assert "Your session expired" in response.body.decode()
