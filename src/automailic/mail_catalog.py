"""The mail catalog: one header row for every message in a mailbox's folders.

The local message store only holds what was ingested (live mail plus a few hundred
backfilled messages), so it can't answer questions about a whole mailbox: how many unread
messages there are, who sent them, which senders offer unsubscribe. The catalog can. It is
built from a headers-only scan of each folder (``scan_folder_headers`` on drivers that have
one, a paged listing otherwise) and stored in a sibling ``*.catalog.db`` beside the main
SQLite store, the same way the RAG index is.

A refresh replaces a folder's rows with what the server has now, so moved and deleted mail
drops out. The catalog stores only headers (sender, subject, date, read state, list
headers), never bodies. Email-derived fields are untrusted text: tools that show them to a
model label them as such.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Drivers without a bulk header scan are listed page by page, up to this many per folder.
FALLBACK_SCAN_LIMIT = 2000
_FALLBACK_PAGE_SIZE = 200
# New messages' headers are fetched this many per driver call. Each call holds the
# mailbox connection, so chunks let listing and the mail watcher run in between.
HEADER_SCAN_CHUNK = 2000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_messages (
    tenant_id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    from_address TEXT NOT NULL,
    from_domain TEXT NOT NULL,
    from_name TEXT,
    subject TEXT NOT NULL,
    date TEXT,
    read INTEGER NOT NULL,
    list_unsubscribe TEXT,
    one_click INTEGER NOT NULL,
    list_id TEXT,
    uid INTEGER,
    PRIMARY KEY (tenant_id, mailbox_id, provider_message_id)
);
CREATE INDEX IF NOT EXISTS idx_catalog_uid ON catalog_messages (tenant_id, mailbox_id, folder, uid);
CREATE INDEX IF NOT EXISTS idx_catalog_folder ON catalog_messages (tenant_id, mailbox_id, folder, date);
CREATE INDEX IF NOT EXISTS idx_catalog_sender ON catalog_messages (tenant_id, mailbox_id, from_address);
CREATE INDEX IF NOT EXISTS idx_catalog_domain ON catalog_messages (tenant_id, mailbox_id, from_domain);
CREATE TABLE IF NOT EXISTS catalog_folders (
    tenant_id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    message_count INTEGER NOT NULL,
    complete INTEGER NOT NULL,
    uidvalidity TEXT,
    PRIMARY KEY (tenant_id, mailbox_id, folder)
);
"""


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[1].lower() if "@" in address else ""


def _uid_of(provider_message_id: str) -> int | None:
    """The IMAP UID in a ``folder:uid`` provider id; None for other providers' ids."""
    tail = provider_message_id.rsplit(":", 1)[-1]
    return int(tail) if ":" in provider_message_id and tail.isdigit() else None


def _record(tenant_id: str, mailbox_id: str, folder: str, row: dict[str, Any]) -> tuple[Any, ...]:
    provider_message_id = str(row["provider_message_id"])
    address = str(row.get("from_address") or "").lower()
    return (
        tenant_id,
        mailbox_id,
        folder,
        provider_message_id,
        address,
        _domain(address),
        row.get("from_name"),
        str(row.get("subject") or ""),
        row.get("date"),
        1 if row.get("read") else 0,
        row.get("list_unsubscribe"),
        1 if row.get("list_unsubscribe_post") else 0,
        row.get("list_id"),
        _uid_of(provider_message_id),
    )


_INSERT = "INSERT OR REPLACE INTO catalog_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"


class MailCatalog:
    """The catalog's SQLite store. Thread-safe; callers on the event loop go through
    :class:`MailCatalogService`, which runs these in a worker thread."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._path = str(path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            if self._path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(catalog_messages)")}
            if columns and "uid" not in columns:
                # A catalog from before incremental refresh: it is only a cache of the
                # mailbox, so rebuild it rather than migrate.
                self._conn.executescript("DROP TABLE catalog_messages; DROP TABLE IF EXISTS catalog_folders;")
            self._conn.executescript(_SCHEMA)

    def replace_folder(
        self,
        tenant_id: str,
        mailbox_id: str,
        folder: str,
        rows: list[dict[str, Any]],
        *,
        complete: bool = True,
        scanned_at: datetime | None = None,
    ) -> int:
        """Make the catalog's copy of ``folder`` exactly ``rows``, in one transaction."""
        stamp = (scanned_at or datetime.now(timezone.utc)).isoformat()
        records = [_record(tenant_id, mailbox_id, folder, row) for row in rows]
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM catalog_messages WHERE tenant_id = ? AND mailbox_id = ? AND folder = ?",
                (tenant_id, mailbox_id, folder),
            )
            self._conn.executemany(_INSERT, records)
            self._conn.execute(
                "INSERT OR REPLACE INTO catalog_folders VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, mailbox_id, folder, stamp, len(records), 1 if complete else 0, None),
            )
        return len(records)

    def folder_state(self, tenant_id: str, mailbox_id: str, folder: str) -> tuple[bool, str | None, dict[int, bool]]:
        """``(scanned_before, uidvalidity, {uid: read})`` for an incremental refresh."""
        with self._lock:
            folder_row = self._conn.execute(
                "SELECT uidvalidity FROM catalog_folders WHERE tenant_id = ? AND mailbox_id = ? AND folder = ?",
                (tenant_id, mailbox_id, folder),
            ).fetchone()
            known = {
                int(row[0]): bool(row[1])
                for row in self._conn.execute(
                    "SELECT uid, read FROM catalog_messages "
                    "WHERE tenant_id = ? AND mailbox_id = ? AND folder = ? AND uid IS NOT NULL",
                    (tenant_id, mailbox_id, folder),
                )
            }
        if folder_row is None:
            return False, None, known
        return True, folder_row[0], known

    def apply_folder_delta(
        self,
        tenant_id: str,
        mailbox_id: str,
        folder: str,
        *,
        clear: bool,
        removed: list[int],
        read_changes: dict[int, bool],
        uidvalidity: str | None,
    ) -> None:
        """Drop messages that left the folder and update read states, in one transaction."""
        where = "tenant_id = ? AND mailbox_id = ? AND folder = ?"
        key = (tenant_id, mailbox_id, folder)
        with self._lock, self._conn:
            if clear:
                self._conn.execute(f"DELETE FROM catalog_messages WHERE {where}", key)
            else:
                self._conn.executemany(
                    f"DELETE FROM catalog_messages WHERE {where} AND uid = ?", [(*key, uid) for uid in removed]
                )
                self._conn.executemany(
                    f"UPDATE catalog_messages SET read = ? WHERE {where} AND uid = ?",
                    [(1 if read else 0, *key, uid) for uid, read in read_changes.items()],
                )
            self._conn.execute(
                "INSERT INTO catalog_folders VALUES (?, ?, ?, ?, 0, 0, ?) "
                "ON CONFLICT (tenant_id, mailbox_id, folder) DO UPDATE SET uidvalidity = excluded.uidvalidity, complete = 0",
                (*key, datetime.now(timezone.utc).isoformat(), uidvalidity),
            )

    def add_rows(self, tenant_id: str, mailbox_id: str, folder: str, rows: list[dict[str, Any]]) -> None:
        with self._lock, self._conn:
            self._conn.executemany(_INSERT, [_record(tenant_id, mailbox_id, folder, row) for row in rows])

    def finish_folder(self, tenant_id: str, mailbox_id: str, folder: str, *, scanned_at: datetime) -> int:
        with self._lock, self._conn:
            (count,) = self._conn.execute(
                "SELECT COUNT(*) FROM catalog_messages WHERE tenant_id = ? AND mailbox_id = ? AND folder = ?",
                (tenant_id, mailbox_id, folder),
            ).fetchone()
            self._conn.execute(
                "UPDATE catalog_folders SET scanned_at = ?, message_count = ?, complete = 1 "
                "WHERE tenant_id = ? AND mailbox_id = ? AND folder = ?",
                (scanned_at.isoformat(), count, tenant_id, mailbox_id, folder),
            )
        return int(count)

    def summary(self, tenant_id: str, mailbox_id: str) -> dict[str, Any]:
        """Totals per scanned folder and overall: messages, unread, distinct senders and
        how many messages carry a List-Unsubscribe header."""
        with self._lock:
            folders = [
                dict(row)
                for row in self._conn.execute(
                    """
                    SELECT f.folder, f.scanned_at, f.complete,
                           COUNT(m.provider_message_id) AS total,
                           COALESCE(SUM(1 - m.read), 0) AS unread,
                           COUNT(DISTINCT m.from_address) AS senders,
                           COALESCE(SUM(m.list_unsubscribe IS NOT NULL), 0) AS with_unsubscribe
                    FROM catalog_folders f
                    LEFT JOIN catalog_messages m
                      ON m.tenant_id = f.tenant_id AND m.mailbox_id = f.mailbox_id AND m.folder = f.folder
                    WHERE f.tenant_id = ? AND f.mailbox_id = ?
                    GROUP BY f.folder ORDER BY f.folder
                    """,
                    (tenant_id, mailbox_id),
                )
            ]
            totals = self._conn.execute(
                """
                SELECT COUNT(*) AS total, COALESCE(SUM(1 - read), 0) AS unread,
                       COUNT(DISTINCT from_address) AS senders,
                       COALESCE(SUM(list_unsubscribe IS NOT NULL), 0) AS with_unsubscribe
                FROM catalog_messages WHERE tenant_id = ? AND mailbox_id = ?
                """,
                (tenant_id, mailbox_id),
            ).fetchone()
        for folder in folders:
            folder["complete"] = bool(folder["complete"])
        return {"mailbox_id": mailbox_id, **dict(totals), "folders": folders}

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class MailCatalogService:
    """Refreshes the catalog from the mailbox and answers questions about it."""

    def __init__(self, catalog: MailCatalog, driver_manager: Any) -> None:
        self._catalog = catalog
        self._driver_manager = driver_manager
        self._refresh_locks: dict[tuple[str, str], asyncio.Lock] = {}

    @property
    def catalog(self) -> MailCatalog:
        return self._catalog

    async def refresh(
        self, tenant_id: str, mailbox_id: str, folders: list[str] | None = None
    ) -> dict[str, Any]:
        """Rescan ``folders`` (default: the inbox) and return the catalog summary. One
        refresh per mailbox at a time; a second caller waits for the first and rescans."""
        lock = self._refresh_locks.setdefault((tenant_id, mailbox_id), asyncio.Lock())
        async with lock:
            driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
            scanned: list[dict[str, Any]] = []
            for folder in folders or ["INBOX"]:
                started = datetime.now(timezone.utc)
                try:
                    uid_state = driver.folder_uid_state
                except AttributeError:
                    uid_state = None
                if uid_state is not None:
                    report = await self._refresh_incremental(tenant_id, mailbox_id, driver, folder, started)
                else:
                    rows, complete = await self._scan(driver, mailbox_id, folder)
                    count = await asyncio.to_thread(
                        self._catalog.replace_folder,
                        tenant_id,
                        mailbox_id,
                        folder,
                        rows,
                        complete=complete,
                        scanned_at=started,
                    )
                    report = {"folder": folder, "messages": count, "complete": complete, "mode": "full"}
                report["seconds"] = round((datetime.now(timezone.utc) - started).total_seconds(), 1)
                logger.info("mail catalog: %s/%s %s", tenant_id, mailbox_id, report)
                scanned.append(report)
        summary = await self.summary(tenant_id, mailbox_id)
        summary["scanned"] = scanned
        return summary

    async def summary(self, tenant_id: str, mailbox_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._catalog.summary, tenant_id, mailbox_id)

    async def _refresh_incremental(
        self, tenant_id: str, mailbox_id: str, driver: Any, folder: str, started: datetime
    ) -> dict[str, Any]:
        """Flags-only pass for every message, then headers only for UIDs the catalog hasn't
        seen. A changed UIDVALIDITY (the server renumbered the folder) means a full rescan."""
        state = await _maybe_await(driver.folder_uid_state(mailbox_id, folder))
        server = {int(uid): bool(read) for uid, read in state.get("messages", [])}
        validity = state.get("uidvalidity")
        scanned_before, stored_validity, known = await asyncio.to_thread(
            self._catalog.folder_state, tenant_id, mailbox_id, folder
        )
        full = not scanned_before or (validity is not None and stored_validity is not None and validity != stored_validity)
        if full:
            known = {}
        removed = [uid for uid in known if uid not in server]
        read_changes = {uid: read for uid, read in server.items() if uid in known and known[uid] != read}
        new = sorted((uid for uid in server if uid not in known), reverse=True)
        await asyncio.to_thread(
            self._catalog.apply_folder_delta,
            tenant_id,
            mailbox_id,
            folder,
            clear=full,
            removed=removed,
            read_changes=read_changes,
            uidvalidity=validity,
        )
        for start in range(0, len(new), HEADER_SCAN_CHUNK):
            chunk = new[start : start + HEADER_SCAN_CHUNK]
            rows = await _maybe_await(driver.scan_folder_headers(mailbox_id, folder, uids=chunk))
            await asyncio.to_thread(self._catalog.add_rows, tenant_id, mailbox_id, folder, list(rows))
        count = await asyncio.to_thread(self._catalog.finish_folder, tenant_id, mailbox_id, folder, scanned_at=started)
        return {
            "folder": folder,
            "messages": count,
            "complete": True,
            "mode": "full" if full else "incremental",
            "added": len(new),
            "removed": len(removed),
            "read_changed": len(read_changes),
        }

    async def _scan(self, driver: Any, mailbox_id: str, folder: str) -> tuple[list[dict[str, Any]], bool]:
        try:
            scan = driver.scan_folder_headers
        except AttributeError:
            scan = None
        if scan is not None:
            return list(await _maybe_await(scan(mailbox_id, folder))), True
        return await self._scan_by_listing(driver, mailbox_id, folder)

    async def _scan_by_listing(self, driver: Any, mailbox_id: str, folder: str) -> tuple[list[dict[str, Any]], bool]:
        """Fallback for drivers without a bulk header scan: page through the listing (no
        list headers, so no unsubscribe information), up to FALLBACK_SCAN_LIMIT."""
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        paged = hasattr(driver, "list_messages_page")
        while len(rows) < FALLBACK_SCAN_LIMIT:
            if paged:
                items, cursor = await _maybe_await(
                    driver.list_messages_page(mailbox_id, folder=folder, page_cursor=cursor, page_size=_FALLBACK_PAGE_SIZE)
                )
            else:
                items = await _maybe_await(driver.list_messages(mailbox_id, folder=folder, page_size=FALLBACK_SCAN_LIMIT))
                cursor = None
            for item in items:
                rows.append(
                    {
                        "provider_message_id": item.provider_message_id,
                        "from_address": item.from_address,
                        "from_name": item.from_name,
                        "subject": item.subject,
                        "date": item.date.isoformat() if item.date else None,
                        "read": bool((item.flags or {}).get("read")),
                    }
                )
            if not cursor or not items:
                return rows[:FALLBACK_SCAN_LIMIT], True
        return rows[:FALLBACK_SCAN_LIMIT], False


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def catalog_path_for(persistence: Any) -> str:
    """``<db>.catalog.db`` beside a file-backed SQLite store, else in memory."""
    db_path = getattr(persistence, "_db_path", None)
    if not isinstance(db_path, str) or db_path == ":memory:":
        return ":memory:"
    return str(Path(db_path).with_suffix(".catalog.db"))
