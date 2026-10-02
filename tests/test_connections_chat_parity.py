"""Nobody needs the Connections screen (owner decision, Sep 2026).

Everything the screen does is reachable by talking to the assistant, with the screen's own
permission rules — the chat tools run the screen's read model and Check now
(setup/connection_tools.py over api/routes/connections.py):

* connections.list — what the screen shows, for the person the chat belongs to;
* connections.check — Check now for a tool server (shared: workspace managers) or a mailbox
  (visibility; a stopped mail watch restarts only with mailbox authority);
* mcp.sign_out with all_users — "Sign everyone out" of a per-person tool (managers only).

Sign in / Reconnect (mcp.sign_in), Sign out (mcp.sign_out) and Revoke (apps.revoke) already
had chat paths; the alert cards carry their own Sign in button.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import pytest

pytest.importorskip("fastapi")

from automailic.api import ApiSettings, create_app  # noqa: E402
from automailic.domain import AutomationMode, ConversationRecord, ConversationState  # noqa: E402
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event  # noqa: E402
from automailic.ingest.contract import WatchState, WatchStateStore  # noqa: E402
from automailic.mcp_oauth import tokens_key  # noqa: E402
from automailic.setup.connection_tools import attach_mail_watch  # noqa: E402
from automailic.setup.models import ToolRegistrationManifest  # noqa: E402
from automailic.tool_framework import ToolInvocationStatus  # noqa: E402

from tests.test_connections_api import (  # noqa: E402
    ADMIN,
    MAILBOX_A,
    MAILBOX_B,
    MCP_URL,
    TENANT,
    USER_A,
    USER_B,
    _as,
    _client,
    _live_workflow,
    _login,
    _register_app,
    _rows,
    _seed,
)

SYSTEM = "__system__"
CHATS = {ADMIN: "chat_admin", USER_A: "chat_a", USER_B: "chat_b"}


def _run(coro):
    return asyncio.run(coro)


def _chats(runtime) -> None:
    for owner, chat_id in CHATS.items():
        _run(
            runtime.persistence.upsert_conversation(
                ConversationRecord(
                    id=chat_id,
                    tenant_id=TENANT,
                    mailbox_id=SYSTEM,
                    state=ConversationState.ACTIVE,
                    automation_mode=AutomationMode.ASSISTED,
                    root_message_id=f"root-{chat_id}",
                    subject=f"{owner}'s chat",
                    metadata={"conversation_type": "general", "owner_user_id": owner},
                    last_activity_at=datetime.now(timezone.utc),
                )
            )
        )
        _run(runtime.setup_service.activate_skill(TENANT, chat_id, "builtin.integrations", actor="test"))


def _call(runtime, owner: str, tool: str, args: dict[str, Any] | None = None) -> Any:
    """The assistant in *owner*'s chat calls *tool*; an approval card is granted by *owner*."""
    chat_id = CHATS[owner]
    registry = runtime.tool_registry
    outcome = _run(registry.invoke_tool(chat_id, "run_1", tool, dict(args or {})))
    if outcome.status == ToolInvocationStatus.PENDING_APPROVAL:
        _run(
            runtime.conversation_manager.append_event(
                TENANT,
                chat_id,
                create_event(
                    chat_id, EventType.APPROVAL_GRANTED, EventSource(kind="user", identity=owner),
                    ApprovalGrantedPayload(request_id=outcome.approval_request_id or "", granted_by=owner),
                ),
                dispatch_wake=False,
            )
        )
        outcome = _run(
            registry.invoke_tool(
                chat_id, "run_1", tool, dict(outcome.arguments),
                approval_request_id=outcome.approval_request_id, call_id=outcome.call_id,
            )
        )
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    return outcome.result.data


def _servers(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in data["tool_servers"]}


def test_the_chat_sees_what_the_screen_shows_to_the_same_person(tmp_path, monkeypatch) -> None:
    runtime, _ = _seed(tmp_path)
    _live_workflow(runtime, monkeypatch)
    _chats(runtime)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    _register_app(app, USER_A, "A's Claude Code")
    _register_app(app, USER_B, "B's Claude Code")
    for person in (USER_A, ADMIN):
        chat = _call(runtime, person, "connections.list")
        with _client(app) as client:
            screen = client.get("/api/connections", headers=_as(_login(runtime, person))).json()
        rows = _rows(screen)
        assert set(_servers(chat)) == set(rows)
        for server_id, row in _servers(chat).items():
            expected = rows[server_id]
            for key in ("status", "can_manage", "actions", "connection", "auth"):
                assert row[key] == expected[key], (person, server_id, key)
            assert [
                (tool["name"], tool["runs_without_asking"], tool.get("exceptions", []))
                for tool in row["tools"]
            ] == [(tool["name"], tool["runs_without_asking"], tool["exceptions"]) for tool in expected["tools"]]
        assert {row["id"] for row in chat["mailboxes"]} == {row["id"] for row in screen["mailboxes"]}
        assert [app_row["name"] for app_row in chat["claude_code_apps"]] == [row["name"] for row in screen["apps"]]
    # A's own view: only A's mailbox, A's app, and the shared servers are an admin's to manage.
    mine = _call(runtime, USER_A, "connections.list")
    assert [row["id"] for row in mine["mailboxes"]] == [MAILBOX_A]
    assert [row["name"] for row in mine["claude_code_apps"]] == ["A's Claude Code"]
    crm = _servers(mine)["crm"]
    assert crm["can_manage"] is False and crm["read_only_reason"] == "Only an admin can change the shared connection"
    hold = next(tool for tool in _servers(mine)["resorts"]["tools"] if tool["name"] == "resorts.hold_room")
    assert hold["exceptions"] == [{"kind": "workflow", "program": "Organization program", "name": "Quote workflow"}]


def test_check_now_for_a_tool_server_from_chat(tmp_path) -> None:
    runtime, _ = _seed(tmp_path)
    _chats(runtime)
    refreshed: list[tuple[str, str]] = []

    async def refresh(tenant_id: str, server_id: str, *, actor: str = "agent", **_: Any) -> dict[str, Any]:
        refreshed.append((server_id, actor))
        return {"connected": False, "error": "Could not connect: [Errno 2] No such file or directory: 'python3.99'"}

    runtime.setup_service.refresh_mcp_server = refresh  # type: ignore[method-assign]
    # A shared server is a workspace manager's to check — as on the screen (403 there).
    refused = _call(runtime, USER_A, "connections.check", {"server_id": "crm"})
    assert refused == {"status": "error", "server_id": "crm", "error": "Only an admin can change the shared connection"}
    assert refreshed == []
    checked = _call(runtime, ADMIN, "connections.check", {"server_id": "crm"})
    assert checked["checked"] is True
    row = checked["tool_server"]
    assert row["status"] == "error" and "No such file or directory" in row["error"] and row["checked_at"]
    assert refreshed == [("crm", "agent:run_1")]
    # The screen shows the same last check.
    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        listed = _rows(client.get("/api/connections", headers={"X-Tenant-Id": TENANT}).json())["crm"]
    assert listed["status"] == "error" and listed["checked_at"] == row["checked_at"]
    # Nothing to check before anyone signs in to a hosted server; an unknown server is named.
    assert _call(runtime, ADMIN, "connections.check", {"server_id": "notes"})["tool_server"]["status"] == "needs_sign_in"
    assert "no tool server" in _call(runtime, ADMIN, "connections.check", {"server_id": "nope"})["error"]
    assert "one of them" in _call(runtime, ADMIN, "connections.check", {})["error"]


def test_check_now_for_a_mailbox_restarts_the_stopped_watch_like_the_screen(tmp_path) -> None:
    runtime, _ = _seed(tmp_path)
    _chats(runtime)
    store = WatchStateStore(runtime.persistence)
    _run(store.put(TENANT, WatchState(mailbox_id=MAILBOX_A, enabled=False, consecutive_failures=1, last_error="AuthenticationError")))
    restarts: list[str] = []

    class Supervisor:
        async def restart_mailbox(self, tenant_id: str, mailbox_id: str) -> bool:
            restarts.append(mailbox_id)
            await store.put(tenant_id, WatchState(mailbox_id=mailbox_id))
            return True

    attach_mail_watch(runtime, Supervisor())
    listed = {row["id"]: row for row in _call(runtime, USER_A, "connections.list")["mailboxes"]}
    assert listed[MAILBOX_A]["status"] == "reconnect" and listed[MAILBOX_A]["actions"] == ["check", "reconnect"]
    # B may not even see A's mailbox.
    assert "error" in _call(runtime, USER_B, "connections.check", {"mailbox_id": MAILBOX_A})
    checked = _call(runtime, USER_A, "connections.check", {"mailbox_id": MAILBOX_A})
    assert checked["mailbox"]["status"] == "connected" and checked["mail_watch_restarted"] is True
    assert restarts == [MAILBOX_A]
    # B's mailbox has no password yet: the admin's check says so (and restarts nothing).
    missing = _call(runtime, ADMIN, "connections.check", {"mailbox_id": MAILBOX_B})["mailbox"]
    assert missing["status"] == "needs_sign_in" and restarts == [MAILBOX_A]


def test_sign_everyone_out_from_chat_is_for_managers_only(tmp_path) -> None:
    runtime, provider = _seed(tmp_path)
    _chats(runtime)
    manifest = {"id": "journal", "name": "Journal", "transport": "http", "url": MCP_URL, "auth": {"type": "oauth"}, "connection": "per_user"}
    _run(
        runtime.setup_service.register_tool_manifest(
            TENANT, ToolRegistrationManifest.model_validate({"type": "mcp_server", "server": manifest}), actor="test"
        )
    )
    manager = runtime.setup_service.mcp_oauth
    started = _run(
        manager.start_authorization(
            TENANT, "journal", redirect_uri="https://app.example.com/api/mcp/oauth/callback",
            app_origin="https://app.example.com", actor_user_id=USER_A,
        )
    )
    params = provider.authorize(started["authorization_url"])
    outcome = _run(manager.complete_authorization(**params, session_user_id=USER_A, session_tenant_id=TENANT))
    assert outcome.status == "connected", outcome
    assert _run(runtime.persistence.get_config(TENANT, tokens_key("journal", USER_A))) is not None

    refused = _call(runtime, USER_B, "mcp.sign_out", {"server_id": "journal", "all_users": True})
    assert refused["status"] == "error" and "only an admin" in refused["error"]
    assert _run(runtime.persistence.get_config(TENANT, tokens_key("journal", USER_A))) is not None
    shared = _call(runtime, ADMIN, "mcp.sign_out", {"server_id": "notes", "all_users": True})
    assert shared["status"] == "error" and "shared by everyone" in shared["error"]

    done = _call(runtime, ADMIN, "mcp.sign_out", {"server_id": "journal", "all_users": True})
    assert (done["status"], done["disconnected_users"], done["connection"]) == ("needs_sign_in", 1, "per_user")
    assert _run(runtime.persistence.get_config(TENANT, tokens_key("journal", USER_A))) is None
