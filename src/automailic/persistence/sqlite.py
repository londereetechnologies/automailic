"""SQLite reference persistence driver for local mode."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Any, Iterable, TypeVar

from pydantic import BaseModel

from automailic.domain import (
    AgentRunRecord,
    ArtifactRecord,
    ConversationRecord,
    ConversationState,
    FileRecord,
    Group,
    LockRecord,
    Mailbox,
    MailboxView,
    Membership,
    MessageRecord,
    QueuedTriggerRecord,
    RuleRecord,
    Tenant,
    User,
    utc_now,
)
from automailic.events import Event, EventType
from automailic.persistence.base import (
    InvalidStateError,
    LockContentionError,
    PersistenceConflictError,
    PersistenceDriver,
    PersistenceNotFoundError,
    message_matches_search_filters,
    message_search_body,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


class SQLitePersistenceDriver(PersistenceDriver):
    SCHEMA_VERSION = 1

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self._db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._lock = RLock()
        self._transaction_depth = 0
        self._initialize_schema()
        self._fts_enabled = self._initialize_fts()
        self._initialize_provider_refs()

    def close(self) -> None:
        self._connection.close()

    @contextmanager
    def transaction(self):
        with self._transaction_context(immediate=True):
            yield self

    @contextmanager
    def _transaction_context(self, *, immediate: bool) -> Any:
        with self._lock:
            outermost = self._transaction_depth == 0
            if outermost:
                self._connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            self._transaction_depth += 1
            try:
                yield
            except Exception:
                self._transaction_depth -= 1
                if outermost:
                    self._connection.execute("ROLLBACK")
                raise
            else:
                self._transaction_depth -= 1
                if outermost:
                    self._connection.execute("COMMIT")

    def _initialize_schema(self) -> None:
        # sqlite3's executescript() implicitly COMMITs any open transaction, so it
        # must run outside the manual transaction wrapper. Otherwise, on re-opening
        # an existing DB (schema present, no migration row inserted) the wrapper's
        # COMMIT finds no active transaction -> "cannot commit - no transaction".
        self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tenants (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    model_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS mailboxes (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    address TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS config_entries (
                    tenant_id TEXT NOT NULL,
                    scope_type TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, scope_type, scope_id, key)
                );

                CREATE TABLE IF NOT EXISTS messages (
                    tenant_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    mailbox_id TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    message_date TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    mailbox_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    automation_mode TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    root_message_id TEXT NOT NULL,
                    last_activity_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS mailbox_views (
                    tenant_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    mailbox_id TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, conversation_id, mailbox_id)
                );

                CREATE TABLE IF NOT EXISTS events (
                    tenant_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, event_id),
                    UNIQUE (tenant_id, conversation_id, sequence)
                );

                CREATE TABLE IF NOT EXISTS artifacts (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    state TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS blobs (
                    tenant_id TEXT NOT NULL,
                    blob_ref TEXT NOT NULL,
                    data_b64 TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, blob_ref)
                );

                CREATE TABLE IF NOT EXISTS files (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS locks (
                    tenant_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    holder TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, key)
                );

                CREATE TABLE IF NOT EXISTS queued_triggers (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    enqueued_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS agent_runs (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS rules (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS groups (
                    tenant_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, id)
                );

                CREATE TABLE IF NOT EXISTS memberships (
                    tenant_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, group_id, user_id)
                );

                CREATE INDEX IF NOT EXISTS idx_messages_conversation
                    ON messages (tenant_id, conversation_id, message_date);
                CREATE INDEX IF NOT EXISTS idx_conversations_mailbox_state
                    ON conversations (tenant_id, mailbox_id, state, last_activity_at);
                CREATE INDEX IF NOT EXISTS idx_mailbox_views_mailbox
                    ON mailbox_views (tenant_id, mailbox_id);
                CREATE INDEX IF NOT EXISTS idx_events_conversation_sequence
                    ON events (tenant_id, conversation_id, sequence);
                CREATE INDEX IF NOT EXISTS idx_agent_runs_conversation_state
                    ON agent_runs (tenant_id, conversation_id, state, started_at);
                CREATE INDEX IF NOT EXISTS idx_queued_triggers_conversation
                    ON queued_triggers (tenant_id, conversation_id, enqueued_at);
                CREATE INDEX IF NOT EXISTS idx_rules_tenant_enabled
                    ON rules (tenant_id, enabled, updated_at);
                CREATE INDEX IF NOT EXISTS idx_memberships_user
                    ON memberships (tenant_id, user_id);
                CREATE INDEX IF NOT EXISTS idx_files_conversation_path
                    ON files (tenant_id, conversation_id, path, version);
                """
        )
        with self._transaction_context(immediate=True):
            version_row = self._connection.execute(
                "SELECT version FROM schema_migrations WHERE version = ?",
                (self.SCHEMA_VERSION,),
            ).fetchone()
            if version_row is None:
                self._connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (self.SCHEMA_VERSION, utc_now().isoformat()),
                )

    # --- Full-text search over stored mail (FTS5) --------------------------------
    #
    # ``messages_fts`` shadows ``messages`` with the searchable text (subject, best body,
    # sender) so ``search_messages(text=...)`` is a ranked ``MATCH`` instead of decoding
    # every row and substring-matching in Python. Porter stemming + prefix terms make
    # "invoice" find "invoices" and "meet" find "meeting". It is maintained inline on
    # every message write/delete and backfilled at open so an existing store is indexed
    # the first time this code runs. Degrades to the Python scan if FTS5 is missing.

    _FTS_TABLE = "messages_fts"

    def _initialize_fts(self) -> bool:
        try:
            self._connection.executescript(
                f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS {self._FTS_TABLE} USING fts5(
                    subject, body, sender,
                    tenant_id UNINDEXED, message_id UNINDEXED,
                    tokenize='porter unicode61'
                );
                """
            )
        except sqlite3.OperationalError:
            return False
        with self._transaction_context(immediate=True):
            # Backfill rows the shadow table doesn't know about yet (first open after
            # upgrade, or an index dropped by hand). The FTS table's key columns are
            # UNINDEXED, so a per-row NOT EXISTS against it is a full FTS scan per
            # message (quadratic: ~30 s at 3k messages on every open). One set
            # difference finds the missing ids in a single pass instead.
            missing = self._connection.execute(
                f"""
                SELECT tenant_id, message_id FROM messages
                EXCEPT
                SELECT tenant_id, message_id FROM {self._FTS_TABLE}
                """
            ).fetchall()
            for row in missing:
                self._connection.execute(
                    f"""
                    INSERT INTO {self._FTS_TABLE} (subject, body, sender, tenant_id, message_id)
                    SELECT
                        m.subject,
                        COALESCE(json_extract(m.model_json, '$.unique_body'),
                                 json_extract(m.model_json, '$.snippet'), '') || ' ' ||
                            COALESCE(json_extract(m.model_json, '$.summary'), '') || ' ' ||
                            COALESCE(json_extract(m.model_json, '$.brief'), ''),
                        COALESCE(json_extract(m.model_json, '$.from_address'), '') || ' ' ||
                            COALESCE(json_extract(m.model_json, '$.headers.From'), ''),
                        m.tenant_id,
                        m.message_id
                    FROM messages m WHERE m.tenant_id = ? AND m.message_id = ?
                    """,
                    (row["tenant_id"], row["message_id"]),
                )
        return True

    # --- Provider-id → message index -------------------------------------------------
    #
    # The mail list joins every provider row to its stored conversation. Without an
    # index that was a full decode of the messages table per row (50 rows × 3k
    # messages ≈ 17 s for one inbox page). ``message_provider_refs`` is maintained on
    # every write/delete and backfilled at open from the JSON ``provider_refs``.

    def _initialize_provider_refs(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS message_provider_refs (
                tenant_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                provider_message_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                PRIMARY KEY (tenant_id, provider, provider_message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_message_provider_refs_message
                ON message_provider_refs (tenant_id, message_id);
            """
        )
        with self._transaction_context(immediate=True):
            self._connection.execute(
                """
                INSERT OR IGNORE INTO message_provider_refs (tenant_id, provider, provider_message_id, message_id)
                SELECT m.tenant_id,
                       json_extract(r.value, '$.provider'),
                       json_extract(r.value, '$.provider_message_id'),
                       m.message_id
                FROM (
                    -- Filter FIRST on the indexed key so only unindexed messages get their
                    -- JSON parsed; parsing every stored body on each open cost ~30 s.
                    SELECT m.tenant_id, m.message_id, m.model_json FROM messages m
                    WHERE NOT EXISTS (
                        SELECT 1 FROM message_provider_refs p
                        WHERE p.tenant_id = m.tenant_id AND p.message_id = m.message_id
                    )
                ) m, json_each(json_extract(m.model_json, '$.provider_refs')) r
                WHERE json_extract(r.value, '$.provider_message_id') IS NOT NULL
                """
            )

    def _index_provider_refs(self, message: MessageRecord) -> None:
        self._connection.execute(
            "DELETE FROM message_provider_refs WHERE tenant_id = ? AND message_id = ?",
            (message.tenant_id, message.message_id),
        )
        for ref in message.provider_refs:
            if not ref.provider_message_id:
                continue
            self._connection.execute(
                "INSERT OR REPLACE INTO message_provider_refs (tenant_id, provider, provider_message_id, message_id) "
                "VALUES (?, ?, ?, ?)",
                (message.tenant_id, ref.provider, ref.provider_message_id, message.message_id),
            )

    def _delete_provider_refs_where(self, column: str, tenant_id: str, value: str) -> None:
        self._connection.execute(
            "DELETE FROM message_provider_refs WHERE tenant_id = ? AND message_id IN "
            f"(SELECT message_id FROM messages WHERE tenant_id = ? AND {column} = ?)",
            (tenant_id, tenant_id, value),
        )

    def find_message_by_provider_ref(
        self, tenant_id: str, provider: str, provider_message_id: str
    ) -> MessageRecord | None:
        row = self._read_one(
            "SELECT m.model_json FROM message_provider_refs p "
            "JOIN messages m ON m.tenant_id = p.tenant_id AND m.message_id = p.message_id "
            "WHERE p.tenant_id = ? AND p.provider = ? AND p.provider_message_id = ?",
            (tenant_id, provider, provider_message_id),
        )
        if row is None:
            return None
        return self._decode_model(MessageRecord, row["model_json"])

    def _fts_index_message(self, message: MessageRecord) -> None:
        if not getattr(self, "_fts_enabled", False):
            return
        self._connection.execute(
            f"DELETE FROM {self._FTS_TABLE} WHERE tenant_id = ? AND message_id = ?",
            (message.tenant_id, message.message_id),
        )
        sender = " ".join(
            part for part in (message.from_address, str(message.headers.get("From") or "")) if part
        )
        self._connection.execute(
            f"INSERT INTO {self._FTS_TABLE} (subject, body, sender, tenant_id, message_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                message.subject or "",
                message_search_body(message),
                sender,
                message.tenant_id,
                message.message_id,
            ),
        )

    def _fts_delete_where(self, column: str, tenant_id: str, value: str) -> None:
        if not getattr(self, "_fts_enabled", False):
            return
        self._connection.execute(
            f"DELETE FROM {self._FTS_TABLE} WHERE tenant_id = ? AND message_id IN "
            f"(SELECT message_id FROM messages WHERE tenant_id = ? AND {column} = ?)",
            (tenant_id, tenant_id, value),
        )

    @staticmethod
    def _fts_match_expression(text: str) -> str | None:
        """Translate the ``text`` contract (``a b OR c`` = ``(a AND b) OR c``) into an FTS5
        MATCH expression of quoted prefix terms. Returns None when there is nothing to match."""
        groups: list[list[str]] = []
        current: list[str] = []
        for token in text.split():
            upper = token.upper()
            if upper == "OR":
                if current:
                    groups.append(current)
                    current = []
                continue
            if upper == "AND":
                continue
            cleaned = token.strip("\"'()[]{}<>,;:!?").replace('"', '""')
            if cleaned:
                current.append(cleaned)
        if current:
            groups.append(current)
        if not groups:
            return None
        rendered = [" AND ".join(f'"{term}"*' for term in group) for group in groups]
        return " OR ".join(f"({part})" for part in rendered)

    def _fts_search_candidates(
        self, tenant_id: str, text: str, *, base_filters: str, base_params: list[Any], limit: int
    ) -> list[MessageRecord] | None:
        """Ranked FTS hits (best first). ``None`` = FTS unavailable / query unusable, so the
        caller falls back to the substring scan."""
        if not getattr(self, "_fts_enabled", False):
            return None
        expression = self._fts_match_expression(text)
        if expression is None:
            return None
        query = (
            f"SELECT m.model_json FROM {self._FTS_TABLE} f "
            "JOIN messages m ON m.tenant_id = f.tenant_id AND m.message_id = f.message_id "
            f"WHERE {self._FTS_TABLE} MATCH ? AND f.tenant_id = ?" + base_filters +
            # Subject hits outrank body hits; sender hits sit in between.
            f" ORDER BY bm25({self._FTS_TABLE}, 4.0, 1.0, 2.0) LIMIT ?"
        )
        try:
            return self._fetch_models(query, (expression, tenant_id, *base_params, limit), MessageRecord)
        except sqlite3.OperationalError:
            return None

    def _encode_json(self, value: Any) -> str:
        return json.dumps(value, separators=(",", ":"), sort_keys=True)

    def _encode_model(self, model: BaseModel) -> str:
        return self._encode_json(model.model_dump(mode="json"))

    def _decode_model(self, model_type: type[ModelT], raw_json: str) -> ModelT:
        return model_type.model_validate(json.loads(raw_json))

    def _insert_row(self, table: str, row_data: dict[str, Any]) -> None:
        columns = ", ".join(row_data)
        placeholders = ", ".join("?" for _ in row_data)
        self._connection.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
            tuple(row_data.values()),
        )

    def _upsert_row(
        self,
        table: str,
        row_data: dict[str, Any],
        *,
        conflict_columns: list[str],
    ) -> None:
        columns = ", ".join(row_data)
        placeholders = ", ".join("?" for _ in row_data)
        updates = ", ".join(
            f"{column}=excluded.{column}"
            for column in row_data
            if column not in set(conflict_columns)
        )
        self._connection.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
            f"ON CONFLICT ({', '.join(conflict_columns)}) DO UPDATE SET {updates}",
            tuple(row_data.values()),
        )

    def _read_one(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        # The connection is shared across worker threads (check_same_thread=False),
        # so reads must hold the same lock as writes for the whole execute+fetch;
        # otherwise a read can interleave with a write transaction on the shared
        # cursor and return corrupt/empty values (e.g. json.loads("")).
        with self._lock:
            return self._connection.execute(query, params).fetchone()

    def _read_all(self, query: str, params: tuple[Any, ...] = ()) -> list[Any]:
        with self._lock:
            return self._connection.execute(query, params).fetchall()

    def _fetch_model(
        self,
        query: str,
        params: tuple[Any, ...],
        model_type: type[ModelT],
    ) -> ModelT:
        row = self._read_one(query, params)
        if row is None:
            raise PersistenceNotFoundError(model_type.__name__)
        return self._decode_model(model_type, row["model_json"])

    def _fetch_models(
        self,
        query: str,
        params: tuple[Any, ...],
        model_type: type[ModelT],
    ) -> list[ModelT]:
        rows = self._read_all(query, params)
        return [self._decode_model(model_type, row["model_json"]) for row in rows]

    def upsert_tenant(self, tenant: Tenant) -> Tenant:
        with self._transaction_context(immediate=True):
            self._upsert_row(
                "tenants",
                {
                    "id": tenant.id,
                    "name": tenant.name,
                    "created_at": tenant.created_at.isoformat(),
                    "model_json": self._encode_model(tenant),
                },
                conflict_columns=["id"],
            )
        return tenant

    def get_tenant(self, tenant_id: str) -> Tenant:
        return self._fetch_model(
            "SELECT model_json FROM tenants WHERE id = ?",
            (tenant_id,),
            Tenant,
        )

    def list_tenants(self) -> list[Tenant]:
        return self._fetch_models(
            "SELECT model_json FROM tenants ORDER BY id",
            (),
            Tenant,
        )

    def delete_tenant(self, tenant_id: str) -> bool:
        with self._transaction_context(immediate=True):
            for table in [
                "users",
                "mailboxes",
                "config_entries",
                "messages",
                "conversations",
                "events",
                "artifacts",
                "files",
                "blobs",
                "locks",
                "agent_runs",
                "rules",
            ]:
                self._connection.execute(f"DELETE FROM {table} WHERE tenant_id = ?", (tenant_id,))
            cursor = self._connection.execute("DELETE FROM tenants WHERE id = ?", (tenant_id,))
            return cursor.rowcount > 0

    def upsert_user(self, user: User) -> User:
        with self._transaction_context(immediate=True):
            self.get_tenant(user.tenant_id)
            user = user.model_copy(update={"updated_at": utc_now()})
            self._upsert_row(
                "users",
                {
                    "tenant_id": user.tenant_id,
                    "id": user.id,
                    "email": user.email,
                    "updated_at": user.updated_at.isoformat(),
                    "model_json": self._encode_model(user),
                },
                conflict_columns=["tenant_id", "id"],
            )
        return user

    def get_user(self, tenant_id: str, user_id: str) -> User:
        return self._fetch_model(
            "SELECT model_json FROM users WHERE tenant_id = ? AND id = ?",
            (tenant_id, user_id),
            User,
        )

    def list_users(self, tenant_id: str) -> list[User]:
        return self._fetch_models(
            "SELECT model_json FROM users WHERE tenant_id = ? ORDER BY id",
            (tenant_id,),
            User,
        )

    def delete_user(self, tenant_id: str, user_id: str) -> bool:
        with self._transaction_context(immediate=True):
            self._connection.execute(
                "DELETE FROM mailboxes WHERE tenant_id = ? AND user_id = ?",
                (tenant_id, user_id),
            )
            cursor = self._connection.execute(
                "DELETE FROM users WHERE tenant_id = ? AND id = ?",
                (tenant_id, user_id),
            )
            return cursor.rowcount > 0

    def upsert_mailbox(self, mailbox: Mailbox) -> Mailbox:
        with self._transaction_context(immediate=True):
            self.get_user(mailbox.tenant_id, mailbox.user_id)
            mailbox = mailbox.model_copy(update={"updated_at": utc_now()})
            self._upsert_row(
                "mailboxes",
                {
                    "tenant_id": mailbox.tenant_id,
                    "id": mailbox.id,
                    "user_id": mailbox.user_id,
                    "provider": mailbox.provider,
                    "address": mailbox.address,
                    "updated_at": mailbox.updated_at.isoformat(),
                    "model_json": self._encode_model(mailbox),
                },
                conflict_columns=["tenant_id", "id"],
            )
        return mailbox

    def get_mailbox(self, tenant_id: str, mailbox_id: str) -> Mailbox:
        return self._fetch_model(
            "SELECT model_json FROM mailboxes WHERE tenant_id = ? AND id = ?",
            (tenant_id, mailbox_id),
            Mailbox,
        )

    def list_mailboxes(self, tenant_id: str, user_id: str | None = None) -> list[Mailbox]:
        if user_id is None:
            query = "SELECT model_json FROM mailboxes WHERE tenant_id = ? ORDER BY id"
            params: tuple[Any, ...] = (tenant_id,)
        else:
            query = (
                "SELECT model_json FROM mailboxes "
                "WHERE tenant_id = ? AND user_id = ? ORDER BY id"
            )
            params = (tenant_id, user_id)
        return self._fetch_models(query, params, Mailbox)

    def delete_mailbox(self, tenant_id: str, mailbox_id: str) -> bool:
        with self._transaction_context(immediate=True):
            self._fts_delete_where("mailbox_id", tenant_id, mailbox_id)
            self._delete_provider_refs_where("mailbox_id", tenant_id, mailbox_id)
            self._connection.execute(
                "DELETE FROM messages WHERE tenant_id = ? AND mailbox_id = ?",
                (tenant_id, mailbox_id),
            )
            self._connection.execute(
                "DELETE FROM conversations WHERE tenant_id = ? AND mailbox_id = ?",
                (tenant_id, mailbox_id),
            )
            self._connection.execute(
                "DELETE FROM mailbox_views WHERE tenant_id = ? AND mailbox_id = ?",
                (tenant_id, mailbox_id),
            )
            cursor = self._connection.execute(
                "DELETE FROM mailboxes WHERE tenant_id = ? AND id = ?",
                (tenant_id, mailbox_id),
            )
            return cursor.rowcount > 0

    def get_config(
        self,
        tenant_id: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> Any | None:
        scope_id = scope_id or tenant_id
        row = self._read_one(
            "SELECT value_json FROM config_entries "
            "WHERE tenant_id = ? AND scope_type = ? AND scope_id = ? AND key = ?",
            (tenant_id, scope_type, scope_id, key),
        )
        return None if row is None else json.loads(row["value_json"])

    def set_config(
        self,
        tenant_id: str,
        key: str,
        value: Any,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> None:
        scope_id = scope_id or tenant_id
        with self._transaction_context(immediate=True):
            self._upsert_row(
                "config_entries",
                {
                    "tenant_id": tenant_id,
                    "scope_type": scope_type,
                    "scope_id": scope_id,
                    "key": key,
                    "value_json": self._encode_json(value),
                    "updated_at": utc_now().isoformat(),
                },
                conflict_columns=["tenant_id", "scope_type", "scope_id", "key"],
            )

    def delete_config(
        self,
        tenant_id: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> bool:
        scope_id = scope_id or tenant_id
        with self._transaction_context(immediate=True):
            cursor = self._connection.execute(
                "DELETE FROM config_entries "
                "WHERE tenant_id = ? AND scope_type = ? AND scope_id = ? AND key = ?",
                (tenant_id, scope_type, scope_id, key),
            )
            return cursor.rowcount > 0

    def list_config_keys(
        self,
        tenant_id: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
        prefix: str | None = None,
    ) -> list[str]:
        scope_id = scope_id or tenant_id
        query = (
            "SELECT key FROM config_entries WHERE tenant_id = ? AND scope_type = ? AND scope_id = ?"
        )
        params: list[Any] = [tenant_id, scope_type, scope_id]
        if prefix is not None:
            query += " AND key LIKE ?"
            params.append(f"{prefix}%")
        query += " ORDER BY key"
        rows = self._read_all(query, tuple(params))
        return [row["key"] for row in rows]

    def upsert_message(self, message: MessageRecord) -> MessageRecord:
        with self._transaction_context(immediate=True):
            self.get_mailbox(message.tenant_id, message.mailbox_id)
            message = message.model_copy(update={"updated_at": utc_now()})
            self._upsert_row(
                "messages",
                {
                    "tenant_id": message.tenant_id,
                    "message_id": message.message_id,
                    "conversation_id": message.conversation_id,
                    "mailbox_id": message.mailbox_id,
                    "subject": message.subject,
                    "message_date": message.date.isoformat(),
                    "model_json": self._encode_model(message),
                },
                conflict_columns=["tenant_id", "message_id"],
            )
            self._fts_index_message(message)
            self._index_provider_refs(message)
            try:
                conversation = self.get_conversation(message.tenant_id, message.conversation_id)
            except PersistenceNotFoundError:
                return message
            count = self._connection.execute(
                "SELECT COUNT(*) AS count FROM messages WHERE tenant_id = ? AND conversation_id = ?",
                (message.tenant_id, message.conversation_id),
            ).fetchone()["count"]
            last_activity_at = max(conversation.last_activity_at, message.date)
            updated_conversation = conversation.model_copy(
                update={
                    "message_count": count,
                    "last_activity_at": last_activity_at,
                    "subject": message.subject or conversation.subject,
                }
            )
            self._write_conversation(updated_conversation)
        return message

    def get_message(self, tenant_id: str, message_id: str) -> MessageRecord:
        return self._fetch_model(
            "SELECT model_json FROM messages WHERE tenant_id = ? AND message_id = ?",
            (tenant_id, message_id),
            MessageRecord,
        )

    def list_messages_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[MessageRecord]:
        return self._fetch_models(
            "SELECT model_json FROM messages "
            "WHERE tenant_id = ? AND conversation_id = ? ORDER BY message_date",
            (tenant_id, conversation_id),
            MessageRecord,
        )

    def search_messages(
        self,
        tenant_id: str,
        *,
        mailbox_ids: list[str] | None = None,
        folders: list[str] | None = None,
        tags: list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        text: str | None = None,
        conversation_ids: list[str] | None = None,
        limit: int = 200,
    ) -> list[MessageRecord]:
        """Cross-conversation message search (agentic-search §4.2).

        Indexed columns (mailbox, conversation, date) are filtered in SQL; the
        ``text`` boolean/substring match and ``tags``/``folders`` any-of filters
        are evaluated in Python over the decoded records (their metadata layout is
        not yet a first-class column). ``limit`` is applied AFTER all filters, on
        the most-recent-first ordering, so it bounds the returned result set.
        """
        filters = ""
        params: list[Any] = []
        if mailbox_ids:
            placeholders = ", ".join("?" for _ in mailbox_ids)
            filters += f" AND m.mailbox_id IN ({placeholders})"
            params.extend(mailbox_ids)
        if conversation_ids:
            placeholders = ", ".join("?" for _ in conversation_ids)
            filters += f" AND m.conversation_id IN ({placeholders})"
            params.extend(conversation_ids)
        if since is not None:
            filters += " AND m.message_date >= ?"
            params.append(since.isoformat())
        if until is not None:
            filters += " AND m.message_date <= ?"
            params.append(until.isoformat())

        # Tags/folders are still filtered in Python; over-fetch so they don't starve the limit.
        fetch_limit = limit * 4 if (folders or tags) else limit
        results: list[MessageRecord] = []

        if text and text.strip():
            ranked = self._fts_search_candidates(
                tenant_id, text, base_filters=filters, base_params=params, limit=fetch_limit
            )
            if ranked is not None:
                for message in ranked:
                    if message_matches_search_filters(message, folders=folders, tags=tags, text=None):
                        results.append(message)
                        if len(results) >= limit:
                            break
                if results:
                    return results
                # Nothing stemmed/prefix-matched: fall through to the substring scan, which
                # still catches mid-word fragments and odd tokens.

        query = "SELECT m.model_json FROM messages m WHERE m.tenant_id = ?" + filters + " ORDER BY m.message_date DESC"
        sql_params: list[Any] = [tenant_id, *params]
        if not (text and text.strip()) and not folders and not tags:
            # Pure metadata query: the limit can be pushed into SQL.
            query += " LIMIT ?"
            sql_params.append(limit)
        candidates = self._fetch_models(query, tuple(sql_params), MessageRecord)
        for message in candidates:
            if message_matches_search_filters(
                message, folders=folders, tags=tags, text=text
            ):
                results.append(message)
                if len(results) >= limit:
                    break
        return results

    def _write_conversation(self, conversation: ConversationRecord) -> None:
        self._upsert_row(
            "conversations",
            {
                "tenant_id": conversation.tenant_id,
                "id": conversation.id,
                "mailbox_id": conversation.mailbox_id,
                "state": conversation.state,
                "automation_mode": conversation.automation_mode,
                "subject": conversation.subject,
                "root_message_id": conversation.root_message_id,
                "last_activity_at": conversation.last_activity_at.isoformat(),
                "model_json": self._encode_model(conversation),
            },
            conflict_columns=["tenant_id", "id"],
        )

    def upsert_conversation(self, conversation: ConversationRecord) -> ConversationRecord:
        with self._transaction_context(immediate=True):
            if conversation.state == ConversationState.ARCHIVED and conversation.archived_at is None:
                raise InvalidStateError("archived conversations must set archived_at")
            self.get_mailbox(conversation.tenant_id, conversation.mailbox_id)
            self._write_conversation(conversation)
        return conversation

    def get_conversation(self, tenant_id: str, conversation_id: str) -> ConversationRecord:
        return self._fetch_model(
            "SELECT model_json FROM conversations WHERE tenant_id = ? AND id = ?",
            (tenant_id, conversation_id),
            ConversationRecord,
        )

    def find_conversation_by_message_id(
        self, tenant_id: str, message_id: str
    ) -> ConversationRecord | None:
        row = self._read_one(
            "SELECT conversation_id FROM messages WHERE tenant_id = ? AND message_id = ?",
            (tenant_id, message_id),
        )
        if row is None:
            return None
        return self.get_conversation(tenant_id, row["conversation_id"])

    def list_conversations(
        self,
        tenant_id: str,
        *,
        mailbox_id: str | None = None,
        state: ConversationState | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[ConversationRecord]:
        query = "SELECT model_json FROM conversations WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if mailbox_id is not None:
            query += " AND mailbox_id = ?"
            params.append(mailbox_id)
        if state is not None:
            query += " AND state = ?"
            params.append(state)
        if search is not None:
            query += " AND subject LIKE ?"
            params.append(f"%{search}%")
        query += " ORDER BY last_activity_at DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        return self._fetch_models(query, tuple(params), ConversationRecord)

    def delete_conversation(self, tenant_id: str, conversation_id: str) -> bool:
        with self._transaction_context(immediate=True):
            self._connection.execute(
                "DELETE FROM events WHERE tenant_id = ? AND conversation_id = ?",
                (tenant_id, conversation_id),
            )
            self._connection.execute(
                "DELETE FROM artifacts WHERE tenant_id = ? AND conversation_id = ?",
                (tenant_id, conversation_id),
            )
            self._connection.execute(
                "DELETE FROM files WHERE tenant_id = ? AND conversation_id = ?",
                (tenant_id, conversation_id),
            )
            self._fts_delete_where("conversation_id", tenant_id, conversation_id)
            self._delete_provider_refs_where("conversation_id", tenant_id, conversation_id)
            self._connection.execute(
                "DELETE FROM messages WHERE tenant_id = ? AND conversation_id = ?",
                (tenant_id, conversation_id),
            )
            self._connection.execute(
                "DELETE FROM agent_runs WHERE tenant_id = ? AND conversation_id = ?",
                (tenant_id, conversation_id),
            )
            self._connection.execute(
                "DELETE FROM mailbox_views WHERE tenant_id = ? AND conversation_id = ?",
                (tenant_id, conversation_id),
            )
            cursor = self._connection.execute(
                "DELETE FROM conversations WHERE tenant_id = ? AND id = ?",
                (tenant_id, conversation_id),
            )
            return cursor.rowcount > 0

    def upsert_mailbox_view(self, view: MailboxView) -> MailboxView:
        with self._transaction_context(immediate=True):
            self.get_mailbox(view.tenant_id, view.mailbox_id)
            self._upsert_row(
                "mailbox_views",
                {
                    "tenant_id": view.tenant_id,
                    "conversation_id": view.conversation_id,
                    "mailbox_id": view.mailbox_id,
                    "model_json": self._encode_model(view),
                },
                conflict_columns=["tenant_id", "conversation_id", "mailbox_id"],
            )
        return view

    def get_mailbox_view(
        self, tenant_id: str, conversation_id: str, mailbox_id: str
    ) -> MailboxView | None:
        row = self._read_one(
            "SELECT model_json FROM mailbox_views "
            "WHERE tenant_id = ? AND conversation_id = ? AND mailbox_id = ?",
            (tenant_id, conversation_id, mailbox_id),
        )
        if row is None:
            return None
        return MailboxView.model_validate_json(row["model_json"])

    def list_mailbox_views_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[MailboxView]:
        return self._fetch_models(
            "SELECT model_json FROM mailbox_views "
            "WHERE tenant_id = ? AND conversation_id = ? ORDER BY mailbox_id",
            (tenant_id, conversation_id),
            MailboxView,
        )

    def list_mailbox_views_by_mailbox(
        self, tenant_id: str, mailbox_id: str
    ) -> list[MailboxView]:
        return self._fetch_models(
            "SELECT model_json FROM mailbox_views "
            "WHERE tenant_id = ? AND mailbox_id = ?",
            (tenant_id, mailbox_id),
            MailboxView,
        )

    def append_event(self, tenant_id: str, conversation_id: str, event: Event) -> Event:
        with self._transaction_context(immediate=True):
            conversation = self.get_conversation(tenant_id, conversation_id)
            row = self._connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) AS max_sequence FROM events "
                "WHERE tenant_id = ? AND conversation_id = ?",
                (tenant_id, conversation_id),
            ).fetchone()
            next_sequence = int(row["max_sequence"]) + 1
            if event.sequence is not None and event.sequence != next_sequence:
                raise PersistenceConflictError(
                    f"expected event sequence {next_sequence}, got {event.sequence}"
                )
            stored_event = event.model_copy(update={"sequence": next_sequence})
            # Idempotent on the (tenant_id, event_id) primary key: a duplicate
            # event id (e.g. a double-submitted chat message carrying the same
            # client message id) is ignored, and we return the stored original.
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO events "
                "(tenant_id, conversation_id, event_id, sequence, type, timestamp, model_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    tenant_id,
                    conversation_id,
                    stored_event.id,
                    stored_event.sequence,
                    str(stored_event.type),
                    stored_event.timestamp.isoformat(),
                    self._encode_json(stored_event.to_dict()),
                ),
            )
            if cursor.rowcount == 0:
                existing = self._read_one(
                    "SELECT model_json FROM events WHERE tenant_id = ? AND event_id = ?",
                    (tenant_id, stored_event.id),
                )
                return Event.from_dict(json.loads(existing["model_json"]))
            updated_conversation = conversation.model_copy(
                update={
                    "event_count": next_sequence,
                    "last_activity_at": max(conversation.last_activity_at, stored_event.timestamp),
                }
            )
            self._write_conversation(updated_conversation)
            return stored_event

    def list_events(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        after_sequence: int | None = None,
        types: Iterable[EventType] | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        query = "SELECT model_json FROM events WHERE tenant_id = ? AND conversation_id = ?"
        params: list[Any] = [tenant_id, conversation_id]
        if after_sequence is not None:
            query += " AND sequence > ?"
            params.append(after_sequence)
        if types:
            normalized_types = [str(event_type) for event_type in types]
            query += f" AND type IN ({', '.join('?' for _ in normalized_types)})"
            params.extend(normalized_types)
        query += " ORDER BY sequence"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = self._read_all(query, tuple(params))
        return [Event.from_dict(json.loads(row["model_json"])) for row in rows]

    def count_events(self, tenant_id: str, conversation_id: str) -> int:
        row = self._read_one(
            "SELECT COUNT(*) AS count FROM events WHERE tenant_id = ? AND conversation_id = ?",
            (tenant_id, conversation_id),
        )
        return int(row["count"])

    def create_artifact(self, artifact: ArtifactRecord) -> ArtifactRecord:
        with self._transaction_context(immediate=True):
            self.get_conversation(artifact.tenant_id, artifact.conversation_id)
            self._insert_row(
                "artifacts",
                {
                    "tenant_id": artifact.tenant_id,
                    "id": artifact.id,
                    "conversation_id": artifact.conversation_id,
                    "type": artifact.type,
                    "state": artifact.state,
                    "version": artifact.version,
                    "updated_at": artifact.updated_at.isoformat(),
                    "model_json": self._encode_model(artifact),
                },
            )
        return artifact

    def get_artifact(self, tenant_id: str, artifact_id: str) -> ArtifactRecord:
        return self._fetch_model(
            "SELECT model_json FROM artifacts WHERE tenant_id = ? AND id = ?",
            (tenant_id, artifact_id),
            ArtifactRecord,
        )

    def update_artifact(
        self, tenant_id: str, artifact_id: str, patch: dict[str, Any]
    ) -> ArtifactRecord:
        with self._transaction_context(immediate=True):
            artifact = self.get_artifact(tenant_id, artifact_id)
            updated = artifact.model_copy(update={**patch, "updated_at": utc_now()})
            self._upsert_row(
                "artifacts",
                {
                    "tenant_id": updated.tenant_id,
                    "id": updated.id,
                    "conversation_id": updated.conversation_id,
                    "type": updated.type,
                    "state": updated.state,
                    "version": updated.version,
                    "updated_at": updated.updated_at.isoformat(),
                    "model_json": self._encode_model(updated),
                },
                conflict_columns=["tenant_id", "id"],
            )
            return updated

    def list_artifacts_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[ArtifactRecord]:
        return self._fetch_models(
            "SELECT model_json FROM artifacts WHERE tenant_id = ? AND conversation_id = ? "
            "ORDER BY updated_at DESC",
            (tenant_id, conversation_id),
            ArtifactRecord,
        )

    def delete_artifact(self, tenant_id: str, artifact_id: str) -> bool:
        with self._transaction_context(immediate=True):
            cursor = self._connection.execute(
                "DELETE FROM artifacts WHERE tenant_id = ? AND id = ?",
                (tenant_id, artifact_id),
            )
            return cursor.rowcount > 0

    # --- Virtual file system: blobs + versioned files ---

    def put_blob(self, tenant_id: str, data: bytes) -> str:
        blob_ref = hashlib.sha256(data).hexdigest()
        with self._transaction_context(immediate=True):
            self._upsert_row(
                "blobs",
                {
                    "tenant_id": tenant_id,
                    "blob_ref": blob_ref,
                    "data_b64": base64.b64encode(data).decode("ascii"),
                },
                conflict_columns=["tenant_id", "blob_ref"],
            )
        return blob_ref

    def get_blob(self, tenant_id: str, blob_ref: str) -> bytes:
        row = self._read_one(
            "SELECT data_b64 FROM blobs WHERE tenant_id = ? AND blob_ref = ?",
            (tenant_id, blob_ref),
        )
        if row is None:
            raise PersistenceNotFoundError(f"blob {blob_ref}")
        return base64.b64decode(row["data_b64"])

    def delete_blob(self, tenant_id: str, blob_ref: str) -> bool:
        with self._transaction_context(immediate=True):
            cursor = self._connection.execute(
                "DELETE FROM blobs WHERE tenant_id = ? AND blob_ref = ?",
                (tenant_id, blob_ref),
            )
            return cursor.rowcount > 0

    def create_file(self, file: FileRecord) -> FileRecord:
        with self._transaction_context(immediate=True):
            self.get_conversation(file.tenant_id, file.conversation_id)
            self._insert_row(
                "files",
                {
                    "tenant_id": file.tenant_id,
                    "id": file.id,
                    "conversation_id": file.conversation_id,
                    "path": file.path,
                    "version": file.version,
                    "state": file.state,
                    "updated_at": file.updated_at.isoformat(),
                    "model_json": self._encode_model(file),
                },
            )
        return file

    def get_file(self, tenant_id: str, file_id: str) -> FileRecord:
        return self._fetch_model(
            "SELECT model_json FROM files WHERE tenant_id = ? AND id = ?",
            (tenant_id, file_id),
            FileRecord,
        )

    def update_file(self, tenant_id: str, file_id: str, patch: dict[str, Any]) -> FileRecord:
        with self._transaction_context(immediate=True):
            file = self.get_file(tenant_id, file_id)
            updated = file.model_copy(update={**patch, "updated_at": utc_now()})
            self._upsert_row(
                "files",
                {
                    "tenant_id": updated.tenant_id,
                    "id": updated.id,
                    "conversation_id": updated.conversation_id,
                    "path": updated.path,
                    "version": updated.version,
                    "state": updated.state,
                    "updated_at": updated.updated_at.isoformat(),
                    "model_json": self._encode_model(updated),
                },
                conflict_columns=["tenant_id", "id"],
            )
            return updated

    def list_files_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[FileRecord]:
        return self._fetch_models(
            "SELECT model_json FROM files WHERE tenant_id = ? AND conversation_id = ? "
            "ORDER BY path, version",
            (tenant_id, conversation_id),
            FileRecord,
        )

    def latest_file_by_path(
        self, tenant_id: str, conversation_id: str, path: str
    ) -> FileRecord | None:
        row = self._read_one(
            "SELECT model_json FROM files WHERE tenant_id = ? AND conversation_id = ? AND path = ? "
            "ORDER BY version DESC LIMIT 1",
            (tenant_id, conversation_id, path),
        )
        if row is None:
            return None
        return self._decode_model(FileRecord, row["model_json"])

    def delete_file(self, tenant_id: str, file_id: str) -> bool:
        with self._transaction_context(immediate=True):
            cursor = self._connection.execute(
                "DELETE FROM files WHERE tenant_id = ? AND id = ?",
                (tenant_id, file_id),
            )
            return cursor.rowcount > 0

    def inspect_lock(self, tenant_id: str, key: str) -> LockRecord | None:
        row = self._read_one(
            "SELECT model_json FROM locks WHERE tenant_id = ? AND key = ?",
            (tenant_id, key),
        )
        if row is None:
            return None
        lock = self._decode_model(LockRecord, row["model_json"])
        if lock.expires_at <= utc_now():
            with self._transaction_context(immediate=True):
                self._connection.execute(
                    "DELETE FROM locks WHERE tenant_id = ? AND key = ?",
                    (tenant_id, key),
                )
            return None
        return lock

    def acquire_lock(self, tenant_id: str, key: str, holder: str, ttl_ms: int) -> LockRecord:
        with self._transaction_context(immediate=True):
            existing = self.inspect_lock(tenant_id, key)
            if existing is not None and existing.holder != holder:
                raise LockContentionError(f"lock {key} is held by {existing.holder}")
            now = utc_now()
            lock = LockRecord(
                tenant_id=tenant_id,
                key=key,
                holder=holder,
                acquired_at=now,
                expires_at=now + timedelta(milliseconds=ttl_ms),
                renewals=existing.renewals if existing is not None else 0,
            )
            self._upsert_row(
                "locks",
                {
                    "tenant_id": tenant_id,
                    "key": key,
                    "holder": holder,
                    "expires_at": lock.expires_at.isoformat(),
                    "model_json": self._encode_model(lock),
                },
                conflict_columns=["tenant_id", "key"],
            )
            return lock

    def renew_lock(self, tenant_id: str, key: str, holder: str, ttl_ms: int) -> bool:
        with self._transaction_context(immediate=True):
            lock = self.inspect_lock(tenant_id, key)
            if lock is None or lock.holder != holder:
                return False
            renewed = lock.model_copy(
                update={
                    "expires_at": utc_now() + timedelta(milliseconds=ttl_ms),
                    "renewals": lock.renewals + 1,
                }
            )
            self._upsert_row(
                "locks",
                {
                    "tenant_id": tenant_id,
                    "key": key,
                    "holder": holder,
                    "expires_at": renewed.expires_at.isoformat(),
                    "model_json": self._encode_model(renewed),
                },
                conflict_columns=["tenant_id", "key"],
            )
            return True

    def release_lock(self, tenant_id: str, key: str, holder: str) -> bool:
        with self._transaction_context(immediate=True):
            lock = self.inspect_lock(tenant_id, key)
            if lock is None or lock.holder != holder:
                return False
            cursor = self._connection.execute(
                "DELETE FROM locks WHERE tenant_id = ? AND key = ? AND holder = ?",
                (tenant_id, key, holder),
            )
            return cursor.rowcount > 0

    def enqueue_trigger(self, record: QueuedTriggerRecord) -> QueuedTriggerRecord:
        with self._transaction_context(immediate=True):
            self._insert_row(
                "queued_triggers",
                {
                    "tenant_id": record.tenant_id,
                    "id": record.id,
                    "conversation_id": record.conversation_id,
                    "enqueued_at": record.enqueued_at.isoformat(),
                    "model_json": self._encode_model(record),
                },
            )
        return record

    def list_queued_triggers(
        self, tenant_id: str, conversation_id: str
    ) -> list[QueuedTriggerRecord]:
        rows = self._read_all(
            "SELECT model_json FROM queued_triggers "
            "WHERE tenant_id = ? AND conversation_id = ? ORDER BY enqueued_at ASC, id ASC",
            (tenant_id, conversation_id),
        )
        return [self._decode_model(QueuedTriggerRecord, row["model_json"]) for row in rows]

    def drain_queued_triggers(
        self, tenant_id: str, conversation_id: str
    ) -> list[QueuedTriggerRecord]:
        # Select-then-delete in one immediate (write-locked) transaction so a row
        # is claimed by exactly one worker even under cross-process contention.
        with self._transaction_context(immediate=True):
            rows = self._connection.execute(
                "SELECT model_json FROM queued_triggers "
                "WHERE tenant_id = ? AND conversation_id = ? ORDER BY enqueued_at ASC, id ASC",
                (tenant_id, conversation_id),
            ).fetchall()
            if not rows:
                return []
            self._connection.execute(
                "DELETE FROM queued_triggers WHERE tenant_id = ? AND conversation_id = ?",
                (tenant_id, conversation_id),
            )
        return [self._decode_model(QueuedTriggerRecord, row["model_json"]) for row in rows]

    def create_agent_run(self, run: AgentRunRecord) -> AgentRunRecord:
        with self._transaction_context(immediate=True):
            self.get_conversation(run.tenant_id, run.conversation_id)
            self._insert_row(
                "agent_runs",
                {
                    "tenant_id": run.tenant_id,
                    "id": run.id,
                    "conversation_id": run.conversation_id,
                    "state": run.state,
                    "started_at": run.started_at.isoformat(),
                    "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                    "model_json": self._encode_model(run),
                },
            )
        return run

    def update_agent_run(
        self, tenant_id: str, run_id: str, patch: dict[str, Any]
    ) -> AgentRunRecord:
        with self._transaction_context(immediate=True):
            run = self._fetch_model(
                "SELECT model_json FROM agent_runs WHERE tenant_id = ? AND id = ?",
                (tenant_id, run_id),
                AgentRunRecord,
            )
            updated = run.model_copy(update=patch)
            self._upsert_row(
                "agent_runs",
                {
                    "tenant_id": updated.tenant_id,
                    "id": updated.id,
                    "conversation_id": updated.conversation_id,
                    "state": updated.state,
                    "started_at": updated.started_at.isoformat(),
                    "completed_at": updated.completed_at.isoformat()
                    if updated.completed_at
                    else None,
                    "model_json": self._encode_model(updated),
                },
                conflict_columns=["tenant_id", "id"],
            )
            return updated

    def get_active_run(self, tenant_id: str, conversation_id: str) -> AgentRunRecord | None:
        row = self._read_one(
            "SELECT model_json FROM agent_runs WHERE tenant_id = ? AND conversation_id = ? "
            "AND state = ? ORDER BY started_at DESC LIMIT 1",
            (tenant_id, conversation_id, "running"),
        )
        return None if row is None else self._decode_model(AgentRunRecord, row["model_json"])

    def list_runs(self, tenant_id: str, conversation_id: str) -> list[AgentRunRecord]:
        return self._fetch_models(
            "SELECT model_json FROM agent_runs WHERE tenant_id = ? AND conversation_id = ? "
            "ORDER BY started_at DESC",
            (tenant_id, conversation_id),
            AgentRunRecord,
        )

    def upsert_rule(self, rule: RuleRecord) -> RuleRecord:
        with self._transaction_context(immediate=True):
            rule = rule.model_copy(update={"updated_at": utc_now()})
            self._upsert_row(
                "rules",
                {
                    "tenant_id": rule.tenant_id,
                    "id": rule.id,
                    "name": rule.name,
                    "enabled": 1 if rule.enabled else 0,
                    "updated_at": rule.updated_at.isoformat(),
                    "model_json": self._encode_model(rule),
                },
                conflict_columns=["tenant_id", "id"],
            )
        return rule

    def get_rule(self, tenant_id: str, rule_id: str) -> RuleRecord:
        return self._fetch_model(
            "SELECT model_json FROM rules WHERE tenant_id = ? AND id = ?",
            (tenant_id, rule_id),
            RuleRecord,
        )

    def list_rules(
        self,
        tenant_id: str,
        *,
        enabled_only: bool = False,
    ) -> list[RuleRecord]:
        query = "SELECT model_json FROM rules WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if enabled_only:
            query += " AND enabled = 1"
        query += " ORDER BY updated_at DESC"
        return self._fetch_models(query, tuple(params), RuleRecord)

    def delete_rule(self, tenant_id: str, rule_id: str) -> bool:
        with self._transaction_context(immediate=True):
            cursor = self._connection.execute(
                "DELETE FROM rules WHERE tenant_id = ? AND id = ?",
                (tenant_id, rule_id),
            )
            return cursor.rowcount > 0

    # --- Domain 10 T-A.2 — Groups, Distribution Lists & Membership ---

    def upsert_group(self, group: Group) -> Group:
        with self._transaction_context(immediate=True):
            self.get_tenant(group.tenant_id)
            group = group.model_copy(update={"updated_at": utc_now()})
            self._upsert_row(
                "groups",
                {
                    "tenant_id": group.tenant_id,
                    "id": group.id,
                    "kind": group.kind,
                    "updated_at": group.updated_at.isoformat(),
                    "model_json": self._encode_model(group),
                },
                conflict_columns=["tenant_id", "id"],
            )
        return group

    def get_group(self, tenant_id: str, group_id: str) -> Group:
        return self._fetch_model(
            "SELECT model_json FROM groups WHERE tenant_id = ? AND id = ?",
            (tenant_id, group_id),
            Group,
        )

    def list_groups(self, tenant_id: str) -> list[Group]:
        return self._fetch_models(
            "SELECT model_json FROM groups WHERE tenant_id = ? ORDER BY id",
            (tenant_id,),
            Group,
        )

    def delete_group(self, tenant_id: str, group_id: str) -> bool:
        with self._transaction_context(immediate=True):
            self._connection.execute(
                "DELETE FROM memberships WHERE tenant_id = ? AND group_id = ?",
                (tenant_id, group_id),
            )
            cursor = self._connection.execute(
                "DELETE FROM groups WHERE tenant_id = ? AND id = ?",
                (tenant_id, group_id),
            )
            return cursor.rowcount > 0

    def upsert_membership(self, membership: Membership) -> Membership:
        with self._transaction_context(immediate=True):
            self.get_group(membership.tenant_id, membership.group_id)
            self.get_user(membership.tenant_id, membership.user_id)
            membership = membership.model_copy(update={"updated_at": utc_now()})
            self._upsert_row(
                "memberships",
                {
                    "tenant_id": membership.tenant_id,
                    "group_id": membership.group_id,
                    "user_id": membership.user_id,
                    "updated_at": membership.updated_at.isoformat(),
                    "model_json": self._encode_model(membership),
                },
                conflict_columns=["tenant_id", "group_id", "user_id"],
            )
        return membership

    def get_membership(
        self, tenant_id: str, group_id: str, user_id: str
    ) -> Membership:
        return self._fetch_model(
            "SELECT model_json FROM memberships "
            "WHERE tenant_id = ? AND group_id = ? AND user_id = ?",
            (tenant_id, group_id, user_id),
            Membership,
        )

    def list_memberships_by_group(
        self, tenant_id: str, group_id: str
    ) -> list[Membership]:
        return self._fetch_models(
            "SELECT model_json FROM memberships "
            "WHERE tenant_id = ? AND group_id = ? ORDER BY user_id",
            (tenant_id, group_id),
            Membership,
        )

    def list_memberships_by_user(
        self, tenant_id: str, user_id: str
    ) -> list[Membership]:
        return self._fetch_models(
            "SELECT model_json FROM memberships "
            "WHERE tenant_id = ? AND user_id = ? ORDER BY group_id",
            (tenant_id, user_id),
            Membership,
        )

    def delete_membership(
        self, tenant_id: str, group_id: str, user_id: str
    ) -> bool:
        with self._transaction_context(immediate=True):
            cursor = self._connection.execute(
                "DELETE FROM memberships "
                "WHERE tenant_id = ? AND group_id = ? AND user_id = ?",
                (tenant_id, group_id, user_id),
            )
            return cursor.rowcount > 0
