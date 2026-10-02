"""Roadmap T01.7 — durable-wake reconciliation on startup."""

from __future__ import annotations

import asyncio

from datetime import timedelta

from automailic.conversation_manager import ConversationManager
from automailic.domain import (
    AgentRunRecord,
    AgentRunState,
    ConversationRecord,
    ConversationState,
    Mailbox,
    Tenant,
    User,
    utc_now,
)
from automailic.email import RawMessage
from automailic.events import (
    EventSource,
    EventType,
    create_event,
    create_user_chat_event,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence


def _seed(tmp_path) -> SQLitePersistenceDriver:
    driver = SQLitePersistenceDriver(tmp_path / "durable_wake.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user_a@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="imap",
            address="user_a@example.com",
        )
    )
    return driver


def _raw(message_id: str, subject: str) -> RawMessage:
    return RawMessage(
        provider_message_id=f"p-{message_id}",
        message_id=message_id,
        raw_headers={
            "Message-ID": f"<{message_id}>",
            "From": "Alice <alice@example.com>",
            "To": "User <user_a@example.com>",
            "Subject": subject,
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        text_body=f"Body {subject}",
    )


def _agent_run_started(conversation_id: str):
    return create_event(
        conversation_id,
        EventType.AGENT_RUN_STARTED,
        EventSource(kind="agent", identity="runtime"),
        {"run_id": "run-1", "trigger": "user_chat", "model": "m", "execution_mode": "auto"},
    )


def test_reconcile_redispatches_only_owed_conversations(tmp_path) -> None:
    persistence = ensure_async_persistence(_seed(tmp_path))
    manager = ConversationManager(persistence)

    calls: list[tuple[str, str]] = []

    def dispatcher(tenant_id, conversation_id, trigger, event):
        calls.append((conversation_id, event.type.value))

    async def scenario() -> None:
        # Two ACTIVE conversations, each with a wake-eligible USER_CHAT whose wake was
        # "dropped" (appended with dispatch_wake=False, simulating a crash before run).
        owed = await manager.ingest_message("mailbox_a", _raw("a@x.com", "A"))
        handled = await manager.ingest_message("mailbox_a", _raw("b@x.com", "B"))
        for result in (owed, handled):
            await manager.append_event(
                "tenant_a",
                result.conversation_id,
                create_user_chat_event(result.conversation_id, "user_a", "hi"),
                dispatch_wake=False,
            )
        # The "handled" conversation already started a run after its wake → not owed.
        await manager.append_event(
            "tenant_a",
            handled.conversation_id,
            _agent_run_started(handled.conversation_id),
            dispatch_wake=False,
        )

        manager.set_wake_dispatcher(dispatcher)
        reconciled = await manager.reconcile_pending_wakes("tenant_a")

        assert reconciled == [owed.conversation_id]
        assert calls == [(owed.conversation_id, EventType.USER_CHAT.value)]

        # Idempotency: once the owed conversation's run starts, a second startup pass
        # does not re-trigger it.
        await manager.append_event(
            "tenant_a",
            owed.conversation_id,
            _agent_run_started(owed.conversation_id),
            dispatch_wake=False,
        )
        calls.clear()
        assert await manager.reconcile_pending_wakes("tenant_a") == []
        assert calls == []

    asyncio.run(scenario())


def test_reconcile_noop_without_dispatcher(tmp_path) -> None:
    persistence = ensure_async_persistence(_seed(tmp_path))
    manager = ConversationManager(persistence)  # no wake dispatcher set

    async def scenario() -> None:
        result = await manager.ingest_message("mailbox_a", _raw("c@x.com", "C"))
        await manager.append_event(
            "tenant_a",
            result.conversation_id,
            create_user_chat_event(result.conversation_id, "user_a", "hi"),
            dispatch_wake=False,
        )
        assert await manager.reconcile_pending_wakes("tenant_a") == []

    asyncio.run(scenario())


def test_reap_stale_runs_fails_only_orphaned_running_runs(tmp_path) -> None:
    """Finding #4: a run still RUNNING with no lock held has no live executor (it
    crashed mid-turn) and would pin its conversation forever. The reaper marks only
    those FAILED — never re-executing — and clears current_agent_run_id. A live run
    (lock held), a recent run (within stale_after), and a parked WAITING_APPROVAL run
    are all left untouched.
    """
    persistence = ensure_async_persistence(_seed(tmp_path))
    manager = ConversationManager(persistence)
    now = utc_now()
    old = now - timedelta(minutes=30)

    async def make(conv_id: str, run_id: str, state: AgentRunState, started_at, *, lock: bool = False) -> None:
        await persistence.upsert_conversation(
            ConversationRecord(
                id=conv_id,
                tenant_id="tenant_a",
                mailbox_id="mailbox_a",
                state=ConversationState.ACTIVE,
                root_message_id=f"{conv_id}@x",
                subject="S",
                current_agent_run_id=run_id,
            )
        )
        await persistence.create_agent_run(
            AgentRunRecord(
                id=run_id,
                tenant_id="tenant_a",
                conversation_id=conv_id,
                state=state,
                trigger="user_chat",
                started_at=started_at,
            )
        )
        if lock:
            await persistence.acquire_lock("tenant_a", conv_id, holder="agent-runtime:live", ttl_ms=60_000)

    async def scenario() -> None:
        await make("conv_orphan", "run_orphan", AgentRunState.RUNNING, old)            # reaped
        await make("conv_live", "run_live", AgentRunState.RUNNING, old, lock=True)      # alive: lock held
        await make("conv_recent", "run_recent", AgentRunState.RUNNING, now)             # too fresh
        await make("conv_wait", "run_wait", AgentRunState.WAITING_APPROVAL, old)        # parked, not running

        reaped = await manager.reap_stale_runs("tenant_a", now=now)
        assert reaped == ["run_orphan"]

        orphan = (await persistence.list_runs("tenant_a", "conv_orphan"))[0]
        assert orphan.state == AgentRunState.FAILED
        assert orphan.completed_at is not None
        conv = await persistence.get_conversation("tenant_a", "conv_orphan")
        assert conv.current_agent_run_id is None
        events = await persistence.list_events("tenant_a", "conv_orphan")
        assert any(e.type == EventType.AGENT_RUN_FAILED for e in events)

        # Everything else is untouched — same state, pointer intact.
        for conv_id, run_id, expected in (
            ("conv_live", "run_live", AgentRunState.RUNNING),
            ("conv_recent", "run_recent", AgentRunState.RUNNING),
            ("conv_wait", "run_wait", AgentRunState.WAITING_APPROVAL),
        ):
            run = (await persistence.list_runs("tenant_a", conv_id))[0]
            assert run.state == expected
            assert (await persistence.get_conversation("tenant_a", conv_id)).current_agent_run_id == run_id

        # Idempotent: a second pass reaps nothing.
        assert await manager.reap_stale_runs("tenant_a", now=now) == []

    asyncio.run(scenario())
