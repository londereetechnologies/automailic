"""Delayed mail actions: the program language's ``later: {after: 4h, do: [...]}``.

A step can wait and then act on the message it fired on. ``- copy: Alerts`` plus
``- later: {after: 4h, do: [remove]}`` keeps an alert in the Inbox for four hours and in
Alerts for good. The due actions live in a small SQLite table beside the main database
(``<db>.later.db``), so a restart doesn't lose them, and a background loop in the server
carries them out about once a minute.

Each entry remembers where the message was when the step ran (its provider id, which names
the folder). If the message has left that folder by the time it is due (the user moved or
deleted it), the entry is skipped: the user's own action wins.

A deployment that handed its mail off to another one (docs/migration.md) carries out nothing:
the entries travel in the migration bundle and the new deployment runs them.

Actions, in order (the program parser checks them, see ``program.model.LATER_ACTIONS``):
``copy: <folder>``, ``mark_read``, ``mark_unread``, then at most one of ``move: <folder>``,
``archive``, ``delete`` (to Trash) or ``remove`` (out of this folder only; the driver's
``remove_from_folder`` keeps copies elsewhere, on Gmail too).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from automailic.persistence.connect import connect_sqlite

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS delayed_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    signature TEXT NOT NULL,
    due_at TEXT NOT NULL,
    actions_json TEXT NOT NULL,
    message_id TEXT,
    conversation_id TEXT,
    step TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    created_at TEXT NOT NULL,
    done_at TEXT,
    UNIQUE (tenant_id, mailbox_id, provider_message_id, signature)
);
CREATE INDEX IF NOT EXISTS delayed_actions_due ON delayed_actions (status, due_at);
"""

#: Tries before an entry that keeps failing (mailbox offline, etc.) is given up on.
MAX_ATTEMPTS = 10
#: How often the server looks for due entries.
INTERVAL_SECONDS = 60.0
#: The fields of a pending entry that travel in a migration bundle.
_PORTABLE_FIELDS = (
    "mailbox_id", "provider_message_id", "signature", "due_at", "actions", "message_id", "conversation_id", "step",
)


def delayed_actions_path_for(persistence: Any) -> str:
    """``<db>.later.db`` beside a file-backed SQLite store, else in memory."""
    db_path = getattr(persistence, "_db_path", None)
    if not isinstance(db_path, str) or db_path == ":memory:":
        return ":memory:"
    return str(Path(db_path).with_suffix(".later.db"))


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


class DelayedActionStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self._path = str(path)
        self._lock = threading.Lock()
        self._conn = connect_sqlite(self._path)
        with self._lock, self._conn:
            if self._path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)

    def schedule(
        self,
        tenant_id: str,
        mailbox_id: str,
        provider_message_id: str,
        *,
        signature: str,
        due_at: datetime,
        actions: list[Any],
        message_id: str | None = None,
        conversation_id: str | None = None,
        step: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Add an entry. The same (message, signature) is scheduled once: re-running the
        program on a message never adds a second entry or moves the due time. Returns
        whether a new entry was added."""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """INSERT OR IGNORE INTO delayed_actions
                   (tenant_id, mailbox_id, provider_message_id, signature, due_at, actions_json,
                    message_id, conversation_id, step, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    tenant_id, mailbox_id, provider_message_id, signature, _iso(due_at), json.dumps(actions),
                    message_id, conversation_id, step, _iso(now or datetime.now(UTC)),
                ),
            )
            return cursor.rowcount > 0

    def due_tenants(self, now: datetime) -> list[str]:
        """The tenants with something due."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT tenant_id FROM delayed_actions WHERE status = 'pending' AND due_at <= ?",
                (_iso(now),),
            ).fetchall()
        return [row["tenant_id"] for row in rows]

    def due(self, tenant_id: str, now: datetime, *, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM delayed_actions WHERE tenant_id = ? AND status = 'pending' AND due_at <= ? "
                "ORDER BY due_at LIMIT ?",
                (tenant_id, _iso(now), limit),
            ).fetchall()
        return [_decoded(row) for row in rows]

    def export_pending(self, tenant_id: str) -> list[dict[str, Any]]:
        """What is still waiting, for a migration bundle (every field ``import_pending`` needs)."""
        return [
            {key: entry[key] for key in _PORTABLE_FIELDS}
            for entry in self.list(tenant_id, limit=-1)  # SQLite: a negative limit is no limit
        ]

    def import_pending(
        self, tenant_id: str, entries: list[dict[str, Any]], *, supersede_mailboxes: list[str] | None = None
    ) -> int:
        """Take over the entries another deployment was waiting to run; returns how many were
        new. An entry already known here is left as it is, so importing twice changes nothing.

        ``supersede_mailboxes``: this deployment handed these mailboxes off earlier and is
        taking them back. What it still has waiting for them and the bundle doesn't was
        carried out (or cancelled) by the other deployment, so it is cancelled here."""
        added = 0
        for entry in entries:
            added += self.schedule(
                tenant_id,
                entry["mailbox_id"],
                entry["provider_message_id"],
                signature=entry["signature"],
                due_at=datetime.fromisoformat(entry["due_at"]),
                actions=entry["actions"],
                message_id=entry.get("message_id"),
                conversation_id=entry.get("conversation_id"),
                step=entry.get("step"),
            )
        waiting = {(e["mailbox_id"], e["provider_message_id"], e["signature"]) for e in entries}
        for mailbox_id in supersede_mailboxes or []:
            for mine in self.list(tenant_id, mailbox_id=mailbox_id, limit=-1):
                if (mailbox_id, mine["provider_message_id"], mine["signature"]) not in waiting:
                    self.cancel(tenant_id, mine["id"])
        return added

    def list(
        self, tenant_id: str, *, mailbox_id: str | None = None, status: str | None = "pending", limit: int = 100
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM delayed_actions WHERE tenant_id = ?"
        args: list[Any] = [tenant_id]
        if mailbox_id is not None:
            query += " AND mailbox_id = ?"
            args.append(mailbox_id)
        if status is not None:
            query += " AND status = ?"
            args.append(status)
        query += " ORDER BY due_at LIMIT ?"
        args.append(limit)
        with self._lock:
            return [_decoded(row) for row in self._conn.execute(query, args).fetchall()]

    def cancel(self, tenant_id: str, entry_id: int) -> bool:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE delayed_actions SET status = 'cancelled' WHERE tenant_id = ? AND id = ? AND status = 'pending'",
                (tenant_id, entry_id),
            )
            return cursor.rowcount > 0

    def cancel_matching(self, tenant_id: str, mailbox_id: str, provider_message_id: str, signature: str) -> int:
        """Cancel the pending entry for this message and signature (a plan being undone)."""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE delayed_actions SET status = 'cancelled' WHERE tenant_id = ? AND mailbox_id = ? "
                "AND provider_message_id = ? AND signature = ? AND status = 'pending'",
                (tenant_id, mailbox_id, provider_message_id, signature),
            )
            return cursor.rowcount

    def finish(self, entry: dict[str, Any], *, status: str, result: str, now: datetime) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE delayed_actions SET status = ?, result = ?, done_at = ?, attempts = attempts + 1 WHERE id = ?",
                (status, result[:1000], _iso(now), entry["id"]),
            )

    def retry_later(self, entry: dict[str, Any], *, error: str, now: datetime) -> None:
        attempts = int(entry.get("attempts") or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            self.finish(entry, status="failed", result=error, now=now)
            return
        retry_at = now + timedelta(minutes=min(60, 2 ** (attempts - 1)))  # 1, 2, 4 ... 60 minutes
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE delayed_actions SET attempts = ?, result = ?, due_at = ? WHERE id = ?",
                (attempts, error[:1000], _iso(retry_at), entry["id"]),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _decoded(row: sqlite3.Row) -> dict[str, Any]:
    entry = dict(row)
    entry["actions"] = json.loads(entry.pop("actions_json") or "[]")
    return entry


async def _call(driver: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    method = getattr(driver, name, None)
    if method is None:
        raise RuntimeError(f"this mailbox can't {name.replace('_', ' ')}")
    result = method(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


class DelayedActionService:
    """Schedules and carries out ``later:`` (see the module docstring)."""

    def __init__(
        self,
        store: DelayedActionStore,
        driver_manager: Any,
        *,
        handed_off: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self._store = store
        self._driver_manager = driver_manager
        # Whether a tenant's mail now belongs to another deployment (ingest.contract.get_handoff).
        self._handed_off = handed_off
        # Held while one entry is carried out; see wait_for_entry_in_progress().
        self._carrying_out = asyncio.Lock()

    @property
    def store(self) -> DelayedActionStore:
        return self._store

    async def schedule(
        self,
        tenant_id: str,
        mailbox_id: str,
        provider_message_id: str,
        *,
        after_seconds: int,
        actions: list[Any],
        signature: str,
        message_id: str | None = None,
        conversation_id: str | None = None,
        step: str | None = None,
        now: datetime | None = None,
    ) -> datetime:
        now = now or datetime.now(UTC)
        due_at = now + timedelta(seconds=after_seconds)
        await asyncio.to_thread(
            self._store.schedule,
            tenant_id,
            mailbox_id,
            provider_message_id,
            signature=signature,
            due_at=due_at,
            actions=actions,
            message_id=message_id,
            conversation_id=conversation_id,
            step=step,
            now=now,
        )
        return due_at

    async def run_due(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Carry out every entry that is due. Returns each with its ``result``. Entries of a
        tenant that handed its mail off stay pending, untouched."""
        now = now or datetime.now(UTC)
        done: list[dict[str, Any]] = []
        for tenant_id in await asyncio.to_thread(self._store.due_tenants, now):
            for entry in await asyncio.to_thread(self._store.due, tenant_id, now):
                async with self._carrying_out:
                    # Asked before every entry: the handoff can come in the middle of a pass.
                    if self._handed_off is not None and await self._handed_off(tenant_id):
                        break
                    try:
                        result = await self._carry_out(entry)
                        await asyncio.to_thread(self._store.finish, entry, status="done", result=result, now=now)
                        done.append({**entry, "status": "done", "result": result})
                    except Exception as exc:  # noqa: BLE001 - one mailbox's trouble must not stop the rest
                        logger.warning(
                            "later: %s on %s failed (%s); will retry", entry["actions"], entry["provider_message_id"], exc
                        )
                        await asyncio.to_thread(self._store.retry_later, entry, error=str(exc), now=now)
        return done

    async def wait_for_entry_in_progress(self) -> None:
        """Return once no entry is being carried out. After the handoff marker is set and this
        returns, nothing more runs here and the pending entries are final."""
        async with self._carrying_out:
            pass

    async def _carry_out(self, entry: dict[str, Any]) -> str:
        mailbox_id, message = entry["mailbox_id"], entry["provider_message_id"]
        driver = await self._driver_manager.get_driver(entry["tenant_id"], mailbox_id)
        if not await _call(driver, "has_message", mailbox_id, message):
            return "skipped: the message already left that folder"
        results: list[str] = []
        for action in entry["actions"]:
            verb, arg = next(iter(action.items())) if isinstance(action, dict) else (action, None)
            if verb == "copy":
                await _call(driver, "copy_message", mailbox_id, message, arg)
                results.append(f"copied to {arg}")
            elif verb in ("mark_read", "mark_unread"):
                await _call(driver, "set_flags_bulk", mailbox_id, [message], {"read": verb == "mark_read"})
                results.append("marked read" if verb == "mark_read" else "marked unread")
            elif verb == "move":
                await _call(driver, "move_message", mailbox_id, message, arg)
                results.append(f"moved to {arg}")
            elif verb == "archive":
                await _call(driver, "archive_message", mailbox_id, message)
                results.append("archived")
            elif verb == "delete":
                await _call(driver, "delete_message", mailbox_id, message)
                results.append("deleted (to Trash)")
            elif verb == "remove":
                outcome = await _call(driver, "remove_from_folder", mailbox_id, message)
                results.append(f"removed from its folder ({outcome})")
            else:
                raise RuntimeError(f"unknown later action {verb!r}")
        return "; ".join(results)

    async def run_forever(self, interval: float = INTERVAL_SECONDS) -> None:
        while True:
            try:
                await self.run_due()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("later: pass failed")
            await asyncio.sleep(interval)


# --------------------------------------------------------------------------- agent tool


async def register_delayed_action_tools(
    tool_registry: Any, tenant_id: str, service: DelayedActionService, mailbox_resolver: Any, *, persist: bool = False
) -> None:
    """``program.scheduled``: what programs' ``later:`` actions are waiting to do, and what
    they did. Skill-gated with the other program.* tools (builtin.automation_rules)."""
    from pydantic import Field  # noqa: PLC0415

    from automailic.tool_framework import (  # noqa: PLC0415
        SKILL_GATED_TAG,
        ToolCategory,
        ToolDefinition,
        ToolExecutionContext,
        ToolSource,
    )
    from automailic.tool_schema import ToolInput  # noqa: PLC0415

    class ScheduledInput(ToolInput):
        status: str = Field(
            default="pending", description="pending (waiting), done, failed, cancelled, or all."
        )
        limit: int = Field(default=50, ge=1, le=200)

    async def scheduled(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        mailbox = await mailbox_resolver.resolve_mailbox(context)
        status = args.get("status") or "pending"
        rows = await asyncio.to_thread(
            service.store.list,
            context.tenant_id,
            mailbox_id=mailbox.id,
            status=None if status == "all" else status,
            limit=int(args.get("limit") or 50),
        )
        return {
            "mailbox_id": mailbox.id,
            "entries": [
                {
                    key: row.get(key)
                    for key in ("id", "step", "provider_message_id", "message_id", "due_at", "actions", "status", "result", "attempts", "done_at")
                }
                for row in rows
            ],
        }

    await tool_registry.register_tool(
        ToolDefinition(
            id="builtin_program_scheduled",
            tenant_id=tenant_id,
            name="program.scheduled",
            description=(
                "What the programs' `later:` actions are waiting to do (status pending: which message, "
                "which step, when, what) or have done (done / failed / cancelled, with the result). Use "
                "it to check a pipeline that waits, e.g. after adding `- later: {after: 4h, do: [remove]}`. "
                "Read-only."
            ),
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
            tags=[SKILL_GATED_TAG],
            requires=["mailbox"],
            side_effects=False,
        ),
        scheduled,
        input_model=ScheduledInput,
        persist=persist,
    )
