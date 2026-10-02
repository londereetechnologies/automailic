"""Per-user sign-ins for hosted MCP tools (docs/mcp-oauth.md "Per-user connections").

Real stack against the hosted Content Hub mock (demo/travel_agency/hosted/content_hub.py,
auto-approve; its signed-in identity is switched per person), one tenant with an org_admin
(the operator, who owns the system mailbox) and two advisors, A and B, each owning a mailbox
and a chat (the Domain 14 visibility fixture). A server registered with
``connection: "per_user"`` must always act with the sign-in of the person who owns the
conversation: A's token in A's mail thread (an automated run — no human actor) and A's chat,
never in B's; B gets hidden tools, their own alert and their own Sign in card; an org_admin
(reading or approving) never lends or borrows a token; disconnects touch only the caller
(``all_users`` only for admins); the background check refreshes each person; switching modes
never promotes or leaks a token; and ``describe_connection`` is secret-free.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

pytest.importorskip("mcp")
pytest.importorskip("fastmcp")

from fastapi.testclient import TestClient  # noqa: E402

from automailic.alerts import AlertStore  # noqa: E402
from automailic.api import ApiSettings, create_app  # noqa: E402
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event  # noqa: E402
from automailic.audit import AuditStore, AuditWriter  # noqa: E402
from automailic.mcp_oauth import (  # noqa: E402
    CLIENT_FORGOTTEN_MESSAGE,
    CLIENT_REJECTED_MESSAGE,
    McpOAuthNotFoundError,
    clients_key,
    subject_status_key,
    tokens_key,
    valid_user_subject,
)
from automailic.setup.models import ToolRegistrationManifest  # noqa: E402
from automailic.tool_framework import (  # noqa: E402
    ToolHealth,
    ToolInvocationStatus,
    ToolUnavailableError,
    ToolValidationError,
)

from tests.test_conversation_visibility import (  # noqa: E402
    ADMIN,
    CHAT_A,
    CHAT_B,
    CONV_A,
    CONV_B,
    TENANT,
    USER_A,
    USER_B,
    _as,
    _login,
    _seed,
)

DEMO = Path(__file__).resolve().parents[1] / "demo" / "travel_agency"
if not (DEMO / "hosted" / "content_hub.py").exists():  # pragma: no cover
    pytest.skip("the hosted Content Hub mock is not available", allow_module_level=True)
sys.path.insert(0, str(DEMO))

from hosted.content_hub import HubSettings, serve_in_thread  # noqa: E402
from hosted.oauth import Identity  # noqa: E402

APP_ORIGIN = "http://127.0.0.1:5173"
REDIRECT = APP_ORIGIN + "/api/mcp/oauth/callback"
SERVER = "drive"
EMAIL = {
    USER_A: "avery@castleandcompass.example",
    USER_B: "blake@castleandcompass.example",
    ADMIN: "morgan@castleandcompass.example",
}


class _Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


class _TokenSpy:
    """Records every bearer token the hub's MCP endpoint is presented with."""

    def __init__(self, hub) -> None:
        self.seen: list[str] = []
        original = hub.hub.auth.check_access_token

        def spy(token: str):
            self.seen.append(token)
            return original(token)

        hub.hub.auth.check_access_token = spy

    def mark(self) -> int:
        return len(self.seen)

    def since(self, mark: int) -> set[str]:
        return set(self.seen[mark:])


# --------------------------------------------------------------------------- helpers


def _env(tmp_path, *, connection: str = "per_user"):
    runtime = _seed(tmp_path)
    hub = serve_in_thread(HubSettings(port=0, auto_approve=True))
    alerts = AlertStore()
    clock = _Clock()
    runtime.setup_service.mcp_oauth.configure(alert_store=alerts, clock=clock)
    _register(runtime, SERVER, hub.mcp_url, connection=connection)
    return runtime, hub, alerts, clock


def _register(runtime, server_id: str, url: str, *, connection: str | None = None, **extra: Any) -> dict[str, Any]:
    server: dict[str, Any] = {"id": server_id, "name": server_id.capitalize(), "transport": "http", "url": url, **extra}
    if connection is not None:
        server["connection"] = connection
    manifest = ToolRegistrationManifest.model_validate({"type": "mcp_server", "server": server})
    return asyncio.run(runtime.setup_service.register_tool_manifest(TENANT, manifest, actor="test"))


def _as_person(hub, user: str) -> None:
    """The hub's consent screen / id_token now belong to *user*'s account."""
    hub.hub.auth.identity = Identity(email=EMAIL[user], name=f"Person {user}")


def _authorize(url: str) -> dict[str, str]:
    redirect = httpx.get(url, follow_redirects=False, timeout=10)
    assert redirect.status_code == 302, redirect.text
    return dict(parse_qsl(urlsplit(redirect.headers["location"]).query))


def _connect(runtime, hub, user: str, *, server_id: str = SERVER, conversation_id: str | None = None):
    """Sign *user* in (as the popup would, with their own session on the callback)."""
    _as_person(hub, user)
    manager = runtime.setup_service.mcp_oauth
    started = asyncio.run(
        manager.start_authorization(
            TENANT, server_id, redirect_uri=REDIRECT, app_origin=APP_ORIGIN,
            actor_user_id=user, conversation_id=conversation_id,
        )
    )
    params = _authorize(started["authorization_url"])
    outcome = asyncio.run(
        manager.complete_authorization(
            state=params.get("state"), code=params.get("code"), iss=params.get("iss"),
            session_user_id=user, session_tenant_id=TENANT,
        )
    )
    assert outcome.status == "connected", outcome
    return outcome


def _tokens(runtime, subject: str, server_id: str = SERVER) -> dict[str, Any] | None:
    return asyncio.run(runtime.persistence.get_config(TENANT, tokens_key(server_id, subject)))


def _activate(runtime, *conversation_ids: str, skill_id: str = "mcp.drive") -> None:
    for cid in conversation_ids:
        asyncio.run(runtime.setup_service.activate_skill(TENANT, cid, skill_id, actor="test"))


def _visible(runtime, conversation_id: str) -> set[str]:
    return {d.name for d in asyncio.run(runtime.tool_registry.get_tools_for_conversation(TENANT, conversation_id))}


def _invoke(runtime, conversation_id: str, tool: str, args: dict[str, Any], **kwargs: Any):
    return asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, kwargs.pop("run_id", "run_1"), tool, args, **kwargs))


def _invoke_approved(runtime, conversation_id: str, tool: str, args: dict[str, Any], *, approver: str):
    """Invoke; if it waits for approval, *approver* grants it and the call runs."""
    pending = _invoke(runtime, conversation_id, tool, args)
    if pending.status != ToolInvocationStatus.PENDING_APPROVAL:
        return pending
    asyncio.run(
        runtime.conversation_manager.append_event(
            TENANT, conversation_id,
            create_event(
                conversation_id, EventType.APPROVAL_GRANTED, EventSource(kind="user", identity=approver),
                ApprovalGrantedPayload(request_id=pending.approval_request_id or "", granted_by=approver),
            ),
            dispatch_wake=False,
        )
    )
    return _invoke(
        runtime, conversation_id, tool, args, approval_request_id=pending.approval_request_id, call_id=pending.call_id
    )


def _events(runtime, conversation_id: str, event_type: EventType) -> list[dict[str, Any]]:
    events = asyncio.run(runtime.persistence.list_events(TENANT, conversation_id))
    return [event.payload.model_dump(mode="json") for event in events if event.type == event_type]


def _connection_alerts(alerts: AlertStore) -> dict[str, Any]:
    return {a.dedup_key: a for a in alerts.list(TENANT) if a.category == "connection"}


def _describe(runtime, user_id: str | None, server_id: str = SERVER) -> dict[str, Any]:
    return asyncio.run(runtime.setup_service.mcp_oauth.describe_connection(TENANT, server_id, user_id=user_id))


def _stop(runtime, hub) -> None:
    asyncio.run(runtime.setup_service.close_mcp_sessions())
    hub.stop()


# --------------------------------------------------------------------------- the rule


def test_each_person_acts_only_with_their_own_sign_in(tmp_path) -> None:
    runtime, hub, alerts, _ = _env(tmp_path)
    spy = _TokenSpy(hub)
    try:
        _activate(runtime, CONV_A, CHAT_A, CONV_B, CHAT_B)
        # Nobody is connected: the tools are hidden in every run.
        for cid in (CONV_A, CHAT_A, CONV_B, CHAT_B):
            assert not {n for n in _visible(runtime, cid) if n.startswith("drive.")}

        _connect(runtime, hub, USER_A, conversation_id=CHAT_A)
        # Stored under A only — never as the workspace connection, never under B.
        assert _tokens(runtime, USER_A)["access_token"].startswith("cch_at_")
        assert _tokens(runtime, "workspace") is None and _tokens(runtime, USER_B) is None
        status_a = asyncio.run(runtime.persistence.get_config(TENANT, subject_status_key(SERVER, USER_A)))
        assert status_a["status"] == "connected" and status_a["account"] == EMAIL[USER_A]
        # A's chat was woken with A's own account; nothing went to B.
        connected = _events(runtime, CHAT_A, EventType.MCP_OAUTH_CONNECTED)
        assert connected and connected[-1]["account"] == EMAIL[USER_A]
        assert _events(runtime, CHAT_B, EventType.MCP_OAUTH_CONNECTED) == []

        # A's mail thread — an automated run with no human actor — uses A's token.
        assert "drive.search_content" in _visible(runtime, CONV_A)
        mark = spy.mark()
        outcome = _invoke(runtime, CONV_A, "drive.search_content", {"query": "polynesian"})
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome
        assert spy.since(mark) == {_tokens(runtime, USER_A)["access_token"]}
        mark = spy.mark()
        assert _invoke(runtime, CHAT_A, "drive.list_assets", {}).status == ToolInvocationStatus.COMPLETED
        assert spy.since(mark) == {_tokens(runtime, USER_A)["access_token"]}

        # B's conversations: hidden, and refused if invoked anyway — A's token never used.
        for cid in (CONV_B, CHAT_B):
            assert "drive.search_content" not in _visible(runtime, cid)
            mark = spy.mark()
            with pytest.raises(ToolUnavailableError):
                _invoke(runtime, cid, "drive.search_content", {"query": "x"})
            assert spy.since(mark) == set()
        # …and B (only B) was told once that their assistant needed it.
        found = _connection_alerts(alerts)
        assert set(found) == {f"mcp_oauth:{SERVER}:user:{USER_B}"}
        alert_b = found[f"mcp_oauth:{SERVER}:user:{USER_B}"]
        assert alert_b.audience.kind == "user" and alert_b.audience.ref == USER_B
        assert alert_b.title == "Finish connecting Drive" and alert_b.severity.value == "info"
        assert alert_b.metadata["action"]["connection"] == "per_user"

        # B connects their own account: B's runs use B's token, A's keep A's.
        _connect(runtime, hub, USER_B, conversation_id=CHAT_B)
        token_a, token_b = _tokens(runtime, USER_A)["access_token"], _tokens(runtime, USER_B)["access_token"]
        assert token_a != token_b
        assert alerts.get(TENANT, alert_b.id).state.value == "resolved"
        mark = spy.mark()
        assert _invoke(runtime, CONV_B, "drive.search_content", {"query": "skyliner"}).status == ToolInvocationStatus.COMPLETED
        assert spy.since(mark) == {token_b}
        mark = spy.mark()
        assert _invoke(runtime, CONV_A, "drive.search_content", {"query": "skyliner"}).status == ToolInvocationStatus.COMPLETED
        assert spy.since(mark) == {token_a}
        # Warm pool sessions are per person, never shared (both live at once in one loop).
        async def both() -> set[str]:
            registry = runtime.tool_registry
            for cid in (CONV_B, CONV_A, CONV_B):
                done = await registry.invoke_tool(cid, "run_2", "drive.list_assets", {})
                assert done.status == ToolInvocationStatus.COMPLETED, done
            return {key[2] for key in runtime.setup_service._mcp_pool.session_keys() if key[1] == SERVER}

        mark = spy.mark()
        assert asyncio.run(both()) == {f"oauth:{TENANT}:{SERVER}:{USER_A}", f"oauth:{TENANT}:{SERVER}:{USER_B}"}
        assert spy.since(mark) == {token_a, token_b}

        # The workspace-level summary rolls up without anyone's account; each person's is their own.
        (summary,) = [s for s in asyncio.run(runtime.setup_service.list_mcp_server_summaries(TENANT)) if s["server_id"] == SERVER]
        assert summary["connection"] == "per_user"
        assert summary["auth"]["status"] == "connected" and summary["auth"]["connection"] == "per_user"
        assert "account" not in summary["auth"] and "scopes" not in summary["auth"]
        (mine,) = [
            s for s in asyncio.run(runtime.setup_service.list_mcp_server_summaries(TENANT, user_id=USER_B))
            if s["server_id"] == SERVER
        ]
        assert mine["auth"]["account"] == EMAIL[USER_B]
        assert "cch_" not in json.dumps(summary) + json.dumps(mine)
    finally:
        _stop(runtime, hub)


def test_org_admin_neither_lends_nor_borrows_a_sign_in(tmp_path) -> None:
    runtime, hub, alerts, _ = _env(tmp_path)
    spy = _TokenSpy(hub)
    try:
        _activate(runtime, CONV_A, CONV_B, CHAT_B)
        _connect(runtime, hub, ADMIN)  # the admin connects their own account
        _connect(runtime, hub, USER_A)
        token_admin = _tokens(runtime, ADMIN)["access_token"]
        token_a = _tokens(runtime, USER_A)["access_token"]
        # B's thread stays without the tools although the admin (who can read it) is connected.
        assert "drive.search_content" not in _visible(runtime, CONV_B)
        mark = spy.mark()
        with pytest.raises(ToolUnavailableError):
            _invoke(runtime, CONV_B, "drive.search_content", {"query": "x"})
        assert token_admin not in spy.since(mark)

        # An admin approving a call in A's thread: it runs with A's token, not the approver's.
        asyncio.run(
            runtime.setup_service.apply_approval_default(
                TENANT, "mcp_drive_search_content", requires_approval=True, rationale="test", actor="test"
            )
        )
        assert _invoke(runtime, CONV_A, "drive.search_content", {"query": "x"}).status == ToolInvocationStatus.PENDING_APPROVAL
        mark = spy.mark()
        done = _invoke_approved(runtime, CONV_A, "drive.search_content", {"query": "polynesian"}, approver=ADMIN)
        assert done.status == ToolInvocationStatus.COMPLETED, done
        assert spy.since(mark) == {token_a}

        # Over HTTP: the admin can't start a sign-in for B from B's chat or thread.
        app = create_app(runtime, ApiSettings(docs_enabled=False))
        token = _login(runtime, ADMIN)
        with TestClient(app) as client:
            for cid in (CHAT_B, CONV_B):
                refused = client.post(
                    f"/api/mcp/servers/{SERVER}/oauth/start", json={"conversation_id": cid},
                    headers={"Origin": APP_ORIGIN, **_as(token)},
                )
                assert refused.status_code == 403, (cid, refused.text)
        assert _tokens(runtime, USER_B) is None
        assert f"mcp_oauth:{SERVER}:user:{ADMIN}" not in _connection_alerts(alerts)
    finally:
        _stop(runtime, hub)


def test_sign_in_routes_bind_to_the_caller(tmp_path) -> None:
    runtime, hub, alerts, _ = _env(tmp_path)
    try:
        app = create_app(runtime, ApiSettings(docs_enabled=False))
        token_a, token_b = _login(runtime, USER_A), _login(runtime, USER_B)
        with TestClient(app) as client:
            _as_person(hub, USER_A)
            started = client.post(
                f"/api/mcp/servers/{SERVER}/oauth/start", json={"conversation_id": CHAT_A},
                headers={"Origin": APP_ORIGIN, **_as(token_a)},
            )
            assert started.status_code == 200, started.text
            location = httpx.get(started.json()["authorization_url"], follow_redirects=False, timeout=10).headers["location"]
            # B's session can't finish A's sign-in (and nothing is stored for anyone).
            wrong = client.get(location[len(APP_ORIGIN):], headers=_as(token_b))
            assert wrong.status_code == 401 and "session_mismatch" in wrong.text
            assert _tokens(runtime, USER_A) is None and _tokens(runtime, USER_B) is None

            # A starts from A's chat and finishes with A's session: tokens land under A.
            started = client.post(
                f"/api/mcp/servers/{SERVER}/oauth/start", json={"conversation_id": CHAT_A},
                headers={"Origin": APP_ORIGIN, **_as(token_a)},
            )
            location = httpx.get(started.json()["authorization_url"], follow_redirects=False, timeout=10).headers["location"]
            page = client.get(location[len(APP_ORIGIN):], headers=_as(token_a))
            assert page.status_code == 200 and '"status": "connected"' in page.text
            assert _tokens(runtime, USER_A) is not None and _tokens(runtime, "workspace") is None
            # A can't start one from B's chat.
            assert client.post(
                f"/api/mcp/servers/{SERVER}/oauth/start", json={"conversation_id": CHAT_B},
                headers={"Origin": APP_ORIGIN, **_as(token_a)},
            ).status_code == 403

            # Disconnect touches only the caller; nobody but an admin reaches others.
            _connect(runtime, hub, USER_B)
            assert client.post(
                f"/api/mcp/servers/{SERVER}/oauth/disconnect", params={"user_id": USER_A}, headers=_as(token_b)
            ).status_code == 403
            assert client.post(
                f"/api/mcp/servers/{SERVER}/oauth/disconnect", params={"all_users": "true"}, headers=_as(token_b)
            ).status_code == 403
            last_a = _tokens(runtime, USER_A)
            gone = client.post(f"/api/mcp/servers/{SERVER}/oauth/disconnect", headers=_as(token_a))
            assert gone.status_code == 200 and gone.json() == {"status": "needs_sign_in"}
            assert _tokens(runtime, USER_A) is None and _tokens(runtime, USER_B) is not None
            record, problem = hub.hub.auth.check_access_token(last_a["access_token"])
            assert record is None and "revoked" in (problem or "")
            assert _describe(runtime, USER_A)["state"] == "needs_sign_in"
            assert _describe(runtime, USER_B)["state"] == "connected"
            # A deliberately signed out: their runs hide the tools without nagging them.
            _activate(runtime, CONV_A)
            assert "drive.search_content" not in _visible(runtime, CONV_A)
            assert f"mcp_oauth:{SERVER}:user:{USER_A}" not in _connection_alerts(alerts)

            # An advisor left: the admin removes every person's sign-in in one go.
            _connect(runtime, hub, USER_A)
            admin = _login(runtime, ADMIN)
            everyone = client.post(
                f"/api/mcp/servers/{SERVER}/oauth/disconnect", params={"all_users": "true"}, headers=_as(admin)
            )
            assert everyone.status_code == 200 and everyone.json() == {"status": "needs_sign_in", "disconnected_users": 2}
            assert _tokens(runtime, USER_A) is None and _tokens(runtime, USER_B) is None
    finally:
        _stop(runtime, hub)


def test_shared_connections_are_managed_only_by_an_admin_or_the_owner(tmp_path) -> None:
    runtime, hub, _, _ = _env(tmp_path)
    try:
        _register(runtime, "cms", hub.mcp_url)  # shared with the workspace (the default)
        app = create_app(runtime, ApiSettings(docs_enabled=False))
        token_a, admin = _login(runtime, USER_A), _login(runtime, ADMIN)
        with TestClient(app) as client:
            start = "/api/mcp/servers/cms/oauth/start"
            assert client.post(start, json={}, headers={"Origin": APP_ORIGIN, **_as(token_a)}).status_code == 403
            assert client.post("/api/mcp/servers/cms/oauth/disconnect", headers=_as(token_a)).status_code == 403
            assert client.post(
                "/api/mcp/servers/cms/oauth/disconnect", params={"user_id": USER_A}, headers=_as(admin)
            ).status_code == 400
            started = client.post(start, json={}, headers={"Origin": APP_ORIGIN, **_as(admin)})
            assert started.status_code == 200, started.text
            location = httpx.get(started.json()["authorization_url"], follow_redirects=False, timeout=10).headers["location"]
            assert client.get(location[len(APP_ORIGIN):], headers=_as(admin)).status_code == 200
        assert _tokens(runtime, "workspace", "cms") is not None
        assert _tokens(runtime, ADMIN, "cms") is None  # a shared sign-in is the workspace's, not the admin's
    finally:
        _stop(runtime, hub)


# --------------------------------------------------------------------------- alerts & checks


def test_expiry_alerts_the_person_and_the_background_check_covers_everyone(tmp_path) -> None:
    runtime, hub, alerts, clock = _env(tmp_path)
    try:
        _activate(runtime, CONV_A)
        _connect(runtime, hub, USER_A)
        _connect(runtime, hub, USER_B)
        first = {user: _tokens(runtime, user) for user in (USER_A, USER_B)}
        manager = runtime.setup_service.mcp_oauth
        results = asyncio.run(manager.check_connections(next_check_in=21600))
        assert results[TENANT][f"{SERVER}@{USER_A}"] == "refreshed"
        assert results[TENANT][f"{SERVER}@{USER_B}"] == "refreshed"
        assert SERVER not in results[TENANT]  # no workspace connection to check
        for user in (USER_A, USER_B):
            now = _tokens(runtime, user)
            assert now["access_token"] != first[user]["access_token"]
            assert now["refresh_token"] != first[user]["refresh_token"]  # rotated
            doc = asyncio.run(runtime.persistence.get_config(TENANT, subject_status_key(SERVER, user)))
            assert doc["last_checked_at"] and doc["next_check_at"]
        workspace_doc = asyncio.run(manager.get_status(TENANT, SERVER))
        assert "last_checked_at" not in workspace_doc

        # B's grant is revoked at the provider: the next check expires B only, and only B hears.
        grant = _tokens(runtime, USER_B)
        hub.hub.auth.revoke(
            {"token": [grant["refresh_token"]], "token_type_hint": ["refresh_token"], "client_id": [grant["client_id"]]}, None
        )
        clock.offset = 2 * 3600
        results = asyncio.run(manager.check_connections(next_check_in=21600))
        assert results[TENANT][f"{SERVER}@{USER_B}"] == "expired"
        assert results[TENANT][f"{SERVER}@{USER_A}"] == "refreshed"
        clock.offset = 0
        found = _connection_alerts(alerts)
        assert set(found) == {f"mcp_oauth:{SERVER}:user:{USER_B}"}
        reconnect = found[f"mcp_oauth:{SERVER}:user:{USER_B}"]
        assert reconnect.title == "Reconnect Drive" and reconnect.audience.ref == USER_B
        assert reconnect.severity.value == "warning"
        assert _tokens(runtime, USER_B) is None and _tokens(runtime, USER_A) is not None
        assert _describe(runtime, USER_B)["state"] == "expired"

        # A call in A's thread whose sign-in dies mid-flight: A's card, A's alert.
        grant = _tokens(runtime, USER_A)
        hub.hub.auth.revoke(
            {"token": [grant["refresh_token"]], "token_type_hint": ["refresh_token"], "client_id": [grant["client_id"]]}, None
        )
        outcome = _invoke(runtime, CONV_A, "drive.search_content", {"query": "x"})
        assert outcome.status == ToolInvocationStatus.FAILED
        assert outcome.result.error_code == "McpSignInRequiredError"
        assert "person this conversation belongs to" in outcome.result.message and "cch_" not in outcome.result.message
        card = _events(runtime, CONV_A, EventType.MCP_OAUTH_REQUIRED)[-1]
        assert card["user_id"] == USER_A and card["connection"] == "per_user" and card["reason"] == "expired"
        reconnect_a = _connection_alerts(alerts)[f"mcp_oauth:{SERVER}:user:{USER_A}"]
        assert reconnect_a.audience.ref == USER_A and reconnect_a.source.conversation_id == CONV_A
        # Reconnecting resolves A's alert, and only A's.
        _connect(runtime, hub, USER_A, conversation_id=CONV_A)
        assert alerts.get(TENANT, reconnect_a.id).state.value == "resolved"
        assert alerts.get(TENANT, reconnect.id).state.value != "resolved"
    finally:
        _stop(runtime, hub)


# --------------------------------------------------------------------------- mode switches


def test_switching_modes_never_promotes_or_leaks_a_token(tmp_path) -> None:
    runtime, hub, alerts, _ = _env(tmp_path, connection="workspace")
    spy = _TokenSpy(hub)
    setup = runtime.setup_service
    try:
        _activate(runtime, CONV_A)
        _connect(runtime, hub, ADMIN)  # the shared connection
        shared = _tokens(runtime, "workspace")
        assert shared is not None and _tokens(runtime, ADMIN) is None
        assert _invoke(runtime, CONV_A, "drive.list_assets", {}).status == ToolInvocationStatus.COMPLETED

        # workspace → per_user: the shared sign-in is revoked and deleted, never reused.
        switched = asyncio.run(setup.set_mcp_connection(TENANT, SERVER, "per-user", actor="test"))
        assert switched["connection"] == "per_user" and switched["revoked_workspace"] is True
        assert _tokens(runtime, "workspace") is None
        record, problem = hub.hub.auth.check_access_token(shared["access_token"])
        assert record is None and "revoked" in (problem or "")
        mark = spy.mark()
        with pytest.raises(ToolUnavailableError):
            _invoke(runtime, CONV_A, "drive.list_assets", {})
        assert spy.since(mark) == set()
        assert _describe(runtime, USER_A)["connection"] == "per_user"

        _connect(runtime, hub, USER_A)
        _connect(runtime, hub, USER_B)
        personal = {user: _tokens(runtime, user) for user in (USER_A, USER_B)}
        # A sign-in in progress across a switch lands nowhere.
        _as_person(hub, USER_A)
        started = asyncio.run(
            setup.mcp_oauth.start_authorization(TENANT, SERVER, redirect_uri=REDIRECT, app_origin=APP_ORIGIN, actor_user_id=USER_A)
        )
        in_flight = _authorize(started["authorization_url"])

        # per_user → workspace: every personal sign-in is revoked and deleted; none is promoted.
        back = asyncio.run(setup.set_mcp_connection(TENANT, SERVER, "workspace", actor="test"))
        assert back["connection"] == "workspace" and back["removed_user_connections"] == 2
        assert _tokens(runtime, "workspace") is None
        for user, tokens in personal.items():
            assert _tokens(runtime, user) is None
            record, problem = hub.hub.auth.check_access_token(tokens["access_token"])
            assert record is None and "revoked" in (problem or "")
            assert asyncio.run(runtime.persistence.get_config(TENANT, subject_status_key(SERVER, user))) is None
        assert runtime.tool_registry.get_tool(TENANT, "drive.list_assets").health == ToolHealth.UNAVAILABLE
        outcome = asyncio.run(
            setup.mcp_oauth.complete_authorization(
                state=in_flight.get("state"), code=in_flight.get("code"), iss=in_flight.get("iss"),
                session_user_id=USER_A, session_tenant_id=TENANT,
            )
        )
        assert outcome.status == "failed"
        assert _tokens(runtime, "workspace") is None and _tokens(runtime, USER_A) is None
        assert _describe(runtime, USER_A) == {
            "connection": "workspace", "auth": "oauth", "state": "needs_sign_in", "account": None,
            "checked_at": None, "error": None, "can_manage": False, "connected_users": None,
        }

        # A per-user sign-in that completes after its server was changed behind its back.
        asyncio.run(setup.set_mcp_connection(TENANT, SERVER, "per_user", actor="test"))
        _as_person(hub, USER_B)
        started = asyncio.run(
            setup.mcp_oauth.start_authorization(TENANT, SERVER, redirect_uri=REDIRECT, app_origin=APP_ORIGIN, actor_user_id=USER_B)
        )
        raw = asyncio.run(runtime.persistence.get_config(TENANT, f"mcp.server.{SERVER}"))
        asyncio.run(runtime.persistence.set_config(TENANT, f"mcp.server.{SERVER}", {**raw, "connection": "workspace"}))
        params = _authorize(started["authorization_url"])
        outcome = asyncio.run(
            setup.mcp_oauth.complete_authorization(
                state=params.get("state"), code=params.get("code"), iss=params.get("iss"),
                session_user_id=USER_B, session_tenant_id=TENANT,
            )
        )
        assert outcome.status == "failed" and outcome.error == "connection_changed"
        assert _tokens(runtime, "workspace") is None and _tokens(runtime, USER_B) is None
    finally:
        _stop(runtime, hub)


def test_registration_keeps_the_chosen_mode_and_refuses_ambiguity(tmp_path) -> None:
    runtime, hub, _, _ = _env(tmp_path)
    setup = runtime.setup_service
    try:
        _connect(runtime, hub, USER_A)
        # A .mcp.json re-import doesn't say: the admin's per-user choice (and A's sign-in) stay.
        report = asyncio.run(
            setup.import_mcp_config(TENANT, {"mcpServers": {SERVER: {"type": "http", "url": hub.mcp_url}}}, overwrite=True)
        )
        assert report["servers"][0]["status"] in ("connected", "needs_sign_in"), report
        stored = asyncio.run(runtime.persistence.get_config(TENANT, f"mcp.server.{SERVER}"))
        assert stored["connection"] == "per_user" and stored["auth"]["type"] == "oauth"
        assert _tokens(runtime, USER_A) is not None
        # A new import defaults to shared.
        asyncio.run(setup.import_mcp_config(TENANT, {"mcpServers": {"notes": {"type": "http", "url": hub.mcp_url}}}))
        assert asyncio.run(runtime.persistence.get_config(TENANT, "mcp.server.notes"))["connection"] == "workspace"
        # A dotted id could name someone's per-user sign-in: refused.
        with pytest.raises(ToolValidationError):
            _register(runtime, f"{SERVER}.user.{USER_A}", hub.mcp_url)
        # A per-user server can't also carry a shared key.
        with pytest.raises(ToolValidationError):
            _register(
                runtime, "keyed", "https://keyed.example.com/mcp", connection="per_user",
                headers={"X-Api-Key": {"secure_field": {"name": "key", "description": "API key"}}},
            )
        with pytest.raises(ToolValidationError):
            asyncio.run(setup.set_mcp_connection(TENANT, SERVER, "everyone", actor="test"))
        # Reserved / placeholder owners are nobody.
        assert valid_user_subject("workspace") is None and valid_user_subject("__shared__") is None
        assert valid_user_subject("user_a") == "user_a" and valid_user_subject("a b") is None
    finally:
        _stop(runtime, hub)


# --------------------------------------------------------------------------- agent tools & status


def test_agent_tools_act_for_the_conversation_owner(tmp_path) -> None:
    runtime, hub, alerts, _ = _env(tmp_path)
    try:
        _connect(runtime, hub, USER_A)
        for cid in (CHAT_A, CHAT_B):
            asyncio.run(runtime.setup_service.activate_skill(TENANT, cid, "builtin.integrations", actor="test"))
        # mcp.auth_status: each chat sees its own person's connection only.
        mine = _invoke(runtime, CHAT_A, "mcp.auth_status", {"server_id": SERVER}).result.data["servers"][0]
        assert mine["connection"] == "per_user" and mine["auth"]["account"] == EMAIL[USER_A]
        theirs = _invoke(runtime, CHAT_B, "mcp.auth_status", {"server_id": SERVER}).result.data["servers"][0]
        assert theirs["auth"]["status"] == "needs_sign_in" and "account" not in theirs["auth"]
        # mcp.sign_in in B's chat: a card for B, an alert for B — nothing for A or the operators.
        signed = _invoke(runtime, CHAT_B, "mcp.sign_in", {"server_ids": [SERVER]})
        assert signed.status == ToolInvocationStatus.COMPLETED, signed
        assert signed.result.data["status"] == "sign_in_requested" and signed.result.data["connection"] == "per_user"
        card = _events(runtime, CHAT_B, EventType.MCP_OAUTH_REQUIRED)[-1]
        assert card["user_id"] == USER_B and card["group_id"] == signed.result.data["group_id"]
        assert set(_connection_alerts(alerts)) == {f"mcp_oauth:{SERVER}:user:{USER_B}"}
        # mcp.sign_out in B's chat signs B out only (nothing to remove) — A stays connected.
        out = _invoke_approved(runtime, CHAT_B, "mcp.sign_out", {"server_id": SERVER}, approver=USER_B)
        assert out.status == ToolInvocationStatus.COMPLETED and out.result.data["status"] == "needs_sign_in"
        assert _tokens(runtime, USER_A) is not None
        # The assistant can see the mode in its server summaries.
        summaries = asyncio.run(runtime.setup_service.list_mcp_server_summaries(TENANT))
        assert {s["server_id"]: s["connection"] for s in summaries}[SERVER] == "per_user"
    finally:
        _stop(runtime, hub)


def test_describe_connection_contract(tmp_path) -> None:
    runtime, hub, _, _ = _env(tmp_path)
    try:
        _register(runtime, "cms", hub.mcp_url, auth={"type": "oauth"})  # shared, signs in with OAuth
        _register(
            runtime, "keyed", "https://keyed.example.com/mcp",
            headers={"X-Api-Key": {"secure_field": {"name": "key", "description": "API key"}}},
        )
        asyncio.run(
            runtime.setup_service.register_tool_manifest(
                TENANT,
                ToolRegistrationManifest.model_validate(
                    {"type": "mcp_server", "server": {"id": "local", "name": "Local", "transport": "stdio", "command": "python3"}}
                ),
                actor="test",
            )
        )
        _connect(runtime, hub, USER_A)
        keys = {"connection", "auth", "state", "account", "checked_at", "error", "can_manage", "connected_users"}
        a = _describe(runtime, USER_A)
        assert set(a) == keys
        assert a["connection"] == "per_user" and a["auth"] == "oauth" and a["state"] == "connected"
        assert a["account"] == EMAIL[USER_A] and isinstance(a["checked_at"], str) and a["error"] is None
        assert a["can_manage"] is True and a["connected_users"] is None
        b = _describe(runtime, USER_B)
        assert b["state"] == "needs_sign_in" and b["account"] is None and b["can_manage"] is True
        assert b["connected_users"] is None
        admin = _describe(runtime, ADMIN)
        assert admin["connected_users"] == 1 and admin["account"] is None and admin["state"] == "needs_sign_in"
        assert _describe(runtime, None)["connected_users"] == 1  # the trusted local operator
        # A shared connection: only an admin or the owner manages it.
        assert _describe(runtime, USER_A, "cms")["can_manage"] is False
        cms = _describe(runtime, ADMIN, "cms")
        assert cms["connection"] == "workspace" and cms["can_manage"] is True and cms["connected_users"] is None
        keyed = _describe(runtime, ADMIN, "keyed")
        assert keyed["auth"] == "token" and keyed["state"] == "error" and keyed["can_manage"] is True
        assert _describe(runtime, USER_A, "keyed")["can_manage"] is False
        local = _describe(runtime, ADMIN, "local")
        # A shared server of any kind follows the workspace-manager rule (Check now, fixes).
        assert local["auth"] == "none" and local["state"] == "not_applicable" and local["can_manage"] is True
        assert _describe(runtime, USER_A, "local")["can_manage"] is False
        everything = json.dumps([a, b, admin, cms, keyed, local])
        assert "cch_" not in everything and "secret" not in everything.lower()
        with pytest.raises(McpOAuthNotFoundError):
            _describe(runtime, USER_A, "missing")
    finally:
        _stop(runtime, hub)


def test_cli_set_connection_login_as_a_person_and_remove_everyone(tmp_path, monkeypatch) -> None:
    import webbrowser

    from typer.testing import CliRunner

    from automailic import cli

    hub = serve_in_thread(HubSettings(port=0, auto_approve=True))

    def fake_browser(url: str, *args: Any, **kwargs: Any) -> bool:
        location = httpx.get(url, follow_redirects=False, timeout=10).headers["location"]
        assert httpx.get(location, timeout=10).status_code == 200
        return True

    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(cli, "is_server_running", lambda config: False)
        monkeypatch.setattr(webbrowser, "open", fake_browser)
        runner = CliRunner()
        assert runner.invoke(cli.app, ["quickstart", "--configure-only"]).exit_code == 0
        manifest = {"type": "mcp_server", "server": {"id": "hub", "name": "Content Hub", "transport": "http", "url": hub.mcp_url}}
        assert runner.invoke(cli.app, ["mcp", "add", "--manifest-json", json.dumps(manifest)]).exit_code == 0
        switched = runner.invoke(cli.app, ["mcp", "set-connection", "hub", "per-user"])
        assert switched.exit_code == 0, switched.output
        assert json.loads(switched.stdout)["connection"] == "per_user"
        assert runner.invoke(cli.app, ["mcp", "set-connection", "hub", "everyone"]).exit_code != 0
        logged_in = runner.invoke(cli.app, ["mcp", "login", "hub", "--timeout", "30"])
        assert logged_in.exit_code == 0, logged_in.output
        result = json.loads(logged_in.stdout)
        assert result["status"] == "connected" and result["auth"]["connection"] == "per_user"
        assert result["auth"]["account"] == "alex@castleandcompass.example" and "cch_" not in logged_in.stdout
        (entry,) = [s for s in json.loads(runner.invoke(cli.app, ["mcp", "list"]).stdout)["mcp_servers"] if s["server_id"] == "hub"]
        assert entry["connection"] == "per_user" and entry["auth"]["status"] == "connected"
        assert "account" not in entry["auth"]  # the roll-up names nobody
        removed = runner.invoke(cli.app, ["mcp", "logout", "hub", "--all-users"])
        assert removed.exit_code == 0, removed.output
        assert json.loads(removed.stdout) == {"server_id": "hub", "status": "needs_sign_in", "disconnected_users": 1}
    finally:
        hub.stop()


# --------------------------------------------------------------------------- Wave 2 follow-ups


def _decrypts(writer: AuditWriter) -> int:
    return json.dumps(writer.export(TENANT)).count('"decrypt.secret"')


def test_status_reads_decrypt_nothing_and_a_sign_out_forgets_its_times(tmp_path) -> None:
    runtime, hub, _, _ = _env(tmp_path)
    try:
        _register(runtime, "cms", hub.mcp_url, auth={"type": "oauth"})
        _register(
            runtime, "keyed", "https://keyed.example.com/mcp",
            headers={"X-Api-Key": {"secure_field": {"name": "key", "description": "API key"}}},
        )
        (pending,) = [r for r in asyncio.run(runtime.setup_service.list_secure_input_requests(TENANT)) if r.metadata.get("server_id") == "keyed"]
        asyncio.run(runtime.setup_service.provide_secure_input(TENANT, pending.id, "k-123"))
        _connect(runtime, hub, USER_A)
        _connect(runtime, hub, ADMIN, server_id="cms")
        writer = AuditWriter(AuditStore())
        runtime.persistence.sync_driver._audit_writer = writer  # the vault's decrypt audit hook
        # Control: reading a secret is audited.
        asyncio.run(runtime.persistence.get_config(TENANT, pending.target_config_key))
        assert _decrypts(writer) == 1
        runtime.setup_service.mcp_oauth._token_cache.clear()
        for user in (USER_A, USER_B, ADMIN, None):
            for server_id in (SERVER, "cms", "keyed"):
                _describe(runtime, user, server_id)
            asyncio.run(runtime.setup_service.list_mcp_server_summaries(TENANT, user_id=user))
        assert _describe(runtime, ADMIN, "keyed")["state"] != "error"  # the key is there
        assert _describe(runtime, ADMIN, "cms")["state"] == "connected"
        assert _decrypts(writer) == 1, "a status read decrypted a secret"

        mine = _describe(runtime, USER_A)
        assert mine["state"] == "connected" and mine["checked_at"]
        asyncio.run(runtime.setup_service.mcp_oauth.disconnect(TENANT, SERVER, subject=USER_A))
        after = _describe(runtime, USER_A)
        assert after["state"] == "needs_sign_in" and after["checked_at"] is None and after["account"] is None
    finally:
        _stop(runtime, hub)


def test_reconnect_recovers_when_the_provider_forgets_the_app(tmp_path) -> None:
    runtime, hub, _, clock = _env(tmp_path)
    manager = runtime.setup_service.mcp_oauth
    try:
        _activate(runtime, CONV_A)
        _connect(runtime, hub, USER_A)
        forgotten = set(asyncio.run(runtime.persistence.get_config(TENANT, clients_key(SERVER))) or {})
        assert forgotten
        with hub.hub.auth._lock:  # the hub restarted: every dynamically registered app is gone
            hub.hub.auth._clients.clear()
        clock.offset = 2 * 3600
        results = asyncio.run(manager.check_connections(next_check_in=21600))
        clock.offset = 0
        assert results[TENANT][f"{SERVER}@{USER_A}"] == "expired"
        state = _describe(runtime, USER_A)
        assert state["state"] == "expired" and state["error"] == CLIENT_FORGOTTEN_MESSAGE
        assert asyncio.run(runtime.persistence.get_config(TENANT, clients_key(SERVER))) is None  # dropped
        # Reconnect registers the app afresh — no re-import needed — and the tools work again.
        _connect(runtime, hub, USER_A)
        fresh = set(asyncio.run(runtime.persistence.get_config(TENANT, clients_key(SERVER))) or {})
        assert fresh and not (fresh & forgotten)
        assert _invoke(runtime, CONV_A, "drive.list_assets", {}).status == ToolInvocationStatus.COMPLETED
    finally:
        _stop(runtime, hub)


def test_a_rejected_pre_registered_app_is_an_admins_to_fix(tmp_path) -> None:
    runtime = _seed(tmp_path)
    hub = serve_in_thread(
        HubSettings(port=0, auto_approve=True, dcr_enabled=False, client_id="cc-app", client_secret="cc-secret-123")
    )
    clock = _Clock()
    runtime.setup_service.mcp_oauth.configure(alert_store=AlertStore(), clock=clock)
    try:
        registered = _register(
            runtime, "pre", hub.mcp_url,
            auth={"type": "oauth", "client_id": "cc-app", "client_secret": {"secure_field": {"name": "client_secret", "description": "secret"}}},
        )
        (pending,) = registered["pending_secure_inputs"]
        asyncio.run(runtime.setup_service.provide_secure_input(TENANT, pending["request_id"], "cc-secret-123"))
        _connect(runtime, hub, ADMIN, server_id="pre")
        with hub.hub.auth._lock:
            hub.hub.auth._clients.pop("cc-app")
        clock.offset = 2 * 3600
        results = asyncio.run(runtime.setup_service.mcp_oauth.check_connections(next_check_in=21600))
        clock.offset = 0
        assert results[TENANT]["pre"] == "expired"
        state = _describe(runtime, ADMIN, "pre")
        assert state["state"] == "expired" and state["error"] == CLIENT_REJECTED_MESSAGE
        stored = asyncio.run(runtime.persistence.get_config(TENANT, "mcp.server.pre"))
        assert stored["auth"]["client_id"] == "cc-app"  # nothing of the admin's setup was dropped
    finally:
        _stop(runtime, hub)


def test_server_list_shows_each_caller_their_own_per_user_status(tmp_path) -> None:
    runtime, hub, _, _ = _env(tmp_path)
    try:
        _connect(runtime, hub, USER_A)
        token_a, token_b = _login(runtime, USER_A), _login(runtime, USER_B)
        with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
            def drive_auth(headers: dict[str, str]) -> dict[str, Any]:
                servers = client.get("/api/mcp/servers", headers=headers).json()["servers"]
                (row,) = [s for s in servers if s["server_id"] == SERVER]
                assert row["connection"] == "per_user"
                return row["auth"]

            assert drive_auth(_as(token_a))["account"] == EMAIL[USER_A]
            theirs = drive_auth(_as(token_b))
            assert theirs["status"] == "needs_sign_in" and "account" not in theirs
            operator = drive_auth({"X-Tenant-Id": TENANT})  # the trusted host sees the operator's own
            assert operator["status"] == "needs_sign_in" and "account" not in operator
    finally:
        _stop(runtime, hub)
