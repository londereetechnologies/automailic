"""Agent turns in different conversations run side by side.

Every wake used to await the whole agent turn where it was dispatched: the mail watcher
waited minutes per email before reading the next one, and ``POST /chat`` held its request
open for the turn, which kept the page's Send button disabled in every chat. Turns woken
by arriving mail, by startup reconciliation and by chat now run in the background.
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.bootstrap import bootstrap_tenant, build_runtime_services
from automailic.conversation_manager import ConversationManager
from automailic.conversation_manager.events import MAIL_AGENT_CONCURRENCY_ENV
from automailic.domain import AutomationMode, Mailbox, Tenant, User
from automailic.email import (
    DriverCapabilities,
    EmailDriver,
    EmailWatchEvent,
    MailPollResult,
    RawMessage,
    ensure_async_email_driver,
)
from automailic.events import create_user_chat_event
from automailic.ingest import MailWatchSupervisor, WatchStateStore
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import (
    AutomationStartPolicy,
    RoutingAction,
    RoutingPolicy,
    RuleDefinition,
    RuleEffects,
    RuleMatchConditions,
    RulesEngine,
)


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


def _manager(tmp_path) -> ConversationManager:
    """A mailbox whose program wakes the assistant on arrival and files the mail in Quotes."""
    return _manager_and_store(tmp_path)[0]


def _manager_and_store(tmp_path):
    driver = SQLitePersistenceDriver(tmp_path / "parallel.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user_a@example.com"))
    driver.upsert_mailbox(
        Mailbox(id="mailbox_a", tenant_id="tenant_a", user_id="user_a", provider="imap", address="user_a@example.com")
    )
    persistence = ensure_async_persistence(driver)
    rules = RulesEngine(persistence)
    asyncio.run(
        rules.create_rule(
            RuleDefinition(
                id="rule_quotes",
                tenant_id="tenant_a",
                name="Quotes",
                match=RuleMatchConditions(sender_domain="example.com"),
                effects=RuleEffects(
                    automation_mode=AutomationMode.AUTOMATED,
                    initialization_policy=AutomationStartPolicy.MESSAGE_RECEIVED,
                    route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Quotes"),
                ),
            )
        )
    )
    return ConversationManager(persistence, rules_engine=rules), persistence


class _Turns:
    """A stand-in agent runtime whose turns last until released."""

    def __init__(self) -> None:
        self.log: list[tuple[str, str]] = []
        self.running = 0
        self.most_at_once = 0
        self.release = asyncio.Event()

    async def dispatch(self, tenant_id, conversation_id, trigger, event) -> None:
        self.log.append(("start", conversation_id))
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        try:
            await asyncio.wait_for(self.release.wait(), timeout=5)
        finally:
            self.running -= 1
            self.log.append(("end", conversation_id))

    async def route(self, tenant_id, mailbox_id, provider_message_id, folder) -> None:
        self.log.append(("move", provider_message_id))

    def started(self) -> list[str]:
        return [cid for kind, cid in self.log if kind == "start"]


async def _until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.01)


def test_arriving_mail_is_stored_without_waiting_and_threads_are_worked_side_by_side(tmp_path) -> None:
    manager = _manager(tmp_path)
    turns = _Turns()
    manager.set_wake_dispatcher(turns.dispatch)
    manager.set_router(turns.route)

    async def scenario() -> None:
        first = await manager.ingest_message("mailbox_a", _raw("a@example.com", "Quote A"), background_wake=True)
        second = await manager.ingest_message("mailbox_a", _raw("b@example.com", "Quote B"), background_wake=True)
        # Both emails are stored and both turns asked for, while no turn has finished.
        assert first.wake_requested and second.wake_requested
        assert first.conversation_id != second.conversation_id
        await _until(lambda: turns.running == 2)
        assert sorted(turns.started()) == sorted([first.conversation_id, second.conversation_id])
        # The program's move waits for the turn: it works on the message where it arrived.
        assert not [entry for entry in turns.log if entry[0] == "move"]

        turns.release.set()
        await manager.drain_background_wakes()
        for conversation_id, provider_id in (
            (first.conversation_id, "p-a@example.com"),
            (second.conversation_id, "p-b@example.com"),
        ):
            assert turns.log.index(("end", conversation_id)) < turns.log.index(("move", provider_id))

    asyncio.run(scenario())


def test_inline_ingest_still_finishes_the_turn_before_returning(tmp_path) -> None:
    manager = _manager(tmp_path)
    turns = _Turns()
    turns.release.set()
    manager.set_wake_dispatcher(turns.dispatch)
    manager.set_router(turns.route)

    result = asyncio.run(manager.ingest_message("mailbox_a", _raw("a@example.com", "Quote A")))

    assert turns.log == [
        ("start", result.conversation_id),
        ("end", result.conversation_id),
        ("move", "p-a@example.com"),
    ]


def test_mail_turns_share_a_few_slots(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MAIL_AGENT_CONCURRENCY_ENV, "2")
    manager = _manager(tmp_path)
    turns = _Turns()
    manager.set_wake_dispatcher(turns.dispatch)
    manager.set_router(turns.route)

    async def scenario() -> None:
        for index in range(4):
            await manager.ingest_message(
                "mailbox_a", _raw(f"m{index}@example.com", f"Quote {index}"), background_wake=True
            )
        await _until(lambda: turns.running == 2)
        await asyncio.sleep(0.05)  # the other two stay queued for a slot
        assert len(turns.started()) == 2

        turns.release.set()
        await manager.drain_background_wakes()
        assert len(turns.started()) == 4
        assert turns.most_at_once == 2

    asyncio.run(scenario())


def test_startup_reconciliation_runs_owed_turns_in_the_background(tmp_path) -> None:
    manager = _manager(tmp_path)
    turns = _Turns()

    async def scenario() -> None:
        # Two conversations owed a turn (their wakes were lost before any run started).
        owed = []
        for index in range(2):
            result = await manager.ingest_message("mailbox_a", _raw(f"o{index}@example.com", f"Owed {index}"))
            await manager.append_event(
                "tenant_a",
                result.conversation_id,
                create_user_chat_event(result.conversation_id, "user_a", "hello"),
                dispatch_wake=False,
            )
            owed.append(result.conversation_id)

        manager.set_wake_dispatcher(turns.dispatch)
        reconciled = await manager.reconcile_pending_wakes("tenant_a", background=True)

        assert sorted(reconciled) == sorted(owed)
        await _until(lambda: turns.running == 2)  # returned while both turns still run
        turns.release.set()
        await manager.drain_background_wakes()
        assert sorted(turns.started()) == sorted(owed)

    asyncio.run(scenario())


class _Feed(EmailDriver):
    """A polled mailbox holding a fixed list of new messages."""

    def __init__(self, messages: list[RawMessage]) -> None:
        self._messages = messages

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(watch_mode="poll")

    def poll_changes(self, mailbox_id: str, since_state: str | None = None) -> MailPollResult:
        new = self._messages[int(since_state or 0):]
        events = [
            EmailWatchEvent(event_type="email.received", mailbox_id=mailbox_id, provider_message_id=m.provider_message_id)
            for m in new
        ]
        return MailPollResult(events=events, cursor=str(len(self._messages)), fully_drained=True)

    def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        return next(m for m in self._messages if m.provider_message_id == provider_message_id)

    def get_attachment(self, mailbox_id, provider_message_id, attachment_id) -> bytes:  # pragma: no cover
        return b""


def test_the_mail_watcher_reads_on_while_the_assistant_works(tmp_path) -> None:
    manager, persistence = _manager_and_store(tmp_path)
    turns = _Turns()
    manager.set_wake_dispatcher(turns.dispatch)
    manager.set_router(turns.route)
    driver = ensure_async_email_driver(
        _Feed([_raw("a@example.com", "Quote A"), _raw("b@example.com", "Quote B")])
    )

    class _Drivers:
        async def get_driver(self, tenant_id: str, mailbox_id: str):
            return driver

    runtime = SimpleNamespace(persistence=persistence, driver_manager=_Drivers(), conversation_manager=manager)
    supervisor = MailWatchSupervisor(runtime, WatchStateStore(persistence), poll_interval=0.01)

    async def scenario() -> None:
        # One poll round takes in both emails while the first one's turn is still running.
        await supervisor.drain("tenant_a", "mailbox_a")
        assert len(await persistence.list_conversations("tenant_a")) == 2
        await _until(lambda: turns.running == 2)
        turns.release.set()
        await manager.drain_background_wakes()
        assert len(turns.started()) == 2

    asyncio.run(scenario())


def test_chat_answers_at_once_and_turns_in_two_chats_overlap(tmp_path) -> None:
    raw = SQLitePersistenceDriver(tmp_path / "store.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    raw.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    raw.upsert_mailbox(Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="fake", address="ops@example.com"))
    raw.set_config("t1", "automation.default_mode", "automated")
    runtime = build_runtime_services(raw)
    asyncio.run(bootstrap_tenant(runtime, "t1"))
    chats = [
        asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw(f"c{index}@acme.com", f"Chat {index}"))).conversation_id
        for index in range(2)
    ]
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    # The app's event loop runs on the test client's thread, so the turns wait on a thread-safe flag.
    started: list[str] = []
    finished: list[str] = []
    release = threading.Event()

    async def slow_turn(tenant_id, conversation_id, trigger, event) -> None:
        started.append(conversation_id)
        deadline = time.monotonic() + 5
        while not release.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        finished.append(conversation_id)

    def wait_for(predicate) -> None:
        deadline = time.monotonic() + 2
        while not predicate():
            assert time.monotonic() < deadline, "timed out waiting"
            time.sleep(0.01)

    with TestClient(app) as client:
        runtime.conversation_manager.set_wake_dispatcher(slow_turn)
        for conversation_id in chats:
            response = client.post(
                f"/api/conversations/{conversation_id}/chat",
                json={"text": "Please draft a reply."},
                headers={"X-Tenant-Id": "t1"},
            )
            assert response.status_code == 200
            assert response.json()["event"]["type"] == "chat.user"
        # Both requests answered while their turns were still running, and both turns run at once.
        assert finished == []
        wait_for(lambda: len(started) == 2)
        release.set()
        wait_for(lambda: len(finished) == 2)
    assert sorted(started) == sorted(chats)
