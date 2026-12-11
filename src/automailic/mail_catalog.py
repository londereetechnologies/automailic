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
import json
import logging
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from automailic.drivers.common import parse_from_header

logger = logging.getLogger(__name__)

# Drivers without a bulk header scan are listed page by page, up to this many per folder.
FALLBACK_SCAN_LIMIT = 2000
_FALLBACK_PAGE_SIZE = 200
# New messages' headers are fetched this many per driver call. Each call holds the
# mailbox connection, so chunks let listing and the mail watcher run in between.
HEADER_SCAN_CHUNK = 2000
# Stats and selections refresh a folder (incrementally) when its scan is older than this.
FRESH_SECONDS = 600.0
# The background sync checks the inbox and recently viewed folders this often (a STATUS
# each when nothing changed), and keeps a viewed folder in it this long.
SYNC_SECONDS = 20.0
VIEWED_SECONDS = 900.0
# Without CONDSTORE, flag changes made elsewhere are picked up by a full pass this often.
FLAG_PASS_SECONDS = 300.0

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
    flagged INTEGER NOT NULL DEFAULT 0,
    received REAL,
    message_id TEXT,
    PRIMARY KEY (tenant_id, mailbox_id, provider_message_id)
);
CREATE INDEX IF NOT EXISTS idx_catalog_uid ON catalog_messages (tenant_id, mailbox_id, folder, uid);
CREATE INDEX IF NOT EXISTS idx_catalog_folder ON catalog_messages (tenant_id, mailbox_id, folder, date);
CREATE INDEX IF NOT EXISTS idx_catalog_sender ON catalog_messages (tenant_id, mailbox_id, from_address);
CREATE INDEX IF NOT EXISTS idx_catalog_domain ON catalog_messages (tenant_id, mailbox_id, from_domain);
CREATE TABLE IF NOT EXISTS catalog_selections (
    tenant_id TEXT NOT NULL,
    id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    name TEXT NOT NULL,
    filter_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, id)
);
CREATE TABLE IF NOT EXISTS catalog_selection_members (
    tenant_id TEXT NOT NULL,
    selection_id TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    PRIMARY KEY (tenant_id, selection_id, provider_message_id)
);
CREATE TABLE IF NOT EXISTS catalog_batches (
    tenant_id TEXT NOT NULL,
    id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    selection_id TEXT,
    action TEXT NOT NULL,
    target TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    report_json TEXT,
    PRIMARY KEY (tenant_id, id)
);
CREATE TABLE IF NOT EXISTS catalog_batch_items (
    tenant_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    new_provider_message_id TEXT,
    prior_json TEXT,
    PRIMARY KEY (tenant_id, batch_id, provider_message_id)
);
CREATE TABLE IF NOT EXISTS catalog_plans (
    tenant_id TEXT NOT NULL,
    id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    name TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    report_json TEXT,
    PRIMARY KEY (tenant_id, id)
);
CREATE TABLE IF NOT EXISTS catalog_previews (
    tenant_id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    message_key TEXT NOT NULL,
    snippet TEXT,
    attachment_count INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, mailbox_id, message_key)
);
CREATE TABLE IF NOT EXISTS catalog_folders (
    tenant_id TEXT NOT NULL,
    mailbox_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    message_count INTEGER NOT NULL,
    complete INTEGER NOT NULL,
    uidvalidity TEXT,
    status_json TEXT,
    synced_at TEXT,
    PRIMARY KEY (tenant_id, mailbox_id, folder)
);
"""

# Columns added after the first release, added in place (a rebuild rescans every folder).
_ADDED_COLUMNS = (
    ("catalog_messages", "flagged", "INTEGER NOT NULL DEFAULT 0"),
    ("catalog_messages", "received", "REAL"),
    ("catalog_messages", "message_id", "TEXT"),
    ("catalog_folders", "status_json", "TEXT"),
    ("catalog_folders", "synced_at", "TEXT"),
)
_LATE_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_catalog_received ON catalog_messages (tenant_id, mailbox_id, folder, received);
"""

# Folder list orders, and the read/flag filters, for pages served from the catalog.
_PAGE_ORDER = {
    "date_desc": "COALESCE(received, 0) DESC, uid DESC",
    "date_asc": "COALESCE(received, 0) ASC, uid ASC",
    "unread_first": "read ASC, COALESCE(received, 0) DESC, uid DESC",
    "flagged_first": "flagged DESC, COALESCE(received, 0) DESC, uid DESC",
}
_PAGE_SHOW = {"unread": "read = 0", "read": "read = 1", "flagged": "flagged = 1", "unflagged": "flagged = 0"}


def _flag_values(state: Any) -> tuple[int, int | None, float | None]:
    """(read, flagged, received) for an UPDATE, from a state tuple or a bare read bool."""
    if isinstance(state, (list, tuple)):
        flagged = state[1] if len(state) > 1 else None
        received = state[2] if len(state) > 2 else None
        return (1 if state[0] else 0, None if flagged is None else (1 if flagged else 0), received)
    return (1 if state else 0, None, None)


def _changed(report: dict[str, Any]) -> bool:
    """Whether a refresh report says the folder's contents or flags changed."""
    return any(report.get(name) for name in ("added", "removed", "read_changed"))


def _state_of(entry: Any) -> tuple[bool, bool | None, float | None]:
    """``(read, flagged, received)`` from a ``[uid, read, flagged?, received?]`` entry."""
    return (bool(entry[1]), bool(entry[2]) if len(entry) > 2 else None, entry[3] if len(entry) > 3 else None)


def _same_state(known: Any, now: tuple[bool, bool | None, float | None]) -> bool:
    if not isinstance(known, tuple):
        return bool(known) == now[0]
    return known[0] == now[0] and (now[1] is None or known[1] == now[1]) and (now[2] is None or known[2] == now[2])


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[1].lower() if "@" in address else ""


def _uid_of(provider_message_id: str) -> int | None:
    """The IMAP UID in a ``folder:uid`` provider id; None for other providers' ids."""
    tail = provider_message_id.rsplit(":", 1)[-1]
    return int(tail) if ":" in provider_message_id and tail.isdigit() else None


def _record(tenant_id: str, mailbox_id: str, folder: str, row: dict[str, Any]) -> tuple[Any, ...]:
    provider_message_id = str(row["provider_message_id"])
    address = str(row.get("from_address") or "")
    name = row.get("from_name")
    if "<" in address:  # a raw From header where an address belongs ("Ann <ann@x.com>")
        address, parsed_name = parse_from_header(address)
        name = name or parsed_name
    address = address.strip().lower()
    return (
        tenant_id,
        mailbox_id,
        folder,
        provider_message_id,
        address,
        _domain(address),
        name,
        str(row.get("subject") or ""),
        row.get("date"),
        1 if row.get("read") else 0,
        row.get("list_unsubscribe"),
        1 if row.get("list_unsubscribe_post") else 0,
        row.get("list_id"),
        _uid_of(provider_message_id),
        1 if row.get("flagged") else 0,
        row.get("received"),
        row.get("message_id"),
    )


GroupBy = Literal["sender", "domain", "list", "subject", "month", "year", "folder", "read", "unsubscribe"]

_REPLY_PREFIX = re.compile(r"^\s*(?:(?:re|fw|fwd|aw|sv)\s*:\s*)+", re.IGNORECASE)
_NUMBER = re.compile(r"\d+")
_MONTH = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?(?=\s*#)")
_WEEKDAY = re.compile(r"\b(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?,?(?=\s*[#*])")
_PLACEHOLDER_RUN = re.compile(r"[#*](?:[\s,:/.\-]*[#*])+")


def subject_pattern(subject: str | None) -> str:
    """A subject with its changing parts blanked, so one template's mail groups together:
    reply prefixes dropped, numbers and dates become ``#``, case folded. "Notification:
    Bus pickup @ Wed Dec 9, 2026 7:40am" and "... @ Thu Dec 10, 2026 7:40am" both give
    "notification: bus pickup @ #am"."""
    text = _REPLY_PREFIX.sub("", subject or "").lower()
    text = _NUMBER.sub("#", text)
    text = _MONTH.sub("*", text)
    text = _WEEKDAY.sub("*", text)
    text = _PLACEHOLDER_RUN.sub("#", text).replace("*", "#")
    return " ".join(text.split())[:160]


# SQL for each group_by: the grouping key, and an optional display label.
_GROUP_KEYS: dict[str, tuple[str, str | None]] = {
    "sender": ("from_address", "MAX(from_name)"),
    "domain": ("from_domain", None),
    "list": ("COALESCE(list_id, '')", None),
    "subject": ("subject_pattern(subject)", "MAX(subject)"),
    "month": ("COALESCE(substr(date, 1, 7), '')", None),
    "year": ("COALESCE(substr(date, 1, 4), '')", None),
    "folder": ("folder", None),
    "read": ("CASE read WHEN 1 THEN 'read' ELSE 'unread' END", None),
    "unsubscribe": ("CASE WHEN list_unsubscribe IS NULL THEN 'no' ELSE 'yes' END", None),
}
# Group keys whose groups are senders' mail, so a few newest subjects describe them.
_SAMPLED_GROUPS = {"sender", "domain", "list"}
_ORDERS = {
    "count": "count DESC",
    "unread": "unread DESC, count DESC",
    "newest": "newest DESC",
    # Senders you never open first: the safest to unsubscribe from and clear out.
    "least_read": "CAST(count - unread AS REAL) / count ASC, count DESC",
}
_RELATIVE_RE = re.compile(r"^\s*(\d+)\s*([dwmy])\s*$", re.IGNORECASE)


class CatalogFilter(BaseModel):
    """Which catalogued messages a stats/select call covers. Every field narrows (AND);
    a list means any of its values. Email-derived text is matched, never interpreted."""

    folders: list[str] = Field(
        default_factory=lambda: ["INBOX"],
        description="Folders to cover, by provider name (default the inbox). Each is scanned on first use.",
    )
    unread: bool | None = Field(default=None, description="true: only unread; false: only read.")
    senders: list[str] = Field(
        default_factory=list,
        description="Sender addresses; '*' is a wildcard, so '*@x.com' is a whole domain.",
    )
    domains: list[str] = Field(
        default_factory=list, description="Sender domains; 'x.com' also matches subdomains like 'e.x.com'."
    )
    subject_contains: list[str] = Field(default_factory=list, description="Subject contains any of these (case-insensitive).")
    has_unsubscribe: bool | None = Field(default=None, description="true: only mail with a List-Unsubscribe header.")
    list_id_contains: str | None = Field(default=None, description="List-Id header contains this.")
    since: str | None = Field(default=None, description="On or after: ISO date, or relative like '90d', '6m', '1y'.")
    until: str | None = Field(default=None, description="Before: ISO date, or relative like '1y' (older than a year).")
    exclude_senders: list[str] = Field(default_factory=list, description="Leave out these senders (wildcards allowed).")
    exclude_domains: list[str] = Field(default_factory=list, description="Leave out these domains (and subdomains).")
    subject_patterns: list[str] = Field(
        default_factory=list,
        description="Subject templates as stats group_by=subject shows them (numbers and dates as #); any of them.",
    )
    within_selection: str | None = Field(
        default=None, description="Only messages in this selection (e.g. what mail.plan_program set aside)."
    )
    sender_min_messages: int | None = Field(
        default=None, ge=1, description="Only senders with at least this many messages matching the rest of the filter."
    )
    sender_max_read_share: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Only senders whose matching mail you opened at most this share of (0 = never opened one).",
    )

    @field_validator("folders")
    @classmethod
    def _some_folder(cls, value: list[str]) -> list[str]:
        cleaned = [v.strip() for v in value if v and v.strip()]
        return cleaned or ["INBOX"]


def _when(value: str | None, *, now: datetime | None = None) -> str | None:
    """An ISO timestamp for ``since``/``until``: '2025-01-01', or '90d' / '6m' / '1y' ago."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    match = _RELATIVE_RE.match(text)
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        days = amount * {"d": 1, "w": 7, "m": 30, "y": 365}[unit]
        return ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"unreadable date {text!r}: use an ISO date like 2025-01-01 or '90d' / '6m' / '1y'") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _like(pattern: str) -> str:
    escaped = pattern.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped.replace("*", "%")


def _where(tenant_id: str, mailbox_id: str, spec: CatalogFilter) -> tuple[str, list[Any]]:
    clauses = ["tenant_id = ?", "mailbox_id = ?"]
    params: list[Any] = [tenant_id, mailbox_id]
    clauses.append(f"folder IN ({', '.join('?' for _ in spec.folders)})")
    params += spec.folders
    if spec.unread is not None:
        clauses.append("read = ?")
        params.append(0 if spec.unread else 1)
    if spec.senders:
        clauses.append("(" + " OR ".join("from_address LIKE ? ESCAPE '\\'" for _ in spec.senders) + ")")
        params += [_like(s) for s in spec.senders]
    if spec.domains:
        clauses.append("(" + " OR ".join("(from_domain = ? OR from_domain LIKE ? ESCAPE '\\')" for _ in spec.domains) + ")")
        for domain in spec.domains:
            domain = domain.strip().lower().lstrip("@")
            params += [domain, "%." + _like(domain)]
    if spec.subject_contains:
        clauses.append("(" + " OR ".join("lower(subject) LIKE ? ESCAPE '\\'" for _ in spec.subject_contains) + ")")
        params += ["%" + _like(term) + "%" for term in spec.subject_contains]
    if spec.has_unsubscribe is not None:
        clauses.append("list_unsubscribe IS NOT NULL" if spec.has_unsubscribe else "list_unsubscribe IS NULL")
    if spec.list_id_contains:
        clauses.append("lower(list_id) LIKE ? ESCAPE '\\'")
        params.append("%" + _like(spec.list_id_contains) + "%")
    since, until = _when(spec.since), _when(spec.until)
    if since:
        clauses.append("date >= ?")
        params.append(since)
    if until:
        clauses.append("date < ?")
        params.append(until)
    for sender in spec.exclude_senders:
        clauses.append("from_address NOT LIKE ? ESCAPE '\\'")
        params.append(_like(sender))
    for domain in spec.exclude_domains:
        domain = domain.strip().lower().lstrip("@")
        clauses.append("NOT (from_domain = ? OR from_domain LIKE ? ESCAPE '\\')")
        params += [domain, "%." + _like(domain)]
    if spec.subject_patterns:
        clauses.append(f"subject_pattern(subject) IN ({', '.join('?' for _ in spec.subject_patterns)})")
        params += [subject_pattern(p) for p in spec.subject_patterns]
    if spec.within_selection:
        clauses.append(
            "provider_message_id IN (SELECT provider_message_id FROM catalog_selection_members "
            "WHERE tenant_id = ? AND selection_id = ?)"
        )
        params += [tenant_id, spec.within_selection]
    if spec.sender_min_messages is not None or spec.sender_max_read_share is not None:
        # Engagement is judged over the same mail the rest of the filter covers.
        having: list[str] = []
        having_params: list[Any] = []
        if spec.sender_min_messages is not None:
            having.append("COUNT(*) >= ?")
            having_params.append(spec.sender_min_messages)
        if spec.sender_max_read_share is not None:
            having.append("CAST(SUM(read) AS REAL) / COUNT(*) <= ?")
            having_params.append(spec.sender_max_read_share)
        base = " AND ".join(clauses)
        clauses.append(
            f"from_address IN (SELECT from_address FROM catalog_messages WHERE {base} "
            f"GROUP BY from_address HAVING {' AND '.join(having)})"
        )
        params = [*params, *params, *having_params]
    return " AND ".join(clauses), params


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "provider_message_id": row["provider_message_id"],
        "folder": row["folder"],
        "from": row["from_address"],
        "from_name": row["from_name"],
        "subject": row["subject"],
        "date": row["date"],
        "unread": not row["read"],
        "has_unsubscribe": row["list_unsubscribe"] is not None,
    }


_INSERT = (
    "INSERT OR REPLACE INTO catalog_messages (tenant_id, mailbox_id, folder, provider_message_id, from_address, "
    "from_domain, from_name, subject, date, read, list_unsubscribe, one_click, list_id, uid, flagged, received, "
    "message_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


class CatalogBuilding(Exception):
    """A folder's first scan is running in the background; ask again shortly."""

    def __init__(self, folders: list[str], catalogued_so_far: int) -> None:
        super().__init__(f"first scan of {', '.join(folders)} in progress ({catalogued_so_far} messages so far)")
        self.folders = folders
        self.catalogued_so_far = catalogued_so_far


class MailCatalog:
    """The catalog's SQLite store. Thread-safe; callers on the event loop go through
    :class:`MailCatalogService`, which runs these in a worker thread."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._path = str(path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("subject_pattern", 1, subject_pattern, deterministic=True)
        with self._lock, self._conn:
            if self._path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(catalog_messages)")}
            if columns and "uid" not in columns:
                # A catalog from before incremental refresh: it is only a cache of the
                # mailbox, so rebuild it rather than migrate.
                self._conn.executescript("DROP TABLE catalog_messages; DROP TABLE IF EXISTS catalog_folders;")
            self._conn.executescript(_SCHEMA)
            for table, column, kind in _ADDED_COLUMNS:
                if column not in {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            self._conn.executescript(_LATE_INDEXES)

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
                "INSERT OR REPLACE INTO catalog_folders (tenant_id, mailbox_id, folder, scanned_at, message_count, "
                "complete, uidvalidity) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, mailbox_id, folder, stamp, len(records), 1 if complete else 0, None),
            )
        return len(records)

    def folder_state(
        self, tenant_id: str, mailbox_id: str, folder: str
    ) -> tuple[bool, str | None, dict[int, tuple[bool, bool, float | None]]]:
        """``(scanned_before, uidvalidity, {uid: (read, flagged, received)})`` for an
        incremental refresh."""
        with self._lock:
            folder_row = self._conn.execute(
                "SELECT uidvalidity FROM catalog_folders WHERE tenant_id = ? AND mailbox_id = ? AND folder = ?",
                (tenant_id, mailbox_id, folder),
            ).fetchone()
            known = {
                int(row[0]): (bool(row[1]), bool(row[2]), row[3])
                for row in self._conn.execute(
                    "SELECT uid, read, flagged, received FROM catalog_messages "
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
        read_changes: dict[int, Any],
        uidvalidity: str | None,
    ) -> None:
        """Drop messages that left the folder and update flags, in one transaction.
        ``read_changes``: ``{uid: (read, flagged, received)}`` (or a bare read bool)."""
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
                    f"UPDATE catalog_messages SET read = ?, flagged = COALESCE(?, flagged), "
                    f"received = COALESCE(?, received) WHERE {where} AND uid = ?",
                    [(*_flag_values(state), *key, uid) for uid, state in read_changes.items()],
                )
            self._conn.execute(
                "INSERT INTO catalog_folders (tenant_id, mailbox_id, folder, scanned_at, message_count, complete, "
                "uidvalidity) VALUES (?, ?, ?, ?, 0, 0, ?) "
                "ON CONFLICT (tenant_id, mailbox_id, folder) DO UPDATE SET uidvalidity = excluded.uidvalidity, complete = 0",
                (*key, datetime.now(timezone.utc).isoformat(), uidvalidity),
            )

    def set_folder_status(self, tenant_id: str, mailbox_id: str, folder: str, status: dict[str, Any]) -> None:
        """Remember the folder's STATUS as of the last sync (what the next sync diffs against)."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE catalog_folders SET status_json = ?, synced_at = ? WHERE tenant_id = ? AND mailbox_id = ? AND folder = ?",
                (json.dumps(status), datetime.now(timezone.utc).isoformat(), tenant_id, mailbox_id, folder),
            )

    def folder_sync_state(self, tenant_id: str, mailbox_id: str, folder: str) -> dict[str, Any] | None:
        """``{complete, status, synced_at}`` for a folder the catalog holds, else None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT complete, status_json, synced_at FROM catalog_folders WHERE tenant_id = ? AND mailbox_id = ? AND folder = ?",
                (tenant_id, mailbox_id, folder),
            ).fetchone()
        if row is None:
            return None
        return {"complete": bool(row[0]), "status": json.loads(row[1]) if row[1] else {}, "synced_at": row[2]}

    def apply_changes(
        self,
        tenant_id: str,
        mailbox_id: str,
        folder: str,
        *,
        changed: list[list[Any]],
        remaining: list[int] | None,
    ) -> list[int]:
        """Apply a CONDSTORE delta: update flags of known UIDs, drop UIDs not in
        ``remaining`` (when given), and return the UIDs the catalog doesn't have yet."""
        where = "tenant_id = ? AND mailbox_id = ? AND folder = ?"
        key = (tenant_id, mailbox_id, folder)
        with self._lock, self._conn:
            known = {
                int(row[0])
                for row in self._conn.execute(f"SELECT uid FROM catalog_messages WHERE {where} AND uid IS NOT NULL", key)
            }
            self._conn.executemany(
                f"UPDATE catalog_messages SET read = ?, flagged = COALESCE(?, flagged), received = COALESCE(?, received) "
                f"WHERE {where} AND uid = ?",
                [(*_flag_values(row[1:]), *key, int(row[0])) for row in changed if int(row[0]) in known],
            )
            if remaining is not None:
                gone = known - set(remaining)
                self._conn.executemany(f"DELETE FROM catalog_messages WHERE {where} AND uid = ?", [(*key, uid) for uid in gone])
        return sorted((int(row[0]) for row in changed if int(row[0]) not in known), reverse=True)

    def page(
        self,
        tenant_id: str,
        mailbox_id: str,
        folder: str,
        *,
        sort: str = "date_desc",
        show: list[str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """One page of ``folder`` in list order, and how many messages match: the folder
        list served from the index rather than the mail server."""
        clauses = ["tenant_id = ?", "mailbox_id = ?", "folder = ?"] + [_PAGE_SHOW[s] for s in show or [] if s in _PAGE_SHOW]
        where = " AND ".join(clauses)
        params = (tenant_id, mailbox_id, folder)
        with self._lock:
            (total,) = self._conn.execute(f"SELECT COUNT(*) FROM catalog_messages WHERE {where}", params).fetchone()
            rows = self._conn.execute(
                f"SELECT * FROM catalog_messages WHERE {where} ORDER BY {_PAGE_ORDER.get(sort, _PAGE_ORDER['date_desc'])} "
                "LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows], int(total)

    def set_flagged(self, tenant_id: str, mailbox_id: str, provider_message_ids: list[str], flagged: bool) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE catalog_messages SET flagged = ? WHERE tenant_id = ? AND mailbox_id = ? AND provider_message_id = ?",
                [(1 if flagged else 0, tenant_id, mailbox_id, pid) for pid in provider_message_ids],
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

    def folders_scanned(self, tenant_id: str, mailbox_id: str) -> dict[str, str]:
        """``{folder: scanned_at}`` for folders with a finished scan."""
        with self._lock:
            return {
                row[0]: row[1]
                for row in self._conn.execute(
                    "SELECT folder, scanned_at FROM catalog_folders WHERE tenant_id = ? AND mailbox_id = ? AND complete = 1",
                    (tenant_id, mailbox_id),
                )
            }

    def stats(
        self,
        tenant_id: str,
        mailbox_id: str,
        spec: CatalogFilter,
        *,
        group_by: str,
        order_by: str = "count",
        limit: int = 25,
        samples: int = 3,
    ) -> dict[str, Any]:
        """Totals for the filter, and its messages grouped by ``group_by`` (largest first)."""
        key_sql, label_sql = _GROUP_KEYS[group_by]
        where, params = _where(tenant_id, mailbox_id, spec)
        limit = max(1, min(int(limit), 200))
        with self._lock:
            totals = self._conn.execute(
                f"""SELECT COUNT(*) AS count, COALESCE(SUM(1 - read), 0) AS unread,
                           COALESCE(SUM(list_unsubscribe IS NOT NULL), 0) AS with_unsubscribe,
                           COUNT(DISTINCT from_address) AS senders,
                           COUNT(DISTINCT {key_sql}) AS group_count
                    FROM catalog_messages WHERE {where}""",
                params,
            ).fetchone()
            groups = []
            for row in self._conn.execute(
                f"""SELECT {key_sql} AS key, {label_sql or 'NULL'} AS label, COUNT(*) AS count,
                           COALESCE(SUM(1 - read), 0) AS unread,
                           COALESCE(SUM(list_unsubscribe IS NOT NULL), 0) AS with_unsubscribe,
                           MIN(date) AS oldest, MAX(date) AS newest
                    FROM catalog_messages WHERE {where}
                    GROUP BY key ORDER BY {_ORDERS.get(order_by, _ORDERS['count'])} LIMIT ?""",
                [*params, limit],
            ):
                group = {k: row[k] for k in ("key", "count", "unread", "with_unsubscribe", "oldest", "newest")}
                group["read_share"] = round((row["count"] - row["unread"]) / row["count"], 2) if row["count"] else 0.0
                if row["label"] and group_by == "subject":
                    group["example"] = row["label"]
                elif row["label"]:
                    group["name"] = row["label"]
                groups.append(group)
            if group_by in _SAMPLED_GROUPS and samples > 0:
                for group in groups:
                    group["recent_subjects"] = [
                        r[0]
                        for r in self._conn.execute(
                            f"SELECT DISTINCT subject FROM catalog_messages WHERE {where} AND {key_sql} = ? "
                            "ORDER BY date DESC LIMIT ?",
                            [*params, group["key"], samples],
                        )
                    ]
        result = dict(totals)
        result.update({"group_by": group_by, "groups": groups, "truncated": result["group_count"] > len(groups)})
        return result

    def create_selection(
        self, tenant_id: str, mailbox_id: str, spec: CatalogFilter, *, name: str
    ) -> dict[str, Any]:
        """Snapshot the messages matching ``spec`` under a new selection id, so a later
        batch action works on exactly what was reviewed (not on whatever matches then)."""
        selection_id = "sel_" + uuid.uuid4().hex[:12]
        where, params = _where(tenant_id, mailbox_id, spec)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO catalog_selections VALUES (?, ?, ?, ?, ?, ?)",
                (tenant_id, selection_id, mailbox_id, name, spec.model_dump_json(), datetime.now(timezone.utc).isoformat()),
            )
            self._conn.execute(
                f"""INSERT INTO catalog_selection_members (tenant_id, selection_id, provider_message_id)
                    SELECT tenant_id, ?, provider_message_id FROM catalog_messages WHERE {where}""",
                [selection_id, *params],
            )
        return self.selection(tenant_id, selection_id)

    def selection(self, tenant_id: str, selection_id: str, *, offset: int = 0, limit: int = 10) -> dict[str, Any]:
        """A selection's summary (counts, top senders) and one page of its messages, newest
        first. Members that have since left the catalogued folders are not counted."""
        with self._lock:
            meta = self._conn.execute(
                "SELECT * FROM catalog_selections WHERE tenant_id = ? AND id = ?", (tenant_id, selection_id)
            ).fetchone()
            if meta is None:
                raise KeyError(selection_id)
            join = (
                "FROM catalog_selection_members s JOIN catalog_messages m "
                "ON m.tenant_id = s.tenant_id AND m.mailbox_id = ? AND m.provider_message_id = s.provider_message_id "
                "WHERE s.tenant_id = ? AND s.selection_id = ?"
            )
            args = [meta["mailbox_id"], tenant_id, selection_id]
            totals = self._conn.execute(
                f"""SELECT COUNT(*) AS count, COALESCE(SUM(1 - m.read), 0) AS unread,
                           COALESCE(SUM(m.list_unsubscribe IS NOT NULL), 0) AS with_unsubscribe,
                           COUNT(DISTINCT m.from_address) AS senders {join}""",
                args,
            ).fetchone()
            top = [
                {"from": r[0], "name": r[1], "count": r[2]}
                for r in self._conn.execute(
                    f"SELECT m.from_address, MAX(m.from_name), COUNT(*) AS n {join} "
                    "GROUP BY m.from_address ORDER BY n DESC LIMIT 10",
                    args,
                )
            ]
            rows = [
                _row(r)
                for r in self._conn.execute(
                    f"SELECT m.* {join} ORDER BY m.date DESC LIMIT ? OFFSET ?",
                    [*args, max(0, min(int(limit), 200)), max(0, int(offset))],
                )
            ]
        return {
            "selection_id": selection_id,
            "name": meta["name"],
            "mailbox_id": meta["mailbox_id"],
            "created_at": meta["created_at"],
            "filter": json.loads(meta["filter_json"]),
            **dict(totals),
            "top_senders": top,
            "offset": max(0, int(offset)),
            "rows": rows,
        }

    def selection_members(self, tenant_id: str, selection_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """A selection's record and its members still in the catalog, newest first, as raw
        catalog rows (ids, folder, sender, read state, unsubscribe headers)."""
        with self._lock:
            meta = self._conn.execute(
                "SELECT * FROM catalog_selections WHERE tenant_id = ? AND id = ?", (tenant_id, selection_id)
            ).fetchone()
            if meta is None:
                raise KeyError(selection_id)
            rows = self._conn.execute(
                "SELECT m.* FROM catalog_selection_members s JOIN catalog_messages m "
                "ON m.tenant_id = s.tenant_id AND m.mailbox_id = ? AND m.provider_message_id = s.provider_message_id "
                "WHERE s.tenant_id = ? AND s.selection_id = ? ORDER BY m.date DESC",
                (meta["mailbox_id"], tenant_id, selection_id),
            ).fetchall()
        return dict(meta), [dict(row) for row in rows]

    def _selection_meta(self, tenant_id: str, selection_id: str) -> sqlite3.Row:
        meta = self._conn.execute(
            "SELECT * FROM catalog_selections WHERE tenant_id = ? AND id = ?", (tenant_id, selection_id)
        ).fetchone()
        if meta is None:
            raise KeyError(selection_id)
        return meta

    def combine_selections(
        self,
        tenant_id: str,
        mailbox_id: str,
        *,
        name: str,
        op: Literal["union", "intersect", "minus"],
        selection_ids: list[str],
    ) -> dict[str, Any]:
        """A new selection from existing ones: ``union`` (in any), ``intersect`` (in all) or
        ``minus`` (in the first, in none of the others). Works on the snapshots' ids."""
        ids = list(dict.fromkeys(selection_ids))
        if len(ids) < 2:
            raise ValueError("combine needs at least two selections")
        selection_id = "sel_" + uuid.uuid4().hex[:12]
        with self._lock, self._conn:
            for sid in ids:
                if self._selection_meta(tenant_id, sid)["mailbox_id"] != mailbox_id:
                    raise KeyError(sid)
            marks = ", ".join("?" for _ in ids)
            if op == "union":
                query = (
                    f"SELECT DISTINCT provider_message_id FROM catalog_selection_members "
                    f"WHERE tenant_id = ? AND selection_id IN ({marks})"
                )
                args: list[Any] = [tenant_id, *ids]
            elif op == "intersect":
                query = (
                    f"SELECT provider_message_id FROM catalog_selection_members "
                    f"WHERE tenant_id = ? AND selection_id IN ({marks}) "
                    "GROUP BY provider_message_id HAVING COUNT(DISTINCT selection_id) = ?"
                )
                args = [tenant_id, *ids, len(ids)]
            elif op == "minus":
                rest = ", ".join("?" for _ in ids[1:])
                query = (
                    "SELECT provider_message_id FROM catalog_selection_members WHERE tenant_id = ? AND selection_id = ? "
                    "EXCEPT SELECT provider_message_id FROM catalog_selection_members "
                    f"WHERE tenant_id = ? AND selection_id IN ({rest})"
                )
                args = [tenant_id, ids[0], tenant_id, *ids[1:]]
            else:
                raise ValueError(f"unknown op {op!r}: use union, intersect or minus")
            self._conn.execute(
                "INSERT INTO catalog_selections VALUES (?, ?, ?, ?, ?, ?)",
                (tenant_id, selection_id, mailbox_id, name, json.dumps({"combined": op, "of": ids}),
                 datetime.now(timezone.utc).isoformat()),
            )
            self._conn.execute(
                "INSERT INTO catalog_selection_members (tenant_id, selection_id, provider_message_id) "
                f"SELECT ?, ?, provider_message_id FROM ({query})",
                [tenant_id, selection_id, *args],
            )
        return self.selection(tenant_id, selection_id)

    def selection_from_ids(
        self, tenant_id: str, mailbox_id: str, provider_message_ids: list[str], *, name: str, origin: dict[str, Any]
    ) -> str:
        """A selection of exactly these messages (a plan's bucket); returns its id."""
        selection_id = "sel_" + uuid.uuid4().hex[:12]
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO catalog_selections VALUES (?, ?, ?, ?, ?, ?)",
                (tenant_id, selection_id, mailbox_id, name, json.dumps(origin), datetime.now(timezone.utc).isoformat()),
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO catalog_selection_members VALUES (?, ?, ?)",
                [(tenant_id, selection_id, pid) for pid in provider_message_ids],
            )
        return selection_id

    # --- plans: several batch steps behind one approval -----------------------------

    def create_plan(self, tenant_id: str, mailbox_id: str, *, name: str, plan: dict[str, Any]) -> str:
        plan_id = "plan_" + uuid.uuid4().hex[:12]
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO catalog_plans (tenant_id, id, mailbox_id, name, plan_json, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'draft', ?)",
                (tenant_id, plan_id, mailbox_id, name, json.dumps(plan, default=str), datetime.now(timezone.utc).isoformat()),
            )
        return plan_id

    def plan(self, tenant_id: str, plan_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM catalog_plans WHERE tenant_id = ? AND id = ?", (tenant_id, plan_id)
            ).fetchone()
        if row is None:
            raise KeyError(plan_id)
        record = dict(row)
        record["plan"] = json.loads(record.pop("plan_json"))
        record["report"] = json.loads(record.pop("report_json") or "null")
        return record

    def set_plan_status(
        self, tenant_id: str, plan_id: str, *, status: str, report: dict[str, Any] | None = None
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE catalog_plans SET status = ?, finished_at = ?, report_json = COALESCE(?, report_json) "
                "WHERE tenant_id = ? AND id = ?",
                (status, datetime.now(timezone.utc).isoformat(),
                 json.dumps(report, default=str) if report is not None else None, tenant_id, plan_id),
            )

    def list_plans(self, tenant_id: str, mailbox_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, name, status, created_at, finished_at, plan_json FROM catalog_plans "
                "WHERE tenant_id = ? AND mailbox_id = ? ORDER BY created_at DESC LIMIT ?",
                (tenant_id, mailbox_id, max(1, min(int(limit), 100))),
            ).fetchall()
        out = []
        for row in rows:
            plan = json.loads(row["plan_json"])
            out.append({
                "plan_id": row["id"], "name": row["name"], "status": row["status"],
                "created_at": row["created_at"], "finished_at": row["finished_at"],
                "steps": len(plan.get("entries", [])), "messages": plan.get("messages"),
            })
        return out

    def start_batch(
        self, tenant_id: str, mailbox_id: str, *, selection_id: str | None, action: str, target: str | None
    ) -> str:
        batch_id = "batch_" + uuid.uuid4().hex[:12]
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO catalog_batches (tenant_id, id, mailbox_id, selection_id, action, target, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'running', ?)",
                (tenant_id, batch_id, mailbox_id, selection_id, action, target, datetime.now(timezone.utc).isoformat()),
            )
        return batch_id

    def record_batch_items(
        self, tenant_id: str, batch_id: str, items: list[tuple[str, str | None, dict[str, Any] | None]]
    ) -> None:
        """``(provider_message_id, new id after a move or None, prior state or None)`` per item."""
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO catalog_batch_items VALUES (?, ?, ?, ?, ?)",
                [
                    (tenant_id, batch_id, old, new, json.dumps(prior) if prior is not None else None)
                    for old, new, prior in items
                ],
            )

    def finish_batch(self, tenant_id: str, batch_id: str, *, status: str, report: dict[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE catalog_batches SET status = ?, finished_at = ?, report_json = ? WHERE tenant_id = ? AND id = ?",
                (status, datetime.now(timezone.utc).isoformat(), json.dumps(report, default=str), tenant_id, batch_id),
            )

    def batch(self, tenant_id: str, batch_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM catalog_batches WHERE tenant_id = ? AND id = ?", (tenant_id, batch_id)
            ).fetchone()
        if row is None:
            raise KeyError(batch_id)
        record = dict(row)
        record["report"] = json.loads(record.pop("report_json") or "null")
        return record

    def batch_items(self, tenant_id: str, batch_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider_message_id, new_provider_message_id, prior_json FROM catalog_batch_items "
                "WHERE tenant_id = ? AND batch_id = ?",
                (tenant_id, batch_id),
            ).fetchall()
        return [
            {"id": r[0], "new_id": r[1], "prior": json.loads(r[2]) if r[2] else None} for r in rows
        ]

    def list_batches(self, tenant_id: str, mailbox_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM catalog_batches WHERE tenant_id = ? AND mailbox_id = ? ORDER BY created_at DESC LIMIT ?",
                (tenant_id, mailbox_id, max(1, min(int(limit), 100))),
            ).fetchall()
        out = []
        for row in rows:
            record = dict(row)
            report = json.loads(record.pop("report_json") or "null") or {}
            record["summary"] = report.get("summary")
            out.append(record)
        return out

    def forget_messages(self, tenant_id: str, mailbox_id: str, provider_message_ids: list[str]) -> None:
        """Drop moved-away messages from the catalog (their old ids no longer exist)."""
        with self._lock, self._conn:
            self._conn.executemany(
                "DELETE FROM catalog_messages WHERE tenant_id = ? AND mailbox_id = ? AND provider_message_id = ?",
                [(tenant_id, mailbox_id, pid) for pid in provider_message_ids],
            )

    def forget_folder(self, tenant_id: str, mailbox_id: str, folder: str) -> None:
        """Drop a renamed or deleted folder, and its subfolders, from the catalog: their
        rows and scan state name a folder that no longer exists."""
        prefix = f"{folder}/"
        with self._lock, self._conn:
            for table in ("catalog_messages", "catalog_folders"):
                self._conn.execute(
                    f"DELETE FROM {table} WHERE tenant_id = ? AND mailbox_id = ? "  # noqa: S608 - fixed table names
                    "AND (folder = ? OR substr(folder, 1, ?) = ?)",
                    (tenant_id, mailbox_id, folder, len(prefix), prefix),
                )

    def previews(self, tenant_id: str, mailbox_id: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        """Stored list previews by message key (the Message-ID, which survives moves)."""
        found: dict[str, dict[str, Any]] = {}
        unique = list(dict.fromkeys(key for key in keys if key))
        with self._lock:
            for start in range(0, len(unique), 500):
                chunk = unique[start : start + 500]
                rows = self._conn.execute(
                    "SELECT message_key, snippet, attachment_count FROM catalog_previews "
                    f"WHERE tenant_id = ? AND mailbox_id = ? AND message_key IN ({','.join('?' * len(chunk))})",
                    [tenant_id, mailbox_id, *chunk],
                ).fetchall()
                for row in rows:
                    found[row["message_key"]] = {"snippet": row["snippet"], "attachment_count": row["attachment_count"]}
        return found

    def put_previews(self, tenant_id: str, mailbox_id: str, previews: list[dict[str, Any]]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO catalog_previews "
                "(tenant_id, mailbox_id, message_key, snippet, attachment_count, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (tenant_id, mailbox_id, p["message_key"], p.get("snippet"), int(p.get("attachment_count") or 0), now)
                    for p in previews
                    if p.get("message_key")
                ],
            )

    def set_read(self, tenant_id: str, mailbox_id: str, provider_message_ids: list[str], read: bool) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE catalog_messages SET read = ? WHERE tenant_id = ? AND mailbox_id = ? AND provider_message_id = ?",
                [(1 if read else 0, tenant_id, mailbox_id, pid) for pid in provider_message_ids],
            )

    def mark_stale(self, tenant_id: str, mailbox_id: str, folders: list[str]) -> None:
        """Make the next stats/select call refresh these folders (incrementally)."""
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE catalog_folders SET scanned_at = '1970-01-01T00:00:00+00:00' "
                "WHERE tenant_id = ? AND mailbox_id = ? AND folder = ?",
                [(tenant_id, mailbox_id, folder) for folder in folders],
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class MailCatalogService:
    """Refreshes the catalog from the mailbox and answers questions about it."""

    def __init__(self, catalog: MailCatalog, driver_manager: Any) -> None:
        self._catalog = catalog
        self._driver_manager = driver_manager
        self._refresh_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._background: dict[tuple[str, str], asyncio.Task[Any]] = {}
        # Change notifications: a version per mailbox, bumped whenever the index learns a
        # folder changed; the epoch changes with every process, so a client holding a
        # cursor from before a restart knows to reload rather than trust it.
        self._epoch = uuid.uuid4().hex[:8]
        self._versions: dict[tuple[str, str], int] = {}
        self._changed_at: dict[tuple[str, str], dict[str, int]] = {}
        self._change_events: dict[tuple[str, str], asyncio.Event] = {}
        self._wake: dict[tuple[str, str], asyncio.Event] = {}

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
            driver = await bulk_driver(self._driver_manager, tenant_id, mailbox_id)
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
                if report.get("mode") == "full" or _changed(report):
                    self.note_changed(tenant_id, mailbox_id, [folder])
                scanned.append(report)
        summary = await self.summary(tenant_id, mailbox_id)
        summary["scanned"] = scanned
        return summary

    async def summary(self, tenant_id: str, mailbox_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._catalog.summary, tenant_id, mailbox_id)

    async def ensure_fresh(
        self, tenant_id: str, mailbox_id: str, folders: list[str], *, max_age_seconds: float = FRESH_SECONDS
    ) -> dict[str, str]:
        """Refresh any of ``folders`` never scanned or scanned more than ``max_age_seconds``
        ago (incremental after the first scan), and return ``{folder: scanned_at}``."""
        scanned = await asyncio.to_thread(self._catalog.folders_scanned, tenant_id, mailbox_id)
        never = [folder for folder in folders if folder not in scanned]
        if never:
            # A first scan of a big folder takes minutes (65k messages: ~7 min on Gmail):
            # run it in the background instead of holding a tool call open that long.
            self._start_background_refresh(tenant_id, mailbox_id, never)
            summary = await self.summary(tenant_id, mailbox_id)
            so_far = sum(f["total"] for f in summary["folders"] if f["folder"] in never)
            raise CatalogBuilding(never, so_far)
        now = datetime.now(timezone.utc)
        stale = [
            folder for folder in folders if (now - datetime.fromisoformat(scanned[folder])).total_seconds() > max_age_seconds
        ]
        if stale:
            await self.refresh(tenant_id, mailbox_id, stale)
            scanned = await asyncio.to_thread(self._catalog.folders_scanned, tenant_id, mailbox_id)
        return {folder: scanned[folder] for folder in folders if folder in scanned}

    def _start_background_refresh(self, tenant_id: str, mailbox_id: str, folders: list[str]) -> None:
        key = (tenant_id, mailbox_id)
        running = self._background.get(key)
        if running is not None and not running.done():
            return

        async def run() -> None:
            try:
                await self.refresh(tenant_id, mailbox_id, folders)
            except Exception:  # noqa: BLE001 - reported on the next call, which starts it again
                logger.exception("mail catalog: background scan failed for %s/%s %s", tenant_id, mailbox_id, folders)

        self._background[key] = asyncio.create_task(run())

    async def stats(self, tenant_id: str, mailbox_id: str, spec: CatalogFilter, **kwargs: Any) -> dict[str, Any]:
        as_of = await self.ensure_fresh(tenant_id, mailbox_id, spec.folders)
        result = await asyncio.to_thread(self._catalog.stats, tenant_id, mailbox_id, spec, **kwargs)
        result["as_of"] = as_of
        return result

    async def create_selection(self, tenant_id: str, mailbox_id: str, spec: CatalogFilter, *, name: str) -> dict[str, Any]:
        as_of = await self.ensure_fresh(tenant_id, mailbox_id, spec.folders)
        result = await asyncio.to_thread(self._catalog.create_selection, tenant_id, mailbox_id, spec, name=name)
        result["as_of"] = as_of
        return result

    async def selection(self, tenant_id: str, selection_id: str, *, offset: int = 0, limit: int = 10) -> dict[str, Any]:
        return await asyncio.to_thread(self._catalog.selection, tenant_id, selection_id, offset=offset, limit=limit)

    async def combine_selections(
        self, tenant_id: str, mailbox_id: str, *, name: str, op: Any, selection_ids: list[str]
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._catalog.combine_selections, tenant_id, mailbox_id, name=name, op=op, selection_ids=selection_ids
        )

    async def _refresh_incremental(
        self, tenant_id: str, mailbox_id: str, driver: Any, folder: str, started: datetime
    ) -> dict[str, Any]:
        """Flags-only pass for every message, then headers only for UIDs the catalog hasn't
        seen. A changed UIDVALIDITY (the server renumbered the folder) means a full rescan."""
        state = await _maybe_await(driver.folder_uid_state(mailbox_id, folder))
        server = {int(entry[0]): _state_of(entry) for entry in state.get("messages", [])}
        validity = state.get("uidvalidity")
        scanned_before, stored_validity, known = await asyncio.to_thread(
            self._catalog.folder_state, tenant_id, mailbox_id, folder
        )
        full = not scanned_before or (validity is not None and stored_validity is not None and validity != stored_validity)
        if full:
            known = {}
        removed = [uid for uid in known if uid not in server]
        read_changes = {uid: now for uid, now in server.items() if uid in known and not _same_state(known[uid], now)}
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
        await self._add_headers(tenant_id, mailbox_id, driver, folder, new, server)
        count = await asyncio.to_thread(self._catalog.finish_folder, tenant_id, mailbox_id, folder, scanned_at=started)
        if state.get("status"):
            await asyncio.to_thread(self._catalog.set_folder_status, tenant_id, mailbox_id, folder, state["status"])
        return {
            "folder": folder,
            "messages": count,
            "complete": True,
            "mode": "full" if full else "incremental",
            "added": len(new),
            "removed": len(removed),
            "read_changed": len(read_changes),
        }

    async def _add_headers(
        self,
        tenant_id: str,
        mailbox_id: str,
        driver: Any,
        folder: str,
        uids: list[int],
        states: dict[int, tuple[bool, bool | None, float | None]],
    ) -> None:
        """Fetch headers for ``uids`` (newest first, in chunks) and add them with the flags
        and received dates the flag pass already read."""
        for start in range(0, len(uids), HEADER_SCAN_CHUNK):
            chunk = uids[start : start + HEADER_SCAN_CHUNK]
            rows = list(await _maybe_await(driver.scan_folder_headers(mailbox_id, folder, uids=chunk)))
            for row in rows:
                state = states.get(_uid_of(str(row["provider_message_id"])) or -1)
                if state is not None:
                    row["read"] = state[0]
                    if state[1] is not None:
                        row["flagged"] = state[1]
                    row["received"] = state[2]
            await asyncio.to_thread(self._catalog.add_rows, tenant_id, mailbox_id, folder, rows)

    async def sync_folder(self, tenant_id: str, mailbox_id: str, folder: str) -> dict[str, Any]:
        """Bring one indexed folder up to date cheaply: a STATUS round trip when nothing
        changed, a CONDSTORE delta when something did, a flag pass when neither is possible.
        A folder never indexed is scanned in the background instead."""
        state = await asyncio.to_thread(self._catalog.folder_sync_state, tenant_id, mailbox_id, folder)
        if state is None:
            self._start_background_refresh(tenant_id, mailbox_id, [folder])
            return {"folder": folder, "mode": "building"}
        lock = self._refresh_locks.setdefault((tenant_id, mailbox_id), asyncio.Lock())
        async with lock:
            started = datetime.now(timezone.utc)
            driver = await bulk_driver(self._driver_manager, tenant_id, mailbox_id)
            changes = None
            if state["complete"] and hasattr(driver, "folder_changes"):
                changes = await _maybe_await(driver.folder_changes(mailbox_id, folder, state["status"]))
            if changes is None:
                if not hasattr(driver, "folder_uid_state"):
                    return {"folder": folder, "mode": "unsupported"}
                report: dict[str, Any] | None = None
                # No CONDSTORE: a full flag pass reads every message, so skip it while the
                # folder's count and next UID are unchanged, except every FLAG_PASS_SECONDS
                # (flags changed elsewhere show up then).
                if state["complete"] and state["status"] and hasattr(driver, "folder_status"):
                    status = await _maybe_await(driver.folder_status(folder))
                    last = datetime.fromisoformat(state["synced_at"]) if state.get("synced_at") else None
                    same = all(status.get(key) == state["status"].get(key) for key in ("messages", "uidnext", "uidvalidity"))
                    if same and last is not None and (started - last).total_seconds() < FLAG_PASS_SECONDS:
                        return {"folder": folder, "mode": "unchanged"}
                report = await self._refresh_incremental(tenant_id, mailbox_id, driver, folder, started)
                if _changed(report):
                    self.note_changed(tenant_id, mailbox_id, [folder])
                return report
            if not changes["changed"] and changes["uids"] is None:
                await asyncio.to_thread(self._catalog.set_folder_status, tenant_id, mailbox_id, folder, changes["status"])
                return {"folder": folder, "mode": "unchanged"}
            new = await asyncio.to_thread(
                self._catalog.apply_changes,
                tenant_id,
                mailbox_id,
                folder,
                changed=changes["changed"],
                remaining=changes["uids"],
            )
            states = {int(entry[0]): _state_of(entry) for entry in changes["changed"]}
            await self._add_headers(tenant_id, mailbox_id, driver, folder, new, states)
            await asyncio.to_thread(self._catalog.finish_folder, tenant_id, mailbox_id, folder, scanned_at=started)
            await asyncio.to_thread(self._catalog.set_folder_status, tenant_id, mailbox_id, folder, changes["status"])
            self.note_changed(tenant_id, mailbox_id, [folder])
            return {"folder": folder, "mode": "delta", "changed": len(changes["changed"]), "added": len(new)}

    def note_viewed(self, tenant_id: str, mailbox_id: str, folder: str) -> None:
        """Keep ``folder`` in the background sync for a while (the inbox always is), and make
        sure the sync loop runs."""
        viewed = self.__dict__.setdefault("_viewed", {}).setdefault((tenant_id, mailbox_id), {})
        viewed[folder] = datetime.now(timezone.utc)
        loops = self.__dict__.setdefault("_sync_loops", {})
        running = loops.get((tenant_id, mailbox_id))
        if running is None or running.done():
            loops[(tenant_id, mailbox_id)] = asyncio.create_task(self._sync_loop(tenant_id, mailbox_id))

    def forget_folder(self, tenant_id: str, mailbox_id: str, folder: str) -> None:
        """A folder was renamed or deleted: drop it (and its subfolders) from the catalog and
        from the background sync, which would otherwise keep selecting a folder that's gone."""
        self._catalog.forget_folder(tenant_id, mailbox_id, folder)
        viewed = self.__dict__.get("_viewed", {}).get((tenant_id, mailbox_id), {})
        for name in [name for name in viewed if name == folder or name.startswith(f"{folder}/")]:
            viewed.pop(name, None)

    def note_changed(self, tenant_id: str, mailbox_id: str, folders: list[str]) -> None:
        """Record that ``folders`` changed (a sync found something, or a change made here)
        and wake every client waiting in :meth:`changes_since`."""
        key = (tenant_id, mailbox_id)
        version = self._versions.get(key, 0) + 1
        self._versions[key] = version
        changed = self._changed_at.setdefault(key, {})
        for folder in folders:
            changed[folder] = version
        event = self._change_events.pop(key, None)
        if event is not None:
            event.set()

    async def changes_since(self, tenant_id: str, mailbox_id: str, since: str | None, *, wait: float = 0.0) -> dict[str, Any]:
        """Folders changed since ``since`` (a cursor this returned before), waiting up to
        ``wait`` seconds for a change when there is none yet (a long poll). ``reset`` means
        the cursor is from another process (a restart): reload everything."""
        key = (tenant_id, mailbox_id)
        epoch, _, raw = (since or "").partition(":")
        known = int(raw) if epoch == self._epoch and raw.isdigit() else None
        if known is not None and self._versions.get(key, 0) <= known and wait > 0:
            event = self._change_events.setdefault(key, asyncio.Event())
            try:
                await asyncio.wait_for(event.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
        version = self._versions.get(key, 0)
        folders = sorted(f for f, at in self._changed_at.get(key, {}).items() if known is not None and at > known)
        return {"cursor": f"{self._epoch}:{version}", "folders": folders, "reset": bool(since) and known is None}

    def request_sync(self, tenant_id: str, mailbox_id: str, folder: str) -> None:
        """Sync ``folder`` now rather than at the next round (new mail just arrived there)."""
        self.note_viewed(tenant_id, mailbox_id, folder)
        self._wake.setdefault((tenant_id, mailbox_id), asyncio.Event()).set()

    async def _sync_loop(self, tenant_id: str, mailbox_id: str) -> None:
        """Every SYNC_SECONDS (sooner when woken by :meth:`request_sync`): sync the inbox and
        folders viewed in the last VIEWED_SECONDS."""
        wake = self._wake.setdefault((tenant_id, mailbox_id), asyncio.Event())
        while True:
            wake.clear()
            viewed = self.__dict__.get("_viewed", {}).get((tenant_id, mailbox_id), {})
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=VIEWED_SECONDS)
            folders = ["INBOX", *(f for f, at in list(viewed.items()) if at >= cutoff and f != "INBOX")]
            for folder in folders:
                try:
                    report = await self.sync_folder(tenant_id, mailbox_id, folder)
                    if report.get("mode") not in {"unchanged", "building"}:
                        logger.info("mail catalog sync: %s/%s %s", tenant_id, mailbox_id, report)
                except Exception:  # noqa: BLE001 - try again next round
                    logger.warning("mail catalog sync failed for %s/%s %s", tenant_id, mailbox_id, folder, exc_info=True)
            try:
                await asyncio.wait_for(wake.wait(), timeout=SYNC_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def page(
        self,
        tenant_id: str,
        mailbox_id: str,
        folder: str,
        *,
        sort: str,
        show: list[str],
        offset: int,
        limit: int,
    ) -> tuple[list[dict[str, Any]], int] | None:
        """A page of ``folder`` from the index, or None while the folder isn't indexed yet
        (its first scan is started in the background). Keeps the folder in the sync."""
        self.note_viewed(tenant_id, mailbox_id, folder)
        state = await asyncio.to_thread(self._catalog.folder_sync_state, tenant_id, mailbox_id, folder)
        if state is None or not state["complete"]:
            self._start_background_refresh(tenant_id, mailbox_id, [folder])
            return None
        return await asyncio.to_thread(
            self._catalog.page, tenant_id, mailbox_id, folder, sort=sort, show=show, offset=offset, limit=limit
        )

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


async def bulk_driver(driver_manager: Any, tenant_id: str, mailbox_id: str) -> Any:
    """The mailbox's bulk-work connection when the manager has one (see
    ``AsyncPersistedMailboxDriverManager.get_bulk_driver``), else its usual driver."""
    get_bulk = getattr(driver_manager, "get_bulk_driver", None)
    if get_bulk is not None:
        try:
            return await get_bulk(tenant_id, mailbox_id)
        except Exception:  # noqa: BLE001 - a second connection is an optimisation
            logger.warning("bulk connection for %s/%s failed; using the shared one", tenant_id, mailbox_id, exc_info=True)
    return await driver_manager.get_driver(tenant_id, mailbox_id)


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def catalog_path_for(persistence: Any) -> str:
    """``<db>.catalog.db`` beside a file-backed SQLite store, else in memory."""
    db_path = getattr(persistence, "_db_path", None)
    if not isinstance(db_path, str) or db_path == ":memory:":
        return ":memory:"
    return str(Path(db_path).with_suffix(".catalog.db"))
