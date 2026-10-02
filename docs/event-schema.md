# Event Schema Catalog

> **Status: verified against `src/automailic/events.py` (as of 2026-06-25, branch `domain-08-docs`).**
> Payload field names and types below match the Pydantic models field-for-field. Where a field is
> typed `str` in code but only a small set of values is conventional, the allowed values are noted in a
> comment — the wire type is still `str`. All payload models set `extra="forbid"`, so undocumented
> fields are rejected. If you change `events.py`, update this catalog in the same change.

## Overview

Events are the atomic unit of state in Automailic. Every action, observation, decision, and communication is recorded as a typed, append-only event in a conversation's event stream. This document is the canonical reference for all event types and their shapes.

Events are:
- **Immutable** — once appended, never modified or deleted.
- **Ordered** — each event has a monotonically increasing sequence number within its conversation.
- **Typed** — every event has a `type` discriminator that determines its payload schema.
- **Attributed** — every event records who/what produced it (user, agent, system, driver).

## Base Event Structure

Every event shares this envelope (`Event`, `model_config = extra="forbid"`):

```python
class Event:
    id: str                          # Globally unique event ID (time-sortable: "<ms>_<uuid4hex>")
    conversation_id: str             # Parent conversation
    sequence: int | None = None      # Monotonic order within conversation (ge=1); assigned on append
    type: EventType                  # Discriminator (see catalog below)
    timestamp: datetime              # When the event occurred (UTC)
    source: EventSource              # Who produced this event
    payload: EventPayload            # Type-specific model (see per-type schemas; SerializeAsAny)
    metadata: dict | None = None     # Optional unstructured metadata
```

`sequence` is `None` until the persistence driver assigns it on append; readers see a populated,
gap-free sequence. The payload is a typed `EventPayload` subclass (not a raw `dict`); `Event`
validates that the payload model matches `type` and that the serialized payload is ≤ 64 KB
(`MAX_EVENT_PAYLOAD_BYTES`).

### EventSource

```python
class EventSource:
    kind: str        # conventionally "user" | "agent" | "system" | "driver"
    identity: str    # user_id, agent_run_id, "system", or driver name
```

### EventType Enum

`EventType` is a `StrEnum`. Full current catalog (value in quotes):

```python
class EventType(StrEnum):
    # Email events
    EMAIL_RECEIVED = "email.received"
    EMAIL_SENT = "email.sent"
    EMAIL_SEND_FAILED = "email.send_failed"
    EMAIL_DRAFT_CREATED = "email.draft_created"
    EMAIL_DRAFT_UPDATED = "email.draft_updated"
    EMAIL_DRAFT_DISCARDED = "email.draft_discarded"
    EMAIL_FORWARDED = "email.forwarded"
    EMAIL_LABELED = "email.labeled"
    EMAIL_FLAGGED = "email.flagged"
    EMAIL_MOVED = "email.moved"
    EMAIL_ARCHIVED = "email.archived"
    EMAIL_DELETED = "email.deleted"
    EMAIL_UNSUBSCRIBED = "email.unsubscribed"

    # Chat events
    USER_CHAT = "chat.user"
    AGENT_RESPONSE = "chat.agent"
    AGENT_RESPONSE_DELTA = "chat.agent_delta"

    # Tool events
    TOOL_CALL_STARTED = "tool.call_started"
    TOOL_CALL_COMPLETED = "tool.call_completed"
    TOOL_CALL_FAILED = "tool.call_failed"
    TOOL_CALL_BLOCKED = "tool.call_blocked"

    # Approval events
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_DENIED = "approval.denied"
    APPROVAL_MODIFIED = "approval.modified"
    APPROVAL_EXPIRED = "approval.expired"

    # Agent lifecycle events
    AGENT_RUN_STARTED = "agent.run_started"
    AGENT_RUN_COMPLETED = "agent.run_completed"
    AGENT_RUN_FAILED = "agent.run_failed"
    AGENT_RUN_CANCELLED = "agent.run_cancelled"
    AGENT_CHECKPOINT = "agent.checkpoint"
    AGENT_REASONING = "agent.reasoning"

    # Automation control events
    MODE_CHANGED = "automation.mode_changed"
    AUTOMATION_START_REQUESTED = "automation.start_requested"
    RULE_FIRED = "automation.rule_fired"
    RULE_NOTIFY = "automation.rule_notify"
    RULE_ESCALATE = "automation.rule_escalate"
    RULE_DRY_RUN = "automation.rule_dry_run"
    RULE_CREATED = "automation.rule_created"
    RULE_UPDATED = "automation.rule_updated"
    RULE_DELETED = "automation.rule_deleted"

    # Context events
    CONTEXT_INJECTED = "context.injected"
    SKILL_ACTIVATED = "context.skill_activated"

    # System events
    CONVERSATION_VIEWED = "system.conversation_viewed"
    CONVERSATION_CREATED = "system.conversation_created"
    CONVERSATION_PAUSED = "system.conversation_paused"
    CONVERSATION_RESUMED = "system.conversation_resumed"
    CONVERSATION_COMPLETED = "system.conversation_completed"
    CONVERSATION_ARCHIVED = "system.conversation_archived"
    LOCK_ACQUIRED = "system.lock_acquired"
    LOCK_RELEASED = "system.lock_released"
    ERROR = "system.error"
    SYSTEM_NOTE = "system.note"

    # Configuration events
    SECURE_INPUT_REQUESTED = "config.secure_input_requested"
    SECURE_INPUT_PROVIDED = "config.secure_input_provided"
    MAILBOX_CONNECTED = "config.mailbox_connected"
    TOOL_REGISTERED = "config.tool_registered"
    TOOL_UNREGISTERED = "config.tool_unregistered"
    TOOL_ENABLED = "config.tool_enabled"
    TOOL_DISABLED = "config.tool_disabled"
```

## Email Events

### `email.received`

A new email arrived in the conversation thread.

```python
class EmailReceivedPayload:
    message_id: str             # Canonical Message-ID header
    in_reply_to: str | None = None
    references: list[str]       # References header (list of Message-IDs)
    from_address: str
    from_name: str | None = None
    to: list[str]
    cc: list[str]
    subject: str
    date: datetime              # Date header from the email
    snippet: str                # Short body-text preview
    attachments: list[str]      # Attachment identifiers/filenames
    flags: dict[str, bool]      # e.g. { "read": bool, "starred": bool, "flagged": bool }
    labels: list[str]           # Labels/folders from the provider
```

### `email.sent`

An email was sent from this conversation (by agent or user).

```python
class EmailSentPayload:
    message_id: str
    in_reply_to: str | None = None
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    body_preview: str
    sent_by: str                # Run/tool identity that triggered the send
    approved_by: str | None = None   # User ID if an agent send required approval
    draft_id: str | None = None      # If promoted from a draft
    author: str | None = None        # Outbound *From* display name/address (distinct from sent_by)
```

### `email.send_failed`

An attempted send did not succeed.

```python
class EmailSendFailedPayload:
    intended_to: list[str]
    subject: str
    error_code: str
    error_message: str
    retryable: bool
```

### `email.draft_created`

A draft was created (by the agent, or persisted from the user's compose surface).

```python
class EmailDraftCreatedPayload:
    draft_id: str               # Internal draft artifact ID
    reply_to: str | None = None # Message-ID this draft replies to (reply/forward kinds)
    to: list[str]
    cc: list[str]
    subject: str
    body: str                   # Full draft body (markdown)
    body_html: str | None = None
    version: int                # Draft iteration number
    origin: str = "agent"       # "agent" (local until sent) | "user" (persisted to mailserver)
    kind: str = "standalone"    # "standalone" | "reply" | "forward"
    bcc: list[str]
    attachments: list[str]
    provider_draft_id: str | None = None   # Set for user drafts persisted to the provider
```

### `email.draft_updated`

A draft was revised (by user edit or agent revision). Carries a full content snapshot so the UI can
render the latest draft from this event alone.

```python
class EmailDraftUpdatedPayload:
    draft_id: str
    version: int                # Incremented
    changes_summary: str
    body: str                   # New full body
    updated_by: str             # "user" | "agent"
    subject: str | None = None
    to: list[str]
    cc: list[str]
    bcc: list[str]
    body_html: str | None = None
    attachments: list[str]
```

### `email.draft_discarded`

A draft was discarded without sending.

```python
class EmailDraftDiscardedPayload:
    draft_id: str
    reason: str | None = None
    discarded_by: str           # "user" | "agent"
```

### `email.forwarded`

A message was forwarded to new recipients.

```python
class EmailForwardedPayload:
    original_message_id: str
    new_message_id: str         # Message-ID of the forward
    to: list[str]
    body_prepended: str | None = None   # Additional text added
    forwarded_by: str           # "user" | "agent"
```

### `email.labeled`

Labels were added to / removed from a message.

```python
class EmailLabeledPayload:
    message_id: str
    labels: list[str]           # The resulting label set
    added: list[str]
    removed: list[str]
```

### `email.flagged`

Flags were changed on a message.

```python
class EmailFlaggedPayload:
    message_id: str
    flags_set: dict[str, bool]       # e.g. { "read"?: bool, "starred"?: bool, "flagged"?: bool }
    previous_flags: dict[str, bool]
```

### `email.moved`

A message was moved to a different folder.

```python
class EmailMovedPayload:
    message_id: str
    from_folder: str
    to_folder: str
```

### `email.archived` / `email.deleted`

```python
class EmailArchivedPayload:
    message_id: str
    from_folder: str

class EmailDeletedPayload:
    message_id: str
    permanent: bool
```

### `email.unsubscribed`

The agent acted on a list-unsubscribe affordance.

```python
class EmailUnsubscribedPayload:
    message_id: str
    method: str                 # "http_one_click" | "http_get" | "mailto"
    target: str                 # The unsubscribe URL or mailto address invoked
    outcome: str                # "unsubscribed" | "mailto_sent" | "failed"
    detail: str | None = None
```

## Chat Events

### `chat.user`

The user sent a message to the agent in this conversation.

```python
class UserChatPayload:
    text: str                   # User's message (markdown)
    quick_action: str | None = None   # If triggered by a quick-action button
```

### `chat.agent`

The agent produced a (final, durable) response.

```python
class AgentResponsePayload:
    text: str                   # Agent's response (markdown)
    references: list[str]       # Event IDs referenced in the response
    model_used: str             # Which model produced this response
    token_usage: int | None = None    # Total tokens for the response (scalar, not a dict)
    latency_ms: int | None = None
```

### `chat.agent_delta`

An incremental slice of agent response text emitted during token streaming. **Ephemeral** — published
to the SSE bus but never persisted; the final `chat.agent` event carries the assembled text. Clients
concatenate deltas (ordered by `index`) for the same `run_id`, then reconcile against the final
`chat.agent`.

```python
class AgentResponseDeltaPayload:
    run_id: str
    delta: str
    index: int
```

## Tool Events

### `tool.call_started`

The agent initiated a tool call.

```python
class ToolCallStartedPayload:
    call_id: str                # Unique ID for this invocation
    tool_name: str              # e.g. "email.reply", "crm.lookup"
    arguments: dict             # Input arguments (sanitized — no secrets)
    reason: str | None = None
    requires_approval: bool = False
```

### `tool.call_completed`

A tool call finished successfully.

```python
class ToolCallCompletedPayload:
    call_id: str
    tool_name: str
    result: dict | list | str | None = None   # Tool output (may be truncated for large results)
    result_truncated: bool = False
    duration_ms: int
    side_effects: list[str]     # Description of external changes made
```

### `tool.call_failed`

A tool call failed.

```python
class ToolCallFailedPayload:
    call_id: str
    tool_name: str
    error_code: str
    error_message: str
    retryable: bool
    duration_ms: int | None = None
```

### `tool.call_blocked`

A tool call was blocked pending approval.

```python
class ToolCallBlockedPayload:
    call_id: str
    tool_name: str
    arguments: dict
    reason: str                 # Why approval is needed
    approval_request_id: str    # Links to the approval.requested event
    required_permission: str | None = None   # Role required to approve/deny; None = any operator
```

## Approval Events

### `approval.requested`

The agent is asking the user to approve an action.

```python
class ApprovalRequestedPayload:
    request_id: str
    action_type: str            # "tool_call" | "send_email" | "modify_external"
    description: str
    target_call_id: str | None = None    # If approving a tool call
    target_draft_id: str | None = None   # If approving an email send
    urgency: str                # "low" | "normal" | "high"
    expires_at: datetime | None = None
    required_permission: str | None = None
```

### `approval.granted`

```python
class ApprovalGrantedPayload:
    request_id: str
    granted_by: str             # user_id
    comment: str | None = None
```

### `approval.denied`

```python
class ApprovalDeniedPayload:
    request_id: str
    denied_by: str
    reason: str | None = None
```

### `approval.modified`

User approved with modifications.

```python
class ApprovalModifiedPayload:
    request_id: str
    modified_by: str
    modifications: dict         # What was changed (e.g. edited tool args, edited draft body)
    comment: str | None = None
```

### `approval.expired`

An approval request timed out without a response.

```python
class ApprovalExpiredPayload:
    request_id: str
    expired_at: datetime
    fallback_action: str | None = None   # e.g. "denied" | "escalated" | "retried"
```

## Agent Lifecycle Events

### `agent.run_started`

An agent turn began executing.

```python
class AgentRunStartedPayload:
    run_id: str
    trigger: str                # "new_email" | "user_chat" | "approval_resolved" | "scheduled" | "rule_forced"
    trigger_event_id: str | None = None
    model: str
    execution_mode: str         # "local" | "cloud" | "hybrid"
    active_tools: list[str]
    active_rules: list[str]
```

### `agent.run_completed`

```python
class AgentRunCompletedPayload:
    run_id: str
    duration_ms: int
    turns: int                  # Number of model calls in this run
    tool_calls: int
    tokens_used: int            # Total tokens (scalar, not a dict)
    outcome: str
    pending_approvals: int = 0
```

### `agent.run_failed`

```python
class AgentRunFailedPayload:
    run_id: str
    error_code: str
    error_message: str
    duration_ms: int | None = None
    recoverable: bool = False
    retry_scheduled: bool = False
```

### `agent.run_cancelled`

A run was cancelled (e.g. by the Stop button).

```python
class AgentRunCancelledPayload:
    run_id: str
    cancelled_by: str
    turns_completed: int = 0
    duration_ms: int | None = None
```

### `agent.checkpoint`

The agent saved intermediate state during a long-running turn.

```python
class AgentCheckpointPayload:
    run_id: str
    checkpoint_number: int
    state_summary: str
    tokens_so_far: int | None = None     # Scalar, not a dict
    tools_called_so_far: int | None = None
```

### `agent.reasoning`

The agent recorded a reasoning/planning step (for audit and transparency).

```python
class AgentReasoningPayload:
    run_id: str
    reasoning: str
    plan: str | None = None     # Planned next steps (a single string, not a list)
    confidence: float | None = None     # Self-assessed confidence (0–1)
```

## Automation Control Events

### `automation.mode_changed`

```python
class ModeChangedPayload:
    previous_mode: str          # "manual" | "assisted" | "automated"
    new_mode: str
    changed_by: str             # "user" | "rule" | "system"
    reason: str | None = None
```

### `automation.start_requested`

A request to start the agent on this conversation (e.g. a manual "start" button press).

```python
class AutomationStartRequestedPayload:
    requested_by: str
    trigger: str = "button"
    reason: str | None = None
```

### `automation.rule_fired`

A rule matched and produced effects in this conversation.

```python
class RuleFiredPayload:
    rule_id: str
    rule_name: str
    match_reason: str
    effects_applied: list[str]  # Names of the effects applied (list of strings, not a dict)
    trigger_event_id: str | None = None
```

### `automation.rule_notify`

A rule's `notify` action fired.

```python
class RuleNotifyPayload:
    rule_id: str
    rule_name: str
    notify_spec: dict           # Channel, recipients, message template, etc.
    trigger_event_id: str | None = None
```

### `automation.rule_escalate`

A rule's `escalate` action fired.

```python
class RuleEscalatePayload:
    rule_id: str
    rule_name: str
    escalate_spec: dict         # Target, priority, reason, etc.
    trigger_event_id: str | None = None
```

### `automation.rule_dry_run`

A `dry_run` rule matched — records what *would* have been applied without applying it.

```python
class RuleDryRunPayload:
    rule_id: str
    rule_name: str
    match_reason: str
    effects_would_apply: list[str]
    trigger_event_id: str | None = None
```

### `automation.rule_created` / `rule_updated` / `rule_deleted`

Configuration changes to rules made from within this conversation.

```python
class RuleCreatedPayload:
    rule_id: str
    rule_name: str
    rule_summary: str
    created_by: str             # "user" | "agent"

class RuleUpdatedPayload:
    rule_id: str
    changes_summary: str

class RuleDeletedPayload:
    rule_id: str
    rule_name: str
    archived: bool = False
```

## Context Events

### `context.injected`

Context was injected into the agent's working memory by a rule or skill.

```python
class ContextInjectedPayload:
    source_rule_id: str | None = None
    source_skill_id: str | None = None
    content: str                # The injected context text
    scope: str                  # "turn" | "conversation" | "persistent"
```

### `context.skill_activated`

```python
class SkillActivatedPayload:
    skill_id: str
    skill_name: str
    activated_by: str           # "rule" | "user" | "agent"
    configuration: dict         # Skill-specific parameters (defaults to {})
```

## System Events

### `system.conversation_viewed`

The conversation was viewed (drives mark-as-read).

```python
class ConversationViewedPayload:
    viewed_by: str
    host: str | None = None     # The surface/host that recorded the view
```

### `system.conversation_created`

```python
class ConversationCreatedPayload:
    conversation_type: str      # "email_thread" | "configuration" | "administrative"
    initial_message_id: str
    mailbox_id: str
    automation_mode: str        # Initial mode
```

### `system.conversation_paused` / `resumed` / `completed` / `archived`

```python
class ConversationPausedPayload:
    reason: str | None = None
    paused_by: str              # "user" | "system"

class ConversationResumedPayload:
    resumed_by: str             # "user" | "system" | "new_email"

class ConversationCompletedPayload:
    reason: str                 # "user_closed" | "no_activity" | "goal_met"
    summary: str | None = None

class ConversationArchivedPayload:
    reason: str | None = None
```

### `system.lock_acquired` / `lock_released`

```python
class LockAcquiredPayload:
    run_id: str
    lock_type: str              # "agent_turn" | "exclusive_access"
    ttl_seconds: int

class LockReleasedPayload:
    run_id: str
    held_for_ms: int
```

### `system.error`

A system-level error that doesn't belong to a specific tool call or agent run.

```python
class SystemErrorPayload:
    error_code: str
    error_message: str
    component: str              # Which subsystem errored
    severity: str               # "warning" | "error" | "critical"
    recoverable: bool = False
```

### `system.note`

A generic system annotation (catch-all for minor events).

```python
class SystemNotePayload:
    category: str               # "info" | "debug" | "lifecycle" | "performance"
    message: str
```

## Configuration Events

### `config.secure_input_requested` / `provided`

```python
class SecureInputRequestedPayload:
    request_id: str
    field_name: str             # What's being asked for (e.g. "API key", "password")
    description: str
    required: bool = True

class SecureInputProvidedPayload:
    request_id: str
    field_name: str
    # NOTE: the actual value is NEVER stored in the event — only that it was provided.
    stored_in: str              # Secrets-store key reference
```

### `config.mailbox_connected`

A mailbox connection went live (e.g. after delegated Microsoft sign-in and a passing healthcheck).

```python
class MailboxConnectedPayload:
    mailbox_id: str
    provider: str
    account_username: str | None = None
```

### `config.tool_registered` / `unregistered` / `enabled` / `disabled`

```python
class ToolRegisteredPayload:
    tool_id: str
    tool_name: str
    source_type: str            # "mcp_server" | "builtin" | "integration"
    registered_by: str          # "user" | "agent" | "system"

class ToolUnregisteredPayload:
    tool_id: str
    tool_name: str
    reason: str | None = None

class ToolEnabledPayload:
    tool_id: str
    scope: str                  # Where it was enabled
    enabled_by: str             # "user" | "agent" | "rule"

class ToolDisabledPayload:
    tool_id: str
    scope: str
    disabled_by: str            # "user" | "agent" | "rule"
    reason: str | None = None
```

## Event Projections

Events are the source of truth but are projected into different views:

### Agent Context Projection

For building the model's input, events are projected into a turn-based format:

| Event Type | Projects To |
|-----------|-------------|
| `email.received` | `system` turn (message summary) or `user` turn |
| `chat.user` | `user` turn |
| `chat.agent` | `assistant` turn |
| `tool.call_started` + `tool.call_completed` | `assistant` tool_use + `tool` result |
| `context.injected` | `system` turn (prepended to context) |
| `agent.reasoning` | Not projected (internal only) |
| `approval.*` | `system` turn (decision notification) |

### Thread UI Projection

For rendering in the timeline, events map to widgets as defined in thread-ui.md.

### Audit Projection

For compliance and debugging, all events are available in raw form with full payloads.

## Consistency Requirements

- Events within a conversation MUST have strictly monotonic `sequence` numbers with no gaps.
- Appending an event requires a serializable transaction (no two writers can append simultaneously to the same conversation).
- The `id` field must be globally unique and time-sortable.
- Events referencing other events (via `call_id`, `request_id`, `draft_id`, etc.) MUST reference events that already exist in the stream (no forward references).

## Size and Retention

- Individual event payloads are bounded at 64 KB (`MAX_EVENT_PAYLOAD_BYTES`); large content like full email bodies should be stored by reference, not inline.
- The event stream is append-only; retention policies are per-tenant configuration.
- Archived conversations may have their events moved to cold storage but remain queryable.
