"""Go-live wiring: the indexer hook + hybrid search are wired through build_runtime_services.

Proves the end-to-end path — configure embedding → ingest mail → it's indexed via the
hook → search.query(semantic=…) finds it — and that nothing fires until embedding is
actually configured (lazy per-tenant resolution, graceful when absent).
"""

from __future__ import annotations

import asyncio

from automailic.bootstrap import build_runtime_services, build_tenant_embedder, reconcile_rag
from automailic.domain import Mailbox, Tenant, User
from automailic.email import RawMessage
from automailic.persistence import SQLitePersistenceDriver
from automailic.runtime_bootstrap import EMBEDDING_CONFIG_KEY, EmbeddingBootstrapConfig


class _FakeEmbedder:
    model_id = "fake-embed"

    async def embed(self, texts):
        # "valves" topic gets [1,0,0]; everything else [0,1,0] — enough to rank a match.
        return [[1.0, 0.0, 0.0] if "valve" in t.lower() else [0.0, 1.0, 0.0] for t in texts]

    async def probe(self):
        return 3


def _seed(tmp_path):
    persistence = SQLitePersistenceDriver(tmp_path / "store.db")  # file-backed → index co-locates
    persistence.upsert_tenant(Tenant(id="t1", name="T1"))
    persistence.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    persistence.upsert_mailbox(Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="fake", address="ops@example.com"))
    persistence.set_config("t1", "automation.default_mode", "automated")
    return persistence


def _raw(message_id, subject, body):
    return RawMessage(
        provider_message_id=f"p-{message_id}",
        message_id=message_id,
        raw_headers={
            "Message-ID": f"<{message_id}>",
            "From": "Buyer <buyer@acme.com>",
            "To": "Ops <ops@example.com>",
            "Subject": subject,
            "Date": "Wed, 10 Jun 2026 12:00:00 +0000",
        },
        text_body=body,
        attachments=[],
        flags={"read": False},
        folders=["INBOX"],
        labels=[],
    )


def _configure_embedding(persistence, *, base_url="http://localhost:11434/v1"):
    # A local endpoint needs no key, so build_tenant_embedder yields an embedder once set.
    cfg = EmbeddingBootstrapConfig(base_url=base_url, model="fake-embed", dimensions=3)
    persistence.set_config("t1", EMBEDDING_CONFIG_KEY, cfg.model_dump(mode="json"))


def test_vector_index_and_indexer_are_wired(tmp_path) -> None:
    runtime = build_runtime_services(_seed(tmp_path))
    assert runtime.vector_index is not None
    assert runtime.rag_indexer is not None


def test_no_embedder_resolved_until_configured(tmp_path, monkeypatch) -> None:
    persistence = _seed(tmp_path)
    runtime = build_runtime_services(persistence)
    # Nothing configured → provider yields None → ingest hook no-ops, index stays empty.
    asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw("a@x.com", "Order of valves", "ship valves")))
    assert asyncio.run(runtime.vector_index.count("t1")) == 0
    assert asyncio.run(build_tenant_embedder(runtime.persistence, "t1")) is None


def test_ingest_indexes_and_semantic_search_finds_it(tmp_path, monkeypatch) -> None:
    persistence = _seed(tmp_path)
    runtime = build_runtime_services(persistence)
    _configure_embedding(persistence)
    # The build_embedder call inside build_tenant_embedder → our fake (no live endpoint).
    monkeypatch.setattr("automailic.bootstrap.build_embedder", lambda config: _FakeEmbedder())

    asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw("valves@x.com", "Order of valves", "ship three pallets of valves")))
    asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw("receipt@x.com", "Paid receipt", "your receipt is attached")))

    # The hook indexed both at ingest.
    assert asyncio.run(runtime.vector_index.count("t1")) >= 2

    from automailic.tool_framework import ToolExecutionContext

    ctx = ToolExecutionContext(
        conversation_id="search-conv", run_id="r1", tenant_id="t1",
        tool_name="search.query", persistence=runtime.persistence, metadata={},
    )
    out = asyncio.run(runtime.search_service.query({"semantic": "valves order"}, ctx))
    assert out["results"], "semantic search returned nothing"
    assert out["results"][0]["subject"] == "Order of valves"


def test_embedding_endpoint_reports_index_health(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from automailic.api import ApiSettings, create_app
    from tests.support_setup_runtime import seed_setup_runtime

    runtime, _driver, _conv = seed_setup_runtime(tmp_path)  # file-backed → index co-locates
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        body = client.get("/api/config/embedding", headers={"X-Tenant-Id": "tenant_a"}).json()
    # Index-health (T09.7) is surfaced alongside the embedding config.
    assert body["index_wired"] is True
    assert body["indexed_count"] == 0  # nothing embedded yet


def test_reconcile_rag_backfills(tmp_path, monkeypatch) -> None:
    persistence = _seed(tmp_path)
    runtime = build_runtime_services(persistence)
    # Ingest BEFORE configuring embedding → not indexed at ingest time.
    asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw("v@x.com", "Order of valves", "ship valves")))
    assert asyncio.run(runtime.vector_index.count("t1")) == 0

    _configure_embedding(persistence)
    monkeypatch.setattr("automailic.bootstrap.build_embedder", lambda config: _FakeEmbedder())
    stats = asyncio.run(reconcile_rag(runtime, "t1"))
    assert stats["t1"]["indexed"] >= 1
    assert asyncio.run(runtime.vector_index.count("t1")) >= 1
