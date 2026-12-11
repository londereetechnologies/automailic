from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from automailic.conversation_manager import ConversationManager
from automailic.domain import (
    ConversationRecord,
    ConversationState,
    Mailbox,
    MessageRecord,
    ProviderMessageRef,
    Tenant,
    User,
)
from automailic.email import DriverCapabilities, MessageListItem
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.search_tools import SearchService
from automailic.tool_framework import ToolExecutionContext


class _StubDriver:
    def __init__(self, *, search: str, items: list[MessageListItem], bodies: dict[str, str]) -> None:
        self._caps = DriverCapabilities(search=search)  # type: ignore[arg-type]
        self._items = items
        self._bodies = bodies

    def get_capabilities(self) -> DriverCapabilities:
        return self._caps

    async def search_messages(self, mailbox_id, query, folder=None, page_cursor=None):  # type: ignore[no-untyped-def]
        return list(self._items)

    async def get_message_body(self, mailbox_id, provider_message_id, format="html"):  # type: ignore[no-untyped-def]
        return self._bodies.get(provider_message_id)


class _StubDriverManager:
    def __init__(self, driver: _StubDriver | None) -> None:
        self._driver = driver

    async def get_driver(self, tenant_id, mailbox_id):  # type: ignore[no-untyped-def]
        if self._driver is None:
            raise RuntimeError("no driver")
        return self._driver


def _ctx(service: SearchService) -> ToolExecutionContext:
    return ToolExecutionContext(
        tenant_id="tenant_a",
        conversation_id="search_conv",
        run_id="run_1",
        tool_name="search.query",
        persistence=service._persistence,
        metadata={},
    )


def _seed() -> SQLitePersistenceDriver:
    p = SQLitePersistenceDriver(":memory:")
    p.upsert_tenant(Tenant(id="tenant_a", name="T"))
    p.upsert_user(User(id="user_a", tenant_id="tenant_a", email="ops@example.com"))
    p.upsert_mailbox(Mailbox(id="mbox", tenant_id="tenant_a", user_id="user_a", provider="fake", address="ops@example.com"))
    p.upsert_conversation(
        ConversationRecord(
            id="c1", tenant_id="tenant_a", mailbox_id="mbox", state=ConversationState.ACTIVE,
            root_message_id="ingested@example.com", subject="Quote request",
        )
    )
    # One INGESTED message whose provider id matches a provider hit (enrichment path).
    p.upsert_message(
        MessageRecord(
            tenant_id="tenant_a", message_id="ingested@example.com", conversation_id="c1",
            mailbox_id="mbox", subject="Quote request", from_address="buyer@example.com",
            date=datetime(2026, 6, 1, tzinfo=timezone.utc),
            unique_body="Please send a quote for 100 widgets.",
            provider_refs=[ProviderMessageRef(provider="fake", provider_message_id="P-ingested", message_id="ingested@example.com")],
        )
    )
    return p


def _items() -> list[MessageListItem]:
    return [
        MessageListItem(
            provider_message_id="P-ingested", from_address="buyer@example.com",
            subject="Quote request", date=datetime(2026, 6, 1, tzinfo=timezone.utc),
            snippet="Please send a quote",
        ),
        MessageListItem(
            provider_message_id="P-new", from_address="lead@example.com",
            subject="Quote follow-up", date=datetime(2026, 6, 2, tzinfo=timezone.utc),
            snippet="any update on the quote?",
        ),
    ]


def _service(driver: _StubDriver | None) -> SearchService:
    p = _seed()
    async_p = ensure_async_persistence(p)
    return SearchService(async_p, ConversationManager(async_p), _StubDriverManager(driver))


def test_query_uses_mailserver_search_and_covers_uningested_mail() -> None:
    bodies = {"P-new": "<p>Any update on the <b>quote</b>?</p>"}
    service = _service(_StubDriver(search="full", items=_items(), bodies=bodies))

    out = asyncio.run(service.query({"text": "quote"}, _ctx(service)))
    rows = {r["provider_message_id"]: r for r in out["results"]}
    assert set(rows) == {"P-ingested", "P-new"}
    assert all(r["source"] == "mailserver" for r in out["results"])
    # Ingested hit is enriched with our identifiers; un-ingested hit is provider-only.
    assert rows["P-ingested"]["conversation_id"] == "c1"
    assert rows["P-ingested"]["agent_message_id"] is not None
    assert rows["P-new"]["conversation_id"] is None
    assert rows["P-new"]["agent_message_id"] is None


def test_query_falls_back_to_local_when_provider_cannot_search() -> None:
    service = _service(_StubDriver(search="none", items=_items(), bodies={}))
    out = asyncio.run(service.query({"text": "quote"}, _ctx(service)))
    # Local index path: only the ingested message, marked source=index.
    assert [r["source"] for r in out["results"]] == ["index"]
    assert out["results"][0]["conversation_id"] == "c1"


def test_query_with_tags_stays_local() -> None:
    service = _service(_StubDriver(search="full", items=_items(), bodies={}))
    # tags are our concept → provider path is skipped, local index used.
    out = asyncio.run(service.query({"text": "quote", "tags": ["nope"]}, _ctx(service)))
    assert out["results"] == []  # no local message carries that tag


def test_retrieve_returns_actual_bodies() -> None:
    bodies = {"P-new": "<p>Any update on the <b>quote</b>?</p>"}
    service = _service(_StubDriver(search="full", items=_items(), bodies=bodies))

    out = asyncio.run(service.retrieve({"text": "quote", "max_results": 5}, _ctx(service)))
    docs = {d["provider_message_id"]: d for d in out["documents"]}
    # Ingested doc body comes from our rendered unique_body…
    assert docs["P-ingested"]["body"] == "Please send a quote for 100 widgets."
    # …un-ingested doc body is fetched from the mailserver and converted to text.
    assert "quote" in docs["P-new"]["body"].lower()
    assert "<p>" not in docs["P-new"]["body"]


def test_retrieve_respects_max_chars() -> None:
    service = _service(_StubDriver(search="full", items=_items(), bodies={}))
    out = asyncio.run(service.retrieve({"text": "quote", "max_chars": 5}, _ctx(service)))
    assert all(len(d["body"]) <= 5 for d in out["documents"])


class _SlowDriver(_StubDriver):
    async def search_messages(self, mailbox_id, query, folder=None, page_cursor=None):  # type: ignore[no-untyped-def]
        await asyncio.sleep(5)
        return list(self._items)


class _BrokenDriver(_StubDriver):
    async def search_messages(self, mailbox_id, query, folder=None, page_cursor=None):  # type: ignore[no-untyped-def]
        raise RuntimeError("BAD Could not parse command")


def test_a_slow_mailserver_search_falls_back_to_the_local_index(monkeypatch) -> None:
    """Seen live on Gmail: the mail-server search outran the tool timeout and the search bar
    showed nothing. A bounded provider search must leave time to answer from the index."""
    import automailic.search_tools as search_tools

    monkeypatch.setattr(search_tools, "_PROVIDER_SEARCH_TIMEOUT_SECONDS", 0.05)
    service = _service(_SlowDriver(search="basic", items=_items(), bodies={}))
    out = asyncio.run(service.query({"text": "widgets"}, _ctx(service)))
    assert [r["source"] for r in out["results"]] == ["index"]
    assert out["results"][0]["conversation_id"] == "c1"


def test_a_failing_mailserver_search_falls_back_to_the_local_index() -> None:
    service = _service(_BrokenDriver(search="basic", items=_items(), bodies={}))
    out = asyncio.run(service.query({"text": "widgets"}, _ctx(service)))
    assert [r["source"] for r in out["results"]] == ["index"]
