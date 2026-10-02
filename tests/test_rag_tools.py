"""rag.reindex — the agent-facing backfill tool (Domain 09).

Proves it's registered (skill-gated, under the embedding connect bundle) and that
invoking it through the tool registry backfills mail that arrived before embedding was
configured.
"""

from __future__ import annotations

import asyncio

from automailic.bootstrap import bootstrap_tenant, build_runtime_services
from automailic.domain import Mailbox, Tenant, User
from automailic.email import RawMessage
from automailic.persistence import SQLitePersistenceDriver
from automailic.runtime_bootstrap import EMBEDDING_CONFIG_KEY, EmbeddingBootstrapConfig
from automailic.tool_framework import SKILL_GATED_TAG


class _FakeEmbedder:
    model_id = "fake-embed"

    async def embed(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]


def _runtime(tmp_path):
    persistence = SQLitePersistenceDriver(tmp_path / "store.db")  # file-backed → index co-locates
    persistence.upsert_tenant(Tenant(id="t1", name="T1"))
    persistence.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    persistence.upsert_mailbox(Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="fake", address="ops@example.com"))
    persistence.set_config("t1", "automation.default_mode", "automated")
    runtime = build_runtime_services(persistence)
    asyncio.run(bootstrap_tenant(runtime, "t1"))
    return runtime, persistence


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


def test_rag_reindex_registered_and_skill_gated(tmp_path) -> None:
    from automailic.builtin_skills import BUILTIN_SKILL_BUNDLES

    runtime, _ = _runtime(tmp_path)
    tools = {t.name: t for t in runtime.tool_registry.list_tools("t1")}
    assert "rag.reindex" in tools
    assert SKILL_GATED_TAG in tools["rag.reindex"].tags

    bundle = next(b for b in BUILTIN_SKILL_BUNDLES if b.id == "builtin.connect_embedding_model")
    assert "rag.reindex" in bundle.activates


def test_rag_reindex_backfills_preconfig_mail(tmp_path, monkeypatch) -> None:
    runtime, persistence = _runtime(tmp_path)

    # Mail arrives BEFORE embedding is configured → ingest hook no-ops, index empty.
    ingest = asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw("old@x.com", "Order of valves", "ship valves")))
    assert asyncio.run(runtime.vector_index.count("t1")) == 0

    # Connect embedding (local, no key needed), then the agent calls rag.reindex.
    cfg = EmbeddingBootstrapConfig(base_url="http://localhost:11434/v1", model="fake-embed", dimensions=3)
    persistence.set_config("t1", EMBEDDING_CONFIG_KEY, cfg.model_dump(mode="json"))
    monkeypatch.setattr("automailic.bootstrap.build_embedder", lambda config: _FakeEmbedder())

    # The agent activates the embedding connect skill (which unlocks rag.reindex) then calls it.
    asyncio.run(runtime.setup_service.activate_skill("t1", ingest.conversation_id, "builtin.connect_embedding_model", actor="test"))
    outcome = asyncio.run(runtime.tool_registry.invoke_tool(ingest.conversation_id, "run-1", "rag.reindex", {}))
    assert outcome.result.data["indexed"] >= 1
    assert asyncio.run(runtime.vector_index.count("t1")) >= 1


def test_rag_reindex_is_noop_without_embedding(tmp_path) -> None:
    runtime, _ = _runtime(tmp_path)
    ingest = asyncio.run(runtime.conversation_manager.ingest_message("mbx", _raw("a@x.com", "Hi", "body")))
    asyncio.run(runtime.setup_service.activate_skill("t1", ingest.conversation_id, "builtin.connect_embedding_model", actor="test"))
    # No embedding configured → the tool logically cannot work, so it is not offered at
    # all (state-aware hiding); the agent sees embedding.configure instead.
    import pytest

    from automailic.tool_framework import ToolUnavailableError

    with pytest.raises(ToolUnavailableError):
        asyncio.run(runtime.tool_registry.invoke_tool(ingest.conversation_id, "run-1", "rag.reindex", {}))
    names = {t.name for t in asyncio.run(runtime.tool_registry.get_tools_for_conversation("t1", ingest.conversation_id))}
    assert "rag.reindex" not in names
