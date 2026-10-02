"""SQLite-backed AuditStore for production use (T14.C1).

Provides an append-only ``audit_records`` table.  Reads are ordered by
``rowid`` (insertion order) so the audit trail is strictly sequential with no
clock-skew hazard.

Usage::

    from automailic.persistence.audit_store import SQLiteAuditStore
    from automailic.audit import AuditWriter, init_audit

    store = SQLiteAuditStore(db_path)
    writer = init_audit(store)

The in-memory default in ``automailic.audit.AuditStore`` is sufficient for tests
and local-mode; swap to this class at bootstrap for persistent deployments.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from threading import RLock
from typing import Any

from automailic.audit import AuditRecord, AuditStore


class SQLiteAuditStore(AuditStore):
    """Append-only SQLite-backed audit store.

    The table is **insert-only** from application code — no UPDATE or DELETE is
    issued, which makes it a faithful append-only log at the SQL level.  Row
    deletion would require direct DB access (deliberate operational escalation).
    """

    def __init__(self, db_path: str | Path) -> None:
        super().__init__()
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._lock = RLock()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_records (
                    rowid     INTEGER PRIMARY KEY AUTOINCREMENT,
                    id        TEXT    NOT NULL UNIQUE,
                    tenant_id TEXT    NOT NULL,
                    actor     TEXT    NOT NULL,
                    action    TEXT    NOT NULL,
                    target    TEXT,
                    metadata  TEXT    NOT NULL DEFAULT '{}',
                    ts        TEXT    NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_audit_tenant ON audit_records (tenant_id, rowid)"
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # AuditStore interface
    # ------------------------------------------------------------------

    def append(self, record: AuditRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_records (id, tenant_id, actor, action, target, metadata, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.tenant_id,
                    record.actor,
                    record.action,
                    record.target,
                    json.dumps(record.metadata),
                    record.ts.isoformat(),
                ),
            )
            self._conn.commit()

    def list_records(
        self,
        tenant_id: str,
        *,
        limit: int | None = None,
    ) -> list[AuditRecord]:
        with self._lock:
            if limit is not None:
                rows = self._conn.execute(
                    """
                    SELECT id, tenant_id, actor, action, target, metadata, ts
                    FROM audit_records
                    WHERE tenant_id = ?
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (tenant_id, limit),
                ).fetchall()
                # Re-reverse so result is oldest-first
                rows = list(reversed(rows))
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, tenant_id, actor, action, target, metadata, ts
                    FROM audit_records
                    WHERE tenant_id = ?
                    ORDER BY rowid ASC
                    """,
                    (tenant_id,),
                ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def export(self, tenant_id: str) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in self.list_records(tenant_id)]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _row_to_record(self, row: sqlite3.Row) -> AuditRecord:
        from datetime import datetime, timezone

        ts_raw = row["ts"]
        # Parse ISO format; attach UTC if naive.
        ts = datetime.fromisoformat(ts_raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return AuditRecord(
            id=row["id"],
            tenant_id=row["tenant_id"],
            actor=row["actor"],
            action=row["action"],
            target=row["target"],
            metadata=json.loads(row["metadata"]),
            ts=ts,
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
