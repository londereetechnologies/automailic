from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox, MessageRecord, Tenant, User
from automailic.email import AttachmentDescriptor, RawMessage
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rag.embedder import EmbedderUnavailableError
from automailic.rag.index import SqliteVectorIndex
from automailic.rag.indexer import RagIndexer


class FakeEmbedder:
    model_id = "fake-embed"

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts):
        self.calls += 1
        return [[1.0, 0.0, 0.0] for _ in texts]


class DownEmbedder:
    model_id = "fake-embed"

    async def embed(self, texts):
        raise EmbedderUnavailableError("down")


def _provider(embedder):
    """A per-tenant embedder provider that always yields *embedder* (or None to disable)."""

    async def provide(_tenant_id):
        return embedder

    return provide


class FakePersistence:
    """Just enough of AsyncPersistenceDriver for reconcile."""

    def __init__(self, messages: list[MessageRecord]) -> None:
        self._messages = messages

    async def search_messages(self, tenant_id, *, limit=200, **_kw):
        return [m for m in self._messages if m.tenant_id == tenant_id][:limit]


def _msg(message_id, *, body="hello world", subject="Subject", tenant_id="t1", **kw) -> MessageRecord:
    return MessageRecord(
        tenant_id=tenant_id,
        message_id=message_id,
        conversation_id=kw.pop("conversation_id", f"conv-{message_id}"),
        mailbox_id=kw.pop("mailbox_id", "mbx"),
        subject=subject,
        from_address=kw.pop("from_address", "buyer@acme.com"),
        date=kw.pop("date", datetime(2026, 6, 10, tzinfo=timezone.utc)),
        unique_body=body,
        tags=kw.pop("tags", []),
    )


@pytest.fixture
def index(tmp_path):
    idx = SqliteVectorIndex(tmp_path / "vec.db")
    yield idx
    idx.close()


QUERY = [1.0, 0.0, 0.0]


def test_index_message_indexes_and_is_retrievable(index) -> None:
    indexer = RagIndexer(embedder_provider=_provider(FakeEmbedder()), index=index, persistence=FakePersistence([]))
    ok = asyncio.run(indexer.index_message(_msg("m1", subject="Order of valves", body="three pallets please")))
    assert ok is True
    hits = asyncio.run(index.query("t1", QUERY, k=10))
    assert {h.doc_id for h in hits} == {"m1"}
    # from_address / from_domain were derived and are filterable.
    by_addr = asyncio.run(index.query("t1", QUERY, k=10, from_address="buyer@acme.com"))
    by_dom = asyncio.run(index.query("t1", QUERY, k=10, from_domain="acme.com"))
    assert {h.doc_id for h in by_addr} == {"m1"}
    assert {h.doc_id for h in by_dom} == {"m1"}


def test_index_message_skips_when_nothing_to_index(index) -> None:
    indexer = RagIndexer(embedder_provider=_provider(FakeEmbedder()), index=index, persistence=FakePersistence([]))
    ok = asyncio.run(indexer.index_message(_msg("empty", subject="", body="")))
    assert ok is False
    assert asyncio.run(index.count("t1")) == 0


def test_index_message_is_best_effort_on_embedder_failure(index) -> None:
    indexer = RagIndexer(embedder_provider=_provider(DownEmbedder()), index=index, persistence=FakePersistence([]))
    # Must not raise — ingestion can never break because the embedder is down.
    ok = asyncio.run(indexer.index_message(_msg("m1")))
    assert ok is False
    assert asyncio.run(index.count("t1")) == 0


def test_remove_deletes_doc(index) -> None:
    indexer = RagIndexer(embedder_provider=_provider(FakeEmbedder()), index=index, persistence=FakePersistence([]))
    asyncio.run(indexer.index_message(_msg("m1")))
    assert asyncio.run(index.count("t1")) >= 1
    asyncio.run(indexer.remove("t1", "m1"))
    assert asyncio.run(index.count("t1")) == 0


def test_reconcile_indexes_then_is_idempotent(index) -> None:
    messages = [_msg(f"m{i}", body=f"body {i}") for i in range(3)]
    embedder = FakeEmbedder()
    indexer = RagIndexer(embedder_provider=_provider(embedder), index=index, persistence=FakePersistence(messages))

    first = asyncio.run(indexer.reconcile("t1"))
    assert (first.scanned, first.indexed, first.skipped) == (3, 3, 0)
    calls_after_first = embedder.calls
    assert calls_after_first == 3

    # Re-running skips everything already indexed at this model — no re-embedding.
    second = asyncio.run(indexer.reconcile("t1"))
    assert (second.scanned, second.indexed, second.skipped) == (3, 0, 3)
    assert embedder.calls == calls_after_first


def test_reconcile_is_tenant_scoped(index) -> None:
    messages = [_msg("mine", tenant_id="t1"), _msg("theirs", tenant_id="t2")]
    indexer = RagIndexer(embedder_provider=_provider(FakeEmbedder()), index=index, persistence=FakePersistence(messages))
    stats = asyncio.run(indexer.reconcile("t1"))
    assert stats.scanned == 1 and stats.indexed == 1
    assert {h.doc_id for h in asyncio.run(index.query("t1", QUERY, k=10))} == {"mine"}


def test_index_hook_fires_on_ingest(tmp_path, index) -> None:
    persistence = SQLitePersistenceDriver(tmp_path / "store.db")
    persistence.upsert_tenant(Tenant(id="t1", name="T1"))
    persistence.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    persistence.upsert_mailbox(
        Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="fake", address="ops@example.com")
    )
    persistence.set_config("t1", "automation.default_mode", "automated")
    async_p = ensure_async_persistence(persistence)

    manager = ConversationManager(async_p)
    indexer = RagIndexer(embedder_provider=_provider(FakeEmbedder()), index=index, persistence=async_p)
    manager.set_message_index_hook(indexer.index_message)

    raw = RawMessage(
        provider_message_id="p-1",
        message_id="order-1@acme.com",
        raw_headers={
            "Message-ID": "<order-1@acme.com>",
            "From": "Buyer <buyer@acme.com>",
            "To": "Ops <ops@example.com>",
            "Subject": "Order of valves",
            "Date": "Wed, 10 Jun 2026 12:00:00 +0000",
        },
        text_body="Please ship three pallets of valves.",
        attachments=[AttachmentDescriptor(id="a1", filename="po.pdf", mime_type="application/pdf", size_bytes=10)],
        flags={"read": False},
        folders=["INBOX"],
        labels=[],
    )
    asyncio.run(manager.ingest_message("mbx", raw))

    # The freshly-ingested message was indexed via the hook.
    assert asyncio.run(index.count("t1")) >= 1
    hits = asyncio.run(index.query("t1", QUERY, k=10, from_domain="acme.com"))
    assert hits
