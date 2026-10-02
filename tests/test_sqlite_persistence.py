from __future__ import annotations

from datetime import datetime, timezone

import pytest

from automailic.domain import (
    AgentRunRecord,
    AgentRunState,
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MailboxView,
    MessageRecord,
    QueuedTriggerRecord,
    Tenant,
    User,
)
from automailic.events import AgentResponsePayload, Event, EventSource, EventType, create_user_chat_event
from automailic.persistence import (
    LockContentionError,
    PersistenceConflictError,
    PersistenceNotFoundError,
    SQLitePersistenceDriver,
)


def make_driver(tmp_path) -> SQLitePersistenceDriver:
    return SQLitePersistenceDriver(tmp_path / "automailic.db")


def seed_mailbox(driver: SQLitePersistenceDriver) -> None:
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_tenant(Tenant(id="tenant_b", name="Tenant B"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user_a@example.com"))
    driver.upsert_user(User(id="user_b", tenant_id="tenant_b", email="user_b@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="imap",
            address="user_a@example.com",
        )
    )
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_b",
            tenant_id="tenant_b",
            user_id="user_b",
            provider="imap",
            address="user_b@example.com",
        )
    )


def test_tenant_isolation_is_enforced(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)

    conversation = ConversationRecord(
        id="conv_a",
        tenant_id="tenant_a",
        mailbox_id="mailbox_a",
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.ASSISTED,
        root_message_id="root@example.com",
        subject="Hello",
    )
    driver.upsert_conversation(conversation)

    with pytest.raises(PersistenceNotFoundError):
        driver.get_conversation("tenant_b", "conv_a")


def test_event_append_assigns_monotonic_sequences(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    driver.upsert_conversation(
        ConversationRecord(
            id="conv_a",
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.MANUAL,
            root_message_id="root@example.com",
            subject="Hello",
        )
    )

    first = driver.append_event(
        "tenant_a",
        "conv_a",
        create_user_chat_event("conv_a", "user_a", "Summarize this thread"),
    )
    second = driver.append_event(
        "tenant_a",
        "conv_a",
        Event(
            id="evt_2",
            conversation_id="conv_a",
            sequence=None,
            type=EventType.AGENT_RESPONSE,
            timestamp=datetime.now(timezone.utc),
            source=EventSource(kind="agent", identity="run_1"),
            payload=AgentResponsePayload(text="Summary", model_used="gpt-5.4"),
        ),
    )

    assert (first.sequence, second.sequence) == (1, 2)
    assert [event.sequence for event in driver.list_events("tenant_a", "conv_a")] == [1, 2]

    with pytest.raises(PersistenceConflictError):
        driver.append_event(
            "tenant_a",
            "conv_a",
            create_user_chat_event("conv_a", "user_a", "Bad sequence").model_copy(
                update={"sequence": 9}
            ),
        )


def test_duplicate_event_id_is_idempotent(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    driver.upsert_conversation(
        ConversationRecord(
            id="conv_a",
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.MANUAL,
            root_message_id="root@example.com",
            subject="Hello",
        )
    )

    first = driver.append_event(
        "tenant_a",
        "conv_a",
        create_user_chat_event("conv_a", "user_a", "Hi", client_message_id="abc"),
    )
    # A second submit carrying the same client message id (same event id) is a
    # no-op: it returns the stored original and adds no new row or sequence.
    duplicate = driver.append_event(
        "tenant_a",
        "conv_a",
        create_user_chat_event("conv_a", "user_a", "Hi again", client_message_id="abc"),
    )

    assert duplicate.id == first.id
    assert duplicate.sequence == first.sequence
    events = driver.list_events("tenant_a", "conv_a")
    assert [event.payload.text for event in events] == ["Hi"]


def test_lock_semantics_follow_holder_and_expiry_rules(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)

    lock = driver.acquire_lock("tenant_a", "conv_a", "run_1", ttl_ms=1000)
    assert lock.holder == "run_1"
    assert driver.inspect_lock("tenant_a", "conv_a") is not None

    with pytest.raises(LockContentionError):
        driver.acquire_lock("tenant_a", "conv_a", "run_2", ttl_ms=1000)

    assert driver.renew_lock("tenant_a", "conv_a", "run_2", ttl_ms=1000) is False
    assert driver.renew_lock("tenant_a", "conv_a", "run_1", ttl_ms=1000) is True
    assert driver.release_lock("tenant_a", "conv_a", "run_2") is False
    assert driver.release_lock("tenant_a", "conv_a", "run_1") is True

    driver.acquire_lock("tenant_a", "conv_a", "run_1", ttl_ms=0)
    assert driver.acquire_lock("tenant_a", "conv_a", "run_2", ttl_ms=1000).holder == "run_2"


def test_transaction_rolls_back_partial_writes(tmp_path) -> None:
    driver = make_driver(tmp_path)

    with pytest.raises(RuntimeError):
        with driver.transaction():
            driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
            raise RuntimeError("boom")

    with pytest.raises(PersistenceNotFoundError):
        driver.get_tenant("tenant_a")


def test_messages_resolve_back_to_conversation(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    driver.upsert_conversation(
        ConversationRecord(
            id="conv_a",
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.AUTOMATED,
            root_message_id="root@example.com",
            subject="Project Update",
        )
    )
    driver.upsert_message(
        MessageRecord(
            tenant_id="tenant_a",
            message_id="root@example.com",
            conversation_id="conv_a",
            mailbox_id="mailbox_a",
            subject="Project Update",
            from_address="sender@example.com",
        )
    )

    resolved = driver.find_conversation_by_message_id("tenant_a", "root@example.com")
    assert resolved is not None
    assert resolved.id == "conv_a"
    assert driver.get_conversation("tenant_a", "conv_a").message_count == 1


def test_active_run_lookup_returns_current_running_run(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    driver.upsert_conversation(
        ConversationRecord(
            id="conv_a",
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id="root@example.com",
            subject="Project Update",
        )
    )
    driver.create_agent_run(
        AgentRunRecord(
            id="run_done",
            tenant_id="tenant_a",
            conversation_id="conv_a",
            state=AgentRunState.COMPLETED,
            trigger="manual",
            completed_at=datetime.now(timezone.utc),
        )
    )
    running = driver.create_agent_run(
        AgentRunRecord(
            id="run_active",
            tenant_id="tenant_a",
            conversation_id="conv_a",
            state=AgentRunState.RUNNING,
            trigger="email.received",
        )
    )

    assert driver.get_active_run("tenant_a", "conv_a") == running

def test_concurrent_reads_during_writes_do_not_corrupt(tmp_path) -> None:
    """Regression: the shared connection must serialize reads with writes.

    Previously reads called execute()+fetch outside the lock, so a read could
    interleave with a write transaction on the shared cursor and return an empty
    model_json -> json.loads("") crash. Hammer the driver from many threads.
    """
    import threading

    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    driver.upsert_conversation(
        ConversationRecord(
            id="conv_race",
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id="root@example.com",
            subject="Race",
        )
    )

    errors: list[Exception] = []
    stop = threading.Event()

    def writer() -> None:
        i = 0
        while not stop.is_set():
            try:
                driver.append_event(
                    "tenant_a",
                    "conv_race",
                    create_user_chat_event("conv_race", "user_a", f"msg {i}"),
                )
                i += 1
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)
                return

    def reader() -> None:
        for _ in range(200):
            try:
                driver.get_conversation("tenant_a", "conv_race")
                driver.list_events("tenant_a", "conv_race")
                driver.get_config("tenant_a", "ui.branding")
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)
                return

    threads = [threading.Thread(target=writer)] + [threading.Thread(target=reader) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads[1:]:
        t.join()
    stop.set()
    threads[0].join()

    assert not errors, f"concurrent access raised: {errors[:3]}"


def _seed_conversation(driver: SQLitePersistenceDriver, conversation_id: str = "conv_a") -> None:
    driver.upsert_conversation(
        ConversationRecord(
            id=conversation_id,
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.MANUAL,
            root_message_id="root@example.com",
            subject="Hello",
        )
    )


def test_mailbox_view_round_trip_and_listing(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    # A second mailbox in tenant_a so one canonical conversation can fan out to two views.
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a2",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="imap",
            address="team@example.com",
        )
    )
    _seed_conversation(driver)

    assert driver.get_mailbox_view("tenant_a", "conv_a", "mailbox_a") is None

    view = MailboxView(
        tenant_id="tenant_a",
        conversation_id="conv_a",
        mailbox_id="mailbox_a",
        folder="Quotes",
        labels=["rfq"],
        flags=["responsible"],
    )
    driver.upsert_mailbox_view(view)
    driver.upsert_mailbox_view(
        MailboxView(
            tenant_id="tenant_a",
            conversation_id="conv_a",
            mailbox_id="mailbox_a2",
            folder="Shared",
        )
    )

    fetched = driver.get_mailbox_view("tenant_a", "conv_a", "mailbox_a")
    assert fetched is not None
    assert fetched.folder == "Quotes"
    assert fetched.flags == ["responsible"]

    by_conversation = driver.list_mailbox_views_by_conversation("tenant_a", "conv_a")
    assert {v.mailbox_id for v in by_conversation} == {"mailbox_a", "mailbox_a2"}

    by_mailbox = driver.list_mailbox_views_by_mailbox("tenant_a", "mailbox_a")
    assert [v.mailbox_id for v in by_mailbox] == ["mailbox_a"]


def test_mailbox_view_upsert_is_idempotent_on_composite_key(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    _seed_conversation(driver)

    driver.upsert_mailbox_view(
        MailboxView(tenant_id="tenant_a", conversation_id="conv_a", mailbox_id="mailbox_a", folder="Inbox")
    )
    driver.upsert_mailbox_view(
        MailboxView(tenant_id="tenant_a", conversation_id="conv_a", mailbox_id="mailbox_a", folder="Archive")
    )

    views = driver.list_mailbox_views_by_conversation("tenant_a", "conv_a")
    assert len(views) == 1
    assert views[0].folder == "Archive"


def test_mailbox_view_isolated_by_tenant(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    _seed_conversation(driver)
    driver.upsert_mailbox_view(
        MailboxView(tenant_id="tenant_a", conversation_id="conv_a", mailbox_id="mailbox_a")
    )

    assert driver.get_mailbox_view("tenant_b", "conv_a", "mailbox_a") is None
    assert driver.list_mailbox_views_by_mailbox("tenant_b", "mailbox_a") == []


def test_mailbox_view_requires_existing_mailbox(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    _seed_conversation(driver)
    with pytest.raises(PersistenceNotFoundError):
        driver.upsert_mailbox_view(
            MailboxView(tenant_id="tenant_a", conversation_id="conv_a", mailbox_id="ghost")
        )


def test_deleting_conversation_cascades_to_mailbox_views(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    _seed_conversation(driver)
    driver.upsert_mailbox_view(
        MailboxView(tenant_id="tenant_a", conversation_id="conv_a", mailbox_id="mailbox_a")
    )

    driver.delete_conversation("tenant_a", "conv_a")
    assert driver.list_mailbox_views_by_conversation("tenant_a", "conv_a") == []


def test_deleting_mailbox_cascades_to_mailbox_views(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)
    _seed_conversation(driver)
    driver.upsert_mailbox_view(
        MailboxView(tenant_id="tenant_a", conversation_id="conv_a", mailbox_id="mailbox_a")
    )

    driver.delete_mailbox("tenant_a", "mailbox_a")
    assert driver.list_mailbox_views_by_mailbox("tenant_a", "mailbox_a") == []


def _queued_trigger(idx: int, conversation_id: str = "conv_a") -> QueuedTriggerRecord:
    event = create_user_chat_event(conversation_id, "user_a", f"hello {idx}")
    return QueuedTriggerRecord(
        id=f"qt_{idx}",
        tenant_id="tenant_a",
        conversation_id=conversation_id,
        trigger="user_chat",
        event=event.to_dict(),
    )


def test_queued_trigger_enqueue_and_drain_round_trip(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)

    driver.enqueue_trigger(_queued_trigger(1))
    driver.enqueue_trigger(_queued_trigger(2))

    assert [r.id for r in driver.list_queued_triggers("tenant_a", "conv_a")] == ["qt_1", "qt_2"]

    drained = driver.drain_queued_triggers("tenant_a", "conv_a")
    assert [r.id for r in drained] == ["qt_1", "qt_2"]
    # Draining is destructive: a second drain returns nothing.
    assert driver.drain_queued_triggers("tenant_a", "conv_a") == []
    assert driver.list_queued_triggers("tenant_a", "conv_a") == []
    # The serialized event round-trips back into a usable Event.
    assert Event.from_dict(drained[0].event).type == EventType.USER_CHAT


def test_queued_triggers_are_scoped_per_conversation(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed_mailbox(driver)

    driver.enqueue_trigger(_queued_trigger(1, "conv_a"))
    driver.enqueue_trigger(_queued_trigger(2, "conv_b"))

    drained = driver.drain_queued_triggers("tenant_a", "conv_a")
    assert [r.id for r in drained] == ["qt_1"]
    # conv_b is untouched.
    assert [r.id for r in driver.list_queued_triggers("tenant_a", "conv_b")] == ["qt_2"]


def test_two_workers_drain_each_trigger_exactly_once(tmp_path) -> None:
    """Two driver instances over one DB file model two contending workers.

    Every queued trigger must be claimed by exactly one drainer (T01.6).
    """
    db_path = tmp_path / "automailic.db"
    worker_a = SQLitePersistenceDriver(db_path)
    worker_b = SQLitePersistenceDriver(db_path)
    seed_mailbox(worker_a)

    for idx in range(6):
        worker_a.enqueue_trigger(_queued_trigger(idx))

    drained_a = worker_a.drain_queued_triggers("tenant_a", "conv_a")
    drained_b = worker_b.drain_queued_triggers("tenant_a", "conv_a")

    ids_a = {r.id for r in drained_a}
    ids_b = {r.id for r in drained_b}
    assert ids_a.isdisjoint(ids_b)
    assert ids_a | ids_b == {f"qt_{i}" for i in range(6)}
    assert worker_a.list_queued_triggers("tenant_a", "conv_a") == []
