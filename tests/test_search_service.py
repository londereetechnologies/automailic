"""WS-A: SearchService.query/reveal filter logic incl. the awaiting-approval queue.

Covers US-AIS-F01/F02 (task queue join + pending_tool) and F03/F04 (reveal shape,
stable output schema).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from automailic.conversation_manager import ConversationManager
from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MessageRecord,
    Tenant,
    User,
)
from automailic.events import (
    ApprovalGrantedPayload,
    ApprovalRequestedPayload,
    EventSource,
    EventType,
    ToolCallBlockedPayload,
    create_event,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.search_tools import SearchService, _parse_since
from automailic.tool_framework import ToolExecutionContext


def _now() -> datetime:
    return datetime(2026, 6, 19, 12, 0, 0, tzinfo=timezone.utc)


def _build(tmp_path):
    driver = SQLitePersistenceDriver(tmp_path / "svc.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="a@example.com"))
    driver.upsert_mailbox(
        Mailbox(id="mbox", tenant_id="tenant_a", user_id="user_a", provider="imap", address="a@example.com")
    )
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    service = SearchService(async_driver, manager)
    return driver, manager, service


def _ctx(service, *, conversation_id="search-conv", metadata=None) -> ToolExecutionContext:
    return ToolExecutionContext(
        conversation_id=conversation_id,
        run_id="run-1",
        tenant_id="tenant_a",
        tool_name="search.query",
        persistence=service._persistence,
        metadata=metadata or {},
    )


def _conv(driver, conv_id, *, state=ConversationState.ACTIVE) -> None:
    driver.upsert_conversation(
        ConversationRecord(
            id=conv_id,
            tenant_id="tenant_a",
            mailbox_id="mbox",
            state=state,
            automation_mode=AutomationMode.MANUAL,
            root_message_id=f"root-{conv_id}@x",
            subject="seed",
        )
    )


def _msg(driver, conv_id, message_id, subject, *, body="", date=None, tags=None) -> None:
    driver.upsert_message(
        MessageRecord(
            tenant_id="tenant_a",
            message_id=message_id,
            conversation_id=conv_id,
            mailbox_id="mbox",
            subject=subject,
            from_address="customer@example.com",
            date=date or _now(),
            unique_body=body,
            snippet=body[:200],
            metadata={"tags": tags} if tags else {},
        )
    )


def _block_with_approval(manager, conv_id, call_id, tool_name, request_id) -> None:
    """Append the TOOL_CALL_BLOCKED + APPROVAL_REQUESTED pair that forms a pending task."""
    asyncio.run(
        manager.append_event(
            "tenant_a",
            conv_id,
            create_event(
                conv_id,
                EventType.TOOL_CALL_BLOCKED,
                EventSource(kind="agent", identity="run-x"),
                ToolCallBlockedPayload(
                    call_id=call_id,
                    tool_name=tool_name,
                    arguments={},
                    reason="approval required",
                    approval_request_id=request_id,
                ),
            ),
            dispatch_wake=False,
        )
    )
    asyncio.run(
        manager.append_event(
            "tenant_a",
            conv_id,
            create_event(
                conv_id,
                EventType.APPROVAL_REQUESTED,
                EventSource(kind="agent", identity="run-x"),
                ApprovalRequestedPayload(
                    request_id=request_id,
                    action_type="tool_call",
                    description=f"Approve {tool_name}",
                    target_call_id=call_id,
                    urgency="normal",
                ),
            ),
            dispatch_wake=False,
        )
    )


# --- basic query filtering -------------------------------------------------------


def test_query_text_filter_and_output_schema(tmp_path) -> None:
    driver, manager, service = _build(tmp_path)
    _conv(driver, "c1")
    _msg(driver, "c1", "m1@x", "Need a quote", body="please send a quote")
    _msg(driver, "c1", "m2@x", "Lunch", body="grab lunch")

    out = asyncio.run(service.query({"text": "quote"}, _ctx(service)))
    assert out["total"] == 1
    assert out["truncated"] is False
    row = out["results"][0]
    assert set(row) == {
        "agent_message_id", "conversation_id", "mailbox_id", "subject",
        "snippet", "summary", "brief", "from", "from_name", "date", "tags", "pending_tool", "score",
        "provider_message_id", "source",
    }
    assert row["source"] == "index"
    assert row["conversation_id"] == "c1"
    assert row["from"] == "customer@example.com"
    assert row["pending_tool"] is None
    assert isinstance(row["score"], (int, float))


def test_query_ranks_recency_within_equal_match(tmp_path) -> None:
    driver, manager, service = _build(tmp_path)
    _conv(driver, "c1")
    _msg(driver, "c1", "old@x", "quote", date=_now() - timedelta(days=20))
    _msg(driver, "c1", "new@x", "quote", date=_now() - timedelta(hours=1))

    out = asyncio.run(service.query({"text": "quote"}, _ctx(service)))
    assert [r["agent_message_id"] for r in out["results"]][0:1]
    # newest first
    assert out["results"][0]["conversation_id"] == "c1"
    ids = [r["subject"] for r in out["results"]]
    assert ids == ["quote", "quote"]
    # the newer message should rank first
    assert out["results"][0]["date"] > out["results"][1]["date"]


def test_query_limit_truncates(tmp_path) -> None:
    driver, manager, service = _build(tmp_path)
    _conv(driver, "c1")
    for i in range(4):
        _msg(driver, "c1", f"m{i}@x", "quote", date=_now() - timedelta(days=i))
    out = asyncio.run(service.query({"text": "quote", "limit": 2}, _ctx(service)))
    assert len(out["results"]) == 2
    assert out["total"] == 4
    assert out["truncated"] is True


# --- awaiting-approval task queue (the driving user story) -----------------------


def test_awaiting_approval_builds_task_queue_with_pending_tool(tmp_path) -> None:
    driver, manager, service = _build(tmp_path)
    # c1: blocked on email.reply (a quote request awaiting approval)
    _conv(driver, "c1")
    _msg(driver, "c1", "q1@x", "Requesting a quote", body="can you quote this")
    _block_with_approval(manager, "c1", "call-1", "email.reply", "req-1")
    # c2: blocked on email.delete
    _conv(driver, "c2")
    _msg(driver, "c2", "d1@x", "spam quote", body="quote")
    _block_with_approval(manager, "c2", "call-2", "email.delete", "req-2")
    # c3: NOT blocked — should be excluded from the queue even though it matches text.
    _conv(driver, "c3")
    _msg(driver, "c3", "n1@x", "another quote", body="quote")

    out = asyncio.run(
        service.query({"text": "quote", "awaiting_approval": True}, _ctx(service))
    )
    by_conv = {r["conversation_id"]: r["pending_tool"] for r in out["results"]}
    assert by_conv == {"c1": "email.reply", "c2": "email.delete"}


def test_awaiting_approval_sub_filtered_by_pending_tool(tmp_path) -> None:
    driver, manager, service = _build(tmp_path)
    _conv(driver, "c1")
    _msg(driver, "c1", "q1@x", "Requesting a quote", body="quote")
    _block_with_approval(manager, "c1", "call-1", "email.reply", "req-1")
    _conv(driver, "c2")
    _msg(driver, "c2", "d1@x", "delete me", body="quote")
    _block_with_approval(manager, "c2", "call-2", "email.delete", "req-2")

    out = asyncio.run(
        service.query(
            {"awaiting_approval": True, "pending_tool": "email.reply"}, _ctx(service)
        )
    )
    assert [r["conversation_id"] for r in out["results"]] == ["c1"]
    assert out["results"][0]["pending_tool"] == "email.reply"


def test_awaiting_approval_empty_when_no_pending(tmp_path) -> None:
    driver, manager, service = _build(tmp_path)
    _conv(driver, "c1")
    _msg(driver, "c1", "m1@x", "quote")
    out = asyncio.run(service.query({"awaiting_approval": True}, _ctx(service)))
    assert out["results"] == []
    assert out["total"] == 0
    assert out["truncated"] is False


def test_scope_to_origin_narrows_to_origin_folder(tmp_path) -> None:
    driver, manager, service = _build(tmp_path)
    _conv(driver, "c1")
    _msg(driver, "c1", "m1@x", "quote", tags=None)
    driver.upsert_message(
        MessageRecord(
            tenant_id="tenant_a", message_id="m1@x", conversation_id="c1", mailbox_id="mbox",
            subject="quote", from_address="x@example.com", date=_now(),
            metadata={"folders": ["Inbox"]},
        )
    )
    _msg(driver, "c1", "m2@x", "quote")
    driver.upsert_message(
        MessageRecord(
            tenant_id="tenant_a", message_id="m2@x", conversation_id="c1", mailbox_id="mbox",
            subject="quote", from_address="x@example.com", date=_now(),
            metadata={"folders": ["Archive"]},
        )
    )
    ctx = _ctx(service, metadata={"search_origin": {"origin_folder": "Inbox"}})
    out = asyncio.run(service.query({"text": "quote", "scope_to_origin": True}, ctx))
    assert [r["agent_message_id"] for r in out["results"]]
    assert {r["conversation_id"] for r in out["results"]} == {"c1"}
    # Only the Inbox message survives the origin scoping.
    assert len(out["results"]) == 1


# --- operator task queue: filter echo + deterministic replay (Domain 12) ---------


def test_query_echoes_resolved_filter(tmp_path) -> None:
    """US-OTQ-F05: query output carries the RESOLVED filter so a task queue can replay
    the exact membership query without an agent turn. `since` is normalized to ISO."""
    driver, manager, service = _build(tmp_path)
    _conv(driver, "c1")
    _msg(driver, "c1", "q1@x", "order", body="placing an order", tags=["order"])
    _block_with_approval(manager, "c1", "call-1", "place_order", "req-1")

    out = asyncio.run(
        service.query(
            {
                "tags": ["order"],
                "awaiting_approval": True,
                "pending_tool": "place_order",
                "since": "today",
            },
            _ctx(service),
        )
    )
    echoed = out["filter"]
    assert echoed["tags"] == ["order"]
    assert echoed["awaiting_approval"] is True
    assert echoed["pending_tool"] == "place_order"
    assert echoed["limit"] == 50
    # `since` resolved from "today" to an ISO timestamp the queue can replay verbatim.
    assert echoed["since"] is not None
    assert datetime.fromisoformat(echoed["since"]).tzinfo is not None


def test_echoed_filter_replays_and_drops_approved_row(tmp_path) -> None:
    """US-OTQ-F01/F04: the echoed filter, replayed (what /requery does), reflects current
    membership — approving the queued place_order makes that conversation drop out, with
    no bespoke remove-on-approve wiring."""
    driver, manager, service = _build(tmp_path)
    _conv(driver, "c1")
    _msg(driver, "c1", "q1@x", "Order #1", body="placing an order", tags=["order"])
    _block_with_approval(manager, "c1", "call-1", "place_order", "req-1")

    first = asyncio.run(
        service.query(
            {"tags": ["order"], "awaiting_approval": True, "pending_tool": "place_order"},
            _ctx(service),
        )
    )
    assert [r["conversation_id"] for r in first["results"]] == ["c1"]

    # Operator approves the place_order — clears the pending approval (parity with the
    # /api/search/{id}/approve route appending APPROVAL_GRANTED).
    asyncio.run(
        manager.append_event(
            "tenant_a",
            "c1",
            create_event(
                "c1",
                EventType.APPROVAL_GRANTED,
                EventSource(kind="user", identity="user_a"),
                ApprovalGrantedPayload(request_id="req-1", granted_by="user_a"),
            ),
            dispatch_wake=False,
        )
    )

    # Replaying the SAME echoed filter (no agent turn) now returns an empty queue.
    replay = asyncio.run(service.query(first["filter"], _ctx(service)))
    assert replay["results"] == []
    assert replay["total"] == 0


# --- reveal ---------------------------------------------------------------------


def test_reveal_returns_payload(tmp_path) -> None:
    _, _, service = _build(tmp_path)
    out = asyncio.run(
        service.reveal({"agent_message_id": "abc123", "reason": "answers the user"}, _ctx(service))
    )
    assert out == {"revealed": True, "agent_message_id": "abc123", "reason": "answers the user"}


def test_reveal_requires_agent_message_id(tmp_path) -> None:
    _, _, service = _build(tmp_path)
    try:
        asyncio.run(service.reveal({"reason": "x"}, _ctx(service)))
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValueError for missing agent_message_id")


# --- since parsing --------------------------------------------------------------


def test_parse_since_relative_and_iso() -> None:
    ref = _now()
    assert _parse_since("today", now=ref) == ref.replace(hour=0, minute=0, second=0, microsecond=0)
    assert _parse_since("7d", now=ref) == ref - timedelta(days=7)
    assert _parse_since("2026-01-01T00:00:00Z", now=ref) == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert _parse_since(None, now=ref) is None
    assert _parse_since("not-a-date", now=ref) is None
