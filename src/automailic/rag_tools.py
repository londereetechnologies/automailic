"""Agent-facing RAG maintenance tools (Domain 09).

``rag.reindex`` lets the agent backfill the vector index from the stored mail corpus —
the agentic counterpart to the ``reconcile_rag`` ops/CLI entrypoint. It's the natural
follow-up to connecting an embedding model: mail that arrived *before* embedding was
configured isn't indexed by the ingest hook, so the agent calls this once to make the
existing mailbox semantically searchable. Idempotent (skips docs already indexed at the
current model), so re-running is cheap.

Registered only when a vector index is wired (``bootstrap_tenant``), behind the embedding
connect skill so it sits alongside ``embedding.configure`` / ``embedding.healthcheck``.
"""

from __future__ import annotations

from typing import Any

from automailic.rag.indexer import RagIndexer
from automailic.tool_framework import (
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
)


async def register_rag_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    indexer: RagIndexer,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    async def reindex(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        stats = await indexer.reconcile(context.tenant_id)
        return {
            "scanned": stats.scanned,
            "indexed": stats.indexed,
            "skipped": stats.skipped,
            "failed": stats.failed,
        }

    definition = ToolDefinition(
        id="builtin_rag_reindex",
        tenant_id=tenant_id,
        name="rag.reindex",
        requires=["embedding"],
        description=(
            "Backfill the semantic-search index from the stored mailbox so EXISTING mail "
            "(received before the embedding model was connected) becomes searchable. Call "
            "this once after embedding.healthcheck reports ready. Idempotent — it skips mail "
            "already indexed at the current model, so re-running is safe and cheap. Returns "
            "{scanned, indexed, skipped, failed}. No-op (all zero) if embedding isn't "
            "configured yet."
        ),
        source=ToolSource.BUILTIN,
        category=ToolCategory.AUTOMATION,
        side_effects=False,  # reads stored mail, writes the local index; no external action
        tags=[SKILL_GATED_TAG],
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
    )
    registered = await tool_registry.register_tool(definition, executor=reindex, persist=persist)
    return [registered]
