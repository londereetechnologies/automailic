"""WS-MW Component 2: MailWatchSupervisor ingest + durable resume, webhook route."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.domain import Mailbox, Tenant, User
from automailic.email import (
    DriverCapabilities,
    EmailDriver,
    EmailWatchEvent,
    MailPollResult,
    RawMessage,
    ensure_async_email_driver,
)
from automailic.conversation_manager import ConversationManager
from automailic.ingest import MailWatchSupervisor, WatchStateStore
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from tests.support_setup_runtime import seed_setup_runtime


def _raw(provider_id: str, message_id: str, subject: str) -> RawMessage:
    return RawMessage(
        provider_message_id=provider_id,
        message_id=message_id,
        raw_headers={
            "Message-ID": f"<{message_id}>",
            "From": "Alice <alice@example.com>",
            "To": "User <user_a@example.com>",
            "Subject": subject,
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        text_body=f"Body for {subject}",
    )


class _FakeWatchDriver(EmailDriver):
    """Poll-mode driver over an in-memory message list keyed by an integer cursor."""

    def __init__(self, messages: list[RawMessage]) -> None:
        self._messages = messages
        self.get_message_calls: list[str] = []

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(watch_mode="poll")

    def poll_changes(self, mailbox_id: str, since_state: str | None = None) -> MailPollResult:
        start = int(since_state or 0)
        new = self._messages[start:]
        events = [
            EmailWatchEvent(
                event_type="email.received",
                mailbox_id=mailbox_id,
                provider_message_id=m.provider_message_id,
            )
            for m in new
        ]
        return MailPollResult(events=events, cursor=str(len(self._messages)), fully_drained=True)

    def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        self.get_message_calls.append(provider_message_id)
        return next(m for m in self._messages if m.provider_message_id == provider_message_id)

    def get_attachment(self, mailbox_id, provider_message_id, attachment_id) -> bytes:  # pragma: no cover
        return b""


class _FakeDriverManager:
    def __init__(self, driver: _FakeWatchDriver) -> None:
        self._driver = ensure_async_email_driver(driver)

    async def get_driver(self, tenant_id: str, mailbox_id: str):
        return self._driver


def _seed(tmp_path) -> SQLitePersistenceDriver:
    driver = SQLitePersistenceDriver(tmp_path / "supervisor.db")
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


def test_supervisor_ingests_and_resumes_from_persisted_cursor(tmp_path) -> None:
    persistence = ensure_async_persistence(_seed(tmp_path))
    messages = [
        _raw("p-1", "root-1@example.com", "First"),
        _raw("p-2", "root-2@example.com", "Second"),
    ]
    fake = _FakeWatchDriver(messages)
    manager = ConversationManager(persistence)
    runtime = SimpleNamespace(
        persistence=persistence,
        driver_manager=_FakeDriverManager(fake),
        conversation_manager=manager,
    )

    async def scenario() -> None:
        store = WatchStateStore(persistence)
        supervisor = MailWatchSupervisor(runtime, store, poll_interval=0.01)

        # First drain ingests both messages and persists the advanced cursor.
        await supervisor.drain("tenant_a", "mailbox_a")
        assert fake.get_message_calls == ["p-1", "p-2"]
        conversations = await persistence.list_conversations("tenant_a")
        assert len(conversations) == 2
        state = await store.get("tenant_a", "mailbox_a")
        assert state is not None and state.cursor == "2"
        assert state.consecutive_failures == 0

        # A fresh supervisor (simulating a restart) resumes from the stored cursor
        # and does NOT re-ingest already-seen messages.
        restarted = MailWatchSupervisor(runtime, WatchStateStore(persistence), poll_interval=0.01)
        await restarted.drain("tenant_a", "mailbox_a")
        assert fake.get_message_calls == ["p-1", "p-2"]  # unchanged
        assert len(await persistence.list_conversations("tenant_a")) == 2

    asyncio.run(scenario())


def test_supervisor_skips_watch_mode_none(tmp_path) -> None:
    persistence = ensure_async_persistence(_seed(tmp_path))

    class _UnwatchedDriver(_FakeWatchDriver):
        def get_capabilities(self) -> DriverCapabilities:
            return DriverCapabilities(watch_mode="none")

    fake = _UnwatchedDriver([_raw("p-1", "x@example.com", "Hi")])
    runtime = SimpleNamespace(
        persistence=persistence,
        driver_manager=_FakeDriverManager(fake),
        conversation_manager=ConversationManager(persistence),
    )

    async def scenario() -> None:
        supervisor = MailWatchSupervisor(runtime, WatchStateStore(persistence), poll_interval=0.01)
        await supervisor.start()
        # watch_mode "none" ⇒ no task spawned.
        assert supervisor._tasks == {}
        await supervisor.stop()

    asyncio.run(scenario())


def test_graph_webhook_validation_handshake_echoes_token(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        response = client.post("/api/mail/webhooks/graph", params={"validationToken": "abc123"})
        assert response.status_code == 200
        assert response.text == "abc123"
        assert response.headers["content-type"].startswith("text/plain")


def test_gmail_webhook_is_stubbed(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        response = client.post("/api/mail/webhooks/gmail", json={})
        assert response.status_code == 501


class _DroppedConnectionDriver(_FakeWatchDriver):
    """A connection Gmail dropped: every command fails the way imaplib does after its
    socket breaks, while the session still reports itself connected."""

    def poll_changes(self, mailbox_id: str, since_state: str | None = None) -> MailPollResult:
        import imaplib

        raise imaplib.IMAP4.abort("socket error: EOF occurred in violation of protocol (_ssl.c:2501)")


class _ReconnectingDriverManager:
    """Hands back the cached (dead) driver until asked to reconnect."""

    def __init__(self, dead: _FakeWatchDriver, fresh: _FakeWatchDriver) -> None:
        self._current = ensure_async_email_driver(dead)
        self._fresh = ensure_async_email_driver(fresh)
        self.reconnects = 0

    async def get_driver(self, tenant_id: str, mailbox_id: str, *, force_reconnect: bool = False):
        if force_reconnect:
            self.reconnects += 1
            self._current = self._fresh
        return self._current


def test_a_dropped_connection_is_replaced_on_the_next_poll(tmp_path) -> None:
    import imaplib

    persistence = ensure_async_persistence(_seed(tmp_path))
    messages = [_raw("p-1", "root-1@example.com", "Arrived while the connection was down")]
    manager = _ReconnectingDriverManager(_DroppedConnectionDriver(messages), _FakeWatchDriver(messages))
    runtime = SimpleNamespace(
        persistence=persistence,
        driver_manager=manager,
        conversation_manager=ConversationManager(persistence),
    )

    async def scenario() -> None:
        store = WatchStateStore(persistence)
        await store.put("tenant_a", (await store.get_or_create("tenant_a", "mailbox_a")).model_copy(update={"cursor": "0"}))
        supervisor = MailWatchSupervisor(runtime, store, poll_interval=0.01)

        # The first poll hits the dead connection and fails without moving the cursor.
        try:
            await supervisor.drain("tenant_a", "mailbox_a")
        except imaplib.IMAP4.abort:
            pass
        assert manager.reconnects == 0
        assert (await store.get("tenant_a", "mailbox_a")).cursor == "0"

        # The next poll asks for a fresh connection instead of retrying the dead one,
        # and the mail that arrived meanwhile is ingested.
        await supervisor.drain("tenant_a", "mailbox_a")
        assert manager.reconnects == 1
        assert len(await persistence.list_conversations("tenant_a")) == 1

        # Once healthy, it keeps the connection it has.
        await supervisor.drain("tenant_a", "mailbox_a")
        assert manager.reconnects == 1

    asyncio.run(scenario())
