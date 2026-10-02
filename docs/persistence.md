# Persistence Driver Specification

> **Status: reconciled against code.** Interface verified against
> `src/automailic/persistence/base.py` (`PersistenceDriver` Protocol). The driver is a **flat
> Protocol of methods** (e.g. `get_config`, `acquire_lock`), not the namespace-grouped pseudo-API an
> earlier draft of this doc implied. A mirror `AsyncPersistenceDriver` Protocol provides `async`
> equivalents of the same methods. When this doc and the code disagree, the code wins — update here.

## Overview

The persistence layer is responsible for storing all durable state in Automailic: messages, conversations, events, configuration, locks, artifacts, and tenant metadata. It is exposed to the rest of the system through a driver interface so that different storage backends can be swapped without changing orchestration logic.

This document specifies the driver interface contract, the data domains it must cover, the consistency and isolation guarantees it must provide, and guidance for implementers writing new drivers.

## Design Goals

- A single, stable interface that the orchestrator, agent runtime, and UI services program against.
- Backend-agnostic: the same core code should work with SQLite, Postgres, MySQL, DynamoDB, or a custom store.
- Multi-tenant-aware: every operation must be scoped to a tenant unless explicitly cross-tenant (admin only).
- Supports the singleton-agent guarantee through durable locking primitives.
- Supports append-only event semantics for conversation history while allowing mutable state for configuration and locks.
- Transactional where needed: event writes, lock transitions, and approval state changes must be atomic.

## Data Domains

The persistence driver must support storage and retrieval for the following logical domains:

### Configuration

- Tenant definitions and metadata.
- User profiles and mailbox bindings.
- Driver configuration (email, model, persistence itself for bootstrapping metadata).
- Rule definitions.
- Scoped key/value configuration (see `scope_type`/`scope_id` under [Tenant and Configuration](#tenant-and-configuration)).

### Messages

- Canonical email messages keyed by normalized `Message-ID`.
- Secondary client-specific identifiers.
- Message metadata: sender, recipients, subject, timestamps, parent linkage (`In-Reply-To`).
- Render variants (simplified HTML, markdown, rendered image references).
- Attachment manifests and content references.

### Conversations

- Email threads keyed by computed `Conversation-ID`.
- Associated agent conversation state.
- Ordered event streams (`ConversationEvent` records).

### Events

- Typed, timestamped, append-only records within a conversation.
- Event types include: email-received, user-chat, agent-message, tool-call, tool-result, approval-request, approval-decision, checkpoint, system-note.
- Events carry structured payloads and may reference messages, artifacts, or external resources.

### Artifacts

- Draft replies, generated quotes, summaries, and other produced outputs.
- Linked to a conversation and optionally to a specific event.

### Locks

- Conversation-level singleton locks for agent execution.
- Lock records must support acquisition, heartbeat/renewal, release, and expiry.

### Agent Runs

- Execution records tracking which agent run is active or completed for a conversation.
- Includes start time, end time, status, checkpoint references, and cost/token metadata.

## Driver Interface

The persistence driver is a single object implementing the `PersistenceDriver` Protocol
(`src/automailic/persistence/base.py`). It is a **flat set of methods** — there are no `tenants.*`,
`config.*`, or `policies.*` namespaces. Signatures below are the actual Python Protocol signatures; an
`AsyncPersistenceDriver` Protocol mirrors every method with `async def`. Backends implement either the
sync or the async Protocol (the codebase is migrating toward async).

### Lifecycle

```python
close() -> None
transaction() -> ContextManager[PersistenceDriver]   # `with driver.transaction() as tx: ...`
```

### Tenants

```python
upsert_tenant(tenant: Tenant) -> Tenant
get_tenant(tenant_id: str) -> Tenant
list_tenants() -> list[Tenant]
delete_tenant(tenant_id: str) -> bool
```

### Users and Mailboxes

```python
upsert_user(user: User) -> User
get_user(tenant_id: str, user_id: str) -> User
list_users(tenant_id: str) -> list[User]
delete_user(tenant_id: str, user_id: str) -> bool

upsert_mailbox(mailbox: Mailbox) -> Mailbox
get_mailbox(tenant_id: str, mailbox_id: str) -> Mailbox
list_mailboxes(tenant_id: str, user_id: str | None = None) -> list[Mailbox]
delete_mailbox(tenant_id: str, mailbox_id: str) -> bool
```

### Configuration

Config is a **scoped** key/value store. Beyond `tenant_id`, each entry is addressed by `scope_type`
(default `"tenant"`; other values include `"user"`, `"mailbox"`, etc.) and an optional `scope_id`
identifying the scoped entity — so the same `key` can hold a tenant-wide default and per-user/per-mailbox
overrides.

```python
get_config(tenant_id: str, key: str, *, scope_type: str = "tenant", scope_id: str | None = None) -> Any | None
set_config(tenant_id: str, key: str, value: Any, *, scope_type: str = "tenant", scope_id: str | None = None) -> None
delete_config(tenant_id: str, key: str, *, scope_type: str = "tenant", scope_id: str | None = None) -> bool
list_config_keys(tenant_id: str, *, scope_type: str = "tenant", scope_id: str | None = None, prefix: str | None = None) -> list[str]
```

### Messages

```python
upsert_message(message: MessageRecord) -> MessageRecord
get_message(tenant_id: str, message_id: str) -> MessageRecord
list_messages_by_conversation(tenant_id: str, conversation_id: str) -> list[MessageRecord]
search_messages(
    tenant_id: str, *,
    mailbox_ids: list[str] | None = None, folders: list[str] | None = None,
    tags: list[str] | None = None, since: datetime | None = None, until: datetime | None = None,
    text: str | None = None, conversation_ids: list[str] | None = None, limit: int = 200,
) -> list[MessageRecord]
```

### Conversations and Mailbox Views

```python
upsert_conversation(conversation: ConversationRecord) -> ConversationRecord
get_conversation(tenant_id: str, conversation_id: str) -> ConversationRecord
find_conversation_by_message_id(tenant_id: str, message_id: str) -> ConversationRecord | None
list_conversations(
    tenant_id: str, *,
    mailbox_id: str | None = None, state: ConversationState | None = None,
    search: str | None = None, limit: int | None = None,
) -> list[ConversationRecord]
delete_conversation(tenant_id: str, conversation_id: str) -> bool

# Per-mailbox projection of a (possibly shared) conversation — the read/unread + visibility
# state a given mailbox has on a conversation.
upsert_mailbox_view(view: MailboxView) -> MailboxView
get_mailbox_view(tenant_id: str, conversation_id: str, mailbox_id: str) -> MailboxView | None
list_mailbox_views_by_conversation(tenant_id: str, conversation_id: str) -> list[MailboxView]
list_mailbox_views_by_mailbox(tenant_id: str, mailbox_id: str) -> list[MailboxView]
```

### Events

```python
append_event(tenant_id: str, conversation_id: str, event: Event) -> Event
list_events(
    tenant_id: str, conversation_id: str, *,
    after_sequence: int | None = None, types: Iterable[EventType] | None = None, limit: int | None = None,
) -> list[Event]
count_events(tenant_id: str, conversation_id: str) -> int
```

Events are append-only and ordered by a per-conversation `sequence`. `after_sequence` drives cursor
pagination and incremental backfill (the SSE stream resumes from it). There is no `update`/`delete`
for events under normal operation; administrative compaction/retention is a separate concern.

### Artifacts

```python
create_artifact(artifact: ArtifactRecord) -> ArtifactRecord
get_artifact(tenant_id: str, artifact_id: str) -> ArtifactRecord
update_artifact(tenant_id: str, artifact_id: str, patch: dict[str, Any]) -> ArtifactRecord
list_artifacts_by_conversation(tenant_id: str, conversation_id: str) -> list[ArtifactRecord]
delete_artifact(tenant_id: str, artifact_id: str) -> bool
```

### Virtual File System (blobs + versioned files)

Content-addressed blob store plus versioned per-conversation files (see `docs` on the VFS for the
`/mail` + `/workspace` model).

```python
put_blob(tenant_id: str, data: bytes) -> str          # returns a content-addressed blob_ref
get_blob(tenant_id: str, blob_ref: str) -> bytes
delete_blob(tenant_id: str, blob_ref: str) -> bool

create_file(file: FileRecord) -> FileRecord
get_file(tenant_id: str, file_id: str) -> FileRecord
update_file(tenant_id: str, file_id: str, patch: dict[str, Any]) -> FileRecord
list_files_by_conversation(tenant_id: str, conversation_id: str) -> list[FileRecord]
latest_file_by_path(tenant_id: str, conversation_id: str, path: str) -> FileRecord | None
delete_file(tenant_id: str, file_id: str) -> bool
```

### Locks

Locks are keyed by an arbitrary string `key` (the conversation id is the usual key for the
singleton-agent guarantee, but the primitive is general). A `holder` identifies the owner; `ttl_ms`
sets expiry.

```python
acquire_lock(tenant_id: str, key: str, holder: str, ttl_ms: int) -> LockRecord
renew_lock(tenant_id: str, key: str, holder: str, ttl_ms: int) -> bool
release_lock(tenant_id: str, key: str, holder: str) -> bool
inspect_lock(tenant_id: str, key: str) -> LockRecord | None
```

Lock semantics:

- `acquire_lock` must be atomic. If a valid (non-expired) lock exists for another holder it must fail
  with `LockContentionError` (a subclass of `PersistenceConflictError`).
- `renew_lock` extends the TTL only if the caller is the current holder.
- `release_lock` removes the lock only if the caller is the current holder.
- Expired locks are treated as released; any caller may acquire over them.
- Implementations must ensure these operations are safe under concurrent access.

### Queued Triggers

Durable queue of triggers (e.g. inbound mail) that arrived while a conversation's agent was busy, so
they can be drained when the lock frees.

```python
enqueue_trigger(record: QueuedTriggerRecord) -> QueuedTriggerRecord
drain_queued_triggers(tenant_id: str, conversation_id: str) -> list[QueuedTriggerRecord]
list_queued_triggers(tenant_id: str, conversation_id: str) -> list[QueuedTriggerRecord]
```

### Agent Runs

```python
create_agent_run(run: AgentRunRecord) -> AgentRunRecord
update_agent_run(tenant_id: str, run_id: str, patch: dict[str, Any]) -> AgentRunRecord
get_active_run(tenant_id: str, conversation_id: str) -> AgentRunRecord | None
list_runs(tenant_id: str, conversation_id: str) -> list[AgentRunRecord]
```

### Rules

```python
upsert_rule(rule: RuleRecord) -> RuleRecord
get_rule(tenant_id: str, rule_id: str) -> RuleRecord
list_rules(tenant_id: str, *, enabled_only: bool = False) -> list[RuleRecord]
delete_rule(tenant_id: str, rule_id: str) -> bool
```

There is **no** `policies.*` interface — automation behaviour is expressed entirely through rules
(`RuleRecord`) and scoped config. See [rules-engine.md](rules-engine.md).

### Groups, Distribution Lists & Membership

Multi-tenant group/DL membership (Domain 10).

```python
upsert_group(group: Group) -> Group
get_group(tenant_id: str, group_id: str) -> Group
list_groups(tenant_id: str) -> list[Group]
delete_group(tenant_id: str, group_id: str) -> bool

upsert_membership(membership: Membership) -> Membership
get_membership(tenant_id: str, group_id: str, user_id: str) -> Membership
list_memberships_by_group(tenant_id: str, group_id: str) -> list[Membership]
list_memberships_by_user(tenant_id: str, user_id: str) -> list[Membership]
delete_membership(tenant_id: str, group_id: str, user_id: str) -> bool
```

## Consistency Requirements

- Event appends within a conversation must be serializable: two concurrent appends must not interleave or produce duplicate sequence numbers.
- Lock acquire/release must be atomic and linearizable.
- Configuration reads should reflect the most recent write within the same tenant (read-your-writes consistency).
- Cross-conversation operations (listing, bulk queries) may be eventually consistent if the backend requires it, but should prefer strong consistency.

## Multi-Tenant Isolation

- Every data-access method must accept and enforce a `tenantId` scope.
- Implementations must ensure that queries for one tenant cannot return data belonging to another.
- Administrative cross-tenant operations (if any) must be clearly separated and require elevated authorization.

## Transactions

The driver exposes `transaction()`, a context manager yielding a driver bound to the transaction;
operations performed on it commit or roll back together:

```python
with driver.transaction() as tx:
    tx.append_event(tenant_id, conversation_id, event)
    tx.update_agent_run(tenant_id, run_id, {"status": "running"})
# commits on clean exit; rolls back on exception
```

The async Protocol uses `async with driver.transaction() as tx:`. At minimum, the following operations
should be transactional:

- Appending an event and updating conversation metadata.
- Acquiring a lock and creating an agent run.
- Recording an approval decision and appending the corresponding event.

If the backend does not support multi-statement transactions natively, the driver implementation must document which atomicity guarantees it can and cannot provide.

## Migration and Schema Management

- Each driver must support schema creation and migration so that setting up a fresh database is automated.
- Migrations should be versioned and forward-only.
- A driver bootstraps its own schema on initialization; there is no separate `db.migrate` agent tool.

## Error Handling

The driver surfaces errors using the normalized hierarchy in `persistence/base.py`, all rooted at
`PersistenceError`:

- `PersistenceNotFoundError` — requested record does not exist.
- `PersistenceConflictError` — write conflicts with existing state (e.g. duplicate key).
- `LockContentionError` (subclass of `PersistenceConflictError`) — a valid lock is held by another holder.
- `PersistenceTimeoutError` — the operation timed out (e.g. backend unreachable/slow).
- `InvalidStateError` — the operation is invalid for the record's current state.

Callers catch the base `PersistenceError` for blanket handling, or the specific subclass (commonly
`PersistenceNotFoundError` and `LockContentionError`) where they need to branch.

## Expected Implementations

### SQLite (Local)

- Single-file or directory-based storage for local deployments.
- Locking via SQLite's built-in write lock or a companion lock file for the singleton guarantee.
- Suitable for single-user, single-machine setups.

### PostgreSQL (Shared / Cloud)

- Full transactional support, advisory locks for singleton enforcement.
- Row-level security or schema-per-tenant for multi-tenant isolation.
- Suitable for cloud and self-hosted multi-user deployments.

### Custom / Vendor-Specific

- DynamoDB, Firestore, Turso, PlanetScale, or other managed stores.
- Implementers must document any consistency or transaction limitations.
- The core system must degrade gracefully if certain optional guarantees (e.g., multi-key transactions) are unavailable.

## Interaction with Other Components

### Orchestrator

- Reads configuration, acquires locks, appends events, creates runs.

### Agent Runtime

- Reads events for context assembly, appends new events during execution, updates run state.

### UI / API Layer

- Reads conversations, events, artifacts for display.
- Writes user-chat events and approval decisions.

### Configuration / Connection Setup

- Uses `set_config`/`get_config` (and the driver's schema bootstrap) to store and read initial
  connection and behaviour configuration. There is no separate "setup agent"; a single config-aware
  agent reads and writes config through these methods.

### Email Driver

- Writes new messages on ingest, reads messages for context and rendering.

## Performance Guidance

- Event listing for a conversation should support cursor-based pagination and reverse-chronological access for UI rendering.
- Message lookups by `Message-ID` and by conversation must be indexed.
- Conversation lookups by mailbox must be indexed.
- Lock acquire/release should target sub-10ms latency for networked backends.
- Bulk operations (listing all conversations for a mailbox) should support limits and cursors to avoid unbounded queries.