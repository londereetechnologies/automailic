from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from automailic.rag.index import KIND_MESSAGE, IndexItem, SqliteVectorIndex


def _dt(day: int) -> datetime:
    return datetime(2026, 6, day, 12, 0, tzinfo=timezone.utc)


def _item(doc_id, vec, *, chunk=0, kind=KIND_MESSAGE, source_type="email", **kw) -> IndexItem:
    return IndexItem(
        tenant_id=kw.pop("tenant_id", "t1"),
        doc_id=doc_id,
        chunk_id=f"{doc_id}#{chunk}",
        kind=kind,
        source_type=source_type,
        model_id=kw.pop("model_id", "embed-v1"),
        embedding=vec,
        text=kw.pop("text", f"text for {doc_id}"),
        conversation_id=kw.pop("conversation_id", f"conv-{doc_id}"),
        mailbox_id=kw.pop("mailbox_id", "mbx"),
        from_domain=kw.pop("from_domain", None),
        date=kw.pop("date", _dt(10)),
        folders=kw.pop("folders", []),
        tags=kw.pop("tags", []),
    )


@pytest.fixture
def index(tmp_path):
    idx = SqliteVectorIndex(tmp_path / "vec.db")
    yield idx
    idx.close()


# A toy 3-dim space: quote=[1,0,0], invoice=[0,1,0], shipping=[0,0,1].
QUOTE, INVOICE, SHIPPING = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]


def test_semantic_recall_ranks_nearest_first(index) -> None:
    asyncio.run(index.upsert([
        _item("quote-doc", QUOTE),
        _item("invoice-doc", INVOICE),
        _item("shipping-doc", SHIPPING),
    ]))
    hits = asyncio.run(index.query("t1", QUOTE, k=3))
    assert len(hits) == 3
    # The quote query's nearest neighbour ranks first (orthogonal docs tie at 0).
    assert hits[0].doc_id == "quote-doc"
    assert hits[0].score == pytest.approx(1.0)
    assert {h.doc_id for h in hits} == {"quote-doc", "invoice-doc", "shipping-doc"}


def test_chunk_aggregation_keeps_best_chunk_per_doc(index) -> None:
    # One doc, two chunks: the quote chunk should win for a quote query, and the doc
    # appears exactly once.
    asyncio.run(index.upsert([
        _item("multi", INVOICE, chunk=0),
        _item("multi", QUOTE, chunk=1, text="the quote chunk"),
    ]))
    hits = asyncio.run(index.query("t1", QUOTE, k=10))
    assert len(hits) == 1
    assert hits[0].doc_id == "multi"
    assert hits[0].chunk_id == "multi#1"
    assert hits[0].score == pytest.approx(1.0)


def test_k_limits_results(index) -> None:
    asyncio.run(index.upsert([_item(f"d{i}", QUOTE, conversation_id=f"c{i}") for i in range(5)]))
    assert len(asyncio.run(index.query("t1", QUOTE, k=2))) == 2


def test_tenant_isolation(index) -> None:
    asyncio.run(index.upsert([_item("mine", QUOTE)]))
    asyncio.run(index.upsert([_item("theirs", QUOTE, tenant_id="t2")]))
    hits = asyncio.run(index.query("t1", QUOTE, k=10))
    assert [h.doc_id for h in hits] == ["mine"]


def test_kind_and_source_type_filter(index) -> None:
    asyncio.run(index.upsert([
        _item("email-doc", QUOTE, source_type="email"),
        _item("tool-doc", QUOTE, source_type="tool_call"),
        _item("mem-doc", QUOTE, kind="memory", source_type="memory"),
    ]))
    emails = asyncio.run(index.query("t1", QUOTE, k=10, kinds=["message"], source_types=["email"]))
    assert {h.doc_id for h in emails} == {"email-doc"}
    tools = asyncio.run(index.query("t1", QUOTE, k=10, source_types=["tool_call"]))
    assert {h.doc_id for h in tools} == {"tool-doc"}
    memories = asyncio.run(index.query("t1", QUOTE, k=10, kinds=["memory"]))
    assert {h.doc_id for h in memories} == {"mem-doc"}


def test_from_domain_filter_scopes_to_org(index) -> None:
    asyncio.run(index.upsert([
        _item("acme1", QUOTE, from_domain="acme.com"),
        _item("acme2", QUOTE, from_domain="acme.com"),
        _item("other", QUOTE, from_domain="other.com"),
    ]))
    hits = asyncio.run(index.query("t1", QUOTE, k=10, from_domain="acme.com"))
    assert {h.doc_id for h in hits} == {"acme1", "acme2"}


def test_mailbox_and_conversation_filters(index) -> None:
    asyncio.run(index.upsert([
        _item("a", QUOTE, mailbox_id="mbx1", conversation_id="conv1"),
        _item("b", QUOTE, mailbox_id="mbx2", conversation_id="conv2"),
    ]))
    assert {h.doc_id for h in asyncio.run(index.query("t1", QUOTE, k=10, mailbox_ids=["mbx1"]))} == {"a"}
    assert {h.doc_id for h in asyncio.run(index.query("t1", QUOTE, k=10, conversation_ids=["conv2"]))} == {"b"}


def test_date_window_filter(index) -> None:
    asyncio.run(index.upsert([
        _item("old", QUOTE, date=_dt(1)),
        _item("mid", QUOTE, date=_dt(15)),
        _item("new", QUOTE, date=_dt(28)),
    ]))
    hits = asyncio.run(index.query("t1", QUOTE, k=10, since=_dt(10), until=_dt(20)))
    assert {h.doc_id for h in hits} == {"mid"}


def test_folders_and_tags_any_of(index) -> None:
    asyncio.run(index.upsert([
        _item("inbox-quote", QUOTE, folders=["INBOX"], tags=["quote"]),
        _item("archive-bill", QUOTE, folders=["Archive"], tags=["invoice"]),
    ]))
    assert {h.doc_id for h in asyncio.run(index.query("t1", QUOTE, k=10, folders=["inbox"]))} == {"inbox-quote"}
    assert {h.doc_id for h in asyncio.run(index.query("t1", QUOTE, k=10, tags=["invoice"]))} == {"archive-bill"}


def test_model_id_filter_isolates_versions(index) -> None:
    # After a model change the index holds both; queries pin the active model so
    # dimensions/spaces never mix.
    asyncio.run(index.upsert([
        _item("v1doc", QUOTE, model_id="embed-v1"),
        _item("v2doc", QUOTE, model_id="embed-v2"),
    ]))
    hits = asyncio.run(index.query("t1", QUOTE, k=10, model_id="embed-v2"))
    assert {h.doc_id for h in hits} == {"v2doc"}


def test_upsert_is_idempotent_on_chunk_id(index) -> None:
    asyncio.run(index.upsert([_item("d", INVOICE, text="first")]))
    asyncio.run(index.upsert([_item("d", QUOTE, text="updated")]))  # same chunk_id d#0
    hits = asyncio.run(index.query("t1", QUOTE, k=10))
    assert len(hits) == 1
    assert hits[0].text == "updated"
    assert hits[0].score == pytest.approx(1.0)


def test_delete_removes_all_chunks_of_doc(index) -> None:
    asyncio.run(index.upsert([_item("d", QUOTE, chunk=0), _item("d", QUOTE, chunk=1)]))
    assert asyncio.run(index.count("t1")) == 2
    asyncio.run(index.delete("t1", ["d"]))
    assert asyncio.run(index.count("t1")) == 0
    assert asyncio.run(index.query("t1", QUOTE, k=10)) == []


def test_count_by_kind(index) -> None:
    asyncio.run(index.upsert([
        _item("m1", QUOTE),
        _item("mem", QUOTE, kind="memory", source_type="memory"),
    ]))
    assert asyncio.run(index.count("t1")) == 2
    assert asyncio.run(index.count("t1", kind="memory")) == 1
