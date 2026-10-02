"""Claude Code bridge — app registrations, app tokens and scope enforcement.

An app token is an ordinary automailic session (hashed at rest, tenant-pinned) carrying
``app_id`` + ``scopes``; the bridge gate confines it to the scope-mapped route allowlist:
401 for a dead token (in every mode — never a silent fall-back to trusted-host access),
403 for anything out of scope.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.auth import AppAuthError, AppSessionService, is_app_token
from automailic.bridge.scopes import (
    DEFAULT_SCOPES,
    SCOPE_CONVERSATIONS_READ,
    SCOPE_FILES_READ,
    app_route_denial,
    has_scope,
    normalize_scopes,
    qualified,
    qualifier_refs,
)
from automailic.domain import ConversationRecord, ConversationState, Mailbox
from automailic.tool_framework import ToolInvocationStatus

from tests.support_bridge import TENANT, USER, bearer, register_app, seed_bridge_runtime
from tests.support_setup_runtime import grant_tool_approval


def _client(runtime, **settings) -> TestClient:
    return TestClient(create_app(runtime, ApiSettings(docs_enabled=False, **settings)))


# --------------------------------------------------------------------------- scopes


def test_scope_normalization_and_matching() -> None:
    assert normalize_scopes(None) == list(DEFAULT_SCOPES)
    assert "approvals:decide" not in DEFAULT_SCOPES  # approvals stay human by default
    assert normalize_scopes(["files:read", "conversations:read", "files:read"]) == [
        "conversations:read",
        "files:read",
    ]
    with pytest.raises(ValueError):
        normalize_scopes(["mail:send"])
    with pytest.raises(ValueError):
        normalize_scopes(["files:read@mailbox:x"])

    scoped = [qualified(SCOPE_FILES_READ, conversation_id="c1"), qualified("tasks:work", task_id="t1")]
    assert has_scope(scoped, SCOPE_FILES_READ, conversation_id="c1")
    assert not has_scope(scoped, SCOPE_FILES_READ, conversation_id="c2")
    assert not has_scope(scoped, SCOPE_FILES_READ)  # a qualified grant never satisfies a plain check
    assert has_scope(["files:read"], SCOPE_FILES_READ, conversation_id="anything")
    assert qualifier_refs(scoped, "tasks:work", "task") == {"t1"}
    assert qualifier_refs(["tasks:work"], "tasks:work", "task") is None


def test_route_allowlist() -> None:
    full = list(DEFAULT_SCOPES)
    assert app_route_denial("GET", "/api/bridge/conversations", full) is None
    assert app_route_denial("GET", "/api/bridge/approvals", full) is None
    assert app_route_denial("GET", "/api/conversations/c1", full) is None
    assert app_route_denial("POST", "/api/conversations/c1/chat", full) is None
    # approvals:decide is not in the default grant
    assert app_route_denial("POST", "/api/conversations/c1/approve", full) is not None
    # never reachable with an app token, whatever the scopes — including the legacy listing,
    # messages/events and file routes, which don't check the owner's mailbox access
    for method, path in (
        ("GET", "/api/bridge/apps"),
        ("POST", "/api/bridge/apps"),
        ("GET", "/api/config/status"),
        ("POST", "/api/mail/mailbox_a/send"),
        ("GET", "/api/alerts"),
        ("GET", "/api/conversations"),
        ("GET", "/api/conversations/pending-approvals"),
        ("GET", "/api/conversations/c1/messages"),
        ("GET", "/api/conversations/c1/events"),
        ("GET", "/api/conversations/c1/files/content"),
        ("POST", "/api/conversations/c1/files"),
    ):
        assert app_route_denial(method, path, [*full, "approvals:decide"]) is not None, path
    worker = [qualified(SCOPE_CONVERSATIONS_READ, conversation_id="c1"), qualified("tasks:work", task_id="t1")]
    assert app_route_denial("GET", "/api/bridge/conversations/c1", worker) is None
    assert app_route_denial("GET", "/api/bridge/conversations/c2", worker) is not None
    assert app_route_denial("POST", "/api/bridge/tasks/t1/complete", worker) is None
    assert app_route_denial("POST", "/api/bridge/tasks/t2/complete", worker) is not None
    assert app_route_denial("GET", "/api/bridge/conversations", worker) is not None
    assert app_route_denial("GET", "/api/bridge/conversations/c1/files/content", worker) is not None  # no files:read
    reader = [*worker, qualified(SCOPE_FILES_READ, conversation_id="c1")]
    assert app_route_denial("GET", "/api/bridge/conversations/c1/files/content", reader) is None
    assert app_route_denial("GET", "/api/bridge/conversations/c2/files/content", reader) is not None


# --------------------------------------------------------------------------- registry


def test_register_mints_a_hashed_marked_session_token(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    app, token = register_app(runtime)
    assert is_app_token(token) and token.startswith(f"{TENANT}.acapp_")
    assert app.scopes == list(DEFAULT_SCOPES)
    assert app.spawn.enabled is True  # a Claude Code app may be spawned headless by default
    assert app.created_by == USER

    async def check() -> None:
        # Only the hash is stored: no config value anywhere contains the token.
        for key in await runtime.persistence.list_config_keys(TENANT):
            value = await runtime.persistence.get_config(TENANT, key)
            assert token not in json.dumps(value, default=str), key
        record = await AppSessionService(runtime.persistence).validate(token)
        assert record.app_id == app.id and record.scopes == app.scopes
        assert record.user_id == USER and "mailbox_a" in record.mailbox_ids
        listed = await runtime.bridge.apps.list(TENANT)
        assert [item.id for item in listed] == [app.id]
        assert "token_key" not in listed[0].public_dict()

    asyncio.run(check())


def test_bypass_permissions_is_refused_for_workers(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    with pytest.raises(Exception):
        register_app(runtime, spawn={"enabled": True, "permission_mode": "bypassPermissions"})


# --------------------------------------------------------------------------- HTTP: auth


def test_app_token_whoami_and_touch(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    app, token = register_app(runtime)
    client = _client(runtime)
    response = client.get("/api/bridge/whoami", headers=bearer(token))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["app"]["id"] == app.id
    assert body["token_kind"] == "app"
    assert body["tenant_id"] == TENANT
    assert body["scopes"] == list(DEFAULT_SCOPES)
    assert asyncio.run(runtime.bridge.apps.get(TENANT, app.id)).last_seen_at is not None


def test_invalid_and_revoked_app_tokens_get_401_even_in_trusted_mode(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    app, token = register_app(runtime)
    client = _client(runtime)  # trusted loopback mode: no session required
    bogus = f"{TENANT}.acapp_not-a-real-token"
    for path in ("/api/bridge/whoami", "/api/conversations", "/api/bridge/conversations", f"/api/conversations/{cid}/files"):
        response = client.get(path, headers=bearer(bogus))
        assert response.status_code == 401, (path, response.text)
    assert client.get("/api/bridge/conversations", headers=bearer(token)).status_code == 200

    asyncio.run(runtime.bridge.apps.revoke(TENANT, app.id))
    response = client.get("/api/bridge/conversations", headers=bearer(token))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


def test_scope_violations_get_403(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime, scopes=[SCOPE_CONVERSATIONS_READ])
    client = _client(runtime)
    assert client.get("/api/bridge/conversations", headers=bearer(token)).status_code == 200
    assert client.get(f"/api/bridge/conversations/{cid}", headers=bearer(token)).status_code == 200
    assert client.get(f"/api/conversations/{cid}", headers=bearer(token)).status_code == 200
    denied = [
        ("post", f"/api/bridge/conversations/{cid}/messages", {"text": "hi"}),
        ("get", f"/api/bridge/conversations/{cid}/files", None),
        ("get", f"/api/bridge/conversations/{cid}/files/content?ref=/workspace/x", None),
        ("get", f"/api/conversations/{cid}/files/content?ref=/workspace/x", None),
        ("get", f"/api/conversations/{cid}/messages", None),
        ("get", "/api/bridge/tasks", None),
        ("get", "/api/bridge/approvals", None),
        ("get", "/api/conversations/pending-approvals", None),
        ("post", f"/api/conversations/{cid}/approve", {"request_id": "r1"}),
        # operator surfaces are never reachable with an app token
        ("get", "/api/bridge/apps", None),
        ("post", "/api/bridge/apps", {"name": "sneaky"}),
        ("get", "/api/alerts", None),
    ]
    for method, path, body in denied:
        kwargs = {"json": body} if body is not None else {}
        response = getattr(client, method)(path, headers=bearer(token), **kwargs)
        assert response.status_code == 403, (method, path, response.text)
        assert response.json()["error"]["code"] == "insufficient_scope"
    # Non-API paths are refused too.
    assert client.get("/health", headers=bearer(token)).status_code == 403


def test_rotate_invalidates_the_old_token(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    app, old = register_app(runtime)
    client = _client(runtime)
    response = client.post(f"/api/bridge/apps/{app.id}/rotate", json={})
    assert response.status_code == 200, response.text
    new = response.json()["token"]
    assert new != old and is_app_token(new)
    assert response.json()["setup"]["mcp_add_command"].startswith("claude mcp add --transport stdio")
    assert client.get("/api/bridge/whoami", headers=bearer(old)).status_code == 401
    assert client.get("/api/bridge/whoami", headers=bearer(new)).status_code == 200


def test_scope_update_applies_to_the_live_token(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    app, token = register_app(runtime, scopes=[SCOPE_CONVERSATIONS_READ])
    client = _client(runtime)
    assert client.get(f"/api/bridge/conversations/{cid}/files", headers=bearer(token)).status_code == 403
    response = client.patch(f"/api/bridge/apps/{app.id}", json={"scopes": ["conversations:read", "files:read"]})
    assert response.status_code == 200, response.text
    assert client.get(f"/api/bridge/conversations/{cid}/files", headers=bearer(token)).status_code == 200


def test_app_tokens_are_tenant_pinned(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path, extra_tenant=True)
    _app, token = register_app(runtime)
    client = _client(runtime)
    other = {**bearer(token), "X-Tenant-Id": "tenant_b"}
    for path in ("/api/bridge/whoami", "/api/bridge/tasks", "/api/bridge/events?timeout_s=0", "/api/bridge/conversations", "/api/bridge/approvals", f"/api/bridge/conversations/{cid}"):
        response = client.get(path, headers=other)
        assert response.status_code == 403, (path, response.text)
    same = {**bearer(token), "X-Tenant-Id": TENANT}
    assert client.get("/api/bridge/whoami", headers=same).status_code == 200


def test_app_token_follows_its_owners_mailboxes(tmp_path) -> None:
    """A mailbox the owner connects after registering the app is reachable without rotating."""
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime)

    async def add_mailbox() -> str:
        await runtime.persistence.upsert_mailbox(
            Mailbox(id="mailbox_c", tenant_id=TENANT, user_id=USER, provider="fake", address="c@example.com")
        )
        conversation = ConversationRecord(
            id="conv_c",
            tenant_id=TENANT,
            mailbox_id="mailbox_c",
            state=ConversationState.ACTIVE,
            root_message_id="root-c",
            subject="Later mailbox",
        )
        await runtime.persistence.upsert_conversation(conversation)
        return conversation.id

    conv_c = asyncio.run(add_mailbox())
    response = _client(runtime).get(f"/api/conversations/{conv_c}", headers=bearer(token))
    assert response.status_code == 200, response.text


def test_enforced_mode_accepts_app_tokens_and_rejects_missing_ones(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime)
    client = _client(runtime, require_session=True)
    assert client.get("/api/bridge/whoami").status_code == 401
    assert client.get("/api/bridge/apps").status_code == 401  # operators need a real session
    assert client.get("/api/bridge/whoami", headers=bearer(token)).status_code == 200
    assert client.get(f"/api/bridge/conversations/{cid}", headers=bearer(token)).status_code == 200


# --------------------------------------------------------------------------- task tokens


def test_task_token_is_confined_to_its_conversation_and_task(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    app, _token = register_app(runtime)

    async def mint() -> tuple[str, str]:
        other = ConversationRecord(
            id="conv_other",
            tenant_id=TENANT,
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            root_message_id="root-o",
            subject="Other",
        )
        await runtime.persistence.upsert_conversation(other)
        from datetime import timedelta

        token, _key = await runtime.bridge.apps.mint_task_token(
            TENANT,
            conversation_id=cid,
            task_id="task_mine",
            user_id=USER,
            mailbox_id="mailbox_a",
            app_id=app.id,
            ttl=timedelta(minutes=5),
        )
        return token, other.id

    task_token, other_id = asyncio.run(mint())
    client = _client(runtime)
    headers = bearer(task_token)
    whoami = client.get("/api/bridge/whoami", headers=headers).json()
    assert whoami["token_kind"] == "task" and whoami["task_ids"] == ["task_mine"]
    assert client.get(f"/api/bridge/conversations/{cid}/files", headers=headers).status_code == 200
    assert client.get(f"/api/bridge/conversations/{other_id}/files", headers=headers).status_code == 403
    assert client.get("/api/bridge/conversations", headers=headers).status_code == 403
    assert client.get(f"/api/bridge/conversations/{cid}", headers=headers).status_code == 200
    assert client.post(f"/api/bridge/conversations/{cid}/messages", headers=headers, json={"text": "x"}).status_code == 403
    assert client.post("/api/bridge/tasks/task_other/claim", headers=headers, json={}).status_code == 403
    assert client.get("/api/bridge/tasks", headers=headers).json() == {"tasks": []}
    # Revoking the app that spawned the worker kills the worker's token too.
    asyncio.run(runtime.bridge.apps.revoke(TENANT, app.id))
    assert client.get("/api/bridge/whoami", headers=headers).status_code == 401


# --------------------------------------------------------------------------- operator routes + reveal


def test_operator_register_route_returns_token_once_and_setup(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AUTOMAILIC_HOME", str(tmp_path / "home"))
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    client = _client(runtime)
    response = client.post(
        "/api/bridge/apps", json={"name": "Claude Code", "allow_approvals": True, "write_client_config": True}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "approvals:decide" in body["app"]["scopes"]
    assert is_app_token(body["token"])
    # With the client config written, the setup commands carry no secret.
    assert body["token"] not in body["setup"]["mcp_add_command"]
    saved = json.loads((tmp_path / "home" / "claude-code-bridge.json").read_text())
    assert saved["token"] == body["token"] and saved["url"] == "http://testserver"
    assert oct((tmp_path / "home" / "claude-code-bridge.json").stat().st_mode & 0o777) == "0o600"
    listed = client.get("/api/bridge/apps").json()["apps"]
    assert [item["id"] for item in listed] == [body["app"]["id"]]
    assert body["token"] not in json.dumps(listed)


def test_reveal_link_works_exactly_once(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    app, token = register_app(runtime)
    nonce = asyncio.run(runtime.bridge.apps.create_reveal(TENANT, app.id, token))
    # While parked, the token is enveloped by the secret vault: not readable from the DB.
    import sqlite3

    with sqlite3.connect(tmp_path / "bridge.db") as db:
        rows = db.execute("SELECT key, value_json FROM config_entries WHERE tenant_id = ?", (TENANT,)).fetchall()
    assert any(key == f"bridge.secret.reveal.{app.id}" for key, _ in rows)
    assert all(token not in value for _key, value in rows)
    client = _client(runtime)
    assert client.get(f"/api/bridge/apps/{app.id}/reveal", params={"nonce": "wrong"}).status_code == 410
    # An app token can't use the reveal page.
    assert client.get(f"/api/bridge/apps/{app.id}/reveal", params={"nonce": nonce}, headers=bearer(token)).status_code == 403
    # Neither probe consumed the reveal: the right nonce works exactly once.
    first = client.get(f"/api/bridge/apps/{app.id}/reveal", params={"nonce": nonce})
    assert first.status_code == 200, first.text
    assert first.json()["token"] == token
    assert first.headers["cache-control"] == "no-store"
    assert client.get(f"/api/bridge/apps/{app.id}/reveal", params={"nonce": nonce}).status_code == 410

    async def parked() -> object:
        return await runtime.persistence.get_config(TENANT, f"bridge.secret.reveal.{app.id}")

    assert asyncio.run(parked()) is None


def test_reveal_page_renders_html_once(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    app, token = register_app(runtime)
    nonce = asyncio.run(runtime.bridge.apps.create_reveal(TENANT, app.id, token))
    client = _client(runtime)
    page = client.get(f"/api/bridge/apps/{app.id}/reveal", params={"nonce": nonce}, headers={"Accept": "text/html"})
    assert page.status_code == 200
    assert token in page.text and "claude mcp add" in page.text
    assert page.headers["cache-control"] == "no-store"
    again = client.get(f"/api/bridge/apps/{app.id}/reveal", params={"nonce": nonce})
    assert again.status_code == 410


# --------------------------------------------------------------------------- agent tools


def _system_conversation(runtime) -> str:
    conversation = ConversationRecord(
        id="conv_config",
        tenant_id=TENANT,
        mailbox_id="__system__",
        state=ConversationState.ACTIVE,
        root_message_id="root-config",
        subject="Setup",
        metadata={"conversation_type": "general"},
    )
    asyncio.run(runtime.persistence.upsert_conversation(conversation))
    return conversation.id


def test_apps_register_tool_never_puts_the_token_in_the_tool_result(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    conversation_id = _system_conversation(runtime)

    async def tool_names() -> set[str]:
        return {t.name for t in await runtime.tool_registry.get_tools_for_conversation(TENANT, conversation_id)}

    # Skill-gated: hidden until builtin.claude_code is activated.
    assert "apps.register" not in asyncio.run(tool_names())
    asyncio.run(runtime.setup_service.activate_skill(TENANT, conversation_id, "builtin.claude_code", actor="test"))
    assert {"apps.register", "apps.list", "apps.revoke", "claude_code.delegate"} <= asyncio.run(tool_names())

    outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run-1", "apps.register", {"name": "Claude Code"}))
    assert outcome.status == ToolInvocationStatus.PENDING_APPROVAL  # creating a credential needs sign-off
    grant_tool_approval(runtime, conversation_id, outcome.approval_request_id)
    done = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id,
            "run-1",
            "apps.register",
            {"name": "Claude Code"},
            approval_request_id=outcome.approval_request_id,
            call_id=outcome.call_id,
        )
    )
    assert done.status == ToolInvocationStatus.COMPLETED, done
    data = done.result.data
    assert data["registered"] is True
    delivery = data["token_delivery"]
    assert delivery["method"] == "reveal_link"
    # Nothing token-shaped anywhere in the result, nor in the persisted event log.
    assert "acapp_" not in json.dumps(data)
    events = asyncio.run(runtime.persistence.list_events(TENANT, conversation_id))
    assert "acapp_" not in json.dumps([event.model_dump(mode="json") for event in events])
    # The reveal link hands the real token over exactly once.
    app_id = data["app"]["id"]
    nonce = delivery["url"].split("nonce=", 1)[1].split("&", 1)[0]
    client = _client(runtime)
    first = client.get(f"/api/bridge/apps/{app_id}/reveal", params={"nonce": nonce})
    assert first.status_code == 200 and is_app_token(first.json()["token"])
    assert client.get(f"/api/bridge/apps/{app_id}/reveal", params={"nonce": nonce}).status_code == 410
    assert client.get("/api/bridge/whoami", headers=bearer(first.json()["token"])).status_code == 200


def test_session_service_rejects_ordinary_sessions_as_app_tokens(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)

    async def check() -> None:
        sessions = AppSessionService(runtime.persistence)
        user_token, _ = await sessions.mint(
            tenant_id=TENANT, user_id=USER, email="ops@example.com", mailbox_ids=["mailbox_a"], auth_source="microsoft"
        )
        assert not is_app_token(user_token)
        with pytest.raises(AppAuthError):
            await runtime.bridge.apps.authenticate(user_token)

    asyncio.run(check())


def test_app_tokens_only_see_their_owners_mailboxes(tmp_path) -> None:
    """Same tenant, another user's mailbox: invisible to the app (listing, reads, files, approvals)."""
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime)

    async def other_users_thread() -> str:
        from automailic.domain import User

        await runtime.persistence.upsert_user(User(id="user_z", tenant_id=TENANT, email="z@example.com"))
        await runtime.persistence.upsert_mailbox(
            Mailbox(id="mailbox_z", tenant_id=TENANT, user_id="user_z", provider="fake", address="z@example.com")
        )
        conversation = ConversationRecord(
            id="conv_z",
            tenant_id=TENANT,
            mailbox_id="mailbox_z",
            state=ConversationState.ACTIVE,
            root_message_id="root-z",
            subject="Someone else's thread",
            pending_approvals=1,
        )
        await runtime.persistence.upsert_conversation(conversation)
        return conversation.id

    conv_z = asyncio.run(other_users_thread())
    client = _client(runtime)
    listed = client.get("/api/bridge/conversations", headers=bearer(token)).json()["conversations"]
    ids = {row["conversation_id"] for row in listed}
    assert cid in ids and conv_z not in ids
    for path in (
        f"/api/bridge/conversations/{conv_z}",
        f"/api/bridge/conversations/{conv_z}/files",
        f"/api/bridge/conversations/{conv_z}/files/content?ref=/workspace/x",
        f"/api/conversations/{conv_z}",
    ):
        assert client.get(path, headers=bearer(token)).status_code == 403, path
    posted = client.post(f"/api/bridge/conversations/{conv_z}/messages", headers=bearer(token), json={"text": "hi"})
    assert posted.status_code == 403
    # The operator (trusted host, no token) still sees everything.
    operator_ids = {row["conversation_id"] for row in client.get("/api/bridge/conversations").json()["conversations"]}
    assert conv_z in operator_ids


def test_apps_register_tool_on_the_operators_machine_writes_the_client_config(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AUTOMAILIC_HOME", str(tmp_path / "home"))
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    runtime.bridge.local_client_config = True  # what `automailic serve` on loopback sets
    conversation_id = _system_conversation(runtime)
    asyncio.run(runtime.setup_service.activate_skill(TENANT, conversation_id, "builtin.claude_code", actor="test"))
    outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run-1", "apps.register", {}))
    grant_tool_approval(runtime, conversation_id, outcome.approval_request_id)
    done = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run-1", "apps.register", {}, approval_request_id=outcome.approval_request_id, call_id=outcome.call_id
        )
    )
    data = done.result.data
    assert data["token_delivery"]["method"] == "local_file"
    assert "acapp_" not in json.dumps(data)
    assert "AUTOMAILIC_TOKEN" not in data["setup"]["mcp_add_command"]
    saved = json.loads((tmp_path / "home" / "claude-code-bridge.json").read_text())
    assert saved["app_id"] == data["app"]["id"] and is_app_token(saved["token"])
    assert _client(runtime).get("/api/bridge/whoami", headers=bearer(saved["token"])).status_code == 200
