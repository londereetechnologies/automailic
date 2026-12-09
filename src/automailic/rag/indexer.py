"""RagIndexer — turns mail into index rows (Domain 09 / T09.3).

``index_message`` chunks a message, embeds the chunks, and upserts them into the
:class:`VectorIndex`. It is the target of the ``message_index_hook`` ConversationManager
fires after ``upsert_message``, and it is **best-effort**: any failure (embedder down,
index error) is swallowed so it can never break ingestion — mirroring the inline-image
guard in ``conversation_manager.py``.

``reconcile`` backfills the stored corpus, skipping documents already indexed at the
current model so re-runs are cheap and idempotent.

This module owns *how mail becomes index rows*; what is worth indexing beyond mail
(memory, entities) is a later layer on the same index.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from automailic.domain import MessageRecord
from automailic.persistence.base import AsyncPersistenceDriver, message_folders, message_tags
from automailic.rag.chunking import chunk_message
from automailic.rag.embedder import Embedder, EmbedderUnavailableError
from automailic.rag.index import KIND_MESSAGE, IndexItem, VectorIndex

logger = logging.getLogger(__name__)

# Resolves the embedder for a tenant from current config (or None when embedding isn't
# configured/ready). Lazy per-tenant — mirrors how the agent runtime resolves its model —
# so a mid-session embedding.configure takes effect with no refresh wiring.
EmbedderProvider = Callable[[str], Awaitable[Embedder | None]]


@dataclass
class IndexStats:
    scanned: int = 0
    indexed: int = 0
    skipped: int = 0
    failed: int = 0


class RagIndexer:
    def __init__(
        self,
        *,
        embedder_provider: EmbedderProvider,
        index: VectorIndex,
        persistence: AsyncPersistenceDriver,
    ) -> None:
        self._embedder_provider = embedder_provider
        self._index = index
        self._persistence = persistence

    async def index_message(self, message: MessageRecord) -> bool:
        """Chunk → embed → upsert one message. Best-effort: returns False (never raises)
        when embedding isn't configured, there's nothing to index, or the embedder is
        unavailable."""
        try:
            embedder = await self._embedder_provider(message.tenant_id)
            if embedder is None:
                return False
            chunks = chunk_message(
                doc_id=message.message_id,
                subject=message.subject,
                body=message.unique_body or message.snippet,
                summary=message.summary,
            )
            if not chunks:
                return False
            vectors = await embedder.embed([c.text for c in chunks])
            if len(vectors) != len(chunks):
                return False
            from_address = (message.from_address or "").strip().lower() or None
            items = [
                IndexItem(
                    tenant_id=message.tenant_id,
                    doc_id=message.message_id,
                    chunk_id=chunk.chunk_id,
                    kind=KIND_MESSAGE,
                    source_type=_source_type(message),
                    model_id=embedder.model_id,
                    embedding=vector,
                    text=chunk.text,
                    conversation_id=message.conversation_id,
                    mailbox_id=message.mailbox_id,
                    from_address=from_address,
                    from_domain=_domain_of(from_address),
                    date=message.date,
                    folders=message_folders(message),
                    tags=list(dict.fromkeys([*message.tags, *message_tags(message)])),
                )
                for chunk, vector in zip(chunks, vectors)
            ]
            await self._index.upsert(items)
            return True
        except EmbedderUnavailableError:
            logger.debug("rag index skipped (embedder unavailable): %s", message.message_id)
            return False
        except Exception:  # noqa: BLE001 - indexing must never break ingestion
            logger.warning("rag index_message failed for %s", message.message_id, exc_info=True)
            return False

    async def remove(self, tenant_id: str, message_id: str) -> None:
        try:
            await self._index.delete(tenant_id, [message_id])
        except Exception:  # noqa: BLE001
            logger.warning("rag remove failed for %s", message_id, exc_info=True)

    async def reconcile(self, tenant_id: str, *, limit: int = 10000) -> IndexStats:
        """Backfill the stored corpus into the index, skipping docs already indexed at
        the current model. Idempotent — re-running indexes only the gap. No-op when
        embedding isn't configured for the tenant."""
        stats = IndexStats()
        embedder = await self._embedder_provider(tenant_id)
        if embedder is None:
            return stats
        try:
            already = await self._index.existing_doc_ids(tenant_id, model_id=embedder.model_id)
        except Exception:  # noqa: BLE001
            already = set()
        messages = await self._persistence.search_messages(tenant_id, limit=limit)
        for message in messages:
            stats.scanned += 1
            if message.message_id in already:
                stats.skipped += 1
                continue
            if await self.index_message(message):
                stats.indexed += 1
            else:
                stats.failed += 1
        return stats


def _source_type(message: MessageRecord) -> str:
    """Index source_type for a stored message. Mail is ``email``; a future classifier
    can mark agent/tool-call rows (design §1) via metadata without changing callers."""
    value = message.metadata.get("source_type")
    return value if isinstance(value, str) and value else "email"


def _domain_of(address: str | None) -> str | None:
    if not address or "@" not in address:
        return None
    return address.rsplit("@", 1)[1] or None
