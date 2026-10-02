"""Append-only audit log substrate (T14.C1 + T14.C2).

AuditRecord captures *who did what, when, on which tenant and target* for three
event classes:
  - admin/config writes  (action prefix "config.")
  - agent send actions   (action prefix "agent.")
  - approval decisions   (action prefix "approval.")
  - secret decrypts      (action prefix "decrypt.")  — closes secret-security.md §9 Tier-1

Records are written through AuditWriter which owns the AuditStore.  Callers never
write directly to the store; they call the writer so the emission point stays thin
and the store implementation is swappable.

Export:
  writer.export(tenant_id)  -> list[dict]   # full ordered record set, JSON-safe
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from automailic.domain import utc_now

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


class AuditRecord(BaseModel):
    """A single immutable audit entry."""

    model_config = ConfigDict(extra="forbid")

    id: str
    tenant_id: str
    actor: str                    # user_id, "agent:<run_id>", "system", etc.
    action: str                   # "config.set", "agent.send", "approval.granted", "decrypt.secret", …
    target: str | None = None     # config key, conversation_id, secret_ref, …
    metadata: dict[str, Any] = Field(default_factory=dict)
    ts: datetime = Field(default_factory=utc_now)


# ---------------------------------------------------------------------------
# Store interface
# ---------------------------------------------------------------------------


class AuditStore:
    """Append-only storage for AuditRecord objects.

    Default implementation is in-memory (for tests and the initial v0 rollout).
    Replace with a backed store (SQLite/Postgres table) for production.
    See ``persistence/audit_store.py`` for the persistent variant.
    """

    def __init__(self) -> None:
        # tenant_id -> ordered list of records (insertion order = audit order)
        self._records: dict[str, list[AuditRecord]] = {}

    def append(self, record: AuditRecord) -> None:
        bucket = self._records.setdefault(record.tenant_id, [])
        bucket.append(record)

    def list_records(
        self,
        tenant_id: str,
        *,
        limit: int | None = None,
    ) -> list[AuditRecord]:
        records = list(self._records.get(tenant_id, []))
        if limit is not None:
            records = records[-limit:]
        return records

    def export(self, tenant_id: str) -> list[dict[str, Any]]:
        """Return all records for *tenant_id* as JSON-safe dicts, oldest first."""
        return [r.model_dump(mode="json") for r in self.list_records(tenant_id)]


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------

_MISSING = object()


def _generate_id() -> str:
    import secrets
    return secrets.token_hex(12)


class AuditWriter:
    """Thin facade over an AuditStore; all emission goes through this."""

    def __init__(self, store: AuditStore) -> None:
        self._store = store

    # --- primary emit method -----------------------------------------------

    def emit(
        self,
        tenant_id: str,
        actor: str,
        action: str,
        *,
        target: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditRecord:
        record = AuditRecord(
            id=_generate_id(),
            tenant_id=tenant_id,
            actor=actor,
            action=action,
            target=target,
            metadata=metadata or {},
        )
        try:
            self._store.append(record)
        except Exception:
            # Audit must never crash the caller — log and swallow.
            logger.exception("AuditWriter: failed to append record action=%s", action)
        return record

    # --- convenience wrappers for the three event classes ------------------

    def config_write(
        self,
        tenant_id: str,
        actor: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> AuditRecord:
        """Emit when a config/admin value is written."""
        return self.emit(
            tenant_id,
            actor,
            "config.set",
            target=key,
            metadata={"scope_type": scope_type, "scope_id": scope_id},
        )

    def agent_send(
        self,
        tenant_id: str,
        run_id: str,
        tool_name: str,
        *,
        conversation_id: str,
        arguments_summary: dict[str, Any] | None = None,
    ) -> AuditRecord:
        """Emit when an agent executes a side-effecting send action."""
        meta: dict[str, Any] = {"conversation_id": conversation_id, "tool_name": tool_name}
        if arguments_summary:
            meta["arguments_summary"] = arguments_summary
        return self.emit(
            tenant_id,
            f"agent:{run_id}",
            "agent.send",
            target=conversation_id,
            metadata=meta,
        )

    def approval_decision(
        self,
        tenant_id: str,
        actor: str,
        decision: str,                   # "granted" | "denied" | "modified"
        *,
        conversation_id: str,
        request_id: str,
    ) -> AuditRecord:
        """Emit when an operator grants/denies/modifies an approval request."""
        return self.emit(
            tenant_id,
            actor,
            f"approval.{decision}",
            target=conversation_id,
            metadata={"request_id": request_id, "conversation_id": conversation_id},
        )

    def secret_decrypt(
        self,
        tenant_id: str,
        secret_ref: str,
        *,
        caller: str = "system",
    ) -> AuditRecord:
        """Emit on every vault decrypt — closes secret-security.md §9 Tier-1 item."""
        return self.emit(
            tenant_id,
            caller,
            "decrypt.secret",
            target=secret_ref,
        )

    # --- export ------------------------------------------------------------

    def export(self, tenant_id: str) -> list[dict[str, Any]]:
        """Return all records for *tenant_id* as JSON-safe dicts, oldest first."""
        return self._store.export(tenant_id)


# ---------------------------------------------------------------------------
# Module-level singleton (process-scoped; tests may swap it via _set_writer)
# ---------------------------------------------------------------------------

_writer: AuditWriter = AuditWriter(AuditStore())


def get_writer() -> AuditWriter:
    """Return the process-level AuditWriter."""
    return _writer


def set_writer(writer: AuditWriter) -> None:
    """Replace the process-level writer — for bootstrap / tests."""
    global _writer
    _writer = writer


# ---------------------------------------------------------------------------
# FastAPI lifespan helper (called by app.py)
# ---------------------------------------------------------------------------


def init_audit(store: AuditStore | None = None) -> AuditWriter:
    """Initialise the module-level writer with *store* (or a fresh in-memory store).

    Call once at application startup (inside the lifespan).
    """
    writer = AuditWriter(store if store is not None else AuditStore())
    set_writer(writer)
    return writer
