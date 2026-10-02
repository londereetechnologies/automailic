"""WS-MW Component 1: mail-watch contract + durable watch state."""

from __future__ import annotations

import asyncio

from automailic.domain import Mailbox, Tenant, User
from automailic.drivers import GmailApiDriver, ImapSmtpDriver, MicrosoftGraphDriver
from automailic.drivers.gmail import GmailApiDriverConfig
from automailic.drivers.graph import MicrosoftGraphDriverConfig
from automailic.drivers.imap_smtp import (
    ImapEndpoint,
    ImapSmtpDriverConfig,
    SmtpEndpoint,
)
from automailic.email import (
    DriverCapabilities,
    EmailDriver,
    EmailWatchEvent,
    MailPollResult,
    SubscriptionHandle,
    ensure_async_email_driver,
    recover_watch_cursor,
)
from automailic.ingest import (
    WatchState,
    WatchStateStore,
    poll_for_changes,
    watch_mode_for,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence


# --------------------------------------------------------------------------- #
# Driver capability advertisement
# --------------------------------------------------------------------------- #


def _graph_driver() -> MicrosoftGraphDriver:
    return MicrosoftGraphDriver(MicrosoftGraphDriverConfig(mailbox_id="mbox"))


def _imap_driver() -> ImapSmtpDriver:
    return ImapSmtpDriver(
        ImapSmtpDriverConfig(
            mailbox_id="mbox",
            email_address="ops@example.com",
            imap=ImapEndpoint(host="imap.example.com", port=993),
            smtp=SmtpEndpoint(host="smtp.example.com", port=587),
        )
    )


def _gmail_driver() -> GmailApiDriver:
    return GmailApiDriver(GmailApiDriverConfig(mailbox_id="mbox"))


def test_drivers_advertise_expected_watch_mode() -> None:
    # Graph: full push support; IMAP + Gmail (T01.5): durable/historyId poll.
    assert _graph_driver().get_capabilities().watch_mode == "webhook"
    assert _graph_driver().get_capabilities().webhook_subscriptions is True
    assert _imap_driver().get_capabilities().watch_mode == "poll"
    assert _gmail_driver().get_capabilities().watch_mode == "poll"


def test_watch_mode_for_is_explicit_only() -> None:
    # push_notifications/delta_sync describe the live mail API, not the watch seam.
    caps = DriverCapabilities(push_notifications=True, delta_sync=True, watch_mode="none")
    assert watch_mode_for(caps) == "none"
    assert watch_mode_for(DriverCapabilities(watch_mode="delta_poll")) == "delta_poll"


# --------------------------------------------------------------------------- #
# poll_changes default + cursor recovery
# --------------------------------------------------------------------------- #


def test_recover_watch_cursor_reads_legacy_payload() -> None:
    events = [
        EmailWatchEvent(event_type="email.received", mailbox_id="mbox"),
        EmailWatchEvent(
            event_type="email.received",
            mailbox_id="mbox",
            payload={"delta_link": "https://graph/delta?token=abc"},
        ),
    ]
    assert recover_watch_cursor(events, fallback=None) == "https://graph/delta?token=abc"
    # No cursor in payloads ⇒ keep the prior one.
    assert recover_watch_cursor([events[0]], fallback="prev") == "prev"


class _LegacyDriver(EmailDriver):
    """A driver exposing only the legacy ``poll``; inherits the protocol's
    default ``poll_changes`` so the supervisor still gets a cursor."""

    def __init__(self, events: list[EmailWatchEvent]) -> None:
        self._events = events
        self.seen_since: str | None = "unset"

    def poll(self, mailbox_id: str, since_state: str | None = None) -> list[EmailWatchEvent]:
        self.seen_since = since_state
        return self._events


def test_poll_for_changes_wraps_legacy_poll() -> None:
    events = [
        EmailWatchEvent(
            event_type="email.received",
            mailbox_id="mbox",
            payload={"history_id": "777"},
        )
    ]
    driver = _LegacyDriver(events)
    async_driver = ensure_async_email_driver(driver)
    result = asyncio.run(poll_for_changes(async_driver, "mbox", since_state="555"))
    assert isinstance(result, MailPollResult)
    assert result.events == events
    assert result.cursor == "777"
    assert driver.seen_since == "555"


# --------------------------------------------------------------------------- #
# WatchStateStore durability
# --------------------------------------------------------------------------- #


def _seed(tmp_path) -> SQLitePersistenceDriver:
    driver = SQLitePersistenceDriver(tmp_path / "watch.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user_a@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="graph",
            address="user_a@example.com",
        )
    )
    return driver


def test_watch_state_store_roundtrip(tmp_path) -> None:
    persistence = ensure_async_persistence(_seed(tmp_path))
    store = WatchStateStore(persistence)

    async def scenario() -> None:
        assert await store.get("tenant_a", "mailbox_a") is None

        created = await store.get_or_create("tenant_a", "mailbox_a")
        assert created.mailbox_id == "mailbox_a"
        assert created.cursor is None

        created.cursor = "delta-token-1"
        created.subscription = SubscriptionHandle(id="sub-1", client_state="secret")
        created.consecutive_failures = 2
        await store.put("tenant_a", created)

        loaded = await store.get("tenant_a", "mailbox_a")
        assert loaded is not None
        assert loaded.cursor == "delta-token-1"
        assert loaded.subscription is not None
        assert loaded.subscription.id == "sub-1"
        assert loaded.consecutive_failures == 2

        assert await store.delete("tenant_a", "mailbox_a") is True
        assert await store.get("tenant_a", "mailbox_a") is None

    asyncio.run(scenario())
