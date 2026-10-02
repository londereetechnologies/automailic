"""T09.5 — hybrid vector retrieval behind ``search.query``.

The defining criterion: a semantically-phrased query that shares NO literal terms with
the target still surfaces it (vector leg), RRF-fused with the keyword/recency base; and
with no embedder/index the tool falls back to the term-overlap base unchanged.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox, MessageRecord, Tenant, User
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rag.index import KIND_MESSAGE, IndexItem, SqliteVectorIndex
from automailic.tool_framework import ToolExecutionContext


class FakeEmbedder:
    """Maps any semantic query to a fixed vector — here, the 'quote' topic [1,0,0]."""

    model_id = "fake-embed"

    async def embed(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]


def _dt(day: int) -> datetime:
    return datetime(2026, 6, day, 12, 0, tzinfo=timezone.utc)


def _build(tmp_path, *, with_rag: bool):
    from automailic.search_tools import SearchService  # imported here to pick up edits

    driver = SQLitePersistenceDriver(tmp_path / "svc.db")
    driver.upsert_tenant(Tenant(id="t1", name="T1"))
    driver.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    driver.upsert_mailbox(Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="imap", address="ops@example.com"))
    async_driver = ensure_async_persistence(driver)

    # Two messages, neither containing the literal word "quote". The pricing request is
    # OLDER, so recency alone would rank the receipt first.
    driver.upsert_message(_msg("pricing", "send pricing for bulk units", _dt(1)))
    driver.upsert_message(_msg("receipt", "attached is the paid receipt", _dt(20)))

    index = SqliteVectorIndex(tmp_path / "vec.db")
    if with_rag:
        asyncio.run(index.upsert([
            _item("pricing", [1.0, 0.0, 0.0]),   # the 'quote' topic
            _item("receipt", [0.0, 1.0, 0.0]),
        ]))

    async def _provider(_tenant_id):
        return FakeEmbedder()

    embedder_provider = _provider if with_rag else None
    vector_index = index if with_rag else None
    service = SearchService(
        async_driver,
        ConversationManager(async_driver),
        embedder_provider=embedder_provider,
        vector_index=vector_index,
    )
    return service, index


def _msg(message_id, body, date) -> MessageRecord:
    return MessageRecord(
        tenant_id="t1",
        message_id=message_id,
        conversation_id=f"conv-{message_id}",
        mailbox_id="mbx",
        subject=message_id,
        from_address="buyer@acme.com",
        date=date,
        unique_body=body,
    )


def _item(message_id, vec) -> IndexItem:
    return IndexItem(
        tenant_id="t1",
        doc_id=message_id,
        chunk_id=f"{message_id}#0",
        kind=KIND_MESSAGE,
        source_type="email",
        model_id="fake-embed",
        embedding=vec,
        text=message_id,
        conversation_id=f"conv-{message_id}",
        mailbox_id="mbx",
        date=_dt(1),
    )


def _ctx(service) -> ToolExecutionContext:
    return ToolExecutionContext(
        conversation_id="search-conv",
        run_id="run-1",
        tenant_id="t1",
        tool_name="search.query",
        persistence=service._persistence,
        metadata={},
    )


def _query(service, **args):
    return asyncio.run(service.query(args, _ctx(service)))


def test_semantic_recall_surfaces_term_mismatched_message(tmp_path) -> None:
    service, _ = _build(tmp_path, with_rag=True)
    out = _query(service, semantic="requesting a quote")
    ids = [r["conversation_id"] for r in out["results"]]
    # The pricing request has no literal "quote"/"requesting" overlap and is older, yet
    # the vector leg lifts it to the top via RRF.
    assert ids[0] == "conv-pricing"
    assert "conv-receipt" in ids


def test_fallback_without_rag_is_recency_base(tmp_path) -> None:
    service, _ = _build(tmp_path, with_rag=False)
    out = _query(service, semantic="requesting a quote")
    ids = [r["conversation_id"] for r in out["results"]]
    # No embedder/index → term-overlap base only; neither shares terms, so recency wins
    # and the newer receipt ranks first (no semantic lift).
    assert ids[0] == "conv-receipt"


def test_metadata_filter_still_constrains_vector_path(tmp_path) -> None:
    service, _ = _build(tmp_path, with_rag=True)
    # Scope to a mailbox that holds nothing → both legs are constrained away.
    out = _query(service, semantic="requesting a quote", mailbox_ids=["nope"])
    assert out["results"] == []


def test_results_are_deduped_across_legs(tmp_path) -> None:
    service, _ = _build(tmp_path, with_rag=True)
    out = _query(service, semantic="requesting a quote")
    convo_ids = [r["conversation_id"] for r in out["results"]]
    assert len(convo_ids) == len(set(convo_ids))  # a message present in both legs appears once
