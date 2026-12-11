"""Typed event models and helpers for Automailic."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, SerializeAsAny, field_validator, model_serializer, model_validator

from automailic.snippets import clean_snippet

MAX_EVENT_PAYLOAD_BYTES = 64 * 1024


class EventType(StrEnum):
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
    USER_CHAT = "chat.user"
    CONVERSATION_VIEWED = "system.conversation_viewed"
    AGENT_RESPONSE = "chat.agent"
    AGENT_RESPONSE_DELTA = "chat.agent_delta"
    TOOL_CALL_STARTED = "tool.call_started"
    TOOL_CALL_COMPLETED = "tool.call_completed"
    TOOL_CALL_FAILED = "tool.call_failed"
    TOOL_CALL_BLOCKED = "tool.call_blocked"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_DENIED = "approval.denied"
    APPROVAL_MODIFIED = "approval.modified"
    APPROVAL_EXPIRED = "approval.expired"
    AGENT_RUN_STARTED = "agent.run_started"
    AGENT_RUN_COMPLETED = "agent.run_completed"
    AGENT_RUN_FAILED = "agent.run_failed"
    AGENT_CHECKPOINT = "agent.checkpoint"
    AGENT_REASONING = "agent.reasoning"
    MODE_CHANGED = "automation.mode_changed"
    AUTOMATION_START_REQUESTED = "automation.start_requested"
    RULE_FIRED = "automation.rule_fired"
    RULE_NOTIFY = "automation.rule_notify"
    RULE_ESCALATE = "automation.rule_escalate"
    RULE_DRY_RUN = "automation.rule_dry_run"
    RULE_CREATED = "automation.rule_created"
    RULE_UPDATED = "automation.rule_updated"
    RULE_DELETED = "automation.rule_deleted"
    CONTEXT_INJECTED = "context.injected"
    SKILL_ACTIVATED = "context.skill_activated"
    CONVERSATION_CREATED = "system.conversation_created"
    CONVERSATION_PAUSED = "system.conversation_paused"
    CONVERSATION_RESUMED = "system.conversation_resumed"
    CONVERSATION_COMPLETED = "system.conversation_completed"
    CONVERSATION_ARCHIVED = "system.conversation_archived"
    LOCK_ACQUIRED = "system.lock_acquired"
    LOCK_RELEASED = "system.lock_released"
    ERROR = "system.error"
    SYSTEM_NOTE = "system.note"
    SECURE_INPUT_REQUESTED = "config.secure_input_requested"
    SECURE_INPUT_PROVIDED = "config.secure_input_provided"
    FILE_DROP_REQUESTED = "config.file_drop_requested"
    FILE_DROP_FULFILLED = "config.file_drop_fulfilled"
    MAILBOX_CONNECTED = "config.mailbox_connected"
    TOOL_REGISTERED = "config.tool_registered"
    TOOL_UNREGISTERED = "config.tool_unregistered"
    TOOL_ENABLED = "config.tool_enabled"
    TOOL_DISABLED = "config.tool_disabled"
    AGENT_RUN_CANCELLED = "agent.run_cancelled"
    # Claude Code bridge (docs/claude-code-bridge.md): work delegated to a local Claude Code.
    BRIDGE_TASK_REQUESTED = "bridge.task_requested"
    BRIDGE_TASK_CLAIMED = "bridge.task_claimed"
    BRIDGE_TASK_COMPLETED = "bridge.task_completed"
    BRIDGE_TASK_FAILED = "bridge.task_failed"
    BRIDGE_TASK_CANCELLED = "bridge.task_cancelled"
    # --- mcp oauth --- (docs/mcp-oauth.md): hosted MCP server sign-in lifecycle.
    MCP_OAUTH_REQUIRED = "mcp.oauth_required"
    MCP_OAUTH_CONNECTED = "mcp.oauth_connected"
    MCP_OAUTH_FAILED = "mcp.oauth_failed"
    # --- end mcp oauth ---


class EventSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    identity: str


class EventPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmailReceivedPayload(EventPayload):
    message_id: str
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)
    from_address: str
    from_name: str | None = None
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    subject: str
    date: datetime
    snippet: str
    attachments: list[str] = Field(default_factory=list)
    flags: dict[str, bool] = Field(default_factory=dict)
    labels: list[str] = Field(default_factory=list)

    @field_validator("snippet")
    @classmethod
    def _snippet_is_plain_text(cls, value: str) -> str:
        # Shown verbatim in lists; also repairs events stored with a markup snippet.
        return clean_snippet(value) or ""


class EmailSentPayload(EventPayload):
    message_id: str
    in_reply_to: str | None = None
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str
    body_preview: str
    sent_by: str
    approved_by: str | None = None
    draft_id: str | None = None
    # T-C.4: identity carried as the outbound author.  Distinct from ``sent_by``
    # (which is the run/tool identity); this is the *From* display name or address
    # used for the reply (a real user or service-account/rep name).
    author: str | None = None
    # Files that went out with the message (metadata only, never bytes):
    # {"filename", "mime_type", "size_bytes", "sha256"?, "file_ref"?, "version"?}.
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class EmailSendFailedPayload(EventPayload):
    intended_to: list[str] = Field(default_factory=list)
    subject: str
    error_code: str
    error_message: str
    retryable: bool


class EmailDraftCreatedPayload(EventPayload):
    draft_id: str
    reply_to: str | None = None
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    subject: str
    body: str
    body_html: str | None = None
    version: int
    # Drafts model (Domain 07). `origin`: who authored it — user drafts persist to the
    # mailserver (carry `provider_draft_id`); agent drafts stay local until sent.
    # `kind`: standalone | reply | forward (reply/forward set `reply_to`).
    origin: str = "agent"
    kind: str = "standalone"
    bcc: list[str] = Field(default_factory=list)
    attachments: list[str] = Field(default_factory=list)
    provider_draft_id: str | None = None
    # Per-attachment metadata (no bytes) so the UI can seed the editor with chips and
    # round-trip them: {"id", "filename", "mime_type", "size_bytes", "sha256",
    # "file_ref"?, "version"?, "source"?, "pages"?}. ``attachments`` keeps the filenames.
    attachment_details: list[dict[str, Any]] = Field(default_factory=list)


class EmailDraftUpdatedPayload(EventPayload):
    draft_id: str
    version: int
    changes_summary: str
    body: str
    updated_by: str
    # Full content snapshot so the UI can render the latest draft from this event alone.
    subject: str | None = None
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    body_html: str | None = None
    attachments: list[str] = Field(default_factory=list)
    # Same shape as ``EmailDraftCreatedPayload.attachment_details``.
    attachment_details: list[dict[str, Any]] = Field(default_factory=list)


class EmailDraftDiscardedPayload(EventPayload):
    draft_id: str
    reason: str | None = None
    discarded_by: str


class EmailForwardedPayload(EventPayload):
    original_message_id: str
    new_message_id: str
    to: list[str] = Field(default_factory=list)
    body_prepended: str | None = None
    forwarded_by: str


class EmailLabeledPayload(EventPayload):
    message_id: str
    labels: list[str] = Field(default_factory=list)
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)


class EmailFlaggedPayload(EventPayload):
    message_id: str
    flags_set: dict[str, bool] = Field(default_factory=dict)
    previous_flags: dict[str, bool] = Field(default_factory=dict)


class EmailMovedPayload(EventPayload):
    message_id: str
    from_folder: str
    to_folder: str


class EmailArchivedPayload(EventPayload):
    message_id: str
    from_folder: str


class EmailDeletedPayload(EventPayload):
    message_id: str
    permanent: bool


class EmailUnsubscribedPayload(EventPayload):
    message_id: str
    method: str  # "http_one_click" | "http_get" | "mailto"
    target: str  # the unsubscribe URL or mailto address invoked
    outcome: str  # "unsubscribed" | "mailto_sent" | "failed"
    detail: str | None = None


class UserChatPayload(EventPayload):
    text: str
    quick_action: str | None = None
    # Files the user attached to this message (T03.E5 slice 3). Every upload lands in the
    # conversation VFS and its ref is listed here (visible to tools). Images are *also* inlined as
    # multimodal input items in ``content_parts`` (text + image ContentPart dicts) so the model
    # sees them directly; non-image uploads get a reference line in ``text`` instead.
    file_refs: list[str] = Field(default_factory=list)
    content_parts: list[dict[str, Any]] | None = None


class ConversationViewedPayload(EventPayload):
    viewed_by: str
    host: str | None = None


class AutomationStartRequestedPayload(EventPayload):
    requested_by: str
    trigger: str = "button"
    reason: str | None = None


class AgentResponsePayload(EventPayload):
    text: str
    references: list[str] = Field(default_factory=list)
    model_used: str
    token_usage: int | None = None
    latency_ms: int | None = None


class AgentResponseDeltaPayload(EventPayload):
    """An incremental slice of agent response text emitted during token streaming
    (T02.6). Deltas are ephemeral — published to the SSE bus but never persisted;
    the final, durable ``AGENT_RESPONSE`` carries the assembled text. The client
    concatenates deltas (ordered by ``index``) to render text progressively, then
    reconciles against the final ``AGENT_RESPONSE`` for the same ``run_id``."""

    run_id: str
    delta: str
    index: int


class ToolCallStartedPayload(EventPayload):
    call_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str | None = None
    requires_approval: bool = False


class ToolCallCompletedPayload(EventPayload):
    call_id: str
    tool_name: str
    result: dict[str, Any] | list[Any] | str | None = None
    result_truncated: bool = False
    duration_ms: int
    side_effects: list[str] = Field(default_factory=list)


class ToolCallFailedPayload(EventPayload):
    call_id: str
    tool_name: str
    error_code: str
    error_message: str
    retryable: bool
    duration_ms: int | None = None


class ToolCallBlockedPayload(EventPayload):
    call_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str
    approval_request_id: str
    # Permission a user must hold (in User.roles) to approve/deny this call. None = any
    # operator may resolve it.
    required_permission: str | None = None
    # Structured, human-reviewable rendering of what the call will do (see
    # ``tool_framework.ApprovalPreview``): {"kind": "email" | "summary", ...}.
    preview: dict[str, Any] | None = None


class ApprovalRequestedPayload(EventPayload):
    request_id: str
    action_type: str
    description: str
    target_call_id: str | None = None
    target_draft_id: str | None = None
    urgency: str
    expires_at: datetime | None = None
    required_permission: str | None = None
    # Same structured preview as the matching ``tool.call_blocked`` event.
    preview: dict[str, Any] | None = None


class ApprovalGrantedPayload(EventPayload):
    request_id: str
    granted_by: str
    comment: str | None = None


class ApprovalDeniedPayload(EventPayload):
    request_id: str
    denied_by: str
    reason: str | None = None


class ApprovalModifiedPayload(EventPayload):
    request_id: str
    modified_by: str
    modifications: dict[str, Any] = Field(default_factory=dict)
    comment: str | None = None


class ApprovalExpiredPayload(EventPayload):
    request_id: str
    expired_at: datetime
    fallback_action: str | None = None


class AgentRunStartedPayload(EventPayload):
    run_id: str
    trigger: str
    trigger_event_id: str | None = None
    model: str
    execution_mode: str
    active_tools: list[str] = Field(default_factory=list)
    active_rules: list[str] = Field(default_factory=list)


class AgentRunCompletedPayload(EventPayload):
    run_id: str
    duration_ms: int
    turns: int
    tool_calls: int
    tokens_used: int
    outcome: str
    pending_approvals: int = 0
    # The split of ``tokens_used`` (input + output), cumulative over the run including any
    # approval pause and resume. None on events recorded before the split existed.
    input_tokens: int | None = None
    output_tokens: int | None = None


class AgentRunFailedPayload(EventPayload):
    run_id: str
    error_code: str
    error_message: str
    duration_ms: int | None = None
    recoverable: bool = False
    retry_scheduled: bool = False


class AgentRunCancelledPayload(EventPayload):
    run_id: str
    cancelled_by: str
    turns_completed: int = 0
    duration_ms: int | None = None


class AgentCheckpointPayload(EventPayload):
    run_id: str
    checkpoint_number: int
    state_summary: str
    tokens_so_far: int | None = None
    tools_called_so_far: int | None = None
    # The split of ``tokens_so_far`` (same semantics as on AgentRunCompletedPayload).
    input_tokens: int | None = None
    output_tokens: int | None = None


class AgentReasoningPayload(EventPayload):
    run_id: str
    reasoning: str
    plan: str | None = None
    confidence: float | None = None


class ModeChangedPayload(EventPayload):
    previous_mode: str
    new_mode: str
    changed_by: str
    reason: str | None = None


class RuleFiredPayload(EventPayload):
    rule_id: str
    rule_name: str
    match_reason: str
    effects_applied: list[str] = Field(default_factory=list)
    trigger_event_id: str | None = None


class RuleNotifyPayload(EventPayload):
    rule_id: str
    rule_name: str
    # Contents of the notify entry (channel, recipients, message template, etc.)
    notify_spec: dict[str, Any]
    trigger_event_id: str | None = None


class RuleEscalatePayload(EventPayload):
    rule_id: str
    rule_name: str
    # Contents of the escalate dict (target, priority, reason, etc.)
    escalate_spec: dict[str, Any]
    trigger_event_id: str | None = None


class RuleDryRunPayload(EventPayload):
    """Emitted when a dry_run rule matches — records what WOULD have been applied."""
    rule_id: str
    rule_name: str
    match_reason: str
    effects_would_apply: list[str] = Field(default_factory=list)
    trigger_event_id: str | None = None


class RuleCreatedPayload(EventPayload):
    rule_id: str
    rule_name: str
    rule_summary: str
    created_by: str


class RuleUpdatedPayload(EventPayload):
    rule_id: str
    changes_summary: str


class RuleDeletedPayload(EventPayload):
    rule_id: str
    rule_name: str
    archived: bool = False


class ContextInjectedPayload(EventPayload):
    source_rule_id: str | None = None
    source_skill_id: str | None = None
    content: str
    scope: str


class SkillActivatedPayload(EventPayload):
    skill_id: str
    skill_name: str
    activated_by: str
    configuration: dict[str, Any] = Field(default_factory=dict)


class ConversationCreatedPayload(EventPayload):
    conversation_type: str
    initial_message_id: str
    mailbox_id: str
    automation_mode: str


class ConversationPausedPayload(EventPayload):
    reason: str | None = None
    paused_by: str


class ConversationResumedPayload(EventPayload):
    resumed_by: str


class ConversationCompletedPayload(EventPayload):
    reason: str
    summary: str | None = None


class ConversationArchivedPayload(EventPayload):
    reason: str | None = None


class LockAcquiredPayload(EventPayload):
    run_id: str
    lock_type: str
    ttl_seconds: int


class LockReleasedPayload(EventPayload):
    run_id: str
    held_for_ms: int


class SystemErrorPayload(EventPayload):
    error_code: str
    error_message: str
    component: str
    severity: str
    recoverable: bool = False


class SystemNotePayload(EventPayload):
    category: str
    message: str


class SecureInputRequestedPayload(EventPayload):
    request_id: str
    field_name: str
    description: str
    required: bool = True


class SecureInputProvidedPayload(EventPayload):
    request_id: str
    field_name: str
    stored_in: str


class FileDropRequestedPayload(EventPayload):
    """A tool is awaiting a file from the user — render a drop widget in the timeline.

    Mirrors SecureInputRequested: the request is opened by a tool (e.g. ``backup.import``),
    the widget fulfils it via an upload endpoint, and the agent is woken on fulfilment.
    """

    request_id: str
    purpose: str  # e.g. "backup_import"
    prompt: str
    accept: str | None = None  # advisory file-type hint for the widget (e.g. ".acbak")


class FileDropFulfilledPayload(EventPayload):
    """The user dropped a file and it was processed — the agent is woken with the result."""

    request_id: str
    purpose: str
    filename: str | None = None
    ok: bool = True
    summary: str = ""


class MailboxConnectedPayload(EventPayload):
    """A mailbox connection went live (e.g. after delegated Microsoft sign-in).

    Emitted once a live healthcheck passes so the agent can be woken to confirm
    and celebrate, rather than waiting for the user to prod it.
    """

    mailbox_id: str
    provider: str
    account_username: str | None = None


class ToolRegisteredPayload(EventPayload):
    tool_id: str
    tool_name: str
    source_type: str
    registered_by: str


class ToolUnregisteredPayload(EventPayload):
    tool_id: str
    tool_name: str
    reason: str | None = None


class ToolEnabledPayload(EventPayload):
    tool_id: str
    scope: str
    enabled_by: str


class ToolDisabledPayload(EventPayload):
    tool_id: str
    scope: str
    disabled_by: str
    reason: str | None = None


# --- Claude Code bridge (docs/claude-code-bridge.md) -------------------------------------
# A delegated task's lifecycle in the conversation that delegated it. Mirrors the file-drop
# pattern: a tool opens the request, something outside the agent fulfils it, and the
# terminal event (completed / failed) wakes the agent with the outcome.


class BridgeTaskRequestedPayload(EventPayload):
    task_id: str
    title: str
    mode: str  # "queue" | "spawn"
    app_id: str | None = None
    instructions: str = ""
    input_file_refs: list[str] = Field(default_factory=list)
    expected_outputs: list[str] = Field(default_factory=list)


class BridgeTaskClaimedPayload(EventPayload):
    task_id: str
    claimed_by: str
    app_name: str | None = None


class BridgeTaskCompletedPayload(EventPayload):
    task_id: str
    title: str
    summary: str = ""
    output_file_refs: list[str] = Field(default_factory=list)
    completed_by: str | None = None
    # Spawned-worker stats when known: {"session_id", "total_cost_usd", "num_turns", "duration_ms"}.
    run: dict[str, Any] | None = None


class BridgeTaskFailedPayload(EventPayload):
    task_id: str
    title: str
    error: str
    failed_by: str | None = None
    run: dict[str, Any] | None = None


class BridgeTaskCancelledPayload(EventPayload):
    task_id: str
    title: str
    cancelled_by: str
    reason: str | None = None


# --- mcp oauth --- (docs/mcp-oauth.md). None of these ever carry codes, tokens or secrets.


class McpOAuthRequiredPayload(EventPayload):
    """A hosted MCP server needs the operator to sign in (the UI renders a Sign in card)."""

    server_id: str
    server_name: str
    reason: Literal["not_connected", "expired", "insufficient_scope"]
    scopes: list[str] | None = None
    authorization_server: str | None = None
    # Where the operator approves access: the authorization server's host[:port].
    provider_host: str | None = None
    # Cards requested together (one mcp.sign_in call) share it: the tool call id.
    group_id: str | None = None
    # --- mcp oauth: per-user connections --- set for a server each person signs in to:
    # the card is that person's (user_id, the conversation's owner) — only they can finish it.
    # Left out of the serialized payload when unset, so a shared server's card is unchanged.
    connection: Literal["workspace", "per_user"] | None = None
    user_id: str | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_per_user(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict):
            for key in ("connection", "user_id"):
                if data.get(key) is None:
                    data.pop(key, None)
        return data
    # --- end mcp oauth: per-user connections ---


class McpOAuthConnectedPayload(EventPayload):
    """The sign-in completed and the server's tools were discovered — wakes the agent."""

    server_id: str
    server_name: str
    account: str | None = None
    scopes: list[str] = Field(default_factory=list)
    tools: int = 0


class McpOAuthFailedPayload(EventPayload):
    server_id: str
    server_name: str
    error: str
    error_description: str | None = None


# --- end mcp oauth ---


PAYLOAD_MODEL_BY_TYPE: dict[EventType, type[EventPayload]] = {
    EventType.EMAIL_RECEIVED: EmailReceivedPayload,
    EventType.EMAIL_SENT: EmailSentPayload,
    EventType.EMAIL_SEND_FAILED: EmailSendFailedPayload,
    EventType.EMAIL_DRAFT_CREATED: EmailDraftCreatedPayload,
    EventType.EMAIL_DRAFT_UPDATED: EmailDraftUpdatedPayload,
    EventType.EMAIL_DRAFT_DISCARDED: EmailDraftDiscardedPayload,
    EventType.EMAIL_FORWARDED: EmailForwardedPayload,
    EventType.EMAIL_LABELED: EmailLabeledPayload,
    EventType.EMAIL_FLAGGED: EmailFlaggedPayload,
    EventType.EMAIL_MOVED: EmailMovedPayload,
    EventType.EMAIL_ARCHIVED: EmailArchivedPayload,
    EventType.EMAIL_DELETED: EmailDeletedPayload,
    EventType.EMAIL_UNSUBSCRIBED: EmailUnsubscribedPayload,
    EventType.USER_CHAT: UserChatPayload,
    EventType.CONVERSATION_VIEWED: ConversationViewedPayload,
    EventType.AGENT_RESPONSE: AgentResponsePayload,
    EventType.AGENT_RESPONSE_DELTA: AgentResponseDeltaPayload,
    EventType.TOOL_CALL_STARTED: ToolCallStartedPayload,
    EventType.TOOL_CALL_COMPLETED: ToolCallCompletedPayload,
    EventType.TOOL_CALL_FAILED: ToolCallFailedPayload,
    EventType.TOOL_CALL_BLOCKED: ToolCallBlockedPayload,
    EventType.APPROVAL_REQUESTED: ApprovalRequestedPayload,
    EventType.APPROVAL_GRANTED: ApprovalGrantedPayload,
    EventType.APPROVAL_DENIED: ApprovalDeniedPayload,
    EventType.APPROVAL_MODIFIED: ApprovalModifiedPayload,
    EventType.APPROVAL_EXPIRED: ApprovalExpiredPayload,
    EventType.AGENT_RUN_STARTED: AgentRunStartedPayload,
    EventType.AGENT_RUN_COMPLETED: AgentRunCompletedPayload,
    EventType.AGENT_RUN_FAILED: AgentRunFailedPayload,
    EventType.AGENT_RUN_CANCELLED: AgentRunCancelledPayload,
    EventType.AGENT_CHECKPOINT: AgentCheckpointPayload,
    EventType.AGENT_REASONING: AgentReasoningPayload,
    EventType.MODE_CHANGED: ModeChangedPayload,
    EventType.AUTOMATION_START_REQUESTED: AutomationStartRequestedPayload,
    EventType.RULE_FIRED: RuleFiredPayload,
    EventType.RULE_NOTIFY: RuleNotifyPayload,
    EventType.RULE_ESCALATE: RuleEscalatePayload,
    EventType.RULE_DRY_RUN: RuleDryRunPayload,
    EventType.RULE_CREATED: RuleCreatedPayload,
    EventType.RULE_UPDATED: RuleUpdatedPayload,
    EventType.RULE_DELETED: RuleDeletedPayload,
    EventType.CONTEXT_INJECTED: ContextInjectedPayload,
    EventType.SKILL_ACTIVATED: SkillActivatedPayload,
    EventType.CONVERSATION_CREATED: ConversationCreatedPayload,
    EventType.CONVERSATION_PAUSED: ConversationPausedPayload,
    EventType.CONVERSATION_RESUMED: ConversationResumedPayload,
    EventType.CONVERSATION_COMPLETED: ConversationCompletedPayload,
    EventType.CONVERSATION_ARCHIVED: ConversationArchivedPayload,
    EventType.LOCK_ACQUIRED: LockAcquiredPayload,
    EventType.LOCK_RELEASED: LockReleasedPayload,
    EventType.ERROR: SystemErrorPayload,
    EventType.SYSTEM_NOTE: SystemNotePayload,
    EventType.SECURE_INPUT_REQUESTED: SecureInputRequestedPayload,
    EventType.SECURE_INPUT_PROVIDED: SecureInputProvidedPayload,
    EventType.FILE_DROP_REQUESTED: FileDropRequestedPayload,
    EventType.FILE_DROP_FULFILLED: FileDropFulfilledPayload,
    EventType.MAILBOX_CONNECTED: MailboxConnectedPayload,
    EventType.TOOL_REGISTERED: ToolRegisteredPayload,
    EventType.TOOL_UNREGISTERED: ToolUnregisteredPayload,
    EventType.TOOL_ENABLED: ToolEnabledPayload,
    EventType.TOOL_DISABLED: ToolDisabledPayload,
    # Claude Code bridge
    EventType.BRIDGE_TASK_REQUESTED: BridgeTaskRequestedPayload,
    EventType.BRIDGE_TASK_CLAIMED: BridgeTaskClaimedPayload,
    EventType.BRIDGE_TASK_COMPLETED: BridgeTaskCompletedPayload,
    EventType.BRIDGE_TASK_FAILED: BridgeTaskFailedPayload,
    EventType.BRIDGE_TASK_CANCELLED: BridgeTaskCancelledPayload,
    # --- mcp oauth ---
    EventType.MCP_OAUTH_REQUIRED: McpOAuthRequiredPayload,
    EventType.MCP_OAUTH_CONNECTED: McpOAuthConnectedPayload,
    EventType.MCP_OAUTH_FAILED: McpOAuthFailedPayload,
    # --- end mcp oauth ---
}


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    conversation_id: str
    sequence: int | None = Field(default=None, ge=1)
    type: EventType
    timestamp: datetime
    source: EventSource
    payload: SerializeAsAny[EventPayload]
    metadata: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_payload(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data

        raw_type = data.get("type")
        raw_payload = data.get("payload")
        if raw_type is None or raw_payload is None:
            return data

        event_type = EventType(raw_type)
        payload_model = PAYLOAD_MODEL_BY_TYPE[event_type]
        if isinstance(raw_payload, payload_model):
            return data

        coerced = dict(data)
        coerced["payload"] = payload_model.model_validate(raw_payload)
        return coerced

    @model_validator(mode="after")
    def _validate_payload(self) -> Event:
        payload_model = PAYLOAD_MODEL_BY_TYPE[self.type]
        if not isinstance(self.payload, payload_model):
            raise ValueError(f"payload does not match event type {self.type}")

        payload_bytes = len(
            json.dumps(self.payload.model_dump(mode="json"), sort_keys=True).encode("utf-8")
        )
        if payload_bytes > MAX_EVENT_PAYLOAD_BYTES:
            raise ValueError(
                f"payload exceeds {MAX_EVENT_PAYLOAD_BYTES} byte limit: {payload_bytes}"
            )

        return self

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Event:
        return cls.model_validate(raw)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def generate_event_id() -> str:
    timestamp_ms = int(utc_now().timestamp() * 1000)
    return f"{timestamp_ms:013d}_{uuid.uuid4().hex}"


def create_event(
    conversation_id: str,
    event_type: EventType,
    source: EventSource | Mapping[str, Any],
    payload: EventPayload | Mapping[str, Any],
    *,
    metadata: Mapping[str, Any] | None = None,
    event_id: str | None = None,
) -> Event:
    payload_model = PAYLOAD_MODEL_BY_TYPE[event_type]
    normalized_source = (
        source if isinstance(source, EventSource) else EventSource.model_validate(source)
    )
    normalized_payload = (
        payload if isinstance(payload, payload_model) else payload_model.model_validate(payload)
    )

    return Event(
        id=event_id or generate_event_id(),
        conversation_id=conversation_id,
        type=event_type,
        timestamp=utc_now(),
        source=normalized_source,
        payload=normalized_payload,
        metadata=dict(metadata) if metadata is not None else None,
    )


def create_email_received_event(
    conversation_id: str,
    message_metadata: Mapping[str, Any],
    *,
    source: EventSource | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> Event:
    return create_event(
        conversation_id,
        EventType.EMAIL_RECEIVED,
        source or EventSource(kind="driver", identity="email-driver"),
        message_metadata,
        metadata=metadata,
    )


def create_user_chat_event(
    conversation_id: str,
    user_id: str,
    text: str,
    *,
    quick_action: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    client_message_id: str | None = None,
    file_refs: list[str] | None = None,
    content_parts: list[dict[str, Any]] | None = None,
) -> Event:
    # A client-supplied message id doubles as the event id (its primary key), so
    # a retried/double submit collapses onto the same row instead of duplicating.
    merged_metadata = dict(metadata) if metadata is not None else None
    if client_message_id:
        merged_metadata = {**(merged_metadata or {}), "client_message_id": client_message_id}
    return create_event(
        conversation_id,
        EventType.USER_CHAT,
        EventSource(kind="user", identity=user_id),
        UserChatPayload(
            text=text,
            quick_action=quick_action,
            file_refs=list(file_refs or []),
            content_parts=content_parts,
        ),
        metadata=merged_metadata,
        event_id=f"chat_{client_message_id}" if client_message_id else None,
    )


def create_tool_call_event(
    conversation_id: str,
    run_id: str,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    requires_approval: bool = False,
    reason: str | None = None,
    call_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> Event:
    return create_event(
        conversation_id,
        EventType.TOOL_CALL_STARTED,
        EventSource(kind="agent", identity=run_id),
        ToolCallStartedPayload(
            call_id=call_id or generate_event_id(),
            tool_name=tool_name,
            arguments=dict(arguments),
            reason=reason,
            requires_approval=requires_approval,
        ),
        metadata=metadata,
    )


class EventBus:
    """In-process pub/sub for real-time delivery (T02.1, generalized in Domain 13).

    The bus is **topic-keyed**.  A conversation stream is just the topic whose name is
    the ``conversation_id`` (the original, back-compatible behaviour).  The
    cross-conversation alert stream (Domain 13) reuses the same machinery on topics like
    ``alerts:{tenant}:user:{id}`` and ``alerts:{tenant}:role:{role}`` so one SSE
    connection at the app shell can watch alerts regardless of which conversation is
    open.  Items are delivered via asyncio Queues so each subscriber drains at its own
    pace; the persistence-poll tailer in the SSE endpoint is the cross-worker fallback.
    """

    def __init__(self) -> None:
        # topic -> set of live subscriber queues. A topic is a conversation_id for the
        # conversation stream, or an ``alerts:…`` topic for the alert stream.
        self._subscribers: dict[str, set[asyncio.Queue[Any]]] = {}

    # --- Generic topic API (Domain 13) -------------------------------------------------

    def subscribe_topic(self, topic: str) -> asyncio.Queue[Any]:
        """Return a queue that will receive all future items published to *topic*."""
        queue: asyncio.Queue[Any] = asyncio.Queue()
        self._subscribers.setdefault(topic, set()).add(queue)
        return queue

    def unsubscribe_topic(self, topic: str, queue: asyncio.Queue[Any]) -> None:
        """Remove a subscriber queue from *topic* (on disconnect or stream end)."""
        subscribers = self._subscribers.get(topic)
        if subscribers is not None:
            subscribers.discard(queue)
            if not subscribers:
                del self._subscribers[topic]

    def publish_topic(self, topic: str, item: Any) -> None:
        """Publish *item* to all live subscribers of *topic*.  Non-blocking."""
        for queue in list(self._subscribers.get(topic, ())):
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:  # pragma: no cover — slow consumer; skip
                pass

    # --- Conversation stream (back-compat thin wrappers) -------------------------------

    def subscribe(self, conversation_id: str) -> asyncio.Queue[Event]:
        """Return a queue that will receive all future events for *conversation_id*."""
        return self.subscribe_topic(conversation_id)

    def unsubscribe(self, conversation_id: str, queue: asyncio.Queue[Event]) -> None:
        """Remove a subscriber queue (called on client disconnect or stream end)."""
        self.unsubscribe_topic(conversation_id, queue)

    def publish(self, event: Event) -> None:
        """Publish *event* to all live subscribers for its conversation.  Non-blocking."""
        self.publish_topic(event.conversation_id, event)


# Module-level singleton — shared by all components in a single process.
_event_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    """Return the process-wide EventBus, creating it on first call."""
    global _event_bus
    if _event_bus is None:
        _event_bus = EventBus()
    return _event_bus
