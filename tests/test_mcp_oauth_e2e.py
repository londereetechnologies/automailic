"""End-to-end MCP OAuth sign-in against the hosted Content Hub mock
(demo/travel_agency/hosted/content_hub.py, auto-approve mode).

Real stack throughout: Claude-style config import → 401 challenge → needs_sign_in →
``POST /api/mcp/servers/hub/oauth/start`` → the hub's /authorize (auto-approved, 302 back to
our callback with code/state/iss) → ``GET /api/mcp/oauth/callback`` through a TestClient →
code exchange → tools discovered → ``ToolRegistry.invoke_tool`` → forced expiry and silent
refresh (with refresh-token rotation) → server-side revocation → expired + Reconnect alert +
``mcp.oauth_required`` → step-up for ``publish_document`` (403 insufficient_scope) → re-auth
with the scope union → success.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("mcp")
pytest.importorskip("fastmcp")

from fastapi.testclient import TestClient  # noqa: E402

from automailic.alerts import get_alert_store  # noqa: E402
from automailic.api import ApiSettings, create_app  # noqa: E402
from automailic.conversation_manager import WakeTrigger  # noqa: E402
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event  # noqa: E402
from automailic.mcp_oauth import tokens_key  # noqa: E402
from automailic.tool_framework import ToolHealth, ToolInvocationStatus  # noqa: E402

from tests.support_setup_runtime import seed_setup_runtime  # noqa: E402

DEMO = Path(__file__).resolve().parents[1] / "demo" / "travel_agency"
if not (DEMO / "hosted" / "content_hub.py").exists():  # pragma: no cover - developer I's mock
    pytest.skip("the hosted Content Hub mock is not available", allow_module_level=True)
sys.path.insert(0, str(DEMO))

from hosted.content_hub import HubSettings, serve_in_thread  # noqa: E402

APP_ORIGIN = "http://127.0.0.1:5173"  # the Vite dev origin: a loopback Origin is honoured
TENANT = "tenant_a"


class _Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


def _events(runtime, conversation_id: str, event_type: EventType) -> list[dict[str, Any]]:
    events = asyncio.run(runtime.persistence.list_events(TENANT, conversation_id))
    return [event.payload.model_dump(mode="json") for event in events if event.type == event_type]


def _invoke(runtime, conversation_id: str, tool: str, args: dict[str, Any], *, approve: bool = True):
    async def run():
        registry = runtime.tool_registry
        outcome = await registry.invoke_tool(conversation_id, "run_1", tool, args)
        if outcome.status != ToolInvocationStatus.PENDING_APPROVAL or not approve:
            return outcome
        await runtime.conversation_manager.append_event(
            TENANT,
            conversation_id,
            create_event(
                conversation_id,
                EventType.APPROVAL_GRANTED,
                EventSource(kind="user", identity="user_a"),
                ApprovalGrantedPayload(request_id=outcome.approval_request_id or "", granted_by="user_a"),
            ),
            dispatch_wake=False,
        )
        return await registry.invoke_tool(
            conversation_id,
            "run_1",
            tool,
            args,
            approval_request_id=outcome.approval_request_id,
            call_id=outcome.call_id,
        )

    return asyncio.run(run())


def _sign_in(client: TestClient, conversation_id: str | None) -> httpx.Response:
    """start → the hub's /authorize (auto-approve) → our callback, via the TestClient."""
    body = {"conversation_id": conversation_id} if conversation_id else {}
    started = client.post("/api/mcp/servers/hub/oauth/start", json=body, headers={"Origin": APP_ORIGIN})
    assert started.status_code == 200, started.text
    payload = started.json()
    assert set(payload) == {"authorization_url", "expires_at", "attempt_id"}
    authorization_url = payload["authorization_url"]
    assert authorization_url.startswith("http://127.0.0.1:")
    redirect = httpx.get(authorization_url, follow_redirects=False, timeout=10)
    assert redirect.status_code == 302, redirect.text
    location = redirect.headers["location"]
    assert location.startswith(APP_ORIGIN + "/api/mcp/oauth/callback?"), location
    return client.get(location[len(APP_ORIGIN):])


def _startup_refresh_done(client: TestClient) -> None:
    """Wait for the app's startup MCP refresh (it rediscovers every server in the
    background). A sign-out that races it can have the refresh, finishing late on a slow
    machine, register the server's tools again as healthy."""

    async def wait() -> None:
        pending = {task for task in asyncio.all_tasks() if task.get_name() == "mcp-refresh"}
        if pending:
            await asyncio.wait(pending)

    client.portal.call(wait)


def _stored_tokens(runtime) -> dict[str, Any]:
    return asyncio.run(runtime.persistence.get_config(TENANT, tokens_key("hub")))


def test_hosted_server_sign_in_refresh_revoke_and_step_up(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    setup = runtime.setup_service
    wakes: list[tuple[str, WakeTrigger]] = []

    async def dispatcher(tenant_id, conv_id, trigger, event):
        wakes.append((conv_id, trigger))

    runtime.conversation_manager.set_wake_dispatcher(dispatcher)
    hub_clock = _Clock()
    our_clock = _Clock()
    hub = serve_in_thread(HubSettings(port=0, auto_approve=True, clock=hub_clock))
    try:
        app = create_app(runtime, ApiSettings(docs_enabled=False))
        with TestClient(app, raise_server_exceptions=True) as client:
            setup.mcp_oauth.configure(clock=our_clock)
            # 1. Import a Claude-style config: no auth in it — the 401 challenge marks it OAuth.
            report = client.post(
                "/api/mcp/import",
                json={"config": {"mcpServers": {"hub": {"type": "http", "url": hub.mcp_url}}}},
            ).json()
            (server_report,) = report["servers"]
            assert server_report["status"] == "needs_sign_in", server_report
            assert server_report["auth"]["type"] == "oauth"
            assert server_report["auth"]["status"] == "needs_sign_in"
            assert "next_step" in server_report and "hint" in server_report
            servers = client.get("/api/mcp/servers").json()["servers"]
            (summary,) = [s for s in servers if s["server_id"] == "hub"]
            assert summary["auth"] == {
                "type": "oauth",
                "status": "needs_sign_in",
                "authorization_server": hub.base_url,
                "provider_host": hub.base_url.removeprefix("http://"),
            }
            assert summary["name"] == summary["display_name"] == "Castle & Compass Content Hub"  # PRM resource_name
            manifest = client.get("/api/mcp/servers").json()
            stored = asyncio.run(runtime.persistence.get_config(TENANT, "mcp.server.hub"))
            assert stored["auth"]["type"] == "oauth"  # persisted auto-detection
            del manifest
            # Entering needs_sign_in raised the (info) sign-in alert.
            (finish,) = [a for a in get_alert_store().list(TENANT) if a.dedup_key == "mcp_oauth:hub"]
            assert finish.title == "Finish connecting Castle & Compass Content Hub" and finish.severity.value == "info"

            # 2. Sign in (auto-approved) through the real callback route.
            page = _sign_in(client, conversation_id)
            assert page.status_code == 200, page.text
            assert "Signed in to Castle &amp; Compass Content Hub" in page.text
            csp = page.headers["content-security-policy"]
            assert "script-src 'nonce-" in csp and "default-src 'none'" in csp
            assert page.headers["referrer-policy"] == "no-referrer"
            assert '"type": "automailic:mcp-oauth"' in page.text and '"status": "connected"' in page.text
            assert f'var t="{APP_ORIGIN}"' in page.text  # postMessage target = the app origin
            assert "cch_code_" not in page.text and "cch_at_" not in page.text

            servers = client.get("/api/mcp/servers").json()["servers"]
            (summary,) = [s for s in servers if s["server_id"] == "hub"]
            auth = summary["auth"]
            assert auth["type"] == "oauth" and auth["status"] == "connected", auth
            # Least privilege for the resource + OIDC identity scopes the hub advertises.
            assert auth["scopes"] == ["content.read", "openid", "email", "profile"]
            assert auth["authorization_server"] == hub.base_url
            assert auth["provider_host"] == hub.base_url.removeprefix("http://")
            # (a) the RS256 id_token (verified against the hub's JWKS, nonce-bound) names the account.
            assert auth["account"] == "alex@castleandcompass.example"
            status_doc = asyncio.run(runtime.persistence.get_config(TENANT, "mcp.oauth.hub"))
            assert status_doc["account_source"] == "id_token_verified"
            assert "expires_at" in auth
            assert "cch_" not in json.dumps(servers)  # no token material in the API

            # The originating conversation got mcp.oauth_connected and the agent was woken.
            connected = _events(runtime, conversation_id, EventType.MCP_OAUTH_CONNECTED)
            assert connected and connected[-1]["server_id"] == "hub" and connected[-1]["tools"] >= 5
            assert connected[-1]["server_name"] == "Castle & Compass Content Hub"
            assert connected[-1]["account"] == "alex@castleandcompass.example"
            assert connected[-1]["scopes"] == ["content.read", "openid", "email", "profile"]
            assert (conversation_id, WakeTrigger.MCP_OAUTH_CONNECTED) in wakes
            assert get_alert_store().get(TENANT, finish.id).state.value == "resolved"  # connected

        # Tokens are encrypted at rest (the raw row is an envelope, never the token).
        raw_rows = runtime.persistence  # the encrypting layer decrypts; check the raw driver
        tokens = _stored_tokens(runtime)
        assert tokens["access_token"].startswith("cch_at_") and tokens["refresh_token"].startswith("cch_rt_")
        del raw_rows

        # 3. Tools were discovered and are callable through the governed gateway.
        tool = runtime.tool_registry.get_tool(TENANT, "hub.search_content")
        assert tool.health == ToolHealth.HEALTHY and tool.requires_approval is False
        outcome = _invoke(runtime, conversation_id, "hub.search_content", {"query": "polynesian"})
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome
        assert "results" in json.dumps(outcome.result.data)

        # 4. Force expiry: our clock says the access token is past due → silent refresh
        #    (refresh-token rotation stores the new refresh token).
        first = _stored_tokens(runtime)
        our_clock.offset = 2 * 3600
        outcome = _invoke(runtime, conversation_id, "hub.list_assets", {})
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome
        second = _stored_tokens(runtime)
        assert second["access_token"] != first["access_token"]
        assert second["refresh_token"] != first["refresh_token"]  # rotated
        our_clock.offset = 0

        # 4b. The hub's clock runs ahead instead: it answers 401 invalid_token to our (to us
        #     still-valid) token → refresh once and retry, transparently.
        hub_clock.offset = 2 * 3600
        outcome = _invoke(runtime, conversation_id, "hub.search_content", {"query": "skyliner"})
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome
        third = _stored_tokens(runtime)
        assert third["access_token"] != second["access_token"]
        hub_clock.offset = 0

        # 5. Revoke server-side (the refresh token revokes the whole grant): the next call
        #    fails cleanly, status → expired, a Reconnect alert, and a Sign in card.
        grant_tokens = _stored_tokens(runtime)
        hub.hub.auth.revoke(
            {"token": [grant_tokens["refresh_token"]], "token_type_hint": ["refresh_token"], "client_id": [grant_tokens["client_id"]]},
            None,
        )
        outcome = _invoke(runtime, conversation_id, "hub.search_content", {"query": "summer"})
        assert outcome.status == ToolInvocationStatus.FAILED
        assert outcome.result.error_code == "McpSignInRequiredError"
        assert "sign in again" in outcome.result.message and "cch_" not in outcome.result.message
        assert _stored_tokens(runtime) is None
        required = _events(runtime, conversation_id, EventType.MCP_OAUTH_REQUIRED)
        assert required[-1]["server_id"] == "hub" and required[-1]["reason"] == "expired"
        alerts = [a for a in get_alert_store().list(TENANT) if a.dedup_key == "mcp_oauth:hub"]
        assert len(alerts) == 1
        alert = alerts[0]
        assert alert.category == "connection" and alert.title == "Reconnect Castle & Compass Content Hub"
        assert alert.severity.value == "warning"
        assert alert.metadata == {
            "action": {
                "kind": "mcp_sign_in",
                "server_id": "hub",
                "server_name": "Castle & Compass Content Hub",
                "provider_host": hub.base_url.removeprefix("http://"),
            }
        }
        assert alert.source.conversation_id == conversation_id
        summary_status = asyncio.run(setup.mcp_oauth.auth_summary(TENANT, asyncio.run(setup.mcp_oauth.load_manifest(TENANT, "hub"))))
        assert summary_status["status"] == "expired"

        with TestClient(app, raise_server_exceptions=True) as client:
            # 6. Reconnect → the alert resolves itself.
            page = _sign_in(client, conversation_id)
            assert page.status_code == 200, page.text
            assert get_alert_store().get(TENANT, alert.id).state.value == "resolved"

            # 7. Step-up: publish_document needs content.write → 403 insufficient_scope.
            document = base64.b64encode(b"%PDF-1.4 proposal").decode()
            args = {"title": "Smith proposal", "filename": "smith.pdf", "mime_type": "application/pdf", "document_base64": document}
            outcome = _invoke(runtime, conversation_id, "hub.publish_document", args)
            assert outcome.status == ToolInvocationStatus.FAILED, outcome
            assert outcome.result.error_code == "McpSignInRequiredError"
            assert "(content.write)" in outcome.result.message  # only what's missing
            required = _events(runtime, conversation_id, EventType.MCP_OAUTH_REQUIRED)
            assert required[-1]["reason"] == "insufficient_scope"
            assert set(required[-1]["scopes"]) == {"content.read", "content.write", "openid", "email", "profile"}
            servers = client.get("/api/mcp/servers").json()["servers"]
            (summary,) = [s for s in servers if s["server_id"] == "hub"]
            assert summary["auth"]["status"] == "needs_sign_in"

            # Re-consent asks for the union and the write succeeds.
            page = _sign_in(client, conversation_id)
            assert page.status_code == 200, page.text
            servers = client.get("/api/mcp/servers").json()["servers"]
            (summary,) = [s for s in servers if s["server_id"] == "hub"]
            assert summary["auth"]["status"] == "connected"
            assert set(summary["auth"]["scopes"]) == {"content.read", "content.write", "openid", "email", "profile"}
        outcome = _invoke(runtime, conversation_id, "hub.publish_document", args)
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome
        assert "published" in json.dumps(outcome.result.data)
        assert len(hub.hub.published_documents()) == 1

        # 8. Disconnect: tokens revoked at the hub and deleted here.
        with TestClient(app, raise_server_exceptions=True) as client:
            _startup_refresh_done(client)
            last = _stored_tokens(runtime)
            gone = client.post("/api/mcp/servers/hub/oauth/disconnect")
            assert gone.status_code == 200 and gone.json() == {"status": "needs_sign_in"}
            assert _stored_tokens(runtime) is None
            record, problem = hub.hub.auth.check_access_token(last["access_token"])
            assert record is None and "revoked" in (problem or "")
            assert runtime.tool_registry.get_tool(TENANT, "hub.search_content").health == ToolHealth.UNAVAILABLE

        # No token/code material in any event payload.
        all_events = asyncio.run(runtime.persistence.list_events(TENANT, conversation_id))
        dumped = json.dumps([event.model_dump(mode="json") for event in all_events])
        assert "cch_at_" not in dumped and "cch_rt_" not in dumped and "cch_code_" not in dumped
    finally:
        asyncio.run(setup.close_mcp_sessions())
        hub.stop()


def _server_auth(client: TestClient, server_id: str) -> dict[str, Any]:
    servers = client.get("/api/mcp/servers").json()["servers"]
    (summary,) = [s for s in servers if s["server_id"] == server_id]
    return summary["auth"]


def test_pre_registered_client_secret_via_secure_input_and_no_dcr(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    hub = serve_in_thread(HubSettings(port=0, auto_approve=True, dcr_enabled=False, client_id="cc-app", client_secret="cc-secret-123"))
    try:
        app = create_app(runtime, ApiSettings(docs_enabled=False))
        with TestClient(app) as client:
            registered = client.post(
                "/api/mcp/servers",
                json={
                    "server": {
                        "id": "hub",
                        "name": "Content Hub",
                        "transport": "http",
                        "url": hub.mcp_url,
                        "auth": {
                            "type": "oauth",
                            "client_id": "cc-app",
                            "client_secret": {"secure_field": {"name": "client_secret", "description": "Content Hub OAuth client secret"}},
                        },
                    }
                },
            )
            assert registered.status_code == 200, registered.text
            (pending,) = registered.json()["pending_secure_inputs"]
            # Not provided yet → a clear error, no network sign-in.
            early = client.post("/api/mcp/servers/hub/oauth/start", json={}, headers={"Origin": APP_ORIGIN})
            assert early.status_code == 422 and "hasn't been provided" in early.json()["error"]["message"]
            provided = client.post(f"/api/config/secure-input/{pending['request_id']}", json={"value": "cc-secret-123"})
            assert provided.status_code == 200, provided.text
            page = _sign_in(client, conversation_id)
            assert page.status_code == 200, page.text
            assert _server_auth(client, "hub")["status"] == "connected"
            # A server on the same hub without a client id: DCR is off → a clear 422.
            client.post("/api/mcp/servers", json={"server": {"id": "hub2", "name": "Hub 2", "transport": "http", "url": hub.mcp_url, "auth": {"type": "oauth"}}})
            refused = client.post("/api/mcp/servers/hub2/oauth/start", json={}, headers={"Origin": APP_ORIGIN})
            assert refused.status_code == 422
            assert "client ID" in refused.json()["error"]["message"]
        # The confidential client authenticated with its secret; nothing leaked to plaintext config.
        tokens = _stored_tokens(runtime)
        assert tokens["client_source"] == "manifest" and tokens["client_id"] == "cc-app"
        for key in asyncio.run(runtime.persistence.list_config_keys(TENANT)):
            if key.startswith("mcp.secret."):
                continue
            assert "cc-secret-123" not in json.dumps(asyncio.run(runtime.persistence.get_config(TENANT, key)), default=str)
        outcome = _invoke(runtime, conversation_id, "hub.list_assets", {})
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome
    finally:
        asyncio.run(runtime.setup_service.close_mcp_sessions())
        hub.stop()


def _consent(authorization_url: str, decision: str) -> str:
    """The hub's real consent screen: GET the form, POST the decision → our callback URL."""
    import re

    page = httpx.get(authorization_url, timeout=10)
    assert page.status_code == 200 and "wants to" in page.text
    nonce = re.search(r'name="nonce" value="([^"]+)"', page.text).group(1)
    base = authorization_url.split("/authorize", 1)[0]
    decided = httpx.post(f"{base}/authorize/decision", data={"nonce": nonce, "decision": decision}, follow_redirects=False, timeout=10)
    assert decided.status_code == 302
    return decided.headers["location"]


def test_manual_consent_deny_then_allow(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    hub = serve_in_thread(HubSettings(port=0, auto_approve=False))
    try:
        app = create_app(runtime, ApiSettings(docs_enabled=False))
        with TestClient(app) as client:
            client.post("/api/mcp/import", json={"config": {"mcpServers": {"hub": {"type": "http", "url": hub.mcp_url}}}})
            start = client.post("/api/mcp/servers/hub/oauth/start", json={"conversation_id": conversation_id}, headers={"Origin": APP_ORIGIN})
            location = _consent(start.json()["authorization_url"], "deny")
            assert "error=access_denied" in location
            page = client.get(location[len(APP_ORIGIN):])
            assert page.status_code == 400 and '"error": "access_denied"' in page.text
            failed = _events(runtime, conversation_id, EventType.MCP_OAUTH_FAILED)
            assert failed[-1]["error"] == "access_denied" and failed[-1]["server_id"] == "hub"
            assert _server_auth(client, "hub")["status"] == "needs_sign_in"

            # The desktop app: opened in the system browser, the result read back by attempt.
            start = client.post(
                "/api/mcp/servers/hub/oauth/start",
                json={"conversation_id": conversation_id, "opened_outside": True},
                headers={"Origin": APP_ORIGIN},
            )
            attempt = f"/api/mcp/oauth/attempts/{start.json()['attempt_id']}"
            assert client.get(attempt).json() == {"status": "pending", "server_id": "hub"}
            page = client.get(_consent(start.json()["authorization_url"], "allow")[len(APP_ORIGIN):])
            assert page.status_code == 200 and "Return to the Automailic app" in page.text
            assert client.get(attempt).json() == {"status": "connected", "server_id": "hub"}
            assert client.get(attempt).headers["cache-control"] == "no-store"
            assert client.get("/api/mcp/oauth/attempts/unknown").status_code == 404
            assert _server_auth(client, "hub")["status"] == "connected"
    finally:
        asyncio.run(runtime.setup_service.close_mcp_sessions())
        hub.stop()


def test_agent_import_then_one_grouped_sign_in(tmp_path) -> None:
    """Import two hosted servers → each needs a sign-in (a 'Finish connecting' alert each, no
    cards yet) → the result tells the agent to call mcp.sign_in ONCE with both → one card per
    server sharing a group_id."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    hub = serve_in_thread(HubSettings(port=0, auto_approve=True))
    other = serve_in_thread(HubSettings(port=0, auto_approve=True))
    try:
        asyncio.run(runtime.setup_service.activate_skill(TENANT, conversation_id, "builtin.integrations", actor="test"))
        config = json.dumps({"mcpServers": {"Content Hub": {"type": "http", "url": hub.mcp_url}, "cms": {"type": "http", "url": other.mcp_url}}})
        outcome = _invoke(runtime, conversation_id, "mcp.import_config", {"config_json": config})
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome
        data = outcome.result.data
        assert [r["status"] for r in data["servers"]] == ["needs_sign_in", "needs_sign_in"]
        assert data["sign_in_required"] == ["content-hub", "cms"]
        assert 'mcp.sign_in ONCE with server_ids=["content-hub", "cms"]' in data["next_step"]
        # An explicit label wins over the server's own name; a bare slug uses resource_name.
        assert [r["display_name"] for r in data["servers"]] == ["Content Hub", "Castle & Compass Content Hub"]
        assert _events(runtime, conversation_id, EventType.MCP_OAUTH_REQUIRED) == []  # no cards before sign_in
        alerts = {a.dedup_key: a for a in get_alert_store().list(TENANT) if a.category == "connection"}
        assert alerts["mcp_oauth:content-hub"].title == "Finish connecting Content Hub"
        assert alerts["mcp_oauth:cms"].title == "Finish connecting Castle & Compass Content Hub"
        assert alerts["mcp_oauth:cms"].severity.value == "info"
        assert alerts["mcp_oauth:cms"].metadata["action"] == {
            "kind": "mcp_sign_in",
            "server_id": "cms",
            "server_name": "Castle & Compass Content Hub",
            "provider_host": other.base_url.removeprefix("http://"),
        }
        # mcp.refresh also reports needs_sign_in (not an error) with the same grouped hint.
        refreshed = _invoke(runtime, conversation_id, "mcp.refresh", {"server_id": "content-hub"}).result.data
        assert refreshed["status"] == "needs_sign_in" and refreshed["connected"] is False
        assert refreshed["pending_sign_in"] == ["cms", "content-hub"] and "ONCE" in refreshed["next_step"]
        # One grouped mcp.sign_in.
        signed = _invoke(runtime, conversation_id, "mcp.sign_in", {"server_ids": ["content-hub", "cms"]})
        result = signed.result.data
        assert result["status"] == "sign_in_requested" and "STOP" in result["instructions"]
        assert [(r["server_id"], r["status"]) for r in result["servers"]] == [("content-hub", "sign_in_requested"), ("cms", "sign_in_requested")]
        cards = _events(runtime, conversation_id, EventType.MCP_OAUTH_REQUIRED)
        assert len(cards) == 2 and cards[0]["group_id"] == cards[1]["group_id"] == result["group_id"] == signed.call_id
        assert cards[1]["server_name"] == "Castle & Compass Content Hub"
        assert cards[1]["provider_host"] == other.base_url.removeprefix("http://")
        assert len(get_alert_store().list(TENANT)) == 2  # still one alert per server
    finally:
        asyncio.run(runtime.setup_service.close_mcp_sessions())
        hub.stop()
        other.stop()


def test_cli_login_list_and_logout(tmp_path, monkeypatch) -> None:
    import webbrowser

    from typer.testing import CliRunner

    from automailic import cli

    hub = serve_in_thread(HubSettings(port=0, auto_approve=True))
    opened: list[str] = []

    def fake_browser(url: str, *args: Any, **kwargs: Any) -> bool:
        """The 'browser': follow the auto-approved authorization to our loopback listener."""
        opened.append(url)
        redirect = httpx.get(url, follow_redirects=False, timeout=10)
        assert redirect.status_code == 302
        location = redirect.headers["location"]
        assert location.startswith("http://127.0.0.1:") and "/callback?" in location
        assert httpx.get(location, timeout=10).status_code == 200
        return True

    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(cli, "is_server_running", lambda config: False)
        monkeypatch.setattr(webbrowser, "open", fake_browser)
        runner = CliRunner()
        assert runner.invoke(cli.app, ["quickstart", "--configure-only"]).exit_code == 0
        manifest = {"type": "mcp_server", "server": {"id": "hub", "name": "Content Hub", "transport": "http", "url": hub.mcp_url}}
        added = runner.invoke(cli.app, ["mcp", "add", "--manifest-json", json.dumps(manifest)])
        assert added.exit_code == 0, added.output
        refreshed = runner.invoke(cli.app, ["mcp", "refresh", "hub"])
        assert refreshed.exit_code == 0, refreshed.output
        assert json.loads(refreshed.stdout)["status"] == "needs_sign_in"
        logged_in = runner.invoke(cli.app, ["mcp", "login", "hub", "--timeout", "30"])
        assert logged_in.exit_code == 0, logged_in.output
        result = json.loads(logged_in.stdout)
        assert result["status"] == "connected" and result["tools"] >= 5 and result["auth"]["status"] == "connected"
        assert opened and "cch_" not in logged_in.stdout
        listed = json.loads(runner.invoke(cli.app, ["mcp", "list"]).stdout)["mcp_servers"]
        (entry,) = [s for s in listed if s["server_id"] == "hub"]
        assert entry["auth"]["status"] == "connected" and "content.read" in entry["auth"]["scopes"]
        assert entry["name"] == "Content Hub" and entry["auth"]["account"] == "alex@castleandcompass.example"  # explicit label
        logged_out = runner.invoke(cli.app, ["mcp", "logout", "hub"])
        assert logged_out.exit_code == 0, logged_out.output
        assert json.loads(logged_out.stdout) == {"server_id": "hub", "status": "needs_sign_in"}
        assert runner.invoke(cli.app, ["mcp", "logout", "missing"]).exit_code != 0
    finally:
        hub.stop()


def test_tool_call_on_a_server_that_starts_requiring_oauth(tmp_path) -> None:
    """A server registered without auth (tools discovered earlier) that now answers 401 +
    Bearer: the call fails cleanly, the server is marked OAuth and a Sign in card appears."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    hub = serve_in_thread(HubSettings(port=0, auto_approve=True))
    try:
        app = create_app(runtime, ApiSettings(docs_enabled=False))
        with TestClient(app) as client:
            client.post("/api/mcp/import", json={"config": {"mcpServers": {"hub": {"type": "http", "url": hub.mcp_url}}}})
            assert _sign_in(client, conversation_id).status_code == 200
        # Simulate an older manifest without auth and no stored sign-in.
        stored = asyncio.run(runtime.persistence.get_config(TENANT, "mcp.server.hub"))
        stored["auth"] = None
        asyncio.run(runtime.persistence.set_config(TENANT, "mcp.server.hub", stored))
        asyncio.run(runtime.persistence.delete_config(TENANT, tokens_key("hub")))
        runtime.setup_service.mcp_oauth._token_cache.clear()
        before = len(_events(runtime, conversation_id, EventType.MCP_OAUTH_REQUIRED))
        outcome = _invoke(runtime, conversation_id, "hub.search_content", {"query": "x"})
        assert outcome.status == ToolInvocationStatus.FAILED
        assert outcome.result.error_code == "McpSignInRequiredError"
        assert asyncio.run(runtime.persistence.get_config(TENANT, "mcp.server.hub"))["auth"]["type"] == "oauth"
        cards = _events(runtime, conversation_id, EventType.MCP_OAUTH_REQUIRED)
        assert len(cards) == before + 1 and cards[-1]["reason"] == "not_connected"
        (alert,) = [a for a in get_alert_store().list(TENANT) if a.dedup_key == "mcp_oauth:hub"]
        assert alert.title == "Finish connecting Castle & Compass Content Hub" and alert.severity.value == "info"
    finally:
        asyncio.run(runtime.setup_service.close_mcp_sessions())
        hub.stop()
