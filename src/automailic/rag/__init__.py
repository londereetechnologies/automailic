"""Retrieval-augmented layer (Domain 09).

See ``docs/rag-and-memory.md`` and ``tasks/roadmap/09-rag-retrieval-and-qa.md``. This
package starts with the embedder (T09.1); the vector index, indexer, and hybrid
retrieval land in later slices.
"""

from automailic.rag.chunking import Chunk, chunk_message, chunk_text
from automailic.rag.embedder import (
    EmbeddingConfig,
    Embedder,
    EmbedderUnavailableError,
    OpenAICompatibleEmbedder,
    build_embedder,
)
from automailic.rag.index import (
    KIND_ENTITY,
    KIND_MEMORY,
    KIND_MESSAGE,
    IndexItem,
    SqliteVectorIndex,
    VectorHit,
    VectorIndex,
)
from automailic.rag.indexer import EmbedderProvider, IndexStats, RagIndexer

__all__ = [
    "Chunk",
    "chunk_message",
    "chunk_text",
    "EmbeddingConfig",
    "Embedder",
    "EmbedderUnavailableError",
    "OpenAICompatibleEmbedder",
    "build_embedder",
    "IndexItem",
    "VectorHit",
    "VectorIndex",
    "SqliteVectorIndex",
    "KIND_MESSAGE",
    "KIND_MEMORY",
    "KIND_ENTITY",
    "RagIndexer",
    "IndexStats",
    "EmbedderProvider",
]
