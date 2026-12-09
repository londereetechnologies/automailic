"""Shared domain models for phase 1 foundations."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from automailic.snippets import clean_snippet


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DomainModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConversationState(StrEnum):
    CREATED = "created"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class AutomationMode(StrEnum):
    MANUAL = "manual"
    ASSISTED = "assisted"
    AUTOMATED = "automated"


class OrchestrationMode(StrEnum):
    """Which automation engine governs a canonical conversation (Domain 10).

    Distinct from ``AutomationMode`` (how autonomous): this is *which plane/scope* runs.
    Organization-scale orchestration is off by default — the baseline product is
    individual-first.
    """

    NONE = "none"  # nothing runs yet
    INBOX_ONLY = "inbox_only"  # only the deterministic inbox-plane rules
    PERSONAL = "personal"  # a user's private (superset-tool) orchestration
    ORG_SHARED = "org_shared"  # the single shared organization run


class MessageClass(StrEnum):
    """Tenancy posture of a message, classified from metadata only (Domain 10, T-A.1).

    A frozen Lane 0 vocabulary: the metadata classifier produces it, the orchestration-mode
    resolver and the inbox/orchestration rule planes consume it. ``PERSONAL_INBOUND`` is a
    viewer-relative refinement of ``INBOUND`` (the viewing user is explicitly a recipient);
    it is derived per-viewer, not stored as an absolute class.
    """

    INTERNAL = "internal"
    INBOUND = "inbound"
    PERSONAL_INBOUND = "personal_inbound"
    OUTBOUND = "outbound"
    SYSTEM = "system"
    SYSTEM_INBOUND = "system_inbound"
    SYSTEM_OUTBOUND = "system_outbound"


# Service-account / auto-reply classes never drive an orchestration run (reverberation
# guard; suppression itself is deferred — see roadmap §9).
SYSTEM_MESSAGE_CLASSES = frozenset(
    {MessageClass.SYSTEM, MessageClass.SYSTEM_INBOUND, MessageClass.SYSTEM_OUTBOUND}
)


def resolve_orchestration_mode(
    current: OrchestrationMode,
    message_class: MessageClass,
    *,
    org_orchestration_enabled: bool,
) -> OrchestrationMode:
    """Resolve a conversation's orchestration mode as a new message arrives (Domain 10 §4).

    Promotion is **sticky**: once ``ORG_SHARED``, a conversation stays ``ORG_SHARED`` (a
    later internal/inbound reply rides along). Org orchestration is off by default, so an
    ``INBOUND`` message only promotes to ``ORG_SHARED`` when the org has enabled it. SYSTEM*
    classes never drive orchestration. ``PERSONAL`` (a user's private run, set by explicit
    activation in Lane C) is preserved here.
    """
    if current == OrchestrationMode.ORG_SHARED:
        return OrchestrationMode.ORG_SHARED
    if message_class in SYSTEM_MESSAGE_CLASSES:
        return current if current != OrchestrationMode.NONE else OrchestrationMode.INBOX_ONLY
    if org_orchestration_enabled and message_class == MessageClass.INBOUND:
        return OrchestrationMode.ORG_SHARED
    if current == OrchestrationMode.PERSONAL:
        return OrchestrationMode.PERSONAL
    return OrchestrationMode.INBOX_ONLY


class AgentRunState(StrEnum):
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Tenant(DomainModel):
    id: str
    name: str
    settings: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class User(DomainModel):
    id: str
    tenant_id: str
    email: str
    display_name: str | None = None
    # Standing permission roles. A gated tool call may carry a `required_permission`;
    # only a user whose roles include it may approve/deny that call.
    roles: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class Mailbox(DomainModel):
    id: str
    tenant_id: str
    user_id: str
    provider: str
    address: str
    connection_config_ref: str | None = None
    sync_state: dict[str, Any] = Field(default_factory=dict)
    settings: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ProviderMessageRef(DomainModel):
    provider: str
    provider_message_id: str
    message_id: str
    # The mailbox this provider id belongs to. One logical message fanned out to a
    # distribution list yields one canonical MessageRecord whose ``provider_refs``
    # accumulate a ref per recipient mailbox (Domain 10, T0.1) — ``mailbox_id`` makes
    # each copy's provider id attributable to its mailbox.
    mailbox_id: str | None = None


class MessageRecord(DomainModel):
    tenant_id: str
    message_id: str
    conversation_id: str
    mailbox_id: str
    subject: str
    from_address: str
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    date: datetime = Field(default_factory=utc_now)
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)
    # Previews, from least to most processed (``message_digest.py``): ``snippet`` is the
    # opening of the visible text, always set at ingest; ``summary`` (at most two
    # sentences) and ``brief`` (one sentence, at most 20 words) are written by a model
    # after ingest when one is configured, and are None until then.
    snippet: str | None = None
    summary: str | None = None
    brief: str | None = None
    headers: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Per-message classifier tags. Each inbound message is classified
    # independently; the rules engine evaluates per message off these tags
    # (unioned with conversation-level tags). See classifier orchestration.
    tags: list[str] = Field(default_factory=list)
    raw_ref: str | None = None
    provider_refs: list[ProviderMessageRef] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    # --- WS-ER-C: email-representation fields (set at ingest by WS-ER-G) ---
    # New content only (rendered markdown), stripped of quoted ancestors.
    unique_body: str | None = None
    # Handle/pointer to the complete rendered body for on-demand retrieval.
    full_body_ref: str | None = None
    # Cached short agent-facing id; still derivable via agent_message_id(message_id).
    agent_message_id: str | None = None
    # Multimodal body for the projected email turn: a serialized list of
    # ContentParts (text/image) with inline images interspersed at their <img>
    # positions (email-representation-design §3.3). Built at ingest; replayed by
    # the prompt assembler. None when the message has no body/inline images.
    body_content_parts: list[dict[str, Any]] | None = None

    @field_validator("snippet", "summary", "brief")
    @classmethod
    def _snippet_is_plain_text(cls, value: str | None) -> str | None:
        # Shown verbatim in lists; also repairs snippets stored with markup.
        return clean_snippet(value)


# Agentic Inbox Search (docs/agentic-search.md §4.2): an ephemeral conversation kind.
# Marked via `metadata["conversation_type"] = SEARCH_CONVERSATION_TYPE`. Created on the
# `__system__` mailbox like a chat, but excluded from BOTH the `mail` and `chat` listing
# filters so it never shows up in the chats tab. Torn down on dismiss.
SEARCH_CONVERSATION_TYPE = "search"

# The only tools an ephemeral search conversation may load (US-AIS-F05 guardrail):
# read-only query + read-only retrieve (RAG body-read, for content Q&A) + the
# approval-gated reveal. No compose/send/mutate tools — a search can never take an
# outbound action.
SEARCH_TOOL_NAMES = ("search.query", "search.retrieve", "search.reveal")

# Glob added to a search conversation's `active_tools` at creation so the (skill-gated)
# Search bundle tools are unlocked for it. Matches the `activates` glob the Search skill
# bundle declares in builtin_skills.py (WS-A).
SEARCH_TOOL_ACTIVATION_GLOB = "search.*"


def conversation_type_of(conversation: "ConversationRecord") -> str | None:
    """The `conversation_type` marker stored in a conversation's metadata, if any."""
    value = conversation.metadata.get("conversation_type")
    return value if isinstance(value, str) else None


def is_search_conversation(conversation: "ConversationRecord") -> bool:
    """True for the ephemeral agentic-search conversation kind (docs/agentic-search.md)."""
    return conversation_type_of(conversation) == SEARCH_CONVERSATION_TYPE


class ConversationRecord(DomainModel):
    id: str
    tenant_id: str
    mailbox_id: str
    state: ConversationState = ConversationState.CREATED
    automation_mode: AutomationMode = AutomationMode.MANUAL
    # Which automation engine governs this conversation (Domain 10). Off by default —
    # promoted (stickily) by resolve_orchestration_mode as messages arrive.
    orchestration_mode: OrchestrationMode = OrchestrationMode.NONE
    root_message_id: str
    subject: str
    participants: list[str] = Field(default_factory=list)
    primary_contact: str | None = None
    current_agent_run_id: str | None = None
    pending_approvals: int = 0
    last_agent_run_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)
    last_activity_at: datetime = Field(default_factory=utc_now)
    paused_at: datetime | None = None
    completed_at: datetime | None = None
    archived_at: datetime | None = None
    labels: list[str] = Field(default_factory=list)
    rules_applied: list[str] = Field(default_factory=list)
    active_tools: list[str] = Field(default_factory=list)
    active_skills: list[str] = Field(default_factory=list)
    event_count: int = 0
    message_count: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    # T-C.5: when True, further automation is suppressed for this conversation.
    # Operators or rules can set this to indicate that no reply or processing is
    # needed (e.g. a notification-only thread, an already-resolved ticket).
    non_actionable: bool = False
    # Domain 13 — security containment. Set by the `contain` rule effect (e.g. after a
    # jailbreak/prompt-injection classification). A HARD freeze distinct from
    # ``automation_mode``/``non_actionable``: it suppresses every automated wake including
    # USER_CHAT, so the agent stops acting on a poisoned thread until an operator clears it.
    # The reason lands in ``metadata['contained_reason']``.
    contained: bool = False


class MailboxView(DomainModel):
    """Per-mailbox projection of a canonical conversation (Domain 10, T0.1).

    A ``ConversationRecord`` is canonical: deduplicated across every mailbox copy of
    one message identity. Each mailbox that holds a copy gets exactly one
    ``MailboxView`` carrying that mailbox's own projection — folder placement, labels,
    flags (e.g. "responsible"), and read/surfacing state. A solo recipient simply has
    one view; a distribution-list fan-out has one view per recipient mailbox.

    This is the unified substrate: views exist for *every* conversation (one for a
    single recipient), so enabling organization-scale orchestration is a behavioural
    toggle, never a data migration. ``ConversationRecord.mailbox_id`` remains the
    *origin* mailbox (the first/owning copy, and the ``__system__`` marker that
    distinguishes chats from mail); views are the authoritative per-mailbox membership.

    Identity is the composite ``(tenant_id, conversation_id, mailbox_id)``.
    """

    tenant_id: str
    conversation_id: str
    mailbox_id: str
    # Per-mailbox projection state. The inbox-plane rules engine (Domain 10 plane B)
    # writes here; it may override a folder the global orchestration proposed that does
    # not exist in this mailbox.
    folder: str | None = None
    labels: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    is_read: bool = False
    surfaced: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ArtifactRecord(DomainModel):
    id: str
    tenant_id: str
    conversation_id: str
    type: str
    content: dict[str, Any] = Field(default_factory=dict)
    version: int = 1
    state: str = "draft"
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class FileRecord(DomainModel):
    """A versioned file in a conversation's writable virtual file system (``/workspace``).

    The VFS (``automailic.vfs``) presents a path-based filesystem per conversation. Email
    bodies and attachments are a read-only ``/mail`` overlay resolved lazily through the
    driver; *generated* files (e.g. a quote document produced by an integrated tool) live
    here, blob-backed and versioned like ``ArtifactRecord``. A future virtual shell wraps
    the same VFS, so files are addressed by POSIX-ish ``path`` rather than opaque id.

    Identity is ``id``; the current version of a ``path`` is the highest-version row whose
    ``state == "current"``. Bytes are content-addressed in the blob store via ``blob_ref``.
    """

    id: str
    tenant_id: str
    conversation_id: str
    # Absolute VFS path, always under the writable mount (e.g. ``/workspace/quote.pdf``).
    path: str
    version: int = 1
    # sha256 hex of the content, the key into the blob store. Content-addressed → dedup.
    blob_ref: str
    filename: str
    mime_type: str
    size_bytes: int
    kind: str = "generated"
    state: str = "current"
    # Where the bytes came from (tool name, arguments, template/preset) for audit/inspection.
    provenance: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class LockRecord(DomainModel):
    tenant_id: str
    key: str
    holder: str
    acquired_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    renewals: int = 0


class QueuedTriggerRecord(DomainModel):
    """A wake trigger that arrived while a conversation's lock was held (T01.6).

    Persisted so a trigger queued by one worker is not lost when a *different*
    worker holds the lock or when the queuing process crashes before the holder
    releases. The serialized ``event`` carries enough to re-dispatch the trigger
    via ``AgentRuntime.handle_trigger``. Rows are claimed atomically on drain, so
    each queued trigger is consumed by exactly one worker.
    """

    id: str
    tenant_id: str
    conversation_id: str
    trigger: str
    event: dict[str, Any]
    enqueued_at: datetime = Field(default_factory=utc_now)


class AgentRunRecord(DomainModel):
    id: str
    tenant_id: str
    conversation_id: str
    state: AgentRunState
    trigger: str
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None
    stats: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RuleScopeKind(StrEnum):
    GLOBAL = "global"  # tenant-wide; owned by the org
    MAILBOX = "mailbox"  # a (shared) mailbox's own rules
    USER = "user"  # a person's personal rules


class RuleScope(DomainModel):
    """Ownership boundary of a configurable artifact (Domain 10, T0.3).

    A rule (and, later, a tool/skill/classifier) belongs to exactly one scope. The
    capability ceiling and the authority to write are keyed off this — see ``authz`` —
    and evaluation queries the *union* of the scopes applicable to a viewing context
    (GLOBAL always, plus the matching MAILBOX and USER).
    """

    kind: RuleScopeKind = RuleScopeKind.GLOBAL
    # mailbox_id for MAILBOX, user_id for USER, None for GLOBAL.
    ref: str | None = None

    @model_validator(mode="after")
    def _validate_ref(self) -> "RuleScope":
        if self.kind == RuleScopeKind.GLOBAL:
            if self.ref is not None:
                raise ValueError("GLOBAL scope must not set a ref")
        elif not self.ref:
            raise ValueError(f"{self.kind} scope requires a ref")
        return self

    @classmethod
    def global_(cls) -> "RuleScope":
        return cls(kind=RuleScopeKind.GLOBAL)

    @classmethod
    def mailbox(cls, mailbox_id: str) -> "RuleScope":
        return cls(kind=RuleScopeKind.MAILBOX, ref=mailbox_id)

    @classmethod
    def user(cls, user_id: str) -> "RuleScope":
        return cls(kind=RuleScopeKind.USER, ref=user_id)

    def applies_to(self, *, mailbox_id: str | None, user_id: str | None) -> bool:
        """True if this scope is in force for a (mailbox, user) viewing context."""
        if self.kind == RuleScopeKind.GLOBAL:
            return True
        if self.kind == RuleScopeKind.MAILBOX:
            return self.ref == mailbox_id
        return self.ref == user_id


class RuleRecord(DomainModel):
    id: str
    tenant_id: str
    name: str
    description: str | None = None
    priority: int = 100
    scope: RuleScope = Field(default_factory=RuleScope)
    conditions: dict[str, Any] = Field(default_factory=dict)
    effects: dict[str, Any] = Field(default_factory=dict)
    exceptions: list[dict[str, Any]] = Field(default_factory=list)
    enabled: bool = True
    created_by: str = "user"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    fire_count: int = 0
    dry_run: bool = False
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Domain 13 — temporary rules (self-volunteered watches). `expires_at`: the rule stops
    # being in force after this instant. `one_shot`: retire after it first fires (fire_count
    # >= 1). Enforced at evaluation time and by a cleanup sweep.
    expires_at: datetime | None = None
    one_shot: bool = False


# ---------------------------------------------------------------------------
# Domain 10 T-A.2 — Groups, Distribution Lists & Membership
# ---------------------------------------------------------------------------


class GroupKind(StrEnum):
    """The kind of a ``Group`` (Domain 10, T-A.2).

    ``DISTRIBUTION_LIST`` — a mail DL whose inbound copies fan out to every
    member's mailbox. Inbound recipients are resolved against DL addresses so
    the metadata classifier can produce ``INBOUND`` (not ``PERSONAL_INBOUND``)
    for a DL-addressed message, and the dedup machinery can reason about fan-out.

    ``SHARED_MAILBOX`` — a mailbox owned by the org (e.g. ``sales@``). All
    viewers see the mailbox's version; org orchestration is on by default for
    conversations in a shared mailbox (overridable per-mailbox).

    ``TEAM`` — a logical grouping of users with no special mail semantics yet;
    reserved for future Lane B/C use (routing, shared run scoping).
    """

    DISTRIBUTION_LIST = "distribution_list"
    SHARED_MAILBOX = "shared_mailbox"
    TEAM = "team"


class Group(DomainModel):
    """A tenant-scoped collection of users or mailboxes (Domain 10, T-A.2).

    Identity is ``(tenant_id, id)``. A ``SHARED_MAILBOX`` group is linked to a
    ``Mailbox`` via ``mailbox_id``; a ``DISTRIBUTION_LIST`` or ``TEAM`` has no
    mailbox of its own. ``email_address`` is the canonical address used for
    recipient-matching (DL or shared mailbox address). ``org_orchestration``
    defaults to ``True`` for shared mailboxes (org runs by default), ``None``
    for others (falls back to tenant setting).
    """

    id: str
    tenant_id: str
    kind: GroupKind
    name: str
    # The canonical email address of this DL / shared mailbox (lower-cased).
    email_address: str | None = None
    # For SHARED_MAILBOX: the Mailbox this group fronts.
    mailbox_id: str | None = None
    # Override org orchestration for this group's conversations. None = use tenant default.
    org_orchestration: bool | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class MembershipRole(StrEnum):
    """A member's role within a Group (Domain 10, T-A.2)."""

    MEMBER = "member"
    ADMIN = "admin"  # may configure the group's mailbox (SHARED_MAILBOX)


class Membership(DomainModel):
    """Link between a User (or Mailbox) and a Group (Domain 10, T-A.2).

    Identity is ``(tenant_id, group_id, user_id)``. ``mailbox_id`` is set when
    the member is represented by a specific mailbox within the group (e.g. a DL
    fan-out recipient mailbox), allowing recipient→group resolution at ingest time.
    """

    tenant_id: str
    group_id: str
    user_id: str
    mailbox_id: str | None = None
    role: MembershipRole = MembershipRole.MEMBER
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


# ---------------------------------------------------------------------------
# Domain 10 T-E.1 — Onboarding / invitation & shared-address mapping
# ---------------------------------------------------------------------------


class InvitationStatus(StrEnum):
    """Lifecycle of a tenant user invitation."""

    PENDING = "pending"   # Sent; not yet accepted.
    ACCEPTED = "accepted"  # User has provisioned their account.
    REVOKED = "revoked"   # Admin cancelled before acceptance.
    EXPIRED = "expired"   # TTL elapsed without acceptance.


class InvitationRecord(DomainModel):
    """A pending (or resolved) invitation to join a tenant.

    Created by an ``org_admin`` when they invite a new user.  On acceptance
    the invitation transitions to ``accepted`` and a ``User`` + personal
    ``Mailbox`` are provisioned (see ``InvitationService``).  The ``roles``
    field carries the standing roles the new user should receive (e.g.
    ``["mailbox_admin:sales-mbx"]``); an empty list grants member access.
    """

    id: str
    tenant_id: str
    email: str  # The address the invitation was sent to.
    inviter_user_id: str
    # Roles the accepted user will be granted.
    roles: list[str] = Field(default_factory=list)
    status: InvitationStatus = InvitationStatus.PENDING
    # Opaque token embedded in the invite link; must be treated as a secret.
    token: str
    created_at: datetime = Field(default_factory=utc_now)
    # Absolute expiry — None means "no TTL".
    expires_at: datetime | None = None
    accepted_at: datetime | None = None
    revoked_at: datetime | None = None
    # user_id of the provisioned account (set on acceptance).
    accepted_user_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SharedMailboxRecord(DomainModel):
    """A shared address (distribution list or shared mailbox) registered in the tenant.

    A shared mailbox is an email account accessible to multiple users
    (e.g. ``sales@example.com``).  It is represented as a regular ``Mailbox``
    record whose ``user_id`` is ``__shared__`` (the sentinel used here).  The
    ``SharedMailboxRecord`` carries the org-level metadata — which users are
    viewers, who the default responder/author is for automated replies, and
    which ``Mailbox.id`` is the backing provider mailbox.

    Membership is expressed as a list of ``user_id`` strings; use
    ``mailbox_admin_role(mailbox_id)`` from ``authz`` to gate who may alter
    the record.  A viewer merely reads the shared mailbox; the
    ``default_responder_user_id`` is the identity that signs outbound replies
    when the orchestration layer sends autonomously (see Domain 10 §6.2 /
    T-C.4).
    """

    id: str  # Matches the provider Mailbox.id.
    tenant_id: str
    address: str  # e.g. "sales@example.com"
    display_name: str | None = None
    # User IDs that have viewer access to this shared mailbox.
    viewer_user_ids: list[str] = Field(default_factory=list)
    # The user whose identity is used for autonomous outbound replies.
    default_responder_user_id: str | None = None
    # The display name / From-header used for autonomous outbound replies.
    # Falls back to display_name, then address.
    default_author_name: str | None = None
    is_distribution_list: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)


# Sentinel user_id used as owner of a shared mailbox Mailbox record.
SHARED_MAILBOX_OWNER_ID = "__shared__"
