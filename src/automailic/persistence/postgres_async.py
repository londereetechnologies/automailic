"""Native-async Postgres persistence driver for shared and cloud deployments.

This is the async counterpart of :class:`automailic.persistence.postgres.PostgresPersistenceDriver`.
It speaks to Postgres through ``psycopg.AsyncConnection`` so the event loop never
blocks on a query and no thread-pool hop is needed (unlike the sync driver, which
``ThreadedAsyncPersistenceDriver`` wraps in ``asyncio.to_thread``).

Concurrency model — faithful to the sync driver's single-connection design: one
connection guarded by a *reentrant* async lock keyed on the running task. A single
``psycopg.AsyncConnection`` cannot be used by two coroutines at once (their awaits
would interleave mid-statement), so every connection access is serialized through
the lock. Re-entrancy lets a write transaction call read/write helpers on the same
task without deadlocking; cross-task access blocks until the active transaction
tree completes. Scaling past one connection (a pool) is a later enhancement and
would change these semantics — Postgres' own SERIALIZABLE isolation already backs
the transactional methods.

Construction is async (the connection must be awaited), so build it via the
``create`` classmethod::

    driver = await PostgresAsyncPersistenceDriver.create(dsn)

``ensure_async_persistence`` recognises it as already-async and uses it natively.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, AsyncIterator, Iterable, TypeVar

try:
    import psycopg
    from psycopg import IsolationLevel
    from psycopg.rows import dict_row
except ImportError as exc:  # pragma: no cover - depends on the install
    raise ImportError(
        'Postgres persistence needs psycopg: install it with pip install "automailic[postgres]"'
    ) from exc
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
    PersistenceNotFoundError,
    message_matches_search_filters,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


class _ReentrantAsyncLock:
    """A task-reentrant async lock.

    Behaves like ``asyncio.Lock`` across tasks, but a task that already holds it
    re-acquires instantly (depth-counted). This lets a method holding the
    connection for a transaction call sub-helpers that also guard the connection
    without deadlocking — the async analogue of ``threading.RLock``.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        self._depth = 0

    async def acquire(self) -> None:
        task = asyncio.current_task()
        if self._owner is task and task is not None:
            self._depth += 1
            return
        await self._lock.acquire()
        self._owner = task
        self._depth = 1

    def release(self) -> None:
        if self._owner is not asyncio.current_task():
            raise RuntimeError("release of un-owned reentrant lock")
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


class PostgresAsyncPersistenceDriver:
    SCHEMA_VERSION = 1

    def __init__(self, dsn: str, *, connect_timeout: int = 10) -> None:
        self._dsn = dsn
        self._connect_timeout = connect_timeout
        self._connection: psycopg.AsyncConnection[Any] | None = None
        self._lock = _ReentrantAsyncLock()

    @classmethod
    async def create(cls, dsn: str, *, connect_timeout: int = 10) -> "PostgresAsyncPersistenceDriver":
        self = cls(dsn, connect_timeout=connect_timeout)
        # autocommit=True keeps standalone reads from leaving an idle-in-transaction
        # snapshot open; every write is still atomically bracketed by an explicit
        # ``conn.transaction()`` block (see ``_transaction_context``), which uses the
        # connection's configured isolation level.
        conn = await psycopg.AsyncConnection.connect(
            dsn,
            autocommit=True,
            connect_timeout=connect_timeout,
            row_factory=dict_row,
        )
        await conn.set_isolation_level(IsolationLevel.SERIALIZABLE)
        self._connection = conn
        await self._initialize_schema()
        return self

    @property
    def _conn(self) -> psycopg.AsyncConnection[Any]:
        if self._connection is None:
            raise RuntimeError("driver not connected; build it via PostgresAsyncPersistenceDriver.create()")
        return self._connection

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()

    # --- connection guard + fetch helpers ---------------------------------------

    @asynccontextmanager
    async def _guard(self) -> AsyncIterator[None]:
        await self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    async def _exec(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        async with self._guard():
            return await self._conn.execute(query, params)

    async def _one(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        async with self._guard():
            cursor = await self._conn.execute(query, params)
            return await cursor.fetchone()

    async def _all(self, query: str, params: tuple[Any, ...] = ()) -> list[Any]:
        async with self._guard():
            cursor = await self._conn.execute(query, params)
            return await cursor.fetchall()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["PostgresAsyncPersistenceDriver"]:
        async with self._transaction_context(serializable=True):
            yield self

    @asynccontextmanager
    async def _transaction_context(self, *, serializable: bool = True) -> AsyncIterator[None]:
        # The reentrant guard serializes all access to the single connection; psycopg's
        # own ``transaction()`` brackets the work with BEGIN/COMMIT (and turns a nested
        # call on the same connection into a SAVEPOINT automatically), at the SERIALIZABLE
        # isolation configured on the connection. ``serializable`` is retained for
        # call-site compatibility; isolation is now a connection-level setting.
        del serializable
        async with self._guard():
            async with self._conn.transaction():
                yield

    async def _initialize_schema(self) -> None:
        async with self._transaction_context(serializable=True):
            for statement in _SCHEMA_STATEMENTS:
                await self._conn.execute(statement)
            version_row = await (await self._conn.execute(
                "SELECT version FROM schema_migrations WHERE version = %s",
                (self.SCHEMA_VERSION,),
            )).fetchone()
            if version_row is None:
                await self._conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (%s, %s)",
                    (self.SCHEMA_VERSION, utc_now()),
                )

    # --- encode/decode (pure) ----------------------------------------------------

    def _encode_json(self, value: Any) -> str:
        return json.dumps(value, separators=(",", ":"), sort_keys=True)

    def _encode_model(self, model: BaseModel) -> str:
        return self._encode_json(model.model_dump(mode="json"))

    def _decode_model(self, model_type: type[ModelT], raw_json: Any) -> ModelT:
        payload = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
        return model_type.model_validate(payload)

    def _decode_json(self, raw_json: Any) -> dict[str, Any]:
        return json.loads(raw_json) if isinstance(raw_json, str) else raw_json

    # --- row helpers -------------------------------------------------------------

    async def _insert_row(self, table: str, row_data: dict[str, Any]) -> None:
        columns = ", ".join(row_data)
        placeholders = ", ".join("%s" for _ in row_data)
        await self._exec(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
            tuple(row_data.values()),
        )

    async def _upsert_row(
        self,
        table: str,
        row_data: dict[str, Any],
        *,
        conflict_columns: list[str],
    ) -> None:
        columns = ", ".join(row_data)
        placeholders = ", ".join("%s" for _ in row_data)
        updates = ", ".join(
            f"{column}=excluded.{column}"
            for column in row_data
            if column not in set(conflict_columns)
        )
        await self._exec(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
            f"ON CONFLICT ({', '.join(conflict_columns)}) DO UPDATE SET {updates}",
            tuple(row_data.values()),
        )

    async def _fetch_model(
        self, query: str, params: tuple[Any, ...], model_type: type[ModelT]
    ) -> ModelT:
        row = await self._one(query, params)
        if row is None:
            raise PersistenceNotFoundError(model_type.__name__)
        return self._decode_model(model_type, row["model_json"])

    async def _fetch_models(
        self, query: str, params: tuple[Any, ...], model_type: type[ModelT]
    ) -> list[ModelT]:
        rows = await self._all(query, params)
        return [self._decode_model(model_type, row["model_json"]) for row in rows]

    # --- tenants -----------------------------------------------------------------

    async def upsert_tenant(self, tenant: Tenant) -> Tenant:
        async with self._transaction_context(serializable=True):
            await self._upsert_row(
                "tenants",
                {
                    "id": tenant.id,
                    "name": tenant.name,
                    "created_at": tenant.created_at,
                    "model_json": self._encode_json(tenant.model_dump(mode="json")),
                },
                conflict_columns=["id"],
            )
        return tenant

    async def get_tenant(self, tenant_id: str) -> Tenant:
        return await self._fetch_model(
            "SELECT model_json FROM tenants WHERE id = %s", (tenant_id,), Tenant
        )

    async def list_tenants(self) -> list[Tenant]:
        return await self._fetch_models("SELECT model_json FROM tenants ORDER BY id", (), Tenant)

    async def delete_tenant(self, tenant_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            for table in [
                "users", "mailboxes", "config_entries", "messages", "conversations",
                "events", "artifacts", "files", "blobs", "locks", "agent_runs", "rules",
            ]:
                await self._exec(f"DELETE FROM {table} WHERE tenant_id = %s", (tenant_id,))
            cursor = await self._exec("DELETE FROM tenants WHERE id = %s", (tenant_id,))
            return cursor.rowcount > 0

    # --- users -------------------------------------------------------------------

    async def upsert_user(self, user: User) -> User:
        async with self._transaction_context(serializable=True):
            await self.get_tenant(user.tenant_id)
            user = user.model_copy(update={"updated_at": utc_now()})
            await self._upsert_row(
                "users",
                {
                    "tenant_id": user.tenant_id,
                    "id": user.id,
                    "email": user.email,
                    "updated_at": user.updated_at,
                    "model_json": self._encode_json(user.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "id"],
            )
        return user

    async def get_user(self, tenant_id: str, user_id: str) -> User:
        return await self._fetch_model(
            "SELECT model_json FROM users WHERE tenant_id = %s AND id = %s",
            (tenant_id, user_id),
            User,
        )

    async def list_users(self, tenant_id: str) -> list[User]:
        return await self._fetch_models(
            "SELECT model_json FROM users WHERE tenant_id = %s ORDER BY id", (tenant_id,), User
        )

    async def delete_user(self, tenant_id: str, user_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            await self._exec(
                "DELETE FROM mailboxes WHERE tenant_id = %s AND user_id = %s", (tenant_id, user_id)
            )
            cursor = await self._exec(
                "DELETE FROM users WHERE tenant_id = %s AND id = %s", (tenant_id, user_id)
            )
            return cursor.rowcount > 0

    # --- mailboxes ---------------------------------------------------------------

    async def upsert_mailbox(self, mailbox: Mailbox) -> Mailbox:
        async with self._transaction_context(serializable=True):
            await self.get_user(mailbox.tenant_id, mailbox.user_id)
            mailbox = mailbox.model_copy(update={"updated_at": utc_now()})
            await self._upsert_row(
                "mailboxes",
                {
                    "tenant_id": mailbox.tenant_id,
                    "id": mailbox.id,
                    "user_id": mailbox.user_id,
                    "provider": mailbox.provider,
                    "address": mailbox.address,
                    "updated_at": mailbox.updated_at,
                    "model_json": self._encode_json(mailbox.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "id"],
            )
        return mailbox

    async def get_mailbox(self, tenant_id: str, mailbox_id: str) -> Mailbox:
        return await self._fetch_model(
            "SELECT model_json FROM mailboxes WHERE tenant_id = %s AND id = %s",
            (tenant_id, mailbox_id),
            Mailbox,
        )

    async def list_mailboxes(self, tenant_id: str, user_id: str | None = None) -> list[Mailbox]:
        if user_id is None:
            query = "SELECT model_json FROM mailboxes WHERE tenant_id = %s ORDER BY id"
            params: tuple[Any, ...] = (tenant_id,)
        else:
            query = "SELECT model_json FROM mailboxes WHERE tenant_id = %s AND user_id = %s ORDER BY id"
            params = (tenant_id, user_id)
        return await self._fetch_models(query, params, Mailbox)

    async def delete_mailbox(self, tenant_id: str, mailbox_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            await self._exec(
                "DELETE FROM messages WHERE tenant_id = %s AND mailbox_id = %s", (tenant_id, mailbox_id)
            )
            await self._exec(
                "DELETE FROM conversations WHERE tenant_id = %s AND mailbox_id = %s", (tenant_id, mailbox_id)
            )
            await self._exec(
                "DELETE FROM mailbox_views WHERE tenant_id = %s AND mailbox_id = %s", (tenant_id, mailbox_id)
            )
            cursor = await self._exec(
                "DELETE FROM mailboxes WHERE tenant_id = %s AND id = %s", (tenant_id, mailbox_id)
            )
            return cursor.rowcount > 0

    # --- config ------------------------------------------------------------------

    async def get_config(
        self, tenant_id: str, key: str, *, scope_type: str = "tenant", scope_id: str | None = None
    ) -> Any | None:
        scope_id = scope_id or tenant_id
        row = await self._one(
            "SELECT value_json FROM config_entries "
            "WHERE tenant_id = %s AND scope_type = %s AND scope_id = %s AND key = %s",
            (tenant_id, scope_type, scope_id, key),
        )
        return None if row is None else row["value_json"]

    async def set_config(
        self, tenant_id: str, key: str, value: Any, *, scope_type: str = "tenant", scope_id: str | None = None
    ) -> None:
        scope_id = scope_id or tenant_id
        async with self._transaction_context(serializable=True):
            await self._upsert_row(
                "config_entries",
                {
                    "tenant_id": tenant_id,
                    "scope_type": scope_type,
                    "scope_id": scope_id,
                    "key": key,
                    "value_json": self._encode_json(value),
                    "updated_at": utc_now(),
                },
                conflict_columns=["tenant_id", "scope_type", "scope_id", "key"],
            )

    async def delete_config(
        self, tenant_id: str, key: str, *, scope_type: str = "tenant", scope_id: str | None = None
    ) -> bool:
        scope_id = scope_id or tenant_id
        async with self._transaction_context(serializable=True):
            cursor = await self._exec(
                "DELETE FROM config_entries "
                "WHERE tenant_id = %s AND scope_type = %s AND scope_id = %s AND key = %s",
                (tenant_id, scope_type, scope_id, key),
            )
            return cursor.rowcount > 0

    async def list_config_keys(
        self,
        tenant_id: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
        prefix: str | None = None,
    ) -> list[str]:
        scope_id = scope_id or tenant_id
        query = "SELECT key FROM config_entries WHERE tenant_id = %s AND scope_type = %s AND scope_id = %s"
        params: list[Any] = [tenant_id, scope_type, scope_id]
        if prefix is not None:
            query += " AND key LIKE %s"
            params.append(f"{prefix}%")
        query += " ORDER BY key"
        rows = await self._all(query, tuple(params))
        return [row["key"] for row in rows]

    # --- messages ----------------------------------------------------------------

    async def upsert_message(self, message: MessageRecord) -> MessageRecord:
        async with self._transaction_context(serializable=True):
            await self.get_mailbox(message.tenant_id, message.mailbox_id)
            message = message.model_copy(update={"updated_at": utc_now()})
            await self._upsert_row(
                "messages",
                {
                    "tenant_id": message.tenant_id,
                    "message_id": message.message_id,
                    "conversation_id": message.conversation_id,
                    "mailbox_id": message.mailbox_id,
                    "subject": message.subject,
                    "message_date": message.date,
                    "model_json": self._encode_json(message.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "message_id"],
            )
            try:
                conversation = await self.get_conversation(message.tenant_id, message.conversation_id)
            except PersistenceNotFoundError:
                return message
            count_row = await self._one(
                "SELECT COUNT(*) AS count FROM messages WHERE tenant_id = %s AND conversation_id = %s",
                (message.tenant_id, message.conversation_id),
            )
            count = count_row["count"]
            last_activity_at = max(conversation.last_activity_at, message.date)
            updated_conversation = conversation.model_copy(
                update={
                    "message_count": count,
                    "last_activity_at": last_activity_at,
                    "subject": message.subject or conversation.subject,
                }
            )
            await self._write_conversation(updated_conversation)
        return message

    async def get_message(self, tenant_id: str, message_id: str) -> MessageRecord:
        return await self._fetch_model(
            "SELECT model_json FROM messages WHERE tenant_id = %s AND message_id = %s",
            (tenant_id, message_id),
            MessageRecord,
        )

    async def list_messages_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[MessageRecord]:
        return await self._fetch_models(
            "SELECT model_json FROM messages "
            "WHERE tenant_id = %s AND conversation_id = %s ORDER BY message_date",
            (tenant_id, conversation_id),
            MessageRecord,
        )

    async def search_messages(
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
        query = "SELECT model_json FROM messages WHERE tenant_id = %s"
        params: list[Any] = [tenant_id]
        if mailbox_ids:
            query += " AND mailbox_id = ANY(%s)"
            params.append(list(mailbox_ids))
        if conversation_ids:
            query += " AND conversation_id = ANY(%s)"
            params.append(list(conversation_ids))
        if since is not None:
            query += " AND message_date >= %s"
            params.append(since)
        if until is not None:
            query += " AND message_date <= %s"
            params.append(until)
        query += " ORDER BY message_date DESC"
        candidates = await self._fetch_models(query, tuple(params), MessageRecord)
        results: list[MessageRecord] = []
        for message in candidates:
            if message_matches_search_filters(message, folders=folders, tags=tags, text=text):
                results.append(message)
                if len(results) >= limit:
                    break
        return results

    # --- conversations -----------------------------------------------------------

    async def _write_conversation(self, conversation: ConversationRecord) -> None:
        await self._upsert_row(
            "conversations",
            {
                "tenant_id": conversation.tenant_id,
                "id": conversation.id,
                "mailbox_id": conversation.mailbox_id,
                "state": conversation.state,
                "automation_mode": conversation.automation_mode,
                "subject": conversation.subject,
                "root_message_id": conversation.root_message_id,
                "last_activity_at": conversation.last_activity_at,
                "model_json": self._encode_json(conversation.model_dump(mode="json")),
            },
            conflict_columns=["tenant_id", "id"],
        )

    async def upsert_conversation(self, conversation: ConversationRecord) -> ConversationRecord:
        async with self._transaction_context(serializable=True):
            if conversation.state == ConversationState.ARCHIVED and conversation.archived_at is None:
                raise InvalidStateError("archived conversations must set archived_at")
            await self.get_mailbox(conversation.tenant_id, conversation.mailbox_id)
            await self._write_conversation(conversation)
        return conversation

    async def get_conversation(self, tenant_id: str, conversation_id: str) -> ConversationRecord:
        return await self._fetch_model(
            "SELECT model_json FROM conversations WHERE tenant_id = %s AND id = %s",
            (tenant_id, conversation_id),
            ConversationRecord,
        )

    async def find_conversation_by_message_id(
        self, tenant_id: str, message_id: str
    ) -> ConversationRecord | None:
        row = await self._one(
            "SELECT conversation_id FROM messages WHERE tenant_id = %s AND message_id = %s",
            (tenant_id, message_id),
        )
        if row is None:
            return None
        return await self.get_conversation(tenant_id, row["conversation_id"])

    async def list_conversations(
        self,
        tenant_id: str,
        *,
        mailbox_id: str | None = None,
        state: ConversationState | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[ConversationRecord]:
        query = "SELECT model_json FROM conversations WHERE tenant_id = %s"
        params: list[Any] = [tenant_id]
        if mailbox_id is not None:
            query += " AND mailbox_id = %s"
            params.append(mailbox_id)
        if state is not None:
            query += " AND state = %s"
            params.append(state)
        if search is not None:
            query += " AND subject ILIKE %s"
            params.append(f"%{search}%")
        query += " ORDER BY last_activity_at DESC"
        if limit is not None:
            query += " LIMIT %s"
            params.append(limit)
        return await self._fetch_models(query, tuple(params), ConversationRecord)

    async def delete_conversation(self, tenant_id: str, conversation_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            for table in ["events", "artifacts", "files", "messages", "agent_runs", "mailbox_views"]:
                await self._exec(
                    f"DELETE FROM {table} WHERE tenant_id = %s AND conversation_id = %s",
                    (tenant_id, conversation_id),
                )
            cursor = await self._exec(
                "DELETE FROM conversations WHERE tenant_id = %s AND id = %s",
                (tenant_id, conversation_id),
            )
            return cursor.rowcount > 0

    # --- mailbox views -----------------------------------------------------------

    async def upsert_mailbox_view(self, view: MailboxView) -> MailboxView:
        async with self._transaction_context(serializable=True):
            await self.get_mailbox(view.tenant_id, view.mailbox_id)
            await self._upsert_row(
                "mailbox_views",
                {
                    "tenant_id": view.tenant_id,
                    "conversation_id": view.conversation_id,
                    "mailbox_id": view.mailbox_id,
                    "model_json": self._encode_json(view.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "conversation_id", "mailbox_id"],
            )
        return view

    async def get_mailbox_view(
        self, tenant_id: str, conversation_id: str, mailbox_id: str
    ) -> MailboxView | None:
        row = await self._one(
            "SELECT model_json FROM mailbox_views "
            "WHERE tenant_id = %s AND conversation_id = %s AND mailbox_id = %s",
            (tenant_id, conversation_id, mailbox_id),
        )
        if row is None:
            return None
        return self._decode_model(MailboxView, row["model_json"])

    async def list_mailbox_views_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[MailboxView]:
        return await self._fetch_models(
            "SELECT model_json FROM mailbox_views "
            "WHERE tenant_id = %s AND conversation_id = %s ORDER BY mailbox_id",
            (tenant_id, conversation_id),
            MailboxView,
        )

    async def list_mailbox_views_by_mailbox(
        self, tenant_id: str, mailbox_id: str
    ) -> list[MailboxView]:
        return await self._fetch_models(
            "SELECT model_json FROM mailbox_views WHERE tenant_id = %s AND mailbox_id = %s",
            (tenant_id, mailbox_id),
            MailboxView,
        )

    # --- events ------------------------------------------------------------------

    async def append_event(self, tenant_id: str, conversation_id: str, event: Event) -> Event:
        async with self._transaction_context(serializable=True):
            await self._one(
                "SELECT id FROM conversations WHERE tenant_id = %s AND id = %s FOR UPDATE",
                (tenant_id, conversation_id),
            )
            conversation = await self.get_conversation(tenant_id, conversation_id)
            row = await self._one(
                "SELECT COALESCE(MAX(sequence), 0) AS max_sequence FROM events "
                "WHERE tenant_id = %s AND conversation_id = %s",
                (tenant_id, conversation_id),
            )
            next_sequence = int(row["max_sequence"]) + 1
            if event.sequence is not None and event.sequence != next_sequence:
                raise PersistenceConflictError(
                    f"expected event sequence {next_sequence}, got {event.sequence}"
                )
            stored_event = event.model_copy(update={"sequence": next_sequence})
            cursor = await self._exec(
                "INSERT INTO events "
                "(tenant_id, conversation_id, event_id, sequence, type, timestamp, model_json) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, event_id) DO NOTHING",
                (
                    tenant_id,
                    conversation_id,
                    stored_event.id,
                    stored_event.sequence,
                    str(stored_event.type),
                    stored_event.timestamp,
                    self._encode_json(stored_event.to_dict()),
                ),
            )
            if cursor.rowcount == 0:
                existing = await self._one(
                    "SELECT model_json FROM events WHERE tenant_id = %s AND event_id = %s",
                    (tenant_id, stored_event.id),
                )
                return Event.from_dict(self._decode_json(existing["model_json"]))
            updated_conversation = conversation.model_copy(
                update={
                    "event_count": next_sequence,
                    "last_activity_at": max(conversation.last_activity_at, stored_event.timestamp),
                }
            )
            await self._write_conversation(updated_conversation)
            return stored_event

    async def list_events(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        after_sequence: int | None = None,
        types: Iterable[EventType] | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        query = "SELECT model_json FROM events WHERE tenant_id = %s AND conversation_id = %s"
        params: list[Any] = [tenant_id, conversation_id]
        if after_sequence is not None:
            query += " AND sequence > %s"
            params.append(after_sequence)
        if types:
            normalized_types = [str(event_type) for event_type in types]
            query += f" AND type IN ({', '.join('%s' for _ in normalized_types)})"
            params.extend(normalized_types)
        query += " ORDER BY sequence"
        if limit is not None:
            query += " LIMIT %s"
            params.append(limit)
        rows = await self._all(query, tuple(params))
        return [Event.from_dict(self._decode_json(row["model_json"])) for row in rows]

    async def count_events(self, tenant_id: str, conversation_id: str) -> int:
        row = await self._one(
            "SELECT COUNT(*) AS count FROM events WHERE tenant_id = %s AND conversation_id = %s",
            (tenant_id, conversation_id),
        )
        return int(row["count"])

    # --- artifacts ---------------------------------------------------------------

    async def create_artifact(self, artifact: ArtifactRecord) -> ArtifactRecord:
        async with self._transaction_context(serializable=True):
            await self.get_conversation(artifact.tenant_id, artifact.conversation_id)
            await self._insert_row(
                "artifacts",
                {
                    "tenant_id": artifact.tenant_id,
                    "id": artifact.id,
                    "conversation_id": artifact.conversation_id,
                    "type": artifact.type,
                    "state": artifact.state,
                    "version": artifact.version,
                    "updated_at": artifact.updated_at,
                    "model_json": self._encode_json(artifact.model_dump(mode="json")),
                },
            )
        return artifact

    async def get_artifact(self, tenant_id: str, artifact_id: str) -> ArtifactRecord:
        return await self._fetch_model(
            "SELECT model_json FROM artifacts WHERE tenant_id = %s AND id = %s",
            (tenant_id, artifact_id),
            ArtifactRecord,
        )

    async def update_artifact(
        self, tenant_id: str, artifact_id: str, patch: dict[str, Any]
    ) -> ArtifactRecord:
        async with self._transaction_context(serializable=True):
            artifact = await self.get_artifact(tenant_id, artifact_id)
            updated = artifact.model_copy(update={**patch, "updated_at": utc_now()})
            await self._upsert_row(
                "artifacts",
                {
                    "tenant_id": updated.tenant_id,
                    "id": updated.id,
                    "conversation_id": updated.conversation_id,
                    "type": updated.type,
                    "state": updated.state,
                    "version": updated.version,
                    "updated_at": updated.updated_at,
                    "model_json": self._encode_json(updated.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "id"],
            )
            return updated

    async def list_artifacts_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[ArtifactRecord]:
        return await self._fetch_models(
            "SELECT model_json FROM artifacts WHERE tenant_id = %s AND conversation_id = %s "
            "ORDER BY updated_at DESC",
            (tenant_id, conversation_id),
            ArtifactRecord,
        )

    async def delete_artifact(self, tenant_id: str, artifact_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            cursor = await self._exec(
                "DELETE FROM artifacts WHERE tenant_id = %s AND id = %s", (tenant_id, artifact_id)
            )
            return cursor.rowcount > 0

    # --- virtual file system: blobs + versioned files ---------------------------

    async def put_blob(self, tenant_id: str, data: bytes) -> str:
        blob_ref = hashlib.sha256(data).hexdigest()
        async with self._transaction_context(serializable=True):
            await self._upsert_row(
                "blobs",
                {
                    "tenant_id": tenant_id,
                    "blob_ref": blob_ref,
                    "data_b64": base64.b64encode(data).decode("ascii"),
                },
                conflict_columns=["tenant_id", "blob_ref"],
            )
        return blob_ref

    async def get_blob(self, tenant_id: str, blob_ref: str) -> bytes:
        row = await self._one(
            "SELECT data_b64 FROM blobs WHERE tenant_id = %s AND blob_ref = %s",
            (tenant_id, blob_ref),
        )
        if row is None:
            raise PersistenceNotFoundError(f"blob {blob_ref}")
        return base64.b64decode(row["data_b64"])

    async def delete_blob(self, tenant_id: str, blob_ref: str) -> bool:
        async with self._transaction_context(serializable=True):
            cursor = await self._exec(
                "DELETE FROM blobs WHERE tenant_id = %s AND blob_ref = %s", (tenant_id, blob_ref)
            )
            return cursor.rowcount > 0

    async def create_file(self, file: FileRecord) -> FileRecord:
        async with self._transaction_context(serializable=True):
            await self.get_conversation(file.tenant_id, file.conversation_id)
            await self._insert_row(
                "files",
                {
                    "tenant_id": file.tenant_id,
                    "id": file.id,
                    "conversation_id": file.conversation_id,
                    "path": file.path,
                    "version": file.version,
                    "state": file.state,
                    "updated_at": file.updated_at,
                    "model_json": self._encode_json(file.model_dump(mode="json")),
                },
            )
        return file

    async def get_file(self, tenant_id: str, file_id: str) -> FileRecord:
        return await self._fetch_model(
            "SELECT model_json FROM files WHERE tenant_id = %s AND id = %s",
            (tenant_id, file_id),
            FileRecord,
        )

    async def update_file(self, tenant_id: str, file_id: str, patch: dict[str, Any]) -> FileRecord:
        async with self._transaction_context(serializable=True):
            file = await self.get_file(tenant_id, file_id)
            updated = file.model_copy(update={**patch, "updated_at": utc_now()})
            await self._upsert_row(
                "files",
                {
                    "tenant_id": updated.tenant_id,
                    "id": updated.id,
                    "conversation_id": updated.conversation_id,
                    "path": updated.path,
                    "version": updated.version,
                    "state": updated.state,
                    "updated_at": updated.updated_at,
                    "model_json": self._encode_json(updated.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "id"],
            )
            return updated

    async def list_files_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[FileRecord]:
        return await self._fetch_models(
            "SELECT model_json FROM files WHERE tenant_id = %s AND conversation_id = %s "
            "ORDER BY path, version",
            (tenant_id, conversation_id),
            FileRecord,
        )

    async def latest_file_by_path(
        self, tenant_id: str, conversation_id: str, path: str
    ) -> FileRecord | None:
        row = await self._one(
            "SELECT model_json FROM files WHERE tenant_id = %s AND conversation_id = %s AND path = %s "
            "ORDER BY version DESC LIMIT 1",
            (tenant_id, conversation_id, path),
        )
        if row is None:
            return None
        return self._decode_model(FileRecord, row["model_json"])

    async def delete_file(self, tenant_id: str, file_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            cursor = await self._exec(
                "DELETE FROM files WHERE tenant_id = %s AND id = %s", (tenant_id, file_id)
            )
            return cursor.rowcount > 0

    # --- locks -------------------------------------------------------------------

    async def inspect_lock(self, tenant_id: str, key: str) -> LockRecord | None:
        row = await self._one(
            "SELECT model_json FROM locks WHERE tenant_id = %s AND key = %s", (tenant_id, key)
        )
        if row is None:
            return None
        lock = self._decode_model(LockRecord, row["model_json"])
        if lock.expires_at <= utc_now():
            async with self._transaction_context(serializable=True):
                await self._exec(
                    "DELETE FROM locks WHERE tenant_id = %s AND key = %s", (tenant_id, key)
                )
            return None
        return lock

    async def acquire_lock(self, tenant_id: str, key: str, holder: str, ttl_ms: int) -> LockRecord:
        async with self._transaction_context(serializable=True):
            row = await self._one(
                "SELECT model_json FROM locks WHERE tenant_id = %s AND key = %s FOR UPDATE",
                (tenant_id, key),
            )
            existing = None if row is None else self._decode_model(LockRecord, row["model_json"])
            if existing is not None and existing.expires_at <= utc_now():
                await self._exec(
                    "DELETE FROM locks WHERE tenant_id = %s AND key = %s", (tenant_id, key)
                )
                existing = None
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
            await self._upsert_row(
                "locks",
                {
                    "tenant_id": tenant_id,
                    "key": key,
                    "holder": holder,
                    "expires_at": lock.expires_at,
                    "model_json": self._encode_json(lock.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "key"],
            )
            return lock

    async def renew_lock(self, tenant_id: str, key: str, holder: str, ttl_ms: int) -> bool:
        async with self._transaction_context(serializable=True):
            row = await self._one(
                "SELECT model_json FROM locks WHERE tenant_id = %s AND key = %s FOR UPDATE",
                (tenant_id, key),
            )
            if row is None:
                return False
            lock = self._decode_model(LockRecord, row["model_json"])
            if lock.expires_at <= utc_now() or lock.holder != holder:
                return False
            renewed = lock.model_copy(
                update={
                    "expires_at": utc_now() + timedelta(milliseconds=ttl_ms),
                    "renewals": lock.renewals + 1,
                }
            )
            await self._upsert_row(
                "locks",
                {
                    "tenant_id": tenant_id,
                    "key": key,
                    "holder": holder,
                    "expires_at": renewed.expires_at,
                    "model_json": self._encode_json(renewed.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "key"],
            )
            return True

    async def release_lock(self, tenant_id: str, key: str, holder: str) -> bool:
        async with self._transaction_context(serializable=True):
            row = await self._one(
                "SELECT model_json FROM locks WHERE tenant_id = %s AND key = %s FOR UPDATE",
                (tenant_id, key),
            )
            if row is None:
                return False
            lock = self._decode_model(LockRecord, row["model_json"])
            if lock.expires_at <= utc_now() or lock.holder != holder:
                return False
            cursor = await self._exec(
                "DELETE FROM locks WHERE tenant_id = %s AND key = %s AND holder = %s",
                (tenant_id, key, holder),
            )
            return cursor.rowcount > 0

    # --- queued triggers ---------------------------------------------------------

    async def enqueue_trigger(self, record: QueuedTriggerRecord) -> QueuedTriggerRecord:
        async with self._transaction_context(serializable=True):
            await self._insert_row(
                "queued_triggers",
                {
                    "tenant_id": record.tenant_id,
                    "id": record.id,
                    "conversation_id": record.conversation_id,
                    "enqueued_at": record.enqueued_at,
                    "model_json": self._encode_model(record),
                },
            )
        return record

    async def list_queued_triggers(
        self, tenant_id: str, conversation_id: str
    ) -> list[QueuedTriggerRecord]:
        rows = await self._all(
            "SELECT model_json FROM queued_triggers "
            "WHERE tenant_id = %s AND conversation_id = %s ORDER BY enqueued_at ASC, id ASC",
            (tenant_id, conversation_id),
        )
        return [self._decode_model(QueuedTriggerRecord, row["model_json"]) for row in rows]

    async def drain_queued_triggers(
        self, tenant_id: str, conversation_id: str
    ) -> list[QueuedTriggerRecord]:
        async with self._transaction_context(serializable=True):
            rows = await self._all(
                "DELETE FROM queued_triggers "
                "WHERE tenant_id = %s AND conversation_id = %s RETURNING model_json",
                (tenant_id, conversation_id),
            )
        records = [self._decode_model(QueuedTriggerRecord, row["model_json"]) for row in rows]
        records.sort(key=lambda record: (record.enqueued_at, record.id))
        return records

    # --- agent runs --------------------------------------------------------------

    async def create_agent_run(self, run: AgentRunRecord) -> AgentRunRecord:
        async with self._transaction_context(serializable=True):
            await self.get_conversation(run.tenant_id, run.conversation_id)
            await self._insert_row(
                "agent_runs",
                {
                    "tenant_id": run.tenant_id,
                    "id": run.id,
                    "conversation_id": run.conversation_id,
                    "state": run.state,
                    "started_at": run.started_at,
                    "completed_at": run.completed_at,
                    "model_json": self._encode_json(run.model_dump(mode="json")),
                },
            )
        return run

    async def update_agent_run(
        self, tenant_id: str, run_id: str, patch: dict[str, Any]
    ) -> AgentRunRecord:
        async with self._transaction_context(serializable=True):
            run = await self._fetch_model(
                "SELECT model_json FROM agent_runs WHERE tenant_id = %s AND id = %s",
                (tenant_id, run_id),
                AgentRunRecord,
            )
            updated = run.model_copy(update=patch)
            await self._upsert_row(
                "agent_runs",
                {
                    "tenant_id": updated.tenant_id,
                    "id": updated.id,
                    "conversation_id": updated.conversation_id,
                    "state": updated.state,
                    "started_at": updated.started_at,
                    "completed_at": updated.completed_at,
                    "model_json": self._encode_json(updated.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "id"],
            )
            return updated

    async def get_active_run(self, tenant_id: str, conversation_id: str) -> AgentRunRecord | None:
        row = await self._one(
            "SELECT model_json FROM agent_runs WHERE tenant_id = %s AND conversation_id = %s "
            "AND state = %s ORDER BY started_at DESC LIMIT 1",
            (tenant_id, conversation_id, "running"),
        )
        return None if row is None else self._decode_model(AgentRunRecord, row["model_json"])

    async def list_runs(self, tenant_id: str, conversation_id: str) -> list[AgentRunRecord]:
        return await self._fetch_models(
            "SELECT model_json FROM agent_runs WHERE tenant_id = %s AND conversation_id = %s "
            "ORDER BY started_at DESC",
            (tenant_id, conversation_id),
            AgentRunRecord,
        )

    # --- rules -------------------------------------------------------------------

    async def upsert_rule(self, rule: RuleRecord) -> RuleRecord:
        async with self._transaction_context(serializable=True):
            rule = rule.model_copy(update={"updated_at": utc_now()})
            await self._upsert_row(
                "rules",
                {
                    "tenant_id": rule.tenant_id,
                    "id": rule.id,
                    "name": rule.name,
                    "enabled": rule.enabled,
                    "updated_at": rule.updated_at,
                    "model_json": self._encode_json(rule.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "id"],
            )
        return rule

    async def get_rule(self, tenant_id: str, rule_id: str) -> RuleRecord:
        return await self._fetch_model(
            "SELECT model_json FROM rules WHERE tenant_id = %s AND id = %s",
            (tenant_id, rule_id),
            RuleRecord,
        )

    async def list_rules(self, tenant_id: str, *, enabled_only: bool = False) -> list[RuleRecord]:
        query = "SELECT model_json FROM rules WHERE tenant_id = %s"
        params: list[Any] = [tenant_id]
        if enabled_only:
            query += " AND enabled = TRUE"
        query += " ORDER BY updated_at DESC"
        return await self._fetch_models(query, tuple(params), RuleRecord)

    async def delete_rule(self, tenant_id: str, rule_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            cursor = await self._exec(
                "DELETE FROM rules WHERE tenant_id = %s AND id = %s", (tenant_id, rule_id)
            )
            return cursor.rowcount > 0

    # --- groups, distribution lists & membership ---------------------------------

    async def upsert_group(self, group: Group) -> Group:
        async with self._transaction_context(serializable=True):
            await self.get_tenant(group.tenant_id)
            group = group.model_copy(update={"updated_at": utc_now()})
            await self._upsert_row(
                "groups",
                {
                    "tenant_id": group.tenant_id,
                    "id": group.id,
                    "kind": group.kind,
                    "updated_at": group.updated_at,
                    "model_json": self._encode_json(group.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "id"],
            )
        return group

    async def get_group(self, tenant_id: str, group_id: str) -> Group:
        return await self._fetch_model(
            "SELECT model_json FROM groups WHERE tenant_id = %s AND id = %s",
            (tenant_id, group_id),
            Group,
        )

    async def list_groups(self, tenant_id: str) -> list[Group]:
        return await self._fetch_models(
            "SELECT model_json FROM groups WHERE tenant_id = %s ORDER BY id", (tenant_id,), Group
        )

    async def delete_group(self, tenant_id: str, group_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            await self._exec(
                "DELETE FROM memberships WHERE tenant_id = %s AND group_id = %s", (tenant_id, group_id)
            )
            cursor = await self._exec(
                "DELETE FROM groups WHERE tenant_id = %s AND id = %s", (tenant_id, group_id)
            )
            return cursor.rowcount > 0

    async def upsert_membership(self, membership: Membership) -> Membership:
        async with self._transaction_context(serializable=True):
            await self.get_group(membership.tenant_id, membership.group_id)
            await self.get_user(membership.tenant_id, membership.user_id)
            membership = membership.model_copy(update={"updated_at": utc_now()})
            await self._upsert_row(
                "memberships",
                {
                    "tenant_id": membership.tenant_id,
                    "group_id": membership.group_id,
                    "user_id": membership.user_id,
                    "updated_at": membership.updated_at,
                    "model_json": self._encode_json(membership.model_dump(mode="json")),
                },
                conflict_columns=["tenant_id", "group_id", "user_id"],
            )
        return membership

    async def get_membership(self, tenant_id: str, group_id: str, user_id: str) -> Membership:
        return await self._fetch_model(
            "SELECT model_json FROM memberships "
            "WHERE tenant_id = %s AND group_id = %s AND user_id = %s",
            (tenant_id, group_id, user_id),
            Membership,
        )

    async def list_memberships_by_group(self, tenant_id: str, group_id: str) -> list[Membership]:
        return await self._fetch_models(
            "SELECT model_json FROM memberships "
            "WHERE tenant_id = %s AND group_id = %s ORDER BY user_id",
            (tenant_id, group_id),
            Membership,
        )

    async def list_memberships_by_user(self, tenant_id: str, user_id: str) -> list[Membership]:
        return await self._fetch_models(
            "SELECT model_json FROM memberships "
            "WHERE tenant_id = %s AND user_id = %s ORDER BY group_id",
            (tenant_id, user_id),
            Membership,
        )

    async def delete_membership(self, tenant_id: str, group_id: str, user_id: str) -> bool:
        async with self._transaction_context(serializable=True):
            cursor = await self._exec(
                "DELETE FROM memberships "
                "WHERE tenant_id = %s AND group_id = %s AND user_id = %s",
                (tenant_id, group_id, user_id),
            )
            return cursor.rowcount > 0


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tenants (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        email TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mailboxes (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        address TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS config_entries (
        tenant_id TEXT NOT NULL,
        scope_type TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        key TEXT NOT NULL,
        value_json JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (tenant_id, scope_type, scope_id, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        tenant_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        mailbox_id TEXT NOT NULL,
        subject TEXT NOT NULL,
        message_date TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, message_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        mailbox_id TEXT NOT NULL,
        state TEXT NOT NULL,
        automation_mode TEXT NOT NULL,
        subject TEXT NOT NULL,
        root_message_id TEXT NOT NULL,
        last_activity_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        tenant_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        type TEXT NOT NULL,
        timestamp TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, event_id),
        UNIQUE (tenant_id, conversation_id, sequence)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS artifacts (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        type TEXT NOT NULL,
        state TEXT NOT NULL,
        version INTEGER NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS blobs (
        tenant_id TEXT NOT NULL,
        blob_ref TEXT NOT NULL,
        data_b64 TEXT NOT NULL,
        PRIMARY KEY (tenant_id, blob_ref)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS files (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        path TEXT NOT NULL,
        version INTEGER NOT NULL,
        state TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_files_conversation_path
        ON files (tenant_id, conversation_id, path, version)
    """,
    """
    CREATE TABLE IF NOT EXISTS locks (
        tenant_id TEXT NOT NULL,
        key TEXT NOT NULL,
        holder TEXT NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS queued_triggers (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        enqueued_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_queued_triggers_conversation
        ON queued_triggers (tenant_id, conversation_id, enqueued_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_runs (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        state TEXT NOT NULL,
        started_at TIMESTAMPTZ NOT NULL,
        completed_at TIMESTAMPTZ,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rules (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        name TEXT NOT NULL,
        enabled BOOLEAN NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mailbox_views (
        tenant_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        mailbox_id TEXT NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, conversation_id, mailbox_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS groups (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        kind TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memberships (
        tenant_id TEXT NOT NULL,
        group_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL,
        model_json JSONB NOT NULL,
        PRIMARY KEY (tenant_id, group_id, user_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages (tenant_id, conversation_id, message_date)",
    "CREATE INDEX IF NOT EXISTS idx_conversations_mailbox_state ON conversations (tenant_id, mailbox_id, state, last_activity_at)",
    "CREATE INDEX IF NOT EXISTS idx_mailbox_views_mailbox ON mailbox_views (tenant_id, mailbox_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_conversation_sequence ON events (tenant_id, conversation_id, sequence)",
    "CREATE INDEX IF NOT EXISTS idx_agent_runs_conversation_state ON agent_runs (tenant_id, conversation_id, state, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_rules_tenant_enabled ON rules (tenant_id, enabled, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_memberships_user ON memberships (tenant_id, user_id)",
)
