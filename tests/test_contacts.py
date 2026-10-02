from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from automailic.contacts import Contact, ContactService, parse_address
from automailic.domain import ConversationRecord, ConversationState, Mailbox, MessageRecord, Tenant, User
from automailic.email import DriverCapabilities
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence


class _StubDriver:
    def __init__(self, *, contacts: bool, results: list[dict[str, str]] | None = None) -> None:
        self._caps = DriverCapabilities(contacts=contacts)
        self._results = results or []

    async def get_capabilities(self) -> DriverCapabilities:
        return self._caps

    async def search_contacts(self, mailbox_id: str, query: str, *, limit: int = 10) -> list[dict[str, str]]:
        return self._results


class _StubDriverManager:
    def __init__(self, driver: _StubDriver | None = None) -> None:
        self._driver = driver

    async def get_driver(self, tenant_id: str, mailbox_id: str):  # type: ignore[no-untyped-def]
        if self._driver is None:
            raise RuntimeError("driver unavailable")
        return self._driver


def _seed(tmp_path) -> SQLitePersistenceDriver:
    persistence = SQLitePersistenceDriver(tmp_path / "contacts.db")
    persistence.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="ops@example.com"))
    persistence.upsert_mailbox(
        Mailbox(id="mailbox_a", tenant_id="tenant_a", user_id="user_a", provider="fake", address="ops@example.com")
    )
    persistence.upsert_conversation(
        ConversationRecord(
            id="conv_a",
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            root_message_id="root@example.com",
            subject="Thread",
        )
    )
    base = datetime(2026, 6, 1, tzinfo=timezone.utc)
    # Jane appears 3x (frequent), Bob once.
    rows = [
        ("m1", "Jane Doe <jane@example.com>", ["ops@example.com"]),
        ("m2", "Jane Doe <jane@example.com>", ["ops@example.com"]),
        ("m3", "jane@example.com", ["ops@example.com", "Bob <bob@example.com>"]),
    ]
    for idx, (mid, sender, to) in enumerate(rows):
        persistence.upsert_message(
            MessageRecord(
                tenant_id="tenant_a",
                message_id=mid,
                conversation_id="conv_a",
                mailbox_id="mailbox_a",
                subject="Hi",
                from_address=sender,
                to=to,
                date=base + timedelta(hours=idx),
            )
        )
    return persistence


def test_parse_address_variants() -> None:
    assert parse_address("Jane Doe <jane@example.com>") == ("Jane Doe", "jane@example.com")
    assert parse_address("bob@example.com") == (None, "bob@example.com")
    assert parse_address("not-an-email") is None
    assert parse_address("") is None


def test_local_address_book_ranks_by_frequency(tmp_path) -> None:
    persistence = _seed(tmp_path)
    service = ContactService(ensure_async_persistence(persistence), _StubDriverManager())

    contacts = asyncio.run(service.search("tenant_a", "mailbox_a", "", limit=10))
    emails = [c.email for c in contacts]
    # Jane (seen 3x) outranks Bob (seen once); ops@ (self) is just another address.
    assert emails[0] == "jane@example.com"
    jane = next(c for c in contacts if c.email == "jane@example.com")
    assert jane.name == "Jane Doe"  # display name captured from the "Name <addr>" form
    assert jane.source == "local"
    assert "bob@example.com" in emails


def test_search_query_filters_results(tmp_path) -> None:
    persistence = _seed(tmp_path)
    service = ContactService(ensure_async_persistence(persistence), _StubDriverManager())
    contacts = asyncio.run(service.search("tenant_a", "mailbox_a", "bob", limit=10))
    assert [c.email for c in contacts] == ["bob@example.com"]


def test_provider_contacts_outrank_local_and_merge(tmp_path) -> None:
    persistence = _seed(tmp_path)
    driver = _StubDriver(contacts=True, results=[{"name": "Jane (Work)", "email": "jane@example.com"}])
    service = ContactService(ensure_async_persistence(persistence), _StubDriverManager(driver))

    contacts = asyncio.run(service.search("tenant_a", "mailbox_a", "jane", limit=10))
    jane = next(c for c in contacts if c.email == "jane@example.com")
    # De-duped to one entry, marked as provider-sourced (provider wins the merge).
    assert sum(1 for c in contacts if c.email == "jane@example.com") == 1
    assert jane.source == "provider"
    assert contacts[0].source == "provider"


def test_resolve_name_to_email(tmp_path) -> None:
    persistence = _seed(tmp_path)
    service = ContactService(ensure_async_persistence(persistence), _StubDriverManager())
    contact = asyncio.run(service.resolve("tenant_a", "mailbox_a", "jane"))
    assert isinstance(contact, Contact)
    assert contact.email == "jane@example.com"
    # Resolving an address passes through even if not in the book.
    passthrough = asyncio.run(service.resolve("tenant_a", "mailbox_a", "new@example.com"))
    assert passthrough is not None and passthrough.email == "new@example.com"
