"""The Connections screen's API (src/automailic/api/routes/connections.py, docs/connections.md).

One tenant: the operator (org_admin, owns the system mailbox), user A (mailbox_a) and user B
(mailbox_b). Tool servers: a local (stdio) pricing server with one read-only and one writing
tool, a hosted server behind an OAuth sign-in (the fake provider from test_mcp_oauth), and a
hosted server with a credential header and a URL that carries a key. Covers what the
projection contains, that it never carries a secret, who sees what, the 403s, and Check now.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import httpx
import pytest

pytest.importorskip("mcp")

from fastapi.testclient import TestClient  # noqa: E402

from automailic.alerts import AlertStore  # noqa: E402
from automailic.api import ApiSettings, create_app  # noqa: E402
from automailic.api.routes.connections import scrub_error  # noqa: E402
from automailic.auth import AppSessionService  # noqa: E402
from automailic.authz import ROLE_ORG_ADMIN  # noqa: E402
from automailic.bootstrap import bootstrap_tenant, build_encrypting_persistence, build_runtime_services  # noqa: E402
from automailic.domain import Mailbox, RuleScope, Tenant, User, utc_now  # noqa: E402
from automailic.drivers.manager import PersistedMailboxDriverManager  # noqa: E402
from automailic.email import CredentialBundle  # noqa: E402
from automailic.ingest.contract import WatchState, WatchStateStore  # noqa: E402
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence  # noqa: E402
from automailic.rules import RuleDefinition, RuleEffects, RuleMatchConditions  # noqa: E402
from automailic.setup.models import ToolRegistrationManifest  # noqa: E402
from automailic.tool_framework import ToolDefinition, ToolHealth, ToolSource  # noqa: E402

from tests.support_setup_runtime import FakeSetupDriver  # noqa: E402
from tests.test_mcp_oauth import MCP_URL, FakeProvider, _resolver  # noqa: E402

TENANT = "tenant_c"
ADMIN, USER_A, USER_B = "user_admin", "user_a", "user_b"
MAILBOX_A, MAILBOX_B = "mailbox_a", "mailbox_b"
TRUSTED = {"X-Tenant-Id": TENANT}
URL_SECRET = "URLSECRETvalue123"
HEADER_SECRET = "HEADERSECRETvalue456"
ENV_SECRET = "ENVSECRETvalue789"
MAIL_PASSWORD = "MAILPASSWORDvalue000"


def _seed(tmp_path):
    persistence = SQLitePersistenceDriver(tmp_path / "connections.db")
    persistence.upsert_tenant(Tenant(id=TENANT, name="Castle & Compass"))
    for user_id, roles in ((ADMIN, [ROLE_ORG_ADMIN]), (USER_A, []), (USER_B, [])):
        persistence.upsert_user(User(id=user_id, tenant_id=TENANT, email=f"{user_id}@example.com", roles=roles))
    drivers: dict[str, FakeSetupDriver] = {}
    for mailbox_id, user_id in ((MAILBOX_A, USER_A), (MAILBOX_B, USER_B)):
        address = f"{user_id}@example.com"
        persistence.set_config(
            TENANT,
            f"email.connection.{mailbox_id}",
            {"provider": "fake", "driver_config": {"email_address": address}, "credential_ref": f"email.credentials.{mailbox_id}"},
        )
        persistence.upsert_mailbox(
            Mailbox(
                id=mailbox_id,
                tenant_id=TENANT,
                user_id=user_id,
                provider="fake",
                address=address,
                connection_config_ref=f"email.connection.{mailbox_id}",
            )
        )
        drivers[mailbox_id] = FakeSetupDriver()
    persistence.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id=TENANT,
            user_id=ADMIN,
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    persistence = build_encrypting_persistence(persistence)
    persistence.set_config(
        TENANT,
        f"email.credentials.{MAILBOX_A}",
        CredentialBundle(kind="password", values={"password": MAIL_PASSWORD}).model_dump(mode="json"),
    )
    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence,
            provider_builders={"fake": lambda mailbox, connection, credential_provider: drivers[mailbox.id]},
        ),
    )
    asyncio.run(bootstrap_tenant(runtime, TENANT))
    provider = FakeProvider()
    runtime.setup_service.mcp_oauth.configure(
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)),
        resolver=_resolver({}),
        alert_store=AlertStore(),
    )
    asyncio.run(_seed_tools(runtime))
    return runtime, provider


async def _seed_tools(runtime) -> None:
    setup = runtime.setup_service
    servers = [
        {
            "id": "resorts",
            "name": "resorts",
            "transport": "stdio",
            "command": "python",
            "args": ["servers/resorts.py"],
            "env": {"RESORTS_API_KEY": {"secret_ref": "mcp.secret.resorts.resorts_api_key"}},
        },
        {"id": "notes", "name": "Notes", "transport": "http", "url": MCP_URL, "auth": {"type": "oauth"}},
        {
            "id": "crm",
            "name": "crm",
            "display_name": "Agency CRM",
            "transport": "http",
            "url": f"https://crm.example.com/mcp?api_key={URL_SECRET}",
            "headers": {"Authorization": {"secret_ref": "mcp.secret.crm.header.authorization"}},
        },
    ]
    for server in servers:
        await setup.register_tool_manifest(
            TENANT, ToolRegistrationManifest.model_validate({"type": "mcp_server", "server": server}), actor="test"
        )
    await runtime.persistence.set_config(TENANT, "mcp.secret.resorts.resorts_api_key", ENV_SECRET)
    await runtime.persistence.set_config(TENANT, "mcp.secret.crm.header.authorization", f"Bearer {HEADER_SECRET}")
    for name, side_effects, description in (
        ("check_rates", False, "Nightly rates for a resort and dates.\nMore detail the screen never shows."),
        ("hold_room", True, "Put a courtesy hold on a room."),
    ):
        await runtime.tool_registry.register_tool(
            ToolDefinition(
                id=f"mcp_resorts_{name}",
                tenant_id=TENANT,
                name=f"resorts.{name}",
                description=description,
                source=ToolSource.MCP_SERVER,
                side_effects=side_effects,
                tags=["mcp_server:resorts", f"mcp_tool:{name}"],
            ),
            executor=lambda args, context: {"ok": True},
            persist=False,
        )
    await runtime.tool_registry.register_tool(
        ToolDefinition(
            id="mcp_crm_find_client",
            tenant_id=TENANT,
            name="crm.find_client",
            description="Look up a client.",
            source=ToolSource.MCP_SERVER,
            health=ToolHealth.UNAVAILABLE,
            tags=["mcp_server:crm", "mcp_tool:find_client"],
        ),
        executor=lambda args, context: {"ok": True},
        persist=False,
    )
    engine = runtime.rules_engine
    # An org step that lets the room hold run without asking — part of a live workflow.
    await engine.create_rule(
        RuleDefinition(
            id="quote-requests",
            tenant_id=TENANT,
            name="Quote requests",
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(auto_approve_tools=["resorts.hold_room"], assign_skill=["wdw-quotes"]),
            scope=RuleScope.global_(),
        )
    )
    # B's own mailbox program also auto-approves it: only B (and admins) may see that.
    await engine.create_rule(
        RuleDefinition(
            id="b-holds",
            tenant_id=TENANT,
            name="B holds rooms",
            match=RuleMatchConditions(subject="hold"),
            effects=RuleEffects(auto_approve_tools=["resorts.*"]),
            scope=RuleScope.mailbox(MAILBOX_B),
        )
    )


def _login(runtime, user_id: str) -> str:
    async def mint() -> str:
        persistence = ensure_async_persistence(runtime.persistence)
        mailbox_ids = [mailbox.id for mailbox in await persistence.list_mailboxes(TENANT, user_id=user_id)]
        token, _record = await AppSessionService(persistence).mint(
            tenant_id=TENANT, user_id=user_id, email=f"{user_id}@example.com", mailbox_ids=mailbox_ids, auth_source="microsoft"
        )
        return token

    return asyncio.run(mint())


@contextmanager
def _client(app, **kwargs: Any):
    """A client without the app lifespan: its startup MCP reconnect would re-run discovery for
    every seeded server in the background (spawning the fake stdio command) mid-test."""
    client = TestClient(app, **kwargs)
    try:
        yield client
    finally:
        client.close()


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _live_workflow(runtime, monkeypatch) -> None:
    async def list_workflows(tenant_id: str) -> list[dict[str, Any]]:
        return [
            {"name": "Quote workflow", "status": "live", "steps": [{"scope": "org", "name": "Quote requests"}]},
            {"name": "Old workflow", "status": "rolled_back", "steps": [{"scope": "org", "name": "Quote requests"}]},
        ]

    monkeypatch.setattr(runtime.setup_service, "list_workflows", list_workflows)


def _rows(payload: dict[str, Any], group: str = "tools") -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in payload[group]}


def _tool(row: dict[str, Any], name: str) -> dict[str, Any]:
    (tool,) = [tool for tool in row["tools"] if tool["name"] == name]
    return tool


def _register_app(app, user_id: str, name: str) -> tuple[str, str]:
    registration, token = asyncio.run(app.state.bridge.apps.register(TENANT, name=name, created_by=user_id))
    return registration.id, token


# ---------------------------------------------------------------------------
# The projection
# ---------------------------------------------------------------------------


def test_projection_shows_every_connection_with_status_and_what_runs_without_asking(tmp_path, monkeypatch) -> None:
    runtime, _ = _seed(tmp_path)
    _live_workflow(runtime, monkeypatch)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    app_id, _ = _register_app(app, ADMIN, "Alex's Claude Code")
    _register_app(app, USER_A, "A's Claude Code")
    with _client(app) as client:
        response = client.get("/api/connections", headers=TRUSTED)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"tools", "mailboxes", "apps", "generated_at"}
    tools = _rows(payload)
    assert [row["name"] for row in payload["tools"]] == ["Agency CRM", "Notes", "Resorts"]  # alphabetical

    resorts = tools["resorts"]
    assert resorts["runs_on"] == "On this computer" and resorts["local"] is True
    # A saved key (env secret ref) and live tools: describe_connection says connected.
    assert (resorts["connection"], resorts["auth"], resorts["state"]) == ("workspace", "token", "connected")
    assert resorts["status"] == "connected" and resorts["can_manage"] is True and resorts["read_only_reason"] is None
    assert (resorts["tool_count"], resorts["available_tool_count"]) == (2, 2)
    assert resorts["actions"] == ["check"]
    rates = _tool(resorts, "resorts.check_rates")
    assert rates["label"] == "Check rates" and rates["description"] == "Nightly rates for a resort and dates."
    assert rates["read_only"] is True and rates["runs_without_asking"] is True and rates["exceptions"] == []
    hold = _tool(resorts, "resorts.hold_room")
    assert hold["runs_without_asking"] is False and hold["read_only"] is False
    # The org step belongs to a live workflow: it is named as the workflow. B's mailbox
    # program is visible to the trusted host (everything is), and names its program.
    assert hold["exceptions"] == [
        {"kind": "workflow", "program": "Organization program", "name": "Quote workflow"},
        {"kind": "step", "program": "Mailbox program (user_b@example.com)", "name": "B holds rooms"},
    ]

    notes = tools["notes"]
    assert notes["runs_on"] == "mcp.example.com" and notes["local"] is False
    assert (notes["auth"], notes["state"], notes["status"]) == ("oauth", "needs_sign_in", "needs_sign_in")
    assert notes["actions"] == ["sign_in"] and notes["account"] is None

    crm = tools["crm"]
    assert crm["runs_on"] == "crm.example.com" and crm["auth"] == "token"
    assert crm["status"] == "not_connected" and (crm["tool_count"], crm["available_tool_count"]) == (1, 0)
    assert crm["actions"] == ["check", "ask_assistant"]

    mailboxes = _rows(payload, "mailboxes")
    assert set(mailboxes) == {MAILBOX_A, MAILBOX_B}  # never the system mailbox
    assert mailboxes[MAILBOX_A]["address"] == "user_a@example.com" and mailboxes[MAILBOX_A]["status"] == "unknown"
    assert mailboxes[MAILBOX_A]["provider_label"] == "Fake" and mailboxes[MAILBOX_A]["actions"] == ["check"]

    (app_row,) = payload["apps"]  # only the apps the caller registered
    assert app_row["id"] == app_id and app_row["name"] == "Alex's Claude Code" and app_row["status"] == "active"
    assert app_row["summary"].startswith("Can read conversations, post messages")
    assert app_row["actions"] == ["revoke"] and app_row["last_used_at"] is None


def test_the_projection_never_carries_a_secret(tmp_path, monkeypatch) -> None:
    runtime, provider = _seed(tmp_path)
    counter = {"n": 0}

    def long_tokens(scope: str) -> dict[str, Any]:  # distinctive, long token values to look for
        counter["n"] += 1
        access, refresh = f"ACCESSTOKEN{counter['n']}xyzxyz", f"REFRESHTOKEN{counter['n']}xyzxyz"
        provider.access[access] = set(scope.split())
        provider.refresh[refresh] = set(scope.split())
        return {"access_token": access, "token_type": "bearer", "expires_in": 3600, "scope": scope, "refresh_token": refresh}

    provider._issue = long_tokens  # type: ignore[method-assign]

    async def failing_refresh(tenant_id: str, server_id: str, **_: Any) -> dict[str, Any]:
        return {
            "connected": False,
            "error": f"401 for https://crm.example.com/mcp?api_key={URL_SECRET} with Bearer {HEADER_SECRET} password={MAIL_PASSWORD}",
        }

    monkeypatch.setattr(runtime.setup_service, "refresh_mcp_server", failing_refresh)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    _, app_token = _register_app(app, ADMIN, "Alex's Claude Code")
    with _client(app) as client:
        started = client.post("/api/mcp/servers/notes/oauth/start", json={}, headers=TRUSTED)
        assert started.status_code == 200, started.text
        page = client.get("/api/mcp/oauth/callback", params=provider.authorize(started.json()["authorization_url"]))
        assert page.status_code == 200
        checked = client.post("/api/connections/mcp/crm/check", headers=TRUSTED)
        assert checked.status_code == 200, checked.text
        assert checked.json()["connection"]["status"] == "error"
        payload = client.get("/api/connections", headers=TRUSTED).json()
    text = json.dumps(payload) + checked.text
    assert _rows(payload)["notes"]["state"] == "connected"
    tokens = asyncio.run(runtime.setup_service.mcp_oauth.load_tokens(TENANT, "notes", fresh=True))
    assert tokens is not None
    for secret in (
        tokens.access_token,
        tokens.refresh_token,
        tokens.client_id,
        URL_SECRET,
        HEADER_SECRET,
        ENV_SECRET,
        MAIL_PASSWORD,
        app_token,
        "mcp.secret",
        "secret_ref",
        "email.credentials",
        "api_key=",
        "https://",
        "http://",
    ):
        assert secret and secret not in text, secret
    for key in ("env", "headers", "url", "command", "args", "token_hint", "token_key", "credential_ref"):
        assert all(key not in row for group in ("tools", "mailboxes", "apps") for row in payload[group]), key
    error = _rows(payload)["crm"]["error"]
    assert error.startswith("401 for crm.example.com with Bearer [hidden] password=[hidden]")


def test_scrub_error_keeps_the_sentence_and_drops_credentials() -> None:
    assert scrub_error(None) is None and scrub_error("  ") is None
    assert scrub_error("Connection refused") == "Connection refused"
    scrubbed = scrub_error("GET https://u:p@host.example:8443/x?token=abc failed: token=abc; refresh_token: 'r1' " + "a" * 40)
    assert scrubbed == "GET host.example:8443 failed: token=[hidden]; refresh_token: [hidden] [hidden]"
    assert len(scrub_error("x " * 400) or "") <= 200


# ---------------------------------------------------------------------------
# Visibility and 403s
# ---------------------------------------------------------------------------


def test_each_user_sees_their_own_mailboxes_apps_and_program_exceptions(tmp_path, monkeypatch) -> None:
    runtime, _ = _seed(tmp_path)
    _live_workflow(runtime, monkeypatch)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    app_a, _ = _register_app(app, USER_A, "A's Claude Code")
    app_b, _ = _register_app(app, USER_B, "B's Claude Code")
    token_a, token_b, token_admin = (_login(runtime, user) for user in (USER_A, USER_B, ADMIN))
    with _client(app) as client:
        seen = {name: client.get("/api/connections", headers=_as(token)).json() for name, token in (("a", token_a), ("b", token_b), ("admin", token_admin))}

    assert set(_rows(seen["a"], "mailboxes")) == {MAILBOX_A}
    assert set(_rows(seen["b"], "mailboxes")) == {MAILBOX_B}
    assert set(_rows(seen["admin"], "mailboxes")) == {MAILBOX_A, MAILBOX_B}  # org_admin reads everything
    assert [row["id"] for row in seen["a"]["apps"]] == [app_a]
    assert [row["id"] for row in seen["b"]["apps"]] == [app_b]
    assert seen["admin"]["apps"] == []  # the admin registered none of these

    # Everyone sees the shared tool servers; only an admin may change them.
    for who in ("a", "b"):
        for row in seen[who]["tools"]:
            assert row["can_manage"] is False and row["actions"] == []
            assert row["read_only_reason"] == "Only an admin can change the shared connection"
    for row in seen["admin"]["tools"]:
        assert row["can_manage"] is True and row["read_only_reason"] is None
    # Mailbox authority: A manages mailbox_a; the admin manages both.
    assert _rows(seen["a"], "mailboxes")[MAILBOX_A]["can_manage"] is True
    assert _rows(seen["admin"], "mailboxes")[MAILBOX_B]["can_manage"] is True

    def exceptions(payload: dict[str, Any]) -> list[str]:
        return [entry["name"] for entry in _tool(_rows(payload)["resorts"], "resorts.hold_room")["exceptions"]]

    assert exceptions(seen["a"]) == ["Quote workflow"]  # B's mailbox program stays B's
    assert exceptions(seen["b"]) == ["Quote workflow", "B holds rooms"]
    assert exceptions(seen["admin"]) == ["Quote workflow", "B holds rooms"]


def test_actions_the_caller_cannot_take_are_refused(tmp_path) -> None:
    runtime, _ = _seed(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    token_a = _login(runtime, USER_A)
    _, app_token = _register_app(app, USER_A, "A's Claude Code")
    calls: list[str] = []

    async def refresh(tenant_id: str, server_id: str, **_: Any) -> dict[str, Any]:
        calls.append(server_id)
        return {"connected": True}

    runtime.setup_service.refresh_mcp_server = refresh  # type: ignore[method-assign]
    with _client(app) as client:
        denied = client.post("/api/connections/mcp/resorts/check", headers=_as(token_a))
        assert denied.status_code == 403 and denied.json()["detail"] == "Only an admin can change the shared connection"
        assert calls == []
        assert client.post(f"/api/connections/mailboxes/{MAILBOX_B}/check", headers=_as(token_a)).status_code == 403
        assert client.post("/api/connections/mailboxes/__system__/check", headers=_as(token_a)).status_code == 404
        assert client.post("/api/connections/mailboxes/nope/check", headers=_as(token_a)).status_code == 404
        assert client.post("/api/connections/mcp/nope/check", headers=TRUSTED).status_code == 404
        # A session is pinned to its tenant, and an app token never reaches this screen.
        assert client.get("/api/connections", headers={**_as(token_a), "X-Tenant-Id": "tenant_other"}).status_code == 403
        assert client.get("/api/connections", headers=_as(app_token)).status_code == 403
        assert client.post("/api/connections/mcp/resorts/check", headers=_as(app_token)).status_code == 403


def test_enforced_mode_requires_a_session(tmp_path) -> None:
    runtime, _ = _seed(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))
    with _client(app, raise_server_exceptions=False) as client:
        assert client.get("/api/connections").status_code == 401
        assert client.post("/api/connections/mcp/resorts/check").status_code == 401


# ---------------------------------------------------------------------------
# Check now
# ---------------------------------------------------------------------------


def test_check_now_reconnects_the_server_and_records_the_result(tmp_path) -> None:
    runtime, _ = _seed(tmp_path)
    outcomes: list[dict[str, Any]] = [
        {"connected": True, "tool_ids": ["x"]},
        {"connected": False, "error": "Could not connect: [Errno 2] No such file or directory: 'python3.99'"},
        RuntimeError("the server crashed at https://crm.example.com/mcp?api_key=zzz"),
    ]
    seen: list[tuple[str, str | None]] = []

    async def refresh(tenant_id: str, server_id: str, *, actor: str = "agent", **_: Any) -> dict[str, Any]:
        seen.append((server_id, actor))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    runtime.setup_service.refresh_mcp_server = refresh  # type: ignore[method-assign]
    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        first = client.post("/api/connections/mcp/crm/check", headers=TRUSTED)
        assert first.status_code == 200, first.text
        row = first.json()["connection"]
        assert row["id"] == "crm" and row["status"] == "connected" and row["checked_at"] and row["error"] is None
        second = client.post("/api/connections/mcp/crm/check", headers=TRUSTED).json()["connection"]
        assert second["status"] == "error" and "No such file or directory" in second["error"]
        third = client.post("/api/connections/mcp/crm/check", headers=TRUSTED).json()["connection"]
        assert third["status"] == "error" and third["error"] == "the server crashed at crm.example.com"
        # The last result is what the list shows (a GET never opens a connection).
        listed = _rows(client.get("/api/connections", headers=TRUSTED).json())["crm"]
        assert listed["status"] == "error" and listed["checked_at"] == third["checked_at"]
        # Nothing to check for a hosted server nobody has signed in to: no refresh, same row.
        untouched = client.post("/api/connections/mcp/notes/check", headers=TRUSTED).json()["connection"]
        assert untouched["status"] == "needs_sign_in"
    assert seen == [("crm", "api.connections.check")] * 3


def test_check_now_on_a_signed_in_server_runs_the_background_check_first(tmp_path) -> None:
    runtime, provider = _seed(tmp_path)
    refreshed: list[str] = []

    async def refresh(tenant_id: str, server_id: str, **_: Any) -> dict[str, Any]:
        refreshed.append(server_id)
        return {"connected": True, "server_id": server_id}

    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        started = client.post("/api/mcp/servers/notes/oauth/start", json={}, headers=TRUSTED)
        client.get("/api/mcp/oauth/callback", params=provider.authorize(started.json()["authorization_url"]))
        runtime.setup_service.refresh_mcp_server = refresh  # type: ignore[method-assign]
        row = client.post("/api/connections/mcp/notes/check", headers=TRUSTED).json()["connection"]
        assert row["state"] == "connected" and row["status"] == "connected"
        assert row["actions"] == ["check", "disconnect"]
        doc = asyncio.run(runtime.setup_service.mcp_oauth.get_status(TENANT, "notes"))
        assert doc.get("last_checked_at") and row["checked_at"]  # the background check recorded its pass
        # Disconnect (the existing route) → the row asks for a sign-in again.
        assert client.post("/api/mcp/servers/notes/oauth/disconnect", headers=TRUSTED).status_code == 200
        after = _rows(client.get("/api/connections", headers=TRUSTED).json())["notes"]
        assert (after["state"], after["status"], after["actions"]) == ("needs_sign_in", "needs_sign_in", ["sign_in"])
    assert refreshed == ["notes"]


def test_mailbox_status_comes_from_the_watch_and_check_now(tmp_path) -> None:
    runtime, _ = _seed(tmp_path)
    token_a = _login(runtime, USER_A)
    store = WatchStateStore(runtime.persistence)
    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        # A mail watch that polled a moment ago → connected, as of that poll.
        polled = utc_now() - timedelta(seconds=30)
        asyncio.run(store.put(TENANT, WatchState(mailbox_id=MAILBOX_A, last_polled_at=polled)))
        row = _rows(client.get("/api/connections", headers=_as(token_a)).json(), "mailboxes")[MAILBOX_A]
        assert row["status"] == "connected" and row["checked_at"] == polled.isoformat()
        # The supervisor stopped the watch on an auth error → reconnect (scrubbed reason).
        asyncio.run(
            store.put(
                TENANT,
                WatchState(mailbox_id=MAILBOX_A, enabled=False, consecutive_failures=1, last_error="AuthenticationError: token=abc rejected"),
            )
        )
        row = _rows(client.get("/api/connections", headers=_as(token_a)).json(), "mailboxes")[MAILBOX_A]
        assert row["status"] == "reconnect" and row["error"] == "AuthenticationError: token=[hidden] rejected"
        assert row["actions"] == ["check", "ask_assistant"]
        # Check now: the live healthcheck passes; the owner's check restarts the stopped watch.
        restarts: list[str] = []

        async def restart_mailbox(tenant_id: str, mailbox_id: str) -> bool:
            restarts.append(mailbox_id)
            await store.put(TENANT, WatchState(mailbox_id=mailbox_id))
            return True

        client.app.state.mail_watch_supervisor.restart_mailbox = restart_mailbox
        checked = client.post(f"/api/connections/mailboxes/{MAILBOX_A}/check", headers=_as(token_a))
        assert checked.status_code == 200, checked.text
        assert checked.json()["mailbox"]["status"] == "connected" and restarts == [MAILBOX_A]
        # mailbox_b has no stored password: the check says it needs a sign-in (admin view).
        token_admin = _login(runtime, ADMIN)
        missing = client.post(f"/api/connections/mailboxes/{MAILBOX_B}/check", headers=_as(token_admin)).json()["mailbox"]
        assert missing["status"] == "needs_sign_in" and missing["actions"] == ["check", "ask_assistant"]


# ---------------------------------------------------------------------------
# describe_connection (per-user sign-ins) when the manager has it
# ---------------------------------------------------------------------------


def test_describe_connection_is_used_when_the_manager_has_it(tmp_path, monkeypatch) -> None:
    runtime, _ = _seed(tmp_path)
    calls: list[tuple[str, str, str | None]] = []

    async def describe_connection(tenant_id: str, server_id: str, *, user_id: str | None) -> dict[str, Any]:
        calls.append((tenant_id, server_id, user_id))
        if server_id != "notes":
            return {"connection": "workspace", "auth": "none", "state": "not_applicable", "can_manage": False}
        return {
            "connection": "per_user",
            "auth": "oauth",
            "state": "connected",
            "account": "alex@castleandcompass.example",
            "checked_at": "2026-09-26T12:00:00+00:00",
            "error": f"last refresh failed: https://auth.example.com/token?refresh_token={URL_SECRET}",
            "can_manage": True,
            "connected_users": 3,
            "access_token": "NEVER-SHOWN",  # anything outside the contract is dropped
        }

    monkeypatch.setattr(runtime.setup_service.mcp_oauth, "describe_connection", describe_connection, raising=False)
    token_a = _login(runtime, USER_A)
    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        payload = client.get("/api/connections", headers=_as(token_a)).json()
    notes = _rows(payload)["notes"]
    assert (notes["connection"], notes["state"], notes["status"]) == ("per_user", "connected", "connected")
    assert notes["account"] == "alex@castleandcompass.example" and notes["connected_users"] == 3
    # connected_users is only there for a manager: they may also sign everyone out.
    assert notes["can_manage"] is True and notes["actions"] == ["check", "disconnect", "disconnect_all"]
    assert notes["error"] == "last refresh failed: auth.example.com"
    assert "NEVER-SHOWN" not in json.dumps(payload) and URL_SECRET not in json.dumps(payload)
    assert _rows(payload)["resorts"]["can_manage"] is False
    assert ("tenant_c", "notes", USER_A) in calls


def test_without_describe_connection_the_workspace_status_stands_in(tmp_path, monkeypatch) -> None:
    """An older McpOAuthManager (no describe_connection): the same row shape comes from the
    workspace-level sign-in status, and only an admin may manage the shared connections."""
    runtime, _ = _seed(tmp_path)
    manager = runtime.setup_service.mcp_oauth
    if hasattr(type(manager), "describe_connection"):
        monkeypatch.delattr(type(manager), "describe_connection")
    if hasattr(type(manager), "is_connection_manager"):
        monkeypatch.delattr(type(manager), "is_connection_manager")
    assert not hasattr(manager, "describe_connection")
    token_a, token_admin = _login(runtime, USER_A), _login(runtime, ADMIN)
    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        trusted = _rows(client.get("/api/connections", headers=TRUSTED).json())
        as_a = _rows(client.get("/api/connections", headers=_as(token_a)).json())
        as_admin = _rows(client.get("/api/connections", headers=_as(token_admin)).json())
    notes = trusted["notes"]
    assert (notes["connection"], notes["auth"], notes["state"], notes["status"]) == (
        "workspace", "oauth", "needs_sign_in", "needs_sign_in"
    )
    assert notes["connected_users"] is None and notes["actions"] == ["sign_in"]
    assert (trusted["resorts"]["auth"], trusted["resorts"]["status"]) == ("none", "connected")  # stdio: health
    assert trusted["crm"]["auth"] == "token"
    assert all(row["can_manage"] for row in trusted.values())
    assert not any(row["can_manage"] for row in as_a.values())
    assert all(row["can_manage"] for row in as_admin.values())


def test_tool_policies_set_the_default_and_combine_with_steps_like_the_gate(tmp_path) -> None:
    """The organization program's tool policies decide a tool's default; a mailbox program's
    policies and steps are exceptions — evaluated with the policies overlaid, as the gate sees
    them (an org `auto` glob still wins over a mailbox `required`)."""
    from automailic.rules import ToolPolicy

    runtime, _ = _seed(tmp_path)
    engine = runtime.rules_engine

    async def setup() -> None:
        await runtime.tool_registry.register_tool(
            ToolDefinition(
                id="mcp_resorts_cancel_hold",
                tenant_id=TENANT,
                name="resorts.cancel_hold",
                description="Cancel a courtesy hold.",
                source=ToolSource.MCP_SERVER,
                side_effects=True,
                tags=["mcp_server:resorts", "mcp_tool:cancel_hold"],
            ),
            executor=lambda args, context: {"ok": True},
            persist=False,
        )
        org = await engine.get_program(TENANT, RuleScope.global_())
        await engine.put_program(TENANT, org.model_copy(update={"policies": [ToolPolicy(tool="resorts.hold_room", approval="auto")]}))
        mailbox_a = await engine.get_program(TENANT, RuleScope.mailbox(MAILBOX_A))
        await engine.put_program(
            TENANT,
            mailbox_a.model_copy(
                update={
                    "policies": [
                        ToolPolicy(tool="resorts.*", approval="required"),
                        ToolPolicy(tool="resorts.cancel_hold", approval="auto"),
                    ]
                }
            ),
        )

    asyncio.run(setup())
    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        resorts = _rows(client.get("/api/connections", headers=TRUSTED).json())["resorts"]
    hold = _tool(resorts, "resorts.hold_room")
    assert hold["runs_without_asking"] is True and hold["exceptions"] == []
    assert hold["set_by"] == {"kind": "policy", "program": "Organization program"}
    cancel = _tool(resorts, "resorts.cancel_hold")
    assert cancel["runs_without_asking"] is False and cancel["set_by"] is None
    assert cancel["exceptions"] == [
        {"kind": "policy", "program": "Mailbox program (user_a@example.com)"},
        {"kind": "step", "program": "Mailbox program (user_b@example.com)", "name": "B holds rooms"},
    ]
    rates = _tool(resorts, "resorts.check_rates")  # read-only: `required` never holds a lookup
    assert rates["runs_without_asking"] is True and rates["exceptions"] == []


def test_per_user_rows_show_each_viewer_their_own_sign_in(tmp_path) -> None:
    """With the real per-user sign-ins (McpOAuthManager.describe_connection): A signs in to
    their own account; B still needs to; the admin sees how many people are connected and may
    sign everyone out (the existing disconnect route, all_users=true)."""
    runtime, provider = _seed(tmp_path)
    manifest = {
        "id": "journal",
        "name": "Journal",
        "transport": "http",
        "url": MCP_URL,
        "auth": {"type": "oauth"},
        "connection": "per_user",
    }
    asyncio.run(
        runtime.setup_service.register_tool_manifest(
            TENANT, ToolRegistrationManifest.model_validate({"type": "mcp_server", "server": manifest}), actor="test"
        )
    )
    token_a, token_b, token_admin = (_login(runtime, user) for user in (USER_A, USER_B, ADMIN))
    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:

        def journal(token: str) -> dict[str, Any]:
            return _rows(client.get("/api/connections", headers=_as(token)).json())["journal"]

        before = journal(token_a)
        assert (before["connection"], before["state"], before["status"]) == ("per_user", "needs_sign_in", "needs_sign_in")
        assert before["can_manage"] is True and before["actions"] == ["sign_in"]

        started = client.post("/api/mcp/servers/journal/oauth/start", json={}, headers=_as(token_a))
        assert started.status_code == 200, started.text
        page = client.get("/api/mcp/oauth/callback", params=provider.authorize(started.json()["authorization_url"]), headers=_as(token_a))
        assert page.status_code == 200, page.text

        mine = journal(token_a)
        assert (mine["state"], mine["status"], mine["connected_users"]) == ("connected", "connected", None)
        assert "disconnect" in mine["actions"] and "disconnect_all" not in mine["actions"]
        theirs = journal(token_b)
        assert (theirs["state"], theirs["actions"]) == ("needs_sign_in", ["sign_in"])
        admin = journal(token_admin)
        assert admin["state"] == "needs_sign_in" and admin["connected_users"] == 1
        assert admin["actions"] == ["sign_in", "disconnect_all"]

        # B can't sign everyone out; the admin can.
        assert client.post("/api/mcp/servers/journal/oauth/disconnect?all_users=true", headers=_as(token_b)).status_code == 403
        assert client.post("/api/mcp/servers/journal/oauth/disconnect?all_users=true", headers=_as(token_admin)).status_code == 200
        assert journal(token_a)["state"] == "needs_sign_in"
        assert journal(token_admin)["connected_users"] == 0
