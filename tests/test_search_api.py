"""WS-B route tests for the ephemeral agentic-search conversation kind.

Covers US-AIS-F09/F10/F12: POST /api/search creates an ephemeral `search` conversation
on the `__system__` mailbox, it is excluded from BOTH the `mail` and `chat` listing
filters (never appears in any tab), and DELETE tears it down.

See docs/agentic-search.md §4.2 and tasks/agentic-search-implementation-plan.md (WS-B).
"""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.domain import SEARCH_CONVERSATION_TYPE, SEARCH_TOOL_ACTIVATION_GLOB, Mailbox
from automailic.persistence.base import PersistenceNotFoundError

from tests.support_setup_runtime import seed_setup_runtime


def _runtime_with_system_mailbox(tmp_path):
    """seed_setup_runtime gives us a mail mailbox + tenant; add the `__system__` mailbox
    the search conversation lives on (parity with the chat-conversation tests)."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    asyncio.run(
        runtime.persistence.upsert_mailbox(
            Mailbox(
                id="__system__",
                tenant_id="tenant_a",
                user_id="user_a",
                provider="system",
                address="system@local",
                settings={"system_mailbox": True},
            )
        )
    )
    return runtime


def test_create_search_conversation_seeds_origin_and_query(tmp_path) -> None:
    runtime = _runtime_with_system_mailbox(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        response = client.post(
            "/api/search",
            headers={"X-Tenant-Id": "tenant_a"},
            json={
                "text": "quote requests today awaiting approval",
                "origin_folder": "Inbox",
                "origin_mailbox_id": "mailbox_a",
                "origin_conversation_id": "conv-origin",
            },
        )
        assert response.status_code == 200
        conversation = response.json()["conversation"]
        conversation_id = conversation["conversation_id"]
        assert conversation["mailbox_id"] == "__system__"
        assert conversation["conversation_type"] == SEARCH_CONVERSATION_TYPE

        # The conversation exists and is marked as the search kind, with the Search tool
        # bundle auto-activated (US-AIS-F05).
        raw = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
        assert raw.metadata.get("conversation_type") == SEARCH_CONVERSATION_TYPE
        assert SEARCH_TOOL_ACTIVATION_GLOB in raw.active_tools
        # Origin is persisted on the conversation (not just as a prompt note) so the tool
        # layer can populate ctx.metadata["search_origin"] for `scope_to_origin` (US-AIS-11).
        assert raw.metadata.get("search_origin") == {
            "origin_folder": "Inbox",
            "origin_mailbox_id": "mailbox_a",
            "origin_conversation_id": "conv-origin",
        }

        # Origin context was recorded as a system note + the user's query as a chat event.
        events_response = client.get(
            f"/api/search/{conversation_id}/events",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert events_response.status_code == 200
        events = events_response.json()["events"]
        event_types = {event["type"] for event in events}
        assert "system.conversation_created" in event_types
        assert "system.note" in event_types
        assert "chat.user" in event_types
        origin_notes = [
            event
            for event in events
            if event["type"] == "system.note"
            and event["payload"].get("category") == "search_origin"
        ]
        assert origin_notes, "expected a search_origin system note seeding the agent prompt"
        assert "Inbox" in origin_notes[0]["payload"]["message"]


def test_search_conversation_excluded_from_chat_and_mail_lists(tmp_path) -> None:
    runtime = _runtime_with_system_mailbox(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        create = client.post(
            "/api/search",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"text": "find quotes"},
        )
        assert create.status_code == 200
        search_id = create.json()["conversation"]["conversation_id"]

        # Also create a real chat conversation so the chat list is non-empty.
        chat = client.post(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"subject": "A chat", "mailbox_id": "__system__"},
        )
        assert chat.status_code == 200
        chat_id = chat.json()["conversation"]["conversation_id"]

        chat_list = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "chat"},
        )
        assert chat_list.status_code == 200
        chat_ids = {row["conversation_id"] for row in chat_list.json()["conversations"]}
        assert chat_id in chat_ids, "real chat should appear in the chat tab"
        assert search_id not in chat_ids, "search conversation must never appear in chats"

        mail_list = client.get(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            params={"kind": "mail"},
        )
        assert mail_list.status_code == 200
        mail_ids = {row["conversation_id"] for row in mail_list.json()["conversations"]}
        assert search_id not in mail_ids, "search conversation must never appear in mail"


def test_delete_search_conversation_removes_it(tmp_path) -> None:
    runtime = _runtime_with_system_mailbox(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        create = client.post(
            "/api/search",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"text": "ephemeral search"},
        )
        assert create.status_code == 200
        search_id = create.json()["conversation"]["conversation_id"]

        delete = client.delete(
            f"/api/search/{search_id}",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert delete.status_code == 200
        assert delete.json()["deleted"] is True

        # The ephemeral conversation is gone — no history retained (US-AIS-F12).
        try:
            asyncio.run(runtime.persistence.get_conversation("tenant_a", search_id))
            raise AssertionError("search conversation should have been deleted")
        except PersistenceNotFoundError:
            pass

        # And the search routes now 404 for it.
        events = client.get(
            f"/api/search/{search_id}/events",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert events.status_code == 404


def test_requery_replays_filter_without_agent(tmp_path) -> None:
    """US-OTQ-F01: POST /api/search/{id}/requery re-runs a captured filter agent-less and
    returns the result shape an operator task queue diffs against."""
    runtime = _runtime_with_system_mailbox(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        create = client.post(
            "/api/search",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"text": "orders awaiting approval"},
        )
        search_id = create.json()["conversation"]["conversation_id"]

        requery = client.post(
            f"/api/search/{search_id}/requery",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"filter": {"awaiting_approval": True, "pending_tool": "place_order"}},
        )
        assert requery.status_code == 200
        body = requery.json()
        assert body["results"] == []  # nothing pending in a fresh runtime
        assert body["total"] == 0
        assert body["truncated"] is False
        # The replayed query echoes the resolved filter back for the next re-evaluation.
        assert body["filter"]["pending_tool"] == "place_order"

    # Requery is rejected for a non-search conversation (parity with the other wrappers).
    with TestClient(app) as client:
        chat = client.post(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"subject": "A chat", "mailbox_id": "__system__"},
        )
        chat_id = chat.json()["conversation"]["conversation_id"]
        rejected = client.post(
            f"/api/search/{chat_id}/requery",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"filter": {}},
        )
        assert rejected.status_code == 404


def test_search_routes_reject_non_search_conversation(tmp_path) -> None:
    """The /api/search/{id}/* wrappers only operate on search conversations."""
    runtime = _runtime_with_system_mailbox(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        chat = client.post(
            "/api/conversations",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"subject": "A chat", "mailbox_id": "__system__"},
        )
        chat_id = chat.json()["conversation"]["conversation_id"]

        events = client.get(
            f"/api/search/{chat_id}/events",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert events.status_code == 404

        delete = client.delete(
            f"/api/search/{chat_id}",
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert delete.status_code == 404
