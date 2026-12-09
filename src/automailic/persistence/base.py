"""Persistence driver contract and errors."""

from __future__ import annotations

import asyncio
import inspect
import sys
from collections.abc import AsyncIterator, Iterable
from datetime import datetime
from contextlib import AbstractAsyncContextManager, AbstractContextManager, asynccontextmanager
from typing import Any, Protocol, TypeVar, cast, runtime_checkable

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
)
from automailic.events import Event, EventType

PersistenceDriverT = TypeVar("PersistenceDriverT", bound="AsyncPersistenceDriver")


# --- search_messages shared semantics (WS-A / agentic-search §4.2) ---------------
#
# ``search_messages`` filters tags/folders/text in Python after an indexed SQL
# pre-filter (tenant + mailbox + conversation + date range). The metadata layout
# for tags/folders is not first-class on ``MessageRecord`` yet, so these helpers
# define one canonical place both the SQLite and Postgres drivers read them from —
# keeping the two backends' filter semantics identical (the contract is the
# signature; the body is upgradeable to FTS/tsvector later without changing it).


def message_tags(message: MessageRecord) -> list[str]:
    """Tags attached to a message (any-of filter target).

    Sourced from ``metadata['tags']`` (our enrichment tags); falls back to
    ``metadata['labels']`` so provider labels also satisfy a tag filter.
    """
    raw = message.metadata.get("tags")
    if raw is None:
        raw = message.metadata.get("labels")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    return []


def message_folders(message: MessageRecord) -> list[str]:
    """Folders a message lives in (any-of filter target).

    Sourced from ``metadata['folders']`` / ``metadata['folder']``; falls back to
    provider ``metadata['labels']`` (IMAP/Graph surface folders as labels).
    """
    raw = message.metadata.get("folders")
    if raw is None:
        raw = message.metadata.get("folder")
    if raw is None:
        raw = message.metadata.get("labels")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    return []


def message_search_body(message: MessageRecord) -> str:
    """The body text a message is found by: its best available text (rendered unique
    body, then snippet) plus the model-written summary and brief when ingest wrote them."""
    parts = [message.unique_body or message.snippet or "", message.summary or "", message.brief or ""]
    return "\n".join(part for part in parts if part)


def message_search_haystack(message: MessageRecord) -> str:
    """The lower-cased text a substring/boolean ``text`` query is matched against.

    Subject + the best available body text, snippet, summary and brief.
    """
    parts = [message.subject or "", message_search_body(message), message.snippet or ""]
    return "\n".join(parts).lower()


def _tokenize_text_query(text: str) -> list[str]:
    """Split a boolean text query into OR-groups of AND-terms.

    Naive-but-correct (D1): ``"a b OR c"`` -> ``[["a", "b"], ["c"]]`` meaning
    ``(a AND b) OR c``. Case-insensitive, whitespace-delimited, bare substrings.
    A document matches if ANY group has ALL of its terms as substrings. FTS/vector
    backends can replace this without changing the ``text`` parameter contract.
    """
    groups: list[list[str]] = []
    current: list[str] = []
    for token in text.split():
        if token.upper() == "OR":
            if current:
                groups.append(current)
                current = []
            continue
        if token.upper() == "AND":
            continue
        current.append(token.lower())
    if current:
        groups.append(current)
    return groups


def message_matches_text(message: MessageRecord, text: str | None) -> bool:
    """True when *message* satisfies the boolean/substring ``text`` query."""
    if not text or not text.strip():
        return True
    groups = _tokenize_text_query(text)
    if not groups:
        return True
    haystack = message_search_haystack(message)
    return any(all(term in haystack for term in group) for group in groups)


def message_matches_search_filters(
    message: MessageRecord,
    *,
    folders: list[str] | None,
    tags: list[str] | None,
    text: str | None,
) -> bool:
    """Apply the Python-side (non-indexed) search filters to a message."""
    if folders:
        wanted = {folder.lower() for folder in folders}
        if not ({folder.lower() for folder in message_folders(message)} & wanted):
            return False
    if tags:
        wanted = {tag.lower() for tag in tags}
        if not ({tag.lower() for tag in message_tags(message)} & wanted):
            return False
    return message_matches_text(message, text)


class PersistenceError(Exception):
    pass


class PersistenceNotFoundError(PersistenceError):
    pass


class PersistenceConflictError(PersistenceError):
    pass


class LockContentionError(PersistenceConflictError):
    pass


class PersistenceTimeoutError(PersistenceError):
    pass


class InvalidStateError(PersistenceError):
    pass


@runtime_checkable
class PersistenceDriver(Protocol):
    def close(self) -> None: ...

    def transaction(self) -> AbstractContextManager[PersistenceDriver]: ...

    def upsert_tenant(self, tenant: Tenant) -> Tenant: ...

    def get_tenant(self, tenant_id: str) -> Tenant: ...

    def list_tenants(self) -> list[Tenant]: ...

    def delete_tenant(self, tenant_id: str) -> bool: ...

    def upsert_user(self, user: User) -> User: ...

    def get_user(self, tenant_id: str, user_id: str) -> User: ...

    def list_users(self, tenant_id: str) -> list[User]: ...

    def delete_user(self, tenant_id: str, user_id: str) -> bool: ...

    def upsert_mailbox(self, mailbox: Mailbox) -> Mailbox: ...

    def get_mailbox(self, tenant_id: str, mailbox_id: str) -> Mailbox: ...

    def list_mailboxes(self, tenant_id: str, user_id: str | None = None) -> list[Mailbox]: ...

    def delete_mailbox(self, tenant_id: str, mailbox_id: str) -> bool: ...

    def get_config(
        self,
        tenant_id: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> Any | None: ...

    def set_config(
        self,
        tenant_id: str,
        key: str,
        value: Any,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> None: ...

    def delete_config(
        self,
        tenant_id: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> bool: ...

    def list_config_keys(
        self,
        tenant_id: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
        prefix: str | None = None,
    ) -> list[str]: ...

    def upsert_message(self, message: MessageRecord) -> MessageRecord: ...

    def get_message(self, tenant_id: str, message_id: str) -> MessageRecord: ...

    def list_messages_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[MessageRecord]: ...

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
    ) -> list[MessageRecord]: ...

    def upsert_conversation(self, conversation: ConversationRecord) -> ConversationRecord: ...

    def get_conversation(self, tenant_id: str, conversation_id: str) -> ConversationRecord: ...

    def find_conversation_by_message_id(
        self, tenant_id: str, message_id: str
    ) -> ConversationRecord | None: ...

    def list_conversations(
        self,
        tenant_id: str,
        *,
        mailbox_id: str | None = None,
        state: ConversationState | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[ConversationRecord]: ...

    def delete_conversation(self, tenant_id: str, conversation_id: str) -> bool: ...

    def upsert_mailbox_view(self, view: MailboxView) -> MailboxView: ...

    def get_mailbox_view(
        self, tenant_id: str, conversation_id: str, mailbox_id: str
    ) -> MailboxView | None: ...

    def list_mailbox_views_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[MailboxView]: ...

    def list_mailbox_views_by_mailbox(
        self, tenant_id: str, mailbox_id: str
    ) -> list[MailboxView]: ...

    def append_event(self, tenant_id: str, conversation_id: str, event: Event) -> Event: ...

    def list_events(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        after_sequence: int | None = None,
        types: Iterable[EventType] | None = None,
        limit: int | None = None,
    ) -> list[Event]: ...

    def count_events(self, tenant_id: str, conversation_id: str) -> int: ...

    def create_artifact(self, artifact: ArtifactRecord) -> ArtifactRecord: ...

    def get_artifact(self, tenant_id: str, artifact_id: str) -> ArtifactRecord: ...

    def update_artifact(
        self, tenant_id: str, artifact_id: str, patch: dict[str, Any]
    ) -> ArtifactRecord: ...

    def list_artifacts_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[ArtifactRecord]: ...

    def delete_artifact(self, tenant_id: str, artifact_id: str) -> bool: ...

    # --- Virtual file system: content-addressed blob store + versioned files ---

    def put_blob(self, tenant_id: str, data: bytes) -> str: ...

    def get_blob(self, tenant_id: str, blob_ref: str) -> bytes: ...

    def delete_blob(self, tenant_id: str, blob_ref: str) -> bool: ...

    def create_file(self, file: FileRecord) -> FileRecord: ...

    def get_file(self, tenant_id: str, file_id: str) -> FileRecord: ...

    def update_file(self, tenant_id: str, file_id: str, patch: dict[str, Any]) -> FileRecord: ...

    def list_files_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[FileRecord]: ...

    def latest_file_by_path(
        self, tenant_id: str, conversation_id: str, path: str
    ) -> FileRecord | None: ...

    def delete_file(self, tenant_id: str, file_id: str) -> bool: ...

    def acquire_lock(self, tenant_id: str, key: str, holder: str, ttl_ms: int) -> LockRecord: ...

    def renew_lock(self, tenant_id: str, key: str, holder: str, ttl_ms: int) -> bool: ...

    def release_lock(self, tenant_id: str, key: str, holder: str) -> bool: ...

    def inspect_lock(self, tenant_id: str, key: str) -> LockRecord | None: ...

    def enqueue_trigger(self, record: QueuedTriggerRecord) -> QueuedTriggerRecord: ...

    def drain_queued_triggers(
        self, tenant_id: str, conversation_id: str
    ) -> list[QueuedTriggerRecord]: ...

    def list_queued_triggers(
        self, tenant_id: str, conversation_id: str
    ) -> list[QueuedTriggerRecord]: ...

    def create_agent_run(self, run: AgentRunRecord) -> AgentRunRecord: ...

    def update_agent_run(
        self, tenant_id: str, run_id: str, patch: dict[str, Any]
    ) -> AgentRunRecord: ...

    def get_active_run(self, tenant_id: str, conversation_id: str) -> AgentRunRecord | None: ...

    def list_runs(self, tenant_id: str, conversation_id: str) -> list[AgentRunRecord]: ...

    def upsert_rule(self, rule: RuleRecord) -> RuleRecord: ...

    def get_rule(self, tenant_id: str, rule_id: str) -> RuleRecord: ...

    def list_rules(
        self,
        tenant_id: str,
        *,
        enabled_only: bool = False,
    ) -> list[RuleRecord]: ...

    def delete_rule(self, tenant_id: str, rule_id: str) -> bool: ...

    # --- Domain 10 T-A.2 — Groups, Distribution Lists & Membership ---

    def upsert_group(self, group: Group) -> Group: ...

    def get_group(self, tenant_id: str, group_id: str) -> Group: ...

    def list_groups(self, tenant_id: str) -> list[Group]: ...

    def delete_group(self, tenant_id: str, group_id: str) -> bool: ...

    def upsert_membership(self, membership: Membership) -> Membership: ...

    def get_membership(
        self, tenant_id: str, group_id: str, user_id: str
    ) -> Membership: ...

    def list_memberships_by_group(
        self, tenant_id: str, group_id: str
    ) -> list[Membership]: ...

    def list_memberships_by_user(
        self, tenant_id: str, user_id: str
    ) -> list[Membership]: ...

    def delete_membership(
        self, tenant_id: str, group_id: str, user_id: str
    ) -> bool: ...


# Backward-compatible name for synchronous driver references used elsewhere in the codebase.
SyncPersistenceDriver = PersistenceDriver


@runtime_checkable
class AsyncPersistenceDriver(Protocol):
    async def close(self) -> None: ...

    def transaction(self) -> AbstractAsyncContextManager[AsyncPersistenceDriver]: ...

    async def upsert_tenant(self, tenant: Tenant) -> Tenant: ...

    async def get_tenant(self, tenant_id: str) -> Tenant: ...

    async def list_tenants(self) -> list[Tenant]: ...

    async def delete_tenant(self, tenant_id: str) -> bool: ...

    async def upsert_user(self, user: User) -> User: ...

    async def get_user(self, tenant_id: str, user_id: str) -> User: ...

    async def list_users(self, tenant_id: str) -> list[User]: ...

    async def delete_user(self, tenant_id: str, user_id: str) -> bool: ...

    async def upsert_mailbox(self, mailbox: Mailbox) -> Mailbox: ...

    async def get_mailbox(self, tenant_id: str, mailbox_id: str) -> Mailbox: ...

    async def list_mailboxes(self, tenant_id: str, user_id: str | None = None) -> list[Mailbox]: ...

    async def delete_mailbox(self, tenant_id: str, mailbox_id: str) -> bool: ...

    async def get_config(
        self,
        tenant_id: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> Any | None: ...

    async def set_config(
        self,
        tenant_id: str,
        key: str,
        value: Any,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> None: ...

    async def delete_config(
        self,
        tenant_id: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> bool: ...

    async def list_config_keys(
        self,
        tenant_id: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
        prefix: str | None = None,
    ) -> list[str]: ...

    async def upsert_message(self, message: MessageRecord) -> MessageRecord: ...

    async def get_message(self, tenant_id: str, message_id: str) -> MessageRecord: ...

    async def list_messages_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[MessageRecord]: ...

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
    ) -> list[MessageRecord]: ...

    async def upsert_conversation(self, conversation: ConversationRecord) -> ConversationRecord: ...

    async def get_conversation(self, tenant_id: str, conversation_id: str) -> ConversationRecord: ...

    async def find_conversation_by_message_id(
        self, tenant_id: str, message_id: str
    ) -> ConversationRecord | None: ...

    async def list_conversations(
        self,
        tenant_id: str,
        *,
        mailbox_id: str | None = None,
        state: ConversationState | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[ConversationRecord]: ...

    async def delete_conversation(self, tenant_id: str, conversation_id: str) -> bool: ...

    async def upsert_mailbox_view(self, view: MailboxView) -> MailboxView: ...

    async def get_mailbox_view(
        self, tenant_id: str, conversation_id: str, mailbox_id: str
    ) -> MailboxView | None: ...

    async def list_mailbox_views_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[MailboxView]: ...

    async def list_mailbox_views_by_mailbox(
        self, tenant_id: str, mailbox_id: str
    ) -> list[MailboxView]: ...

    async def append_event(self, tenant_id: str, conversation_id: str, event: Event) -> Event: ...

    async def list_events(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        after_sequence: int | None = None,
        types: Iterable[EventType] | None = None,
        limit: int | None = None,
    ) -> list[Event]: ...

    async def count_events(self, tenant_id: str, conversation_id: str) -> int: ...

    async def create_artifact(self, artifact: ArtifactRecord) -> ArtifactRecord: ...

    async def get_artifact(self, tenant_id: str, artifact_id: str) -> ArtifactRecord: ...

    async def update_artifact(
        self, tenant_id: str, artifact_id: str, patch: dict[str, Any]
    ) -> ArtifactRecord: ...

    async def list_artifacts_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[ArtifactRecord]: ...

    async def delete_artifact(self, tenant_id: str, artifact_id: str) -> bool: ...

    # --- Virtual file system: content-addressed blob store + versioned files ---

    async def put_blob(self, tenant_id: str, data: bytes) -> str: ...

    async def get_blob(self, tenant_id: str, blob_ref: str) -> bytes: ...

    async def delete_blob(self, tenant_id: str, blob_ref: str) -> bool: ...

    async def create_file(self, file: FileRecord) -> FileRecord: ...

    async def get_file(self, tenant_id: str, file_id: str) -> FileRecord: ...

    async def update_file(
        self, tenant_id: str, file_id: str, patch: dict[str, Any]
    ) -> FileRecord: ...

    async def list_files_by_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> list[FileRecord]: ...

    async def latest_file_by_path(
        self, tenant_id: str, conversation_id: str, path: str
    ) -> FileRecord | None: ...

    async def delete_file(self, tenant_id: str, file_id: str) -> bool: ...

    async def acquire_lock(self, tenant_id: str, key: str, holder: str, ttl_ms: int) -> LockRecord: ...

    async def renew_lock(self, tenant_id: str, key: str, holder: str, ttl_ms: int) -> bool: ...

    async def release_lock(self, tenant_id: str, key: str, holder: str) -> bool: ...

    async def inspect_lock(self, tenant_id: str, key: str) -> LockRecord | None: ...

    async def enqueue_trigger(self, record: QueuedTriggerRecord) -> QueuedTriggerRecord: ...

    async def drain_queued_triggers(
        self, tenant_id: str, conversation_id: str
    ) -> list[QueuedTriggerRecord]: ...

    async def list_queued_triggers(
        self, tenant_id: str, conversation_id: str
    ) -> list[QueuedTriggerRecord]: ...

    async def create_agent_run(self, run: AgentRunRecord) -> AgentRunRecord: ...

    async def update_agent_run(
        self, tenant_id: str, run_id: str, patch: dict[str, Any]
    ) -> AgentRunRecord: ...

    async def get_active_run(self, tenant_id: str, conversation_id: str) -> AgentRunRecord | None: ...

    async def list_runs(self, tenant_id: str, conversation_id: str) -> list[AgentRunRecord]: ...

    async def upsert_rule(self, rule: RuleRecord) -> RuleRecord: ...

    async def get_rule(self, tenant_id: str, rule_id: str) -> RuleRecord: ...

    async def list_rules(
        self,
        tenant_id: str,
        *,
        enabled_only: bool = False,
    ) -> list[RuleRecord]: ...

    async def delete_rule(self, tenant_id: str, rule_id: str) -> bool: ...

    # --- Domain 10 T-A.2 — Groups, Distribution Lists & Membership ---

    async def upsert_group(self, group: Group) -> Group: ...

    async def get_group(self, tenant_id: str, group_id: str) -> Group: ...

    async def list_groups(self, tenant_id: str) -> list[Group]: ...

    async def delete_group(self, tenant_id: str, group_id: str) -> bool: ...

    async def upsert_membership(self, membership: Membership) -> Membership: ...

    async def get_membership(
        self, tenant_id: str, group_id: str, user_id: str
    ) -> Membership: ...

    async def list_memberships_by_group(
        self, tenant_id: str, group_id: str
    ) -> list[Membership]: ...

    async def list_memberships_by_user(
        self, tenant_id: str, user_id: str
    ) -> list[Membership]: ...

    async def delete_membership(
        self, tenant_id: str, group_id: str, user_id: str
    ) -> bool: ...


class ThreadedAsyncPersistenceDriver:
    def __init__(self, driver: PersistenceDriver) -> None:
        self._driver = driver

    @property
    def sync_driver(self) -> PersistenceDriver:
        return self._driver

    async def close(self) -> None:
        await asyncio.to_thread(self._driver.close)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncPersistenceDriver]:
        manager = self._driver.transaction()
        await asyncio.to_thread(manager.__enter__)
        try:
            yield self
        except Exception:
            await asyncio.to_thread(manager.__exit__, *sys.exc_info())
            raise
        else:
            await asyncio.to_thread(manager.__exit__, None, None, None)

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._driver, name)
        if not callable(attribute):
            return attribute

        async def invoke(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(attribute, *args, **kwargs)

        return invoke


def ensure_async_persistence(driver: PersistenceDriver | AsyncPersistenceDriver) -> AsyncPersistenceDriver:
    candidate = getattr(driver, "list_tenants", None)
    if candidate is not None and inspect.iscoroutinefunction(candidate):
        return cast(AsyncPersistenceDriver, driver)
    return ThreadedAsyncPersistenceDriver(cast(PersistenceDriver, driver))
