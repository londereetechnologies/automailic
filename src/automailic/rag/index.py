"""Vector index for the RAG layer (Domain 09 / T09.2).

The ``VectorIndex`` is the store retrieval reads from. One index serves the unified
corpus discriminated by two dimensions (``docs/rag-and-memory.md`` §1):

- ``kind``        — ``message | memory | entity``
- ``source_type`` — within messages: ``email | agent_message | tool_call``

``query`` applies the *same* metadata filters ``search.query`` exposes (mailbox / folder
/ tag / date / conversation / org-domain) as a pre-filter, then ranks by vector
similarity and **aggregates chunk hits to the best per document**.

This module ships a :class:`SqliteVectorIndex` that does **exact cosine** — correct
semantics over a bounded corpus, with no native dependency. The pgvector / sqlite-vec
ANN backends are a performance swap behind the *same* protocol (they change retrieval
speed, not results), added when the Postgres path lands.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

# Corpus discriminators (kept as plain strings so user skills can extend source_type
# without a platform enum change — substrate, not application).
KIND_MESSAGE = "message"
KIND_MEMORY = "memory"
KIND_ENTITY = "entity"


@dataclass(frozen=True)
class IndexItem:
    """One embedded chunk to upsert. ``doc_id`` is the parent record (message/memory)
    id; ``chunk_id`` is unique per chunk (``f"{doc_id}#{n}"``)."""

    tenant_id: str
    doc_id: str
    chunk_id: str
    kind: str
    source_type: str
    model_id: str
    embedding: list[float]
    text: str
    conversation_id: str | None = None
    mailbox_id: str | None = None
    # Two-level participant scope (design §4.5 / US-CRL): exact address (the individual)
    # and domain (the org, matched via a wildcard at the tool surface).
    from_address: str | None = None
    from_domain: str | None = None
    date: datetime | None = None
    folders: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class VectorHit:
    doc_id: str
    chunk_id: str
    kind: str
    source_type: str
    conversation_id: str | None
    score: float
    text: str


@runtime_checkable
class VectorIndex(Protocol):
    async def upsert(self, items: Sequence[IndexItem]) -> None: ...

    async def query(
        self,
        tenant_id: str,
        vector: Sequence[float],
        *,
        k: int = 10,
        kinds: Sequence[str] | None = None,
        source_types: Sequence[str] | None = None,
        mailbox_ids: Sequence[str] | None = None,
        folders: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        conversation_ids: Sequence[str] | None = None,
        from_address: str | None = None,
        from_domain: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        model_id: str | None = None,
    ) -> list[VectorHit]: ...

    async def delete(self, tenant_id: str, doc_ids: Sequence[str]) -> None: ...

    async def count(self, tenant_id: str, *, kind: str | None = None) -> int: ...

    async def existing_doc_ids(self, tenant_id: str, *, model_id: str | None = None) -> set[str]: ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS message_embeddings (
    tenant_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_type TEXT NOT NULL,
    conversation_id TEXT,
    mailbox_id TEXT,
    from_address TEXT,
    from_domain TEXT,
    model_id TEXT NOT NULL,
    dim INTEGER NOT NULL,
    embedding TEXT NOT NULL,
    text TEXT NOT NULL,
    date TEXT,
    folders TEXT NOT NULL,
    tags TEXT NOT NULL,
    PRIMARY KEY (tenant_id, chunk_id)
);
CREATE INDEX IF NOT EXISTS idx_embeddings_kind
    ON message_embeddings (tenant_id, kind, source_type);
CREATE INDEX IF NOT EXISTS idx_embeddings_conversation
    ON message_embeddings (tenant_id, conversation_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_participant
    ON message_embeddings (tenant_id, from_domain, from_address);
CREATE INDEX IF NOT EXISTS idx_embeddings_doc
    ON message_embeddings (tenant_id, doc_id);
"""


class SqliteVectorIndex:
    """SQLite-backed exact-cosine vector index. Self-contained (own connection + table);
    pass the same DB path as the persistence driver to co-locate, or a separate file."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(self._db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.executescript(_SCHEMA)
        self._connection.commit()

    def close(self) -> None:
        self._connection.close()

    async def upsert(self, items: Sequence[IndexItem]) -> None:
        rows = [self._row(item) for item in items]
        if not rows:
            return
        columns = list(rows[0].keys())
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{c}=excluded.{c}" for c in columns if c not in {"tenant_id", "chunk_id"})
        sql = (
            f"INSERT INTO message_embeddings ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT (tenant_id, chunk_id) DO UPDATE SET {updates}"
        )
        with self._lock:
            self._connection.executemany(sql, [tuple(r.values()) for r in rows])
            self._connection.commit()

    async def query(
        self,
        tenant_id: str,
        vector: Sequence[float],
        *,
        k: int = 10,
        kinds: Sequence[str] | None = None,
        source_types: Sequence[str] | None = None,
        mailbox_ids: Sequence[str] | None = None,
        folders: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        conversation_ids: Sequence[str] | None = None,
        from_address: str | None = None,
        from_domain: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        model_id: str | None = None,
    ) -> list[VectorHit]:
        clauses = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        for column, values in (
            ("kind", kinds),
            ("source_type", source_types),
            ("mailbox_id", mailbox_ids),
            ("conversation_id", conversation_ids),
        ):
            if values:
                clauses.append(f"{column} IN ({', '.join('?' for _ in values)})")
                params.extend(values)
        if from_address:
            clauses.append("from_address = ?")
            params.append(from_address)
        if from_domain:
            clauses.append("from_domain = ?")
            params.append(from_domain)
        if model_id:
            clauses.append("model_id = ?")
            params.append(model_id)
        sql = f"SELECT * FROM message_embeddings WHERE {' AND '.join(clauses)}"
        with self._lock:
            rows = self._connection.execute(sql, tuple(params)).fetchall()

        query_vec = [float(v) for v in vector]
        folder_set = {f.lower() for f in folders} if folders else None
        tag_set = {t.lower() for t in tags} if tags else None
        # Best chunk per document (chunk-aggregation).
        best: dict[str, VectorHit] = {}
        for row in rows:
            row_date = _parse_iso(row["date"])
            if since is not None and (row_date is None or row_date < since):
                continue
            if until is not None and (row_date is None or row_date > until):
                continue
            if folder_set is not None and not (folder_set & {f.lower() for f in json.loads(row["folders"])}):
                continue
            if tag_set is not None and not (tag_set & {t.lower() for t in json.loads(row["tags"])}):
                continue
            score = _cosine(query_vec, json.loads(row["embedding"]))
            existing = best.get(row["doc_id"])
            if existing is None or score > existing.score:
                best[row["doc_id"]] = VectorHit(
                    doc_id=row["doc_id"],
                    chunk_id=row["chunk_id"],
                    kind=row["kind"],
                    source_type=row["source_type"],
                    conversation_id=row["conversation_id"],
                    score=score,
                    text=row["text"],
                )
        hits = sorted(best.values(), key=lambda h: h.score, reverse=True)
        return hits[: max(k, 0)]

    async def delete(self, tenant_id: str, doc_ids: Sequence[str]) -> None:
        ids = list(doc_ids)
        if not ids:
            return
        sql = f"DELETE FROM message_embeddings WHERE tenant_id = ? AND doc_id IN ({', '.join('?' for _ in ids)})"
        with self._lock:
            self._connection.execute(sql, (tenant_id, *ids))
            self._connection.commit()

    async def count(self, tenant_id: str, *, kind: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM message_embeddings WHERE tenant_id = ?"
        params: list[object] = [tenant_id]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        with self._lock:
            return int(self._connection.execute(sql, tuple(params)).fetchone()["n"])

    async def existing_doc_ids(self, tenant_id: str, *, model_id: str | None = None) -> set[str]:
        """Distinct ``doc_id``s already indexed (optionally at a given model) — lets
        reconcile skip what's current and index only the gap."""
        sql = "SELECT DISTINCT doc_id FROM message_embeddings WHERE tenant_id = ?"
        params: list[object] = [tenant_id]
        if model_id:
            sql += " AND model_id = ?"
            params.append(model_id)
        with self._lock:
            return {row["doc_id"] for row in self._connection.execute(sql, tuple(params)).fetchall()}

    def _row(self, item: IndexItem) -> dict[str, object]:
        return {
            "tenant_id": item.tenant_id,
            "chunk_id": item.chunk_id,
            "doc_id": item.doc_id,
            "kind": item.kind,
            "source_type": item.source_type,
            "conversation_id": item.conversation_id,
            "mailbox_id": item.mailbox_id,
            "from_address": item.from_address,
            "from_domain": item.from_domain,
            "model_id": item.model_id,
            "dim": len(item.embedding),
            "embedding": json.dumps([float(v) for v in item.embedding]),
            "text": item.text,
            "date": item.date.isoformat() if item.date is not None else None,
            "folders": json.dumps(list(item.folders)),
            "tags": json.dumps(list(item.tags)),
        }


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None
