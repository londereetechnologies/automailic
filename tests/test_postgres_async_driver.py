from __future__ import annotations

import asyncio
import inspect
import os
from datetime import datetime, timezone, timedelta

import pytest

pytest.importorskip("psycopg", reason='needs the "postgres" extra')

from automailic.domain import (
    AgentRunRecord,
    AgentRunState,
    ArtifactRecord,
    ConversationRecord,
    ConversationState,
    AutomationMode,
    FileRecord,
    Group,
    Mailbox,
    Membership,
    MessageRecord,
    QueuedTriggerRecord,
    RuleRecord,
    Tenant,
    User,
)
from automailic.events import AgentResponsePayload, Event, EventSource, EventType, create_user_chat_event
from automailic.persistence import PostgresAsyncPersistenceDriver
from automailic.persistence.base import (
    LockContentionError,
    PersistenceNotFoundError,
    ensure_async_persistence,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def test_async_pg_driver_exposes_schema_version_and_async_api() -> None:
    # Always-on structural checks (no database needed): the driver advertises its
    # schema version and its data methods are genuine coroutines, so
    # ensure_async_persistence will use it natively rather than thread-wrapping it.
    assert PostgresAsyncPersistenceDriver.SCHEMA_VERSION == 1
    for name in ("list_tenants", "get_mailbox", "append_event", "acquire_lock", "close"):
        assert inspect.iscoroutinefunction(getattr(PostgresAsyncPersistenceDriver, name))


@pytest.mark.skipif(
    not os.getenv("AUTOMAILIC_TEST_POSTGRES_DSN"),
    reason="AUTOMAILIC_TEST_POSTGRES_DSN not configured",
)
def test_async_pg_driver_round_trips_core_records() -> None:
    dsn = os.environ["AUTOMAILIC_TEST_POSTGRES_DSN"]

    async def scenario() -> None:
        driver = await PostgresAsyncPersistenceDriver.create(dsn)
        # Recognised as already-async (not wrapped in a thread executor).
        assert ensure_async_persistence(driver) is driver
        try:
            await driver.upsert_tenant(Tenant(id="t1", name="T1"))
            await driver.upsert_user(User(id="u1", tenant_id="t1", email="u1@x.com"))
            await driver.upsert_mailbox(
                Mailbox(id="m1", tenant_id="t1", user_id="u1", provider="imap", address="u1@x.com")
            )
            await driver.upsert_conversation(
                ConversationRecord(
                    id="c1", tenant_id="t1", mailbox_id="m1", state=ConversationState.ACTIVE,
                    automation_mode=AutomationMode.ASSISTED, root_message_id="r@x", subject="Hi",
                )
            )
            # tenant isolation
            with pytest.raises(PersistenceNotFoundError):
                await driver.get_conversation("other", "c1")

            # message upsert bumps the conversation message_count
            await driver.upsert_message(
                MessageRecord(tenant_id="t1", message_id="msg1", conversation_id="c1",
                              mailbox_id="m1", subject="Hi", from_address="a@x.com", date=_now())
            )
            assert (await driver.get_conversation("t1", "c1")).message_count == 1

            # events: monotonic sequence + idempotent re-append
            def evt(eid: str) -> Event:
                return Event(id=eid, conversation_id="c1", sequence=None, type=EventType.AGENT_RESPONSE,
                             timestamp=_now(), source=EventSource(kind="agent", identity="run1"),
                             payload=AgentResponsePayload(text="x", model_used="m"))
            a = await driver.append_event("t1", "c1", evt("e1"))
            b = await driver.append_event("t1", "c1", evt("e2"))
            assert (a.sequence, b.sequence) == (1, 2)
            again = await driver.append_event("t1", "c1", evt("e1"))
            assert again.sequence == 1  # deduped on event id
            assert await driver.count_events("t1", "c1") == 2

            # locks: acquire / contention / renew / release
            await driver.acquire_lock("t1", "k", "A", 60000)
            with pytest.raises(LockContentionError):
                await driver.acquire_lock("t1", "k", "B", 60000)
            assert await driver.renew_lock("t1", "k", "A", 60000) is True
            assert await driver.release_lock("t1", "k", "A") is True

            # artifacts / files / blobs
            await driver.create_artifact(ArtifactRecord(id="a1", tenant_id="t1", conversation_id="c1",
                                                        type="draft", state="open", version=1, updated_at=_now()))
            assert (await driver.update_artifact("t1", "a1", {"state": "closed"})).state == "closed"
            ref = await driver.put_blob("t1", b"hello")
            assert await driver.get_blob("t1", ref) == b"hello"
            await driver.create_file(FileRecord(id="f1", tenant_id="t1", conversation_id="c1", path="/w/a.txt",
                                                version=1, state="active", blob_ref=ref, filename="a.txt",
                                                mime_type="text/plain", size_bytes=5, updated_at=_now()))
            assert (await driver.latest_file_by_path("t1", "c1", "/w/a.txt")).id == "f1"

            # rules / groups / memberships
            await driver.upsert_rule(RuleRecord(id="ru1", tenant_id="t1", name="R", enabled=True))
            assert len(await driver.list_rules("t1", enabled_only=True)) == 1
            await driver.upsert_group(Group(id="g1", tenant_id="t1", kind="distribution_list", name="G1"))
            await driver.upsert_membership(Membership(tenant_id="t1", group_id="g1", user_id="u1"))
            assert len(await driver.list_memberships_by_group("t1", "g1")) == 1

            # queued triggers drain in enqueue order
            for i, ts in enumerate([_now(), _now() + timedelta(seconds=1)], start=1):
                await driver.enqueue_trigger(QueuedTriggerRecord(
                    id=f"q{i}", tenant_id="t1", conversation_id="c1", trigger="user_chat",
                    event=create_user_chat_event("c1", "u1", f"h{i}").to_dict(), enqueued_at=ts))
            assert [t.id for t in await driver.drain_queued_triggers("t1", "c1")] == ["q1", "q2"]

            # agent runs
            await driver.create_agent_run(AgentRunRecord(id="run1", tenant_id="t1", conversation_id="c1",
                                                         state=AgentRunState.RUNNING, trigger="user_chat", started_at=_now()))
            assert (await driver.get_active_run("t1", "c1")).id == "run1"
            await driver.update_agent_run("t1", "run1", {"state": AgentRunState.COMPLETED})
            assert await driver.get_active_run("t1", "c1") is None

            # explicit transaction with a nested savepoint that rolls back
            async with driver.transaction():
                await driver.set_config("t1", "outer", "1")
                with pytest.raises(RuntimeError):
                    async with driver.transaction():
                        await driver.set_config("t1", "inner", "2")
                        raise RuntimeError("boom")
            assert await driver.get_config("t1", "outer") == "1"

            # cascade delete
            assert await driver.delete_conversation("t1", "c1") is True
            with pytest.raises(PersistenceNotFoundError):
                await driver.get_conversation("t1", "c1")
            await driver.delete_tenant("t1")
        finally:
            await driver.close()

    asyncio.run(scenario())
