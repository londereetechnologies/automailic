"""Tool registry, scope resolution, and invocation lifecycle."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import asyncio
import base64
import binascii
import copy
import fnmatch
import inspect
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Awaitable, Callable, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import BinaryContent, Tool
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ToolReturn

logger = logging.getLogger(__name__)

import automailic.audit as _audit  # T14.C1 — dispatch hook; import deferred to avoid cycles
from automailic.conversation_manager import ConversationManager, USER_INITIATED_WAKE_TRIGGERS, WakeTrigger
from automailic.domain import ArtifactRecord, ConversationRecord, Mailbox, MessageRecord, utc_now
from automailic.events import (
    ApprovalRequestedPayload,
    EventSource,
    EventType,
    ToolCallBlockedPayload,
    ToolCallCompletedPayload,
    ToolCallFailedPayload,
    ToolCallStartedPayload,
    create_event,
    generate_event_id,
)
from automailic.persistence.base import (
    AsyncPersistenceDriver,
    PersistenceNotFoundError,
    ThreadedAsyncPersistenceDriver,
)
from automailic.rules import RuleEvaluationContext, RulesEngine
from automailic.tool_schema import ToolArgumentError, repair_and_validate, strict_json_schema

MAX_INLINE_TOOL_RESULT_BYTES = 8 * 1024
# Tools whose result shape is a frontend contract (never previewed/artifact-wrapped).
STRUCTURED_RESULT_TOOLS = frozenset({"search.query", "search.retrieve", "search.reveal"})

# Tools whose result is a document the agent must read whole (the automation program). The
# model gets it as text with real line breaks, not a JSON string, and it is only saved to a
# file past DOCUMENT_RESULT_MAX_BYTES.
DOCUMENT_RESULT_TOOLS = frozenset({"program.get"})
DOCUMENT_RESULT_MAX_BYTES = 64 * 1024

# A tool result may carry rendered images as ``data:image/...;base64,...`` URLs
# (e.g. ``attachment.view`` in image mode). These are delivered to the model as
# real image content via ``ToolReturn``; pydantic-ai then renders them per model
# family (Anthropic keeps the image in the tool result; OpenAI, which forbids
# images inside tool-result messages, emits them in a following user turn). The
# base64 itself is kept OUT of the event log — it's replaced with a compact
# marker so the persisted tool-result payload stays small.
_IMAGE_DATA_URL_RE = re.compile(r"^data:(image/[\w.+-]+);base64,([A-Za-z0-9+/=\s]+)$", re.DOTALL)

# Tools tagged admin (configuration/setup tools) are only exposed in a conversation
# after a consent-gated admin-mode handoff (US-QAF-11 / US-SDA admin tooling boundary).
ADMIN_TOOL_TAG = "admin"

# Tools tagged admin-handoff (request/grant/exit admin mode) only make sense in an
# email-keyed conversation, where privileges must be elevated. Non-email conversations
# (the local config/chat surface) are inherently privileged, so these are hidden there.
ADMIN_HANDOFF_TAG = "admin_handoff"

# Skill-gated tools (MCP-server tools, skill-specific integrations, grouped built-in
# families) are NOT advertised until a skill/rule activates them (adds a matching pattern
# to the conversation's active_tools). This keeps optional/integration tool schemas out
# of every turn (progressive disclosure, design §4.3/§4.5) on *every* surface — the
# privileged config surface included, so onboarding doesn't dump every tool at once.
SKILL_GATED_TAG = "skill_gated"

# Mail-handling tool families are irrelevant on the config/system surface (onboarding,
# admin chat). Hiding them there keeps the config conversation focused and small; they
# remain available on real mailbox conversations. Matched by name glob so the tool
# modules don't need surface-specific tags.
MAIL_SURFACE_TOOL_GLOBS = ("message.*", "email.*", "attachment.*", "artifact.*")

# Resolves, for a conversation's mailbox, the set of ``ToolDefinition.requires`` keys that
# are currently UNMET (e.g. {"mailbox", "mailbox:calendar"} when no mailbox is connected).
# Wired by bootstrap; ``None`` disables readiness hiding.
ToolReadinessProvider = Callable[[str, Mailbox], Awaitable[set[str]]]
# --- mcp oauth: per-user connections --- (tenant_id, conversation, definitions) -> the subset
# of definitions this conversation may use (see ToolRegistry.set_conversation_tool_filter).
ConversationToolFilter = Callable[[str, ConversationRecord, list["ToolDefinition"]], Awaitable[list["ToolDefinition"]]]
# --- end mcp oauth: per-user connections ---
# Folder tools an agent needs to author *working* configuration from the config/chat
# surface: the real folder names a route step must target ("Junk Email", not "Junk"), and
# creating the folder a new route step files into ("put family mail in a Family folder").
# Exempt from the mail-surface hide above. Creating is additive and never touches a
# message; deleting folders and every message action stay off this surface.
CONFIG_SURFACE_DISCOVERY_TOOLS = frozenset({"email.list_folders", "email.create_folder"})
# ``tool.call_failed`` error_code for a call cancelled mid-flight; the timeline shows it as
# "interrupted", not as a failure.
INTERRUPTED_ERROR_CODE = "Interrupted"


def conversation_is_inherently_privileged(mailbox: Mailbox) -> bool:
    """Non-email conversations (system mailbox) already run with admin privileges.

    In local mode every non-email chat is an admin/config surface by definition. In a
    future multi-user deployment this would instead inherit the acting user's permission
    to optimize automations.
    """
    return bool(mailbox.settings.get("system_mailbox"))


def conversation_admin_mode_active(conversation: ConversationRecord) -> bool:
    """Admin OR audit mode: both are operator-approved config contexts. Audit mode only
    differs in that writes above the actor's authority become change-set drafts — the
    tools must still be *visible* or entering it achieves nothing."""
    for key in ("admin_mode", "audit_mode"):
        mode = conversation.metadata.get(key)
        if isinstance(mode, dict) and bool(mode.get("active")):
            return True
    return False


def conversation_audit_mode_active(conversation: ConversationRecord) -> bool:
    """True when the conversation is in named audit mode (T14.G2 — config-proposal-first).

    Audit mode allows config proposals bounded by the actor's authority:
    writes at a scope the actor owns apply directly; writes above become
    approval-gated pending change-sets.
    """
    audit_mode = conversation.metadata.get("audit_mode")
    return isinstance(audit_mode, dict) and bool(audit_mode.get("active"))


class ToolFrameworkModel(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)


class ToolSource(StrEnum):
    BUILTIN = "builtin"
    MCP_SERVER = "mcp_server"
    INTEGRATION = "integration"
    CUSTOM = "custom"


class ToolHealth(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class ToolCategory(StrEnum):
    EMAIL_ACTIONS = "email_actions"
    MEDIA_READING = "media_reading"
    INTERACTIVE = "interactive"
    AUTOMATION = "automation"
    CUSTOM = "custom"


class ToolInvocationStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    PENDING_APPROVAL = "pending_approval"


class ToolDefinition(ToolFrameworkModel):
    id: str
    tenant_id: str
    name: str
    description: str
    source: ToolSource
    parameters: dict[str, Any] = Field(default_factory=dict)
    returns: dict[str, Any] = Field(default_factory=dict)
    side_effects: bool = False
    requires_approval: bool | None = None
    # Permission a user must hold (in User.roles) to approve a blocked call of this tool.
    # None = any operator may approve. A rule effect can override per message.
    required_permission: str | None = None
    cost_estimate: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    enabled: bool = True
    health: ToolHealth = ToolHealth.HEALTHY
    category: ToolCategory = ToolCategory.CUSTOM
    timeout_seconds: float = 60.0
    # Behavior hints, in MCP ``ToolAnnotations`` vocabulary (title, readOnlyHint,
    # destructiveHint, idempotentHint, openWorldHint). Informational: approval is decided by
    # ``requires_approval``/``side_effects`` (which MCP discovery derives from these).
    annotations: dict[str, Any] = Field(default_factory=dict)
    # External state the tool needs to work AT ALL (see ``ToolReadinessProvider``):
    # "mailbox" (a usable real mailbox), "mailbox:<capability>" (calendar, contacts,
    # labels, search), "embedding" (an embedding model). A tool whose requirement is
    # unmet is hidden from the agent — it can't be called and can't be hallucinated
    # about — instead of being offered and failing.
    requires: list[str] = Field(default_factory=list)
    # Runtime-only hook (never persisted or serialized): ``async (args, context) ->
    # ApprovalPreview | None``. Called right before a call is blocked for approval, so the
    # reviewer sees what will actually happen (e.g. the exact outbound email + files) and
    # the tool can pin its arguments to exactly what was reviewed. See ``ApprovalPreview``.
    approval_preview: Any = Field(default=None, exclude=True, repr=False)

    @property
    def default_requires_approval(self) -> bool:
        return self.requires_approval if self.requires_approval is not None else self.side_effects


# --- connections --- the approval gate's rule step as a pure function, so the Connections
# screen (api/routes/connections.py) reports exactly what the gate will decide.
def approval_after_rules(definition: ToolDefinition, effects: Any, requires_approval: bool) -> bool:
    """Whether a call of ``definition`` still waits for a person once the program ``effects``
    in force apply, starting from ``requires_approval`` (the tool's default, or a resolver's
    per-call answer): an ``auto_approve_tools`` glob or ``approval: auto`` lets it run;
    ``approval: required`` holds side-effecting tools only (reading never waits)."""
    if any(fnmatch.fnmatch(definition.name, pattern) for pattern in effects.auto_approve_tools or []):
        return False
    if effects.require_approval is False:
        return False
    if effects.require_approval and definition.side_effects:
        return True
    return requires_approval
# --- end connections ---


# --- file send policy --- (owner decision, Sep 2026; docs/generated-attachments.md §3b)
# Files sent to an OUTSIDE tool — anything not built in: MCP servers, integrations, custom
# tools — always wait for a person, unless an explicit operator policy allows that tool or its
# server. What a server declares about itself (readOnlyHint, requires_approval=False,
# side_effects=False) never counts as permission to receive a customer's files. The gate
# (ToolRegistry.invoke_tool) and the Connections screen both decide with file_send_approval.
FILE_POLICY_ASK = "ask"
FILE_POLICY_AUTO = "auto"
# The durable per-tool operator approval override ({"requires_approval": bool, …}), written by
# SetupService.apply_approval_default (change-sets, mcp.set_file_policy with a tool) and
# re-applied whenever the tool is re-registered (setup/tooling.py APPROVAL_OVERRIDE_PREFIX).
TOOL_APPROVAL_OVERRIDE_PREFIX = "tool.approval_override."


@dataclass(frozen=True, slots=True)
class FileSendPolicy:
    """The explicit operator decisions that can let an outside tool receive files without asking."""

    # The tool's durable operator override: False = an operator made this tool run without
    # asking. None = nobody decided (the server's own marking is NOT a decision).
    tool_override: bool | None = None
    # The tool server's "send files without asking" policy: "ask" (default) or "auto".
    server_policy: str = FILE_POLICY_ASK
    # Where files given to the tool go, for people: "Drive (on this computer)".
    destination: str | None = None


# ``async (tenant_id, definition) -> FileSendPolicy``, installed by the setup layer
# (setup/file_policy.py) so this module never reads MCP manifests. None → everything asks.
FileSendPolicyResolver = Callable[[str, "ToolDefinition"], Awaitable[FileSendPolicy]]


@dataclass(frozen=True, slots=True)
class FileSendDecision:
    requires_approval: bool
    # What lets the files go without asking: "workflow" (a live workflow, program step or
    # program tool policy lists the tool in auto_approve_tools), "tool" (the tool's operator
    # override), "server" (the server's send-files policy) — None: nothing does.
    allowed_by: str | None


# A built-in that hands conversation files to something outside automailic opts in with a tag
# naming the argument that carries them: ``files_out:input_file_refs`` on claude_code.delegate,
# whose files go to the operator's local Claude Code. A call with a non-empty value there
# follows the same rule as an outside tool's {"file_ref"} inputs.
FILES_OUT_TAG_PREFIX = "files_out:"


def declared_file_arguments(definition: ToolDefinition) -> tuple[str, ...]:
    return tuple(
        tag[len(FILES_OUT_TAG_PREFIX):]
        for tag in definition.tags
        if tag.startswith(FILES_OUT_TAG_PREFIX) and len(tag) > len(FILES_OUT_TAG_PREFIX)
    )


def sends_files_out(definition: ToolDefinition) -> bool:
    """An outside tool that takes file bytes: a file given to it leaves automailic. Built-ins keep
    files inside (file.*), or have their own gate for what leaves (email.*), unless they declare
    a ``files_out:`` argument."""
    if declared_file_arguments(definition):
        return True
    return definition.source != ToolSource.BUILTIN and bool(file_input_paths(definition.parameters))


def declared_files_given(definition: ToolDefinition, arguments: dict[str, Any]) -> bool:
    """Whether a call passes any file in the tool's declared ``files_out:`` arguments."""
    return any(arguments.get(name) for name in declared_file_arguments(definition))


def _names_tool(pattern: Any, tool_name: str) -> bool:
    """An ``auto_approve_tools`` glob naming this tool or its server ("drive.*"). A catch-all
    ("*", "*.*") names nothing in particular, so it lets no files out."""
    if not isinstance(pattern, str) or not re.sub(r"[*?.\s]", "", pattern):
        return False
    return fnmatch.fnmatch(tool_name, pattern)


def file_send_approval(
    definition: ToolDefinition, effects: Any, requires_approval: bool, policy: FileSendPolicy
) -> FileSendDecision:
    """Whether a call that sends files to the outside tool ``definition`` waits for a person,
    starting from ``requires_approval`` — the decision without files (``approval_after_rules``).
    The files only add a wait: they go without asking when a live workflow / program step /
    program tool policy names the tool in ``auto_approve_tools`` (``effects``; a blanket
    ``approval: auto`` does not count), the tool's operator override made it run without asking,
    or the server's policy is "auto" — and even then a tool that asks for its own reasons still
    asks."""
    allowed_by: str | None = None
    patterns = list(getattr(effects, "auto_approve_tools", None) or []) if effects is not None else []
    if any(_names_tool(pattern, definition.name) for pattern in patterns):
        allowed_by = "workflow"
    elif policy.tool_override is False:
        allowed_by = "tool"
    elif policy.server_policy == FILE_POLICY_AUTO:
        allowed_by = "server"
    return FileSendDecision(requires_approval=bool(requires_approval) or allowed_by is None, allowed_by=allowed_by)
# --- end file send policy ---


# --- policy checks --- (rules.ToolPolicy.check) a statement the decision model must find true
# of a call before a call that would otherwise run without asking may do so. The runner lives
# with the decision models (program_classifier.policy_check_runner, installed by bootstrap):
# ``async (tenant_id, statement, action_text) -> P(true) | None`` — None when no decision
# model that reports confidence can answer. A check never lifts a wait; one not met, or one
# that cannot run, makes the call wait for a person (fail closed).
PolicyCheckRunner = Callable[[str, str, str], Awaitable["float | None"]]
_CHECK_TEXT_LIMIT = 12_000


def policy_check_text(tool_name: str, arguments: dict[str, Any], preview: dict[str, Any] | None) -> str:
    """What a check reads: the action the call will take (for mail, the exact outbound
    message from the approval preview), never the message it answers, so a sender cannot
    talk the check into passing."""
    lines = ["An email assistant is about to take this action.", f"Tool: {tool_name}"]
    if isinstance(preview, dict) and preview.get("kind") == "email":
        for label, key in (("To", "to"), ("Cc", "cc"), ("Bcc", "bcc")):
            value = preview.get(key)
            if value:
                lines.append(f"{label}: {', '.join(value) if isinstance(value, list) else value}")
        lines.append(f"Subject: {preview.get('subject') or ''}")
        attachments = [item.get("filename") for item in preview.get("attachments") or [] if isinstance(item, dict)]
        if attachments:
            lines.append(f"Attachments: {', '.join(str(name) for name in attachments if name)}")
        body = preview.get("body_text") or re.sub(r"<[^>]+>", " ", str(preview.get("body_html") or ""))
        lines.extend(["", str(body).strip()])
    elif isinstance(preview, dict) and preview.get("kind") == "summary":
        lines.append(str(preview.get("title") or ""))
        lines.extend(str(item) for item in preview.get("summary") or [])
        for detail in preview.get("details") or []:
            if isinstance(detail, dict):
                lines.append(f"{detail.get('label')}: {detail.get('value')}")
    else:
        lines.append("Arguments: " + json.dumps(arguments, default=str, ensure_ascii=False))
    return "\n".join(lines)[:_CHECK_TEXT_LIMIT]
# --- end policy checks ---


# A structured approval preview must fit, with the call's arguments, inside one event payload.
MAX_APPROVAL_PREVIEW_BYTES = 40 * 1024


class ApprovalPreview(ToolFrameworkModel):
    """What an approval-gated call will do, rendered for the human reviewer.

    Returned by a ``ToolDefinition.approval_preview`` hook. ``preview`` rides on the
    ``tool.call_blocked`` and ``approval.requested`` events; the UI renders a card per
    ``kind``:

    - ``{"kind": "email", "to", "cc", "bcc", "subject", "body_html", "body_text",
      "reply_to_message_id"?, "attachments": [...]}`` — an outbound message;
    - ``{"kind": "summary", "title", "summary": [str, ...], "details"?: [{"label", "value"}],
      "attachments"?: [...]}`` — a generic plain-language summary any tool can return.

    Attachment chips share one shape: ``{"filename", "mime_type", "size_bytes", "sha256"?,
    "file_ref"?, "version"?, "pages"?}``.
    """

    preview: dict[str, Any] | None = None
    # Human one-liner for the approval request ("Send reply to Jane Smith — 2 attachments").
    # Defaults to ``preview["title"]`` when omitted.
    description: str | None = None
    # Pinned arguments. When set they REPLACE the call's arguments — both the stored
    # proposal and the post-approval execution — so exactly what was reviewed runs (e.g.
    # a file_ref attachment pinned to the version + sha256 the reviewer saw).
    arguments: dict[str, Any] | None = None
    # The draft artifact the call acts on, so a manual send/discard expires the approval.
    target_draft_id: str | None = None


class ToolScopeOverride(ToolFrameworkModel):
    tool_id: str
    tenant_id: str
    scope_type: str
    scope_id: str
    enabled: bool
    updated_at: datetime = Field(default_factory=utc_now)


class ToolResult(ToolFrameworkModel):
    success: bool
    data: Any | None = None
    error_code: str | None = None
    message: str | None = None
    artifact_id: str | None = None
    truncated: bool = False


# An executor may return a ToolResult-shaped dict instead of a ToolResult by setting this
# key to True (e.g. {"__tool_result__": True, "success": False, "message": "..."}). Any
# other dict is plain result data, whatever keys it happens to use.
TOOL_RESULT_ENVELOPE_MARKER = "__tool_result__"
_TOOL_RESULT_KEYS = frozenset(ToolResult.model_fields)


def _is_tool_result_envelope(value: dict[str, Any]) -> bool:
    keys = set(value)
    if value.get(TOOL_RESULT_ENVELOPE_MARKER) is True:
        return keys - {TOOL_RESULT_ENVELOPE_MARKER} <= _TOOL_RESULT_KEYS and "success" in keys
    return keys == _TOOL_RESULT_KEYS and isinstance(value.get("success"), bool)


class ToolInvocationOutcome(ToolFrameworkModel):
    status: ToolInvocationStatus
    tool_name: str
    call_id: str
    result: ToolResult | None = None
    approval_request_id: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Image data URLs pulled out of the result for delivery to the model as
    # binary image content. Transient (``exclude=True``): never serialized into
    # events/persistence — those keep the compacted markers instead.
    model_image_data_urls: list[str] = Field(default_factory=list, exclude=True)


class ToolExecutionContext(ToolFrameworkModel):
    conversation_id: str
    run_id: str
    tenant_id: str
    tool_name: str
    persistence: AsyncPersistenceDriver | ThreadedAsyncPersistenceDriver
    # The human on whose behalf this tool runs — the owner of the conversation's
    # mailbox. Scope-aware config tools (rules.create/update/delete) pass this to the
    # SetupService so the authority gate fires: writes to the actor's own USER scope
    # apply directly; MAILBOX/GLOBAL writes are gated on the actor's roles. None when
    # the owning user can't be resolved (the write is then treated as unprivileged).
    actor_user_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


_TRANSIENT_MARKERS = ("throttl", "mailboxconcurrency", "429", "timeout", "timed out", "temporarily", "503", "connection reset")


def _looks_transient(message: str) -> bool:
    lowered = (message or "").lower()
    return any(marker in lowered for marker in _TRANSIENT_MARKERS)


class ToolsetChangedError(RuntimeError):
    """Raised from inside the model runner's tool loop when a tool changed the set of
    tools this conversation may use (skills.activate, or anything reporting
    ``tools_now_available``). pydantic-ai builds its toolset once per run, so the model
    cannot see the new tools until the outer turn loop rebuilds the agent — this ends
    the current run so that happens now, instead of the model concluding the tools it
    just unlocked "aren't available in this environment"."""

    def __init__(self, outcome: ToolInvocationOutcome, data: Any = None) -> None:
        super().__init__("toolset changed")
        self.outcome = outcome
        self.data = data


class ToolApprovalPendingError(RuntimeError):
    def __init__(self, outcome: ToolInvocationOutcome) -> None:
        super().__init__(f"tool approval pending for {outcome.tool_name}")
        self.outcome = outcome


class ToolFrameworkError(RuntimeError):
    pass


class ToolValidationError(ToolFrameworkError):
    pass


class ToolUnavailableError(ToolFrameworkError):
    pass


@runtime_checkable
class ToolExecutor(Protocol):
    def __call__(self, args: dict[str, Any], context: ToolExecutionContext) -> Any | Awaitable[Any]: ...


@runtime_checkable
class ToolApprovalResolver(Protocol):
    def __call__(
        self,
        definition: ToolDefinition,
        args: dict[str, Any],
        context: ToolExecutionContext,
        conversation: ConversationRecord,
    ) -> bool | None | Awaitable[bool | None]: ...


def provider_safe_tool_name(name: str) -> str:
    """The alias a dotted internal tool name is advertised under (no collision suffix)."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:128] or "tool"


def _provider_safe_tool_name(name: str, used: set[str]) -> str:
    """Map an internal (possibly dotted) tool name to a provider-safe alias.

    Several LLM providers (e.g. Anthropic) require tool names to match
    ``^[a-zA-Z0-9_-]{1,128}$`` and return a 400 for dotted names like
    ``email.reply``. Replace disallowed characters with ``_``, clamp to 128
    chars, and disambiguate the rare case where two names collide after
    sanitizing so every alias presented to the model is unique.
    """
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:128] or "tool"
    if safe not in used:
        return safe
    suffix = 2
    while f"{safe[:125]}_{suffix}" in used:
        suffix += 1
    return f"{safe[:125]}_{suffix}"


# --- file inputs: a conversation file → another tool's base64 input -------------------
#
# A tool parameter that carries file bytes as base64 — ``"contentEncoding": "base64"``, a
# ``format`` of byte/binary/base64, or a string property named ``base64``/``*_base64`` — at
# the top level, or on the object items of a top-level array, also accepts
# ``{"file_ref": "/workspace/…" | "/mail/<id>/<filename>"}``. The registry:
#
# 1. advertises that alternative to the model (``advertise_file_inputs``, applied in
#    ``build_pydantic_ai_tools`` only — stored definitions keep the tool's own schema);
# 2. validates the other arguments with the file refs set aside (typed and dict schemas);
# 3. PINS each ref to ``{"file_ref", "version"?, "sha256"}`` before the approval gate, so the
#    proposal, the events and an approved resume name the exact reviewed version (a missing
#    file fails the call before any human is asked);
# 4. gives an approval-gated tool without its own preview a ``kind: "summary"`` preview with
#    attachment chips (``_file_input_approval_preview``);
# 5. substitutes base64 of the pinned bytes ONLY into the arguments handed to the executor,
#    re-verifying sha256 (a vanished/changed version fails the call loudly). Bytes/base64
#    never reach events, prompts or stored arguments (echoes in results/errors are scrubbed).
#
# Resolution is delegated to a ``FileInputResolver`` the file tools install
# (``file_tools.register_builtin_file_tools``) so this module never imports the VFS.

FILE_INPUT_HINT = (
    'Pass {"file_ref": "/workspace/…"} to send a file from this conversation; automailic fills in the bytes.'
)
FILE_REF_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "file_ref": {
            "type": "string",
            "description": "A /workspace/… or /mail/<id>/… file in this conversation",
        }
    },
    "required": ["file_ref"],
    "additionalProperties": False,
}
_FILE_INPUT_FORMATS = frozenset({"byte", "binary", "base64"})
_FILE_INPUT_NAME_RE = re.compile(r"(^|_)base64$", re.IGNORECASE)
_FILE_REF_PATH_PREFIXES = ("/workspace/", "/mail/")
_NOT_BASE64_CHAR_RE = re.compile(r"[^A-Za-z0-9+/=]")
# Stands in for a set-aside file ref while the other arguments are validated (valid base64).
_FILE_INPUT_PLACEHOLDER = "AA=="
_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/=]{200,}")
_SCHEMA_ANNOTATION_KEYS = ("title", "description", "default", "examples")
_MAX_PREVIEW_DETAILS = 20
_MAX_PREVIEW_VALUE_CHARS = 300


@dataclass(frozen=True, slots=True)
class FileInputPath:
    """A file-capable parameter: top-level ``field``, or ``field[].item_field``."""

    field: str
    item_field: str | None = None

    @property
    def label(self) -> str:
        return f"{self.field}[].{self.item_field}" if self.item_field else self.field


# Where one file ref sits in a call's arguments: (field, array index | None, item field | None).
FileInputPosition = tuple[str, int | None, str | None]


@dataclass(slots=True)
class ResolvedFileInput:
    """A ``FileInputResolver``'s answer for one ``{"file_ref", "version"?, "sha256"?}``."""

    pin: dict[str, Any]  # {"file_ref", "version"?, "sha256"} — the stored, reviewable form
    chip: dict[str, Any]  # attachment-chip metadata for previews (never bytes)
    data: bytes  # the exact bytes — only ever base64'd into the executor's arguments


# ``async (context, {"file_ref", "version"?, "sha256"?}) -> ResolvedFileInput``; raises
# ``ToolValidationError`` for a missing file, a vanished version or a sha256 mismatch.
FileInputResolver = Callable[[ToolExecutionContext, dict[str, Any]], Awaitable[ResolvedFileInput]]


def _schema_type_is(node: dict[str, Any], expected: str) -> bool:
    kind = node.get("type")
    return kind == expected or (isinstance(kind, list) and expected in kind)


def _schema_branches(node: dict[str, Any]) -> list[dict[str, Any]]:
    branches = [node]
    for combinator in ("anyOf", "oneOf"):
        options = node.get(combinator)
        if isinstance(options, list):
            branches.extend(option for option in options if isinstance(option, dict))
    return branches


def _is_file_ref_branch(node: dict[str, Any]) -> bool:
    properties = node.get("properties")
    return _schema_type_is(node, "object") and isinstance(properties, dict) and "file_ref" in properties


def _is_file_capable_property(name: str, node: dict[str, Any]) -> bool:
    branches = [branch for branch in _schema_branches(node) if not _is_file_ref_branch(branch)]
    for branch in branches:
        if str(branch.get("contentEncoding") or "").lower() == "base64":
            return True
        if str(branch.get("format") or "").lower() in _FILE_INPUT_FORMATS and (
            branch.get("type") is None or _schema_type_is(branch, "string")
        ):
            return True
    return bool(_FILE_INPUT_NAME_RE.search(name)) and any(_schema_type_is(b, "string") for b in branches)


def _local_ref_target(node: dict[str, Any]) -> tuple[str, str] | None:
    ref = node.get("$ref")
    if isinstance(ref, str):
        for container in ("$defs", "definitions"):
            prefix = f"#/{container}/"
            if ref.startswith(prefix):
                return container, ref[len(prefix):]
    return None


def _resolve_local_ref(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    target = _local_ref_target(node)
    if target is None:
        return node
    resolved = (schema.get(target[0]) or {}).get(target[1])
    return resolved if isinstance(resolved, dict) else node


def _array_item_schema(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any] | None:
    for branch in _schema_branches(node):
        items = branch.get("items")
        if _schema_type_is(branch, "array") and isinstance(items, dict):
            items = _resolve_local_ref(schema, items)
            if isinstance(items.get("properties"), dict):
                return items
    return None


def file_input_paths(schema: Any) -> tuple[FileInputPath, ...]:
    """The file-capable parameters of a tool's ``parameters`` schema (see the section comment)."""
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        return ()
    paths: list[FileInputPath] = []
    for name, node in schema["properties"].items():
        if not isinstance(node, dict):
            continue
        node = _resolve_local_ref(schema, node)
        if _is_file_capable_property(str(name), node):
            paths.append(FileInputPath(str(name)))
            continue
        items = _array_item_schema(schema, node)
        if items is None:
            continue
        for item_name, item_node in items["properties"].items():
            if isinstance(item_node, dict) and _is_file_capable_property(
                str(item_name), _resolve_local_ref(schema, item_node)
            ):
                paths.append(FileInputPath(str(name), str(item_name)))
    return tuple(paths)


def _advertised_file_property(node: dict[str, Any]) -> dict[str, Any]:
    if any(_is_file_ref_branch(branch) for branch in _schema_branches(node)):
        return node  # already advertised
    outer = {key: node[key] for key in _SCHEMA_ANNOTATION_KEYS if key in node}
    inner = {key: value for key, value in node.items() if key not in _SCHEMA_ANNOTATION_KEYS}
    options = inner.get("anyOf")
    branches: list[dict[str, Any]] = [inner]
    if isinstance(options, list) and all(isinstance(option, dict) for option in options):
        extras = {key: value for key, value in inner.items() if key != "anyOf"}
        if not extras:
            branches = list(options)
        elif set(extras) <= {"contentEncoding", "contentMediaType", "format"} and any(
            _schema_type_is(option, "string") for option in options
        ):
            branches = [{**option, **extras} if _schema_type_is(option, "string") else option for option in options]
    description = str(outer.get("description") or "").strip()
    if description and not description.endswith((".", "!", "?", ":")):
        description += "."
    outer["description"] = f"{description} {FILE_INPUT_HINT}".strip()
    return {**outer, "anyOf": [*branches, copy.deepcopy(FILE_REF_INPUT_SCHEMA)]}


def advertise_file_inputs(schema: Any) -> Any:
    """The model-facing copy of a tool's ``parameters``: every file-capable property becomes
    ``anyOf: [<original>, {"file_ref"}]`` with :data:`FILE_INPUT_HINT` appended to its
    description. Returns ``schema`` itself (no copy) when the tool has no file inputs."""
    paths = file_input_paths(schema)
    if not paths:
        return schema
    advertised = copy.deepcopy(schema)
    properties = advertised["properties"]
    for path in paths:
        node = properties.get(path.field)
        if not isinstance(node, dict):
            continue
        if path.item_field is None:
            properties[path.field] = _advertised_file_property(copy.deepcopy(_resolve_local_ref(advertised, node)))
            continue
        for branch in _schema_branches(node):
            items = branch.get("items")
            if not (_schema_type_is(branch, "array") and isinstance(items, dict)):
                continue
            items = _resolve_local_ref(advertised, items)  # a $defs entry is edited in place (copy)
            item_properties = items.get("properties")
            if isinstance(item_properties, dict) and isinstance(item_properties.get(path.item_field), dict):
                item_properties[path.item_field] = _advertised_file_property(
                    _resolve_local_ref(advertised, item_properties[path.item_field])
                )
                break
    return advertised


def _as_file_ref(value: Any, label: str) -> dict[str, Any] | None:
    """A file-ref argument value in canonical form, or ``None`` when it is ordinary data."""
    if isinstance(value, dict):
        ref = value.get("file_ref")
        if not isinstance(ref, str) or not ref.strip():
            raise ToolValidationError(
                f'{label}: pass base64 text or {{"file_ref": "/workspace/…"}} (a file in this conversation)'
            )
        canonical: dict[str, Any] = {"file_ref": ref.strip()}
        if value.get("version") is not None:
            canonical["version"] = value["version"]
        if value.get("sha256"):
            canonical["sha256"] = str(value["sha256"]).strip().lower()
        return canonical
    if isinstance(value, str):
        text = value.strip()
        # Repair: a bare VFS path where base64 belongs can't be base64 ('.', '-', '_', ' ' …).
        if text.startswith(_FILE_REF_PATH_PREFIXES) and _NOT_BASE64_CHAR_RE.search(text):
            return {"file_ref": text}
    return None


def _file_input_values(
    arguments: dict[str, Any], paths: tuple[FileInputPath, ...]
) -> list[tuple[FileInputPosition, Any, str]]:
    found: list[tuple[FileInputPosition, Any, str]] = []
    for path in paths:
        value = arguments.get(path.field)
        if path.item_field is None:
            if path.field in arguments:
                found.append(((path.field, None, None), value, path.field))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict) and path.item_field in item:
                    label = f"{path.field}[{index}].{path.item_field}"
                    found.append(((path.field, index, path.item_field), item[path.item_field], label))
    return found


def _with_file_input(arguments: dict[str, Any], position: FileInputPosition, value: Any) -> dict[str, Any]:
    field, index, item_field = position
    updated = dict(arguments)
    if index is None:
        updated[field] = value
        return updated
    items = updated.get(field)
    if isinstance(items, list) and 0 <= index < len(items) and isinstance(items[index], dict):
        items = list(items)
        items[index] = {**items[index], str(item_field): value}
        updated[field] = items
    return updated


def _file_pin_key(ref: dict[str, Any]) -> tuple[Any, Any, Any]:
    return ref.get("file_ref"), ref.get("version"), ref.get("sha256")


def _position_label(position: FileInputPosition) -> str:
    field, index, item_field = position
    return field if index is None else f"{field}[{index}].{item_field}"


def _scrub_file_payloads(node: Any, payloads: list[str]) -> Any:
    """Replace file bytes a tool echoed back (a base64 payload we substituted) with a marker."""
    large = [payload for payload in payloads if len(payload) >= 64]
    if not large:
        return node
    if isinstance(node, str):
        for payload in large:
            if payload in node:
                node = node.replace(payload, "<file bytes omitted>")
        return node
    if isinstance(node, list):
        return [_scrub_file_payloads(item, large) for item in node]
    if isinstance(node, dict):
        return {key: _scrub_file_payloads(item, large) for key, item in node.items()}
    return node


def _scrub_base64_runs(text: str) -> str:
    return _BASE64_RUN_RE.sub("<base64 omitted>", text)


def _human_size(size: Any) -> str:
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return "?"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _compact_preview_value(value: Any) -> str:
    def shorten(node: Any) -> Any:
        if isinstance(node, dict):
            if isinstance(node.get("file_ref"), str):
                version = node.get("version")
                return f"file {node['file_ref']}" + (f" (v{version})" if version else "")
            return {key: shorten(item) for key, item in node.items()}
        if isinstance(node, list):
            return [shorten(item) for item in node]
        return node

    compact = shorten(value)
    text = compact if isinstance(compact, str) else json.dumps(compact, ensure_ascii=False, default=str)
    return text if len(text) <= _MAX_PREVIEW_VALUE_CHARS else text[: _MAX_PREVIEW_VALUE_CHARS - 1] + "…"


def _file_input_approval_preview(
    definition: ToolDefinition, arguments: dict[str, Any], file_inputs: Any, file_send: Any = None
) -> ApprovalPreview | None:
    """The generic ``kind: "summary"`` preview for a gated call that sends conversation files:
    which files leave and where they go, in plain words, with the file chips. ``file_send`` is
    the gate's ``{"destination", "allowed_by", "asked_because_of_files"}`` (outside tools)."""
    if not isinstance(file_inputs, list) or not file_inputs:
        return None
    count = len(file_inputs)
    # --- file send policy: say where the files go ("Drive (on this computer)").
    send = file_send if isinstance(file_send, dict) else {}
    destination = str(send.get("destination") or "").strip() or definition.name
    first = str((file_inputs[0].get("chip") or {}).get("filename") or "a file")
    title = f"Send {first} to {destination}" if count == 1 else f"Send {count} files to {destination}"
    top_level = {path.field for path in file_input_paths(definition.parameters) if path.item_field is None}
    details: list[dict[str, str]] = []
    for key, value in arguments.items():
        if key in top_level and isinstance(value, dict) and "file_ref" in value:
            continue
        if len(details) >= _MAX_PREVIEW_DETAILS:
            break
        details.append({"label": str(key), "value": _compact_preview_value(value)})
    summary: list[str] = []
    for entry in file_inputs:
        chip = entry.get("chip") or {}
        version = chip.get("version")
        where = f"version {version}" if version else "email attachment"
        summary.append(
            f"Sends {chip.get('filename')} ({where}, {_human_size(chip.get('size_bytes'))}) to {destination}"
        )
    if send.get("asked_because_of_files"):
        summary.append(
            "Asking because files are leaving automailic: no workflow or admin policy lets this tool receive them on its own."
        )
    preview: dict[str, Any] = {
        "kind": "summary",
        "title": title,
        "summary": summary,
        "attachments": [dict(entry.get("chip") or {}) for entry in file_inputs],
    }
    if details:
        preview["details"] = details
    return ApprovalPreview(preview=preview, description=title)


# --- end file inputs ------------------------------------------------------------------


class ToolRegistry:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        conversation_manager: ConversationManager,
        *,
        rules_engine: RulesEngine | None = None,
    ) -> None:
        self._persistence = persistence
        self._conversation_manager = conversation_manager
        self._rules_engine = rules_engine
        self._definitions: dict[tuple[str, str], ToolDefinition] = {}
        self._definitions_by_id: dict[tuple[str, str], ToolDefinition] = {}
        self._executors: dict[tuple[str, str], ToolExecutor] = {}
        self._approval_resolvers: dict[tuple[str, str], ToolApprovalResolver] = {}
        # Typed tools (WS-T0): the Pydantic input model used to generate the strict
        # advertised schema and to repair/validate args. In-process only — reloaded
        # (persisted) tools fall back to dict-schema repairing validation.
        self._input_models: dict[tuple[str, str], type[BaseModel]] = {}
        self._readiness_provider: ToolReadinessProvider | None = None
        # --- file inputs: installed by the file tools (see the "file inputs" section).
        self._file_input_resolver: FileInputResolver | None = None
        # --- file send policy: installed by setup/file_policy.py (None → files always ask).
        self._file_send_policy_resolver: FileSendPolicyResolver | None = None
        # --- policy checks: installed by bootstrap (None → a call with a check always asks).
        self._policy_check_runner: PolicyCheckRunner | None = None
        # --- mcp oauth: per-user connections --- named per-conversation filters (e.g. hide a
        # per-user MCP server's tools from a run whose owner hasn't signed in to it).
        self._conversation_tool_filters: dict[str, ConversationToolFilter] = {}
        # --- end mcp oauth: per-user connections ---

    async def refresh_registry(self) -> None:
        self._definitions.clear()
        self._definitions_by_id.clear()
        for tenant in await self._persistence.list_tenants():
            for key in await self._persistence.list_config_keys(tenant.id, prefix="tool.definition."):
                raw = await self._persistence.get_config(tenant.id, key)
                if raw is None:
                    continue
                definition = ToolDefinition.model_validate(raw)
                self._remember_definition(definition)

    async def register_tool(
        self,
        definition: ToolDefinition | dict[str, Any],
        executor: ToolExecutor | None = None,
        approval_resolver: ToolApprovalResolver | None = None,
        *,
        persist: bool = True,
        input_model: type[BaseModel] | None = None,
    ) -> ToolDefinition:
        normalized = (
            definition if isinstance(definition, ToolDefinition) else ToolDefinition.model_validate(definition)
        )
        if input_model is not None:
            # Generate the strict, self-documenting advertised schema from the model.
            normalized = normalized.model_copy(update={"parameters": strict_json_schema(input_model)})
            self._input_models[(normalized.tenant_id, normalized.name)] = input_model
        if persist:
            await self._persistence.set_config(
                normalized.tenant_id,
                self._definition_key(normalized.id),
                normalized.model_dump(mode="json"),
            )
        self._remember_definition(normalized)
        if executor is not None:
            self._executors[(normalized.tenant_id, normalized.name)] = executor
        if approval_resolver is not None:
            self._approval_resolvers[(normalized.tenant_id, normalized.name)] = approval_resolver
        return normalized

    async def unregister_tool(self, tenant_id: str, tool_id: str) -> bool:
        definition = self._definitions_by_id.pop((tenant_id, tool_id), None)
        if definition is not None:
            self._definitions.pop((tenant_id, definition.name), None)
            self._executors.pop((tenant_id, definition.name), None)
            self._approval_resolvers.pop((tenant_id, definition.name), None)
            self._input_models.pop((tenant_id, definition.name), None)
        return await self._persistence.delete_config(tenant_id, self._definition_key(tool_id))

    def get_tool(self, tenant_id: str, tool_name_or_id: str) -> ToolDefinition:
        definition = self._definitions.get((tenant_id, tool_name_or_id))
        if definition is None:
            definition = self._definitions_by_id.get((tenant_id, tool_name_or_id))
        if definition is None:
            raise PersistenceNotFoundError("ToolDefinition")
        return definition

    def list_tools(
        self,
        tenant_id: str,
        *,
        source: ToolSource | None = None,
        tags: list[str] | None = None,
        enabled_only: bool = False,
        health: ToolHealth | None = None,
    ) -> list[ToolDefinition]:
        tools = [
            definition
            for (tool_tenant_id, _), definition in self._definitions.items()
            if tool_tenant_id == tenant_id
        ]
        filtered: list[ToolDefinition] = []
        for definition in tools:
            if source is not None and definition.source != source:
                continue
            if tags is not None and not set(tags).issubset(set(definition.tags)):
                continue
            if enabled_only and not definition.enabled:
                continue
            if health is not None and definition.health != health:
                continue
            filtered.append(definition)
        return sorted(filtered, key=lambda tool: tool.name)

    async def enable_tool(self, tenant_id: str, tool_id: str, *, scope_type: str, scope_id: str) -> None:
        await self._set_scope_override(tenant_id, tool_id, scope_type=scope_type, scope_id=scope_id, enabled=True)

    async def disable_tool(self, tenant_id: str, tool_id: str, *, scope_type: str, scope_id: str) -> None:
        await self._set_scope_override(tenant_id, tool_id, scope_type=scope_type, scope_id=scope_id, enabled=False)

    async def get_scope_override(
        self, tenant_id: str, tool_id: str, *, scope_type: str, scope_id: str
    ) -> bool | None:
        raw = await self._persistence.get_config(tenant_id, self._scope_key(tool_id, scope_type, scope_id))
        if raw is None:
            return None
        return ToolScopeOverride.model_validate(raw).enabled

    async def clear_scope_override(
        self, tenant_id: str, tool_id: str, *, scope_type: str, scope_id: str
    ) -> bool:
        return await self._persistence.delete_config(tenant_id, self._scope_key(tool_id, scope_type, scope_id))

    def set_readiness_provider(self, provider: ToolReadinessProvider | None) -> None:
        """Install the state probe that hides tools whose ``requires`` are unmet."""
        self._readiness_provider = provider

    # --- mcp oauth: per-user connections ---
    def set_conversation_tool_filter(self, name: str, tool_filter: ConversationToolFilter | None) -> None:
        """Install (or, with None, remove) a named filter applied last in
        ``get_tools_for_conversation``: ``(tenant_id, conversation, definitions) -> definitions``.
        It can only hide tools, and hidden tools can't be invoked in that conversation either."""
        if tool_filter is None:
            self._conversation_tool_filters.pop(name, None)
        else:
            self._conversation_tool_filters[name] = tool_filter
    # --- end mcp oauth: per-user connections ---

    async def unmet_requirements(self, tenant_id: str, mailbox: Mailbox) -> set[str]:
        if self._readiness_provider is None:
            return set()
        try:
            return set(await self._readiness_provider(tenant_id, mailbox))
        except Exception:  # noqa: BLE001 - a probe failure must never hide everything
            logger.warning("tool readiness probe failed for %s/%s", tenant_id, mailbox.id, exc_info=True)
            return set()

    async def get_tools_for_conversation(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        trigger: WakeTrigger | None = None,
    ) -> list[ToolDefinition]:
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        mailbox = await self._persistence.get_mailbox(tenant_id, conversation.mailbox_id)
        definitions = self.list_tools(tenant_id, enabled_only=True, health=ToolHealth.HEALTHY)
        effective: list[ToolDefinition] = []
        active_patterns = conversation.active_tools
        privileged = conversation_is_inherently_privileged(mailbox)
        admin_mode = privileged or conversation_admin_mode_active(conversation)
        unmet = await self.unmet_requirements(tenant_id, mailbox)
        # Admin-mode handoff is a human decision: only offer it when a user is acting in the
        # conversation right now. On an automated wake (inbound email, forced rule pass) the
        # tool is withheld entirely so the agent can neither call nor mention it — you never
        # escalate into configuration mode off the back of an email. ``trigger is None`` (e.g.
        # the invoke-time enablement check) leaves the handoff visible so an approved
        # admin.enter still resolves on the APPROVAL_RESOLVED continuation.
        offer_admin_handoff = trigger is None or trigger in USER_INITIATED_WAKE_TRIGGERS
        for definition in definitions:
            # Admin-mode handoff tools are meaningless where privileges aren't elevated
            # per-thread (non-email conversations are already privileged), and are withheld
            # on automated wakes so the handoff is only ever offered to a present user.
            if ADMIN_HANDOFF_TAG in definition.tags and (privileged or not offer_admin_handoff):
                continue
            if ADMIN_TOOL_TAG in definition.tags and not admin_mode:
                continue
            # State-aware hiding: a tool that cannot work right now (no mailbox connected,
            # provider lacks the capability, no embedding model) is not offered at all.
            if unmet and any(req in unmet for req in definition.requires):
                continue
            if not await self._scope_enabled(
                tenant_id,
                definition.id,
                mailbox_id=mailbox.id,
                conversation_id=conversation.id,
            ):
                continue
            # The config/system surface is for setup & admin, not mail handling — keep
            # the mail tool families out of it so onboarding stays focused.
            if (
                privileged
                and definition.name not in CONFIG_SURFACE_DISCOVERY_TOOLS
                and self._matches_any_pattern(definition.name, list(MAIL_SURFACE_TOOL_GLOBS))
            ):
                continue
            # Progressive disclosure on every surface: skill-gated tools are hidden until
            # a skill/rule activates them. Activation is *additive* — it only unlocks the
            # matching gated tools and never hides the ungated core, so grouping built-ins
            # into skills can't cripple a conversation.
            if SKILL_GATED_TAG in definition.tags:
                if not (
                    active_patterns
                    and self._matches_any_pattern(definition.name, active_patterns)
                ):
                    # Gated tool with no matching activation: stays hidden.
                    continue
            effective.append(definition)
        # --- mcp oauth: per-user connections --- filters may only hide (never add) tools.
        for name, tool_filter in list(self._conversation_tool_filters.items()):
            allowed = {definition.id for definition in effective}
            try:
                filtered = await tool_filter(tenant_id, conversation, list(effective))
            except Exception:  # noqa: BLE001 - a broken filter must not take every tool down
                logger.warning("conversation tool filter %s failed for %s/%s", name, tenant_id, conversation_id, exc_info=True)
                continue
            effective = [definition for definition in filtered if definition.id in allowed]
        # --- end mcp oauth: per-user connections ---
        return effective

    async def invoke_tool(
        self,
        conversation_id: str,
        run_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        approval_request_id: str | None = None,
        call_id: str | None = None,
        reason: str | None = None,
    ) -> ToolInvocationOutcome:
        conversation = await self._resolve_conversation(conversation_id)
        tenant_id = conversation.tenant_id
        definition = self.get_tool(tenant_id, tool_name)
        if definition.health == ToolHealth.UNAVAILABLE:
            raise ToolUnavailableError(f"tool {tool_name} is unavailable")
        if not any(
            tool.name == definition.name
            for tool in await self.get_tools_for_conversation(tenant_id, conversation_id)
        ):
            raise ToolUnavailableError(f"tool {tool_name} is not enabled for conversation {conversation_id}")

        tool_call_id = call_id or generate_event_id()
        rule_result = await self._evaluate_tool_rules(conversation, definition)
        default_arguments: dict[str, Any] = {}
        context_overlays: dict[str, Any] = {}
        if rule_result is not None:
            default_arguments = self._resolve_tool_mapping_overlays(
                rule_result.merged_effects.tool_argument_defaults,
                definition.name,
            )
            context_overlays = self._resolve_tool_mapping_overlays(
                rule_result.merged_effects.tool_context_overlays,
                definition.name,
            )
        resolved_arguments = {**default_arguments, **arguments}
        conversation_messages = await self._persistence.list_messages_by_conversation(tenant_id, conversation.id)
        latest_message = conversation_messages[-1] if conversation_messages else None
        event_metadata = None
        if default_arguments or context_overlays:
            event_metadata = {
                "rule_argument_defaults": default_arguments,
                "rule_context_overlays": context_overlays,
            }
        # Validate arguments against the JSON schema. Validation errors are
        # returned as a FAILED outcome so the LLM can self-correct on retry.
        # --- file inputs: {"file_ref"} values are set aside while the rest is validated.
        file_input_refs: dict[FileInputPosition, dict[str, Any]] = {}
        try:
            resolved_arguments, file_input_refs = self._set_aside_file_inputs(definition, resolved_arguments)
            input_model = self._input_models.get((definition.tenant_id, definition.name))
            if input_model is not None:
                # Typed tool (WS-T0): the model ignores extras + coerces; required
                # fields still raise (-> ToolValidationError -> FAILED outcome).
                try:
                    resolved_arguments = repair_and_validate(input_model, resolved_arguments)
                except ToolArgumentError as model_err:
                    raise ToolValidationError(str(model_err)) from model_err
            else:
                resolved_arguments = self._validate_arguments(definition.parameters, resolved_arguments)
            resolved_arguments = self._restore_file_inputs(resolved_arguments, file_input_refs)  # file inputs
        except ToolValidationError as e:
            resolved_arguments = self._restore_file_inputs(resolved_arguments, file_input_refs)  # file inputs
            logger.warning(
                "Tool validation failed for %s: %s (received keys: %s)",
                definition.name,
                str(e),
                list(resolved_arguments.keys()),
            )
            result = ToolResult(success=False, error_code="ValidationError", message=str(e))
            return ToolInvocationOutcome(
                status=ToolInvocationStatus.FAILED,
                tool_name=definition.name,
                call_id=tool_call_id,
                result=result,
                arguments=resolved_arguments,
            )
        # Resolve the acting user (owner of the conversation's mailbox) so scope-aware
        # config tools can have their write authority checked. Best-effort: a missing
        # mailbox/owner leaves actor_user_id None (treated as unprivileged downstream).
        actor_user_id: str | None = None
        try:
            mailbox = await self._persistence.get_mailbox(tenant_id, conversation.mailbox_id)
            actor_user_id = mailbox.user_id or None
        except Exception:
            actor_user_id = None
        # --- Domain 14 (automailic/visibility.py): a tenant-level chat acts for *its* owner (the
        # stamp set when it was created), not for the system mailbox's owner (the operator) —
        # so another user's chat can't write config with the operator's authority. An
        # unstamped chat keeps the system mailbox's owner, as before.
        from automailic.visibility import OWNER_METADATA_KEY, SYSTEM_MAILBOX_ID  # noqa: PLC0415

        if conversation.mailbox_id == SYSTEM_MAILBOX_ID and conversation.metadata.get(OWNER_METADATA_KEY):
            actor_user_id = str(conversation.metadata[OWNER_METADATA_KEY])
        # --- end Domain 14
        context = ToolExecutionContext(
            conversation_id=conversation.id,
            run_id=run_id,
            tenant_id=tenant_id,
            tool_name=definition.name,
            persistence=self._persistence,
            actor_user_id=actor_user_id,
            metadata={
                "matched_rule_ids": list(rule_result.matched_rule_ids) if rule_result is not None else [],
                "rule_argument_defaults": default_arguments,
                "rule_context_overlays": context_overlays,
                "resolved_arguments": resolved_arguments,
                "entities": dict(conversation.metadata.get("entities", {})),
                "email": self._email_metadata(latest_message),
                # Origin folder/mailbox for `search.query`'s scope_to_origin (US-AIS-11);
                # empty for non-search conversations.
                "search_origin": dict(conversation.metadata.get("search_origin", {})),
            },
        )
        # --- file inputs: pin each {"file_ref"} to {file_ref, version, sha256} BEFORE the
        # approval gate, so the proposal and every event name the exact reviewed version. A
        # missing file fails here — before any human is asked. On an approved resume the
        # stored pins are re-verified at execution instead (a failure there is recorded).
        file_input_cache: dict[tuple[Any, Any, Any], bytes] = {}
        if file_input_refs:
            try:
                resolved_arguments, file_input_chips, file_input_cache = await self._pin_file_inputs(
                    resolved_arguments, file_input_refs, context, defer_errors=approval_request_id is not None
                )
            except ToolValidationError as exc:
                return ToolInvocationOutcome(
                    status=ToolInvocationStatus.FAILED,
                    tool_name=definition.name,
                    call_id=tool_call_id,
                    result=ToolResult(success=False, error_code="ValidationError", message=str(exc)),
                    arguments=resolved_arguments,
                )
            context.metadata["resolved_arguments"] = resolved_arguments
            context.metadata["file_inputs"] = file_input_chips
        requires_approval = definition.default_requires_approval
        approval_resolver = self._approval_resolvers.get((tenant_id, definition.name))
        if approval_resolver is not None:
            resolved_requires_approval = approval_resolver(definition, resolved_arguments, context, conversation)
            if inspect.isawaitable(resolved_requires_approval):
                resolved_requires_approval = await resolved_requires_approval
            if resolved_requires_approval is not None:
                requires_approval = resolved_requires_approval
        if rule_result is not None:
            # `approval: required` holds anything that changes something (send, move, call
            # out) for the user; reading mail never waits for approval. (--- connections ---
            # one pure helper, shared with the Connections screen.)
            requires_approval = approval_after_rules(definition, rule_result.merged_effects, requires_approval)
        # --- file send policy --- a call that gives an outside tool a conversation file waits
        # for a person unless an explicit operator policy allows that tool or its server (never
        # the server's own hints). Last, so nothing after it can lift the wait.
        if (file_input_refs or declared_files_given(definition, resolved_arguments)) and sends_files_out(definition):
            file_policy = await self.file_send_policy(tenant_id, definition)
            file_send = file_send_approval(
                definition,
                rule_result.merged_effects if rule_result is not None else None,
                requires_approval,
                file_policy,
            )
            context.metadata["file_send"] = {
                "destination": file_policy.destination,
                "allowed_by": file_send.allowed_by,
                "asked_because_of_files": file_send.requires_approval and not requires_approval,
            }
            requires_approval = file_send.requires_approval
        # --- end file send policy ---
        # --- policy checks --- a call that would run without asking runs only when the decision
        # model is sure every matching policy's `check` holds; otherwise it waits (never the reverse).
        policy_checks = list(getattr(rule_result, "tool_checks", None) or [])
        if policy_checks and not requires_approval and approval_request_id is None:
            check_results, unmet = await self._run_policy_checks(definition, resolved_arguments, context, policy_checks)
            event_metadata = {**(event_metadata or {}), "policy_checks": check_results}
            if unmet is not None:
                requires_approval = True
                context.metadata["policy_check"] = unmet
        # --- end policy checks ---

        # Which permission an operator must hold to approve this call: a matching rule
        # overrides the tool's default (lets the rules engine scope approval per message).
        required_permission = definition.required_permission
        if rule_result is not None and rule_result.merged_effects.required_permission is not None:
            required_permission = rule_result.merged_effects.required_permission

        if requires_approval and approval_request_id is None:
            request_id = generate_event_id()
            # Render what the call will do for the reviewer (and let the tool pin its
            # arguments to exactly that). A validation error here means the call could never
            # run as proposed — fail it now so the model can fix it, rather than asking a
            # human to approve something that can't execute.
            try:
                approval = await self._build_approval_preview(definition, resolved_arguments, context)
            except ToolValidationError as exc:
                return ToolInvocationOutcome(
                    status=ToolInvocationStatus.FAILED,
                    tool_name=definition.name,
                    call_id=tool_call_id,
                    result=ToolResult(success=False, error_code="ValidationError", message=str(exc)),
                    arguments=resolved_arguments,
                )
            preview = approval.preview if approval is not None else None
            if approval is not None and approval.arguments is not None:
                resolved_arguments = approval.arguments
            if preview is not None and not self._approval_preview_fits(preview, resolved_arguments):
                logger.warning("approval preview for %s too large for the event log; omitted", definition.name)
                preview = None
            description = (approval.description if approval is not None else None) or (
                str(preview["title"]) if preview and isinstance(preview.get("title"), str) and preview["title"] else None
            )
            await self._conversation_manager.append_event(
                tenant_id,
                conversation.id,
                create_event(
                    conversation.id,
                    EventType.TOOL_CALL_BLOCKED,
                    EventSource(kind="agent", identity=run_id),
                    ToolCallBlockedPayload(
                        call_id=tool_call_id,
                        tool_name=definition.name,
                        arguments=resolved_arguments,
                        reason=str((context.metadata.get("policy_check") or {}).get("reason") or "approval required"),
                        approval_request_id=request_id,
                        required_permission=required_permission,
                        preview=preview,
                    ),
                    metadata=event_metadata,
                ),
                dispatch_wake=False,
            )
            await self._conversation_manager.append_event(
                tenant_id,
                conversation.id,
                create_event(
                    conversation.id,
                    EventType.APPROVAL_REQUESTED,
                    EventSource(kind="agent", identity=run_id),
                    ApprovalRequestedPayload(
                        request_id=request_id,
                        action_type="tool_call",
                        description=description or f"Approve tool {definition.name}",
                        target_call_id=tool_call_id,
                        target_draft_id=approval.target_draft_id if approval is not None else None,
                        urgency="normal",
                        required_permission=required_permission,
                        preview=preview,
                    ),
                ),
                dispatch_wake=False,
            )
            return ToolInvocationOutcome(
                status=ToolInvocationStatus.PENDING_APPROVAL,
                tool_name=definition.name,
                call_id=tool_call_id,
                approval_request_id=request_id,
                arguments=resolved_arguments,
            )

        await self._conversation_manager.append_event(
            tenant_id,
            conversation.id,
            create_event(
                conversation.id,
                EventType.TOOL_CALL_STARTED,
                EventSource(kind="agent", identity=run_id),
                ToolCallStartedPayload(
                    call_id=tool_call_id,
                    tool_name=definition.name,
                    arguments=resolved_arguments,
                    reason=reason,
                    requires_approval=requires_approval,
                ),
                metadata=event_metadata,
            ),
            dispatch_wake=False,
        )
        start = time.monotonic()
        try:
            logger.debug(
                "Executing tool %s (conv: %s, run: %s) with args: %s",
                definition.name,
                conversation.id,
                run_id,
                resolved_arguments,
            )
            # --- file inputs: base64 of the pinned bytes goes ONLY to the executor.
            execution_arguments = resolved_arguments
            file_input_payloads: list[str] = []
            if file_input_refs:
                execution_arguments, file_input_payloads = await self._materialize_file_inputs(
                    definition, resolved_arguments, context, file_input_cache
                )
            raw_result = await self._execute_tool(definition, execution_arguments, context)
            duration_ms = int((time.monotonic() - start) * 1000)
            result = self._normalize_result(raw_result)
            if file_input_payloads:  # never let an echo of the file bytes reach events
                result = result.model_copy(
                    update={
                        "data": _scrub_file_payloads(result.data, file_input_payloads),
                        "message": _scrub_file_payloads(result.message, file_input_payloads),
                    }
                )
            result, image_data_urls = self._extract_result_images(result)
            stored_result = await self._store_large_result_if_needed(conversation, result, tool_name=definition.name)
            logger.debug(
                "Tool %s completed successfully in %dms",
                definition.name,
                duration_ms,
            )
            await self._conversation_manager.append_event(
                tenant_id,
                conversation.id,
                create_event(
                    conversation.id,
                    EventType.TOOL_CALL_COMPLETED,
                    EventSource(kind="agent", identity=run_id),
                    ToolCallCompletedPayload(
                        call_id=tool_call_id,
                        tool_name=definition.name,
                        result=stored_result.data,
                        result_truncated=stored_result.truncated,
                        duration_ms=duration_ms,
                        side_effects=["external_state"] if definition.side_effects else [],
                    ),
                    metadata=event_metadata,
                ),
                dispatch_wake=False,
            )
            # T14.C1 — audit hook: emit for side-effecting (send) actions only.
            if definition.side_effects:
                _audit.get_writer().agent_send(
                    tenant_id,
                    run_id,
                    definition.name,
                    conversation_id=conversation.id,
                )
            return ToolInvocationOutcome(
                status=ToolInvocationStatus.COMPLETED,
                tool_name=definition.name,
                call_id=tool_call_id,
                result=stored_result,
                arguments=resolved_arguments,
                model_image_data_urls=image_data_urls,
            )
        except asyncio.CancelledError:
            # The run was torn down under this call (Stop, shutdown). Say so before letting
            # the cancellation through, or the call reads as "running" forever and the model
            # never learns it didn't finish.
            await self._record_interrupted_call(
                tenant_id,
                conversation.id,
                run_id,
                definition,
                tool_call_id,
                int((time.monotonic() - start) * 1000),
                event_metadata,
            )
            raise
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            # file inputs: an error that echoes the file's base64 must not reach the events.
            error_message = _scrub_base64_runs(str(exc)) if file_input_refs else str(exc)
            result = ToolResult(success=False, error_code=type(exc).__name__, message=error_message)
            logger.error(
                "Tool %s failed after %dms with %s: %s",
                definition.name,
                duration_ms,
                type(exc).__name__,
                error_message,
            )
            await self._conversation_manager.append_event(
                tenant_id,
                conversation.id,
                create_event(
                    conversation.id,
                    EventType.TOOL_CALL_FAILED,
                    EventSource(kind="agent", identity=run_id),
                    ToolCallFailedPayload(
                        call_id=tool_call_id,
                        tool_name=definition.name,
                        error_code=result.error_code or "ToolError",
                        error_message=result.message or "tool execution failed",
                        retryable=False,
                        duration_ms=duration_ms,
                    ),
                    metadata=event_metadata,
                ),
                dispatch_wake=False,
            )
            return ToolInvocationOutcome(
                status=ToolInvocationStatus.FAILED,
                tool_name=definition.name,
                call_id=tool_call_id,
                result=result,
                arguments=resolved_arguments,
            )

    async def _record_interrupted_call(
        self,
        tenant_id: str,
        conversation_id: str,
        run_id: str,
        definition: ToolDefinition,
        call_id: str,
        duration_ms: int,
        metadata: dict[str, Any],
    ) -> None:
        if definition.side_effects:
            message = (
                "Interrupted before it finished (the run was stopped mid-call). It may or may not "
                "have taken effect; check before retrying."
            )
        else:
            message = (
                "Interrupted before it finished (the run was stopped mid-call); nothing came back. "
                "Call it again if you still need it."
            )
        event = create_event(
            conversation_id,
            EventType.TOOL_CALL_FAILED,
            EventSource(kind="agent", identity=run_id),
            ToolCallFailedPayload(
                call_id=call_id,
                tool_name=definition.name,
                error_code=INTERRUPTED_ERROR_CODE,
                error_message=message,
                retryable=not definition.side_effects,
                duration_ms=duration_ms,
            ),
            metadata=metadata,
        )
        try:
            # Shielded so a second cancel can't drop the record half-written.
            await asyncio.shield(
                self._conversation_manager.append_event(tenant_id, conversation_id, event, dispatch_wake=False)
            )
        except Exception:  # noqa: BLE001 - never mask the cancellation being propagated
            logger.warning("could not record interrupted tool call %s (%s)", call_id, definition.name, exc_info=True)

    async def build_pydantic_ai_tools(
        self,
        tenant_id: str,
        conversation_id: str,
        run_id: str,
    ) -> list[Tool[Any]]:
        tools: list[Tool[Any]] = []
        used_names: set[str] = set()
        for definition in await self.get_tools_for_conversation(tenant_id, conversation_id):
            # Present a provider-safe alias to the model. Our internal names are
            # dotted (e.g. "email.reply"); some providers (Anthropic) require tool
            # names to match ^[a-zA-Z0-9_-]{1,128}$ and 400 on dots. Dispatch is by
            # the executor closure (bound to `definition`), so only the name shown
            # to the model changes — internal names/events stay dotted.
            provider_name = _provider_safe_tool_name(definition.name, used_names)
            used_names.add(provider_name)
            # Use Tool.from_schema() so the LLM sees the actual parameter schema.
            # Without this, Tool() would introspect the executor's **kwargs: Any
            # signature and send an empty schema to the model.
            tools.append(
                Tool.from_schema(
                    function=self._make_pydantic_ai_executor(tenant_id, conversation_id, run_id, definition),
                    name=provider_name,
                    description=definition.description,
                    # file inputs: base64 file parameters also accept {"file_ref": …}.
                    json_schema=advertise_file_inputs(definition.parameters or {"type": "object", "properties": {}}),
                )
            )
        return tools

    def _make_pydantic_ai_executor(
        self,
        tenant_id: str,
        conversation_id: str,
        run_id: str,
        definition: ToolDefinition,
    ) -> Callable[..., Any]:
        async def executor(**kwargs: Any) -> Any:
            try:
                outcome = await self.invoke_tool(conversation_id, run_id, definition.name, dict(kwargs))
            except ToolUnavailableError as exc:
                # A tool can drop out mid-run (its hosted MCP server now needs sign-in, or it
                # was disabled) after the model was handed its schema; tell the model instead
                # of aborting the whole run.
                return {
                    "error": str(exc),
                    "error_code": "ToolUnavailable",
                    "retryable": False,
                    "hint": (
                        "This tool is not available right now (it may need someone to sign in again "
                        "or re-enable it). Tell the user; don't retry it until it is back."
                    ),
                }
            if outcome.status == ToolInvocationStatus.PENDING_APPROVAL:
                raise ToolApprovalPendingError(outcome)
            if outcome.status == ToolInvocationStatus.FAILED:
                error_msg = outcome.result.message if outcome.result else "tool failed"
                # Validation errors are retryable — raise ModelRetry so the LLM
                # sees the error and can self-correct on the next turn.
                if outcome.result and outcome.result.error_code == "ValidationError":
                    raise ModelRetry(error_msg)
                # Any other failure (provider throttling, a bad folder, a dead
                # connection) is a *result* the model must see and work around — not a
                # reason to abort the whole run. Raising here killed a 7-archive run on
                # the fifth call when Graph throttled it (`agent.run_failed`), so the
                # user got a red box instead of "4 archived, 3 to retry".
                return {
                    "error": error_msg,
                    "error_code": (outcome.result.error_code if outcome.result else None) or "ToolError",
                    "retryable": _looks_transient(error_msg),
                    "hint": "The call did not take effect. Retry once if retryable, otherwise adjust or report it.",
                }
            data = outcome.result.data if outcome.result is not None else None
            if definition.name == "skills.activate" or (isinstance(data, dict) and data.get("tools_now_available")):
                raise ToolsetChangedError(outcome, data)
            image_content = self._binary_content_from_data_urls(outcome.model_image_data_urls)
            if image_content:
                # Hand the model the textual result plus the image(s). pydantic-ai
                # renders these per model family (see _IMAGE_DATA_URL_RE note).
                return ToolReturn(return_value=data, content=image_content)
            if definition.name in DOCUMENT_RESULT_TOOLS and isinstance(data, dict) and isinstance(data.get("text"), str):
                return _document_for_model(data)
            return data

        return executor

    def _remember_definition(self, definition: ToolDefinition) -> None:
        self._definitions[(definition.tenant_id, definition.name)] = definition
        self._definitions_by_id[(definition.tenant_id, definition.id)] = definition

    def _definition_key(self, tool_id: str) -> str:
        return f"tool.definition.{tool_id}"

    def _scope_key(self, tool_id: str, scope_type: str, scope_id: str) -> str:
        return f"tool.scope.{tool_id}.{scope_type}.{scope_id}"

    async def _set_scope_override(
        self,
        tenant_id: str,
        tool_id: str,
        *,
        scope_type: str,
        scope_id: str,
        enabled: bool,
    ) -> None:
        override = ToolScopeOverride(
            tool_id=tool_id,
            tenant_id=tenant_id,
            scope_type=scope_type,
            scope_id=scope_id,
            enabled=enabled,
        )
        await self._persistence.set_config(
            tenant_id,
            self._scope_key(tool_id, scope_type, scope_id),
            override.model_dump(mode="json"),
        )

    async def _scope_enabled(
        self,
        tenant_id: str,
        tool_id: str,
        *,
        mailbox_id: str,
        conversation_id: str,
    ) -> bool:
        for scope_type, scope_id in [("conversation", conversation_id), ("mailbox", mailbox_id), ("global", "*")]:
            raw = await self._persistence.get_config(
                tenant_id,
                self._scope_key(tool_id, scope_type, scope_id),
            )
            if raw is None:
                continue
            override = ToolScopeOverride.model_validate(raw)
            return override.enabled
        return True

    async def _evaluate_tool_rules(
        self,
        conversation: ConversationRecord,
        definition: ToolDefinition,
    ) -> Any | None:
        if self._rules_engine is None:
            return None
        messages = await self._persistence.list_messages_by_conversation(conversation.tenant_id, conversation.id)
        latest_message: MessageRecord | None = messages[-1] if messages else None
        return await self._rules_engine.evaluate_rules(
            RuleEvaluationContext(
                tenant_id=conversation.tenant_id,
                mailbox_id=conversation.mailbox_id,
                sender=latest_message.from_address if latest_message else None,
                recipients=[*(latest_message.to if latest_message else []), *(latest_message.cc if latest_message else [])],
                subject=latest_message.subject if latest_message else conversation.subject,
                labels=conversation.labels,
                tags=list(
                    dict.fromkeys(
                        [
                            *(latest_message.tags if latest_message else []),
                            *conversation.metadata.get("tags", []),
                        ]
                    )
                ),
                active_skills=list(conversation.active_skills),
                thread_length=max(1, conversation.message_count),
                automation_mode=conversation.automation_mode,
                conversation_created_at=conversation.created_at,
                tool_name=definition.name,
            )
        )

    def _resolve_tool_mapping_overlays(
        self,
        pattern_map: dict[str, dict[str, Any]],
        tool_name: str,
    ) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for pattern, values in pattern_map.items():
            if not self._matches_any_pattern(tool_name, [pattern]):
                continue
            for key, value in values.items():
                resolved.setdefault(key, value)
        return resolved

    def _validate_arguments(self, schema: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate args against the advertised schema, repairing where safe.

        The schema we advertise to the model is strict and self-documenting, but real
        models drift — they pass extra keys or slightly-wrong types. Hard-failing on
        those derails the run, so instead we:
          - drop unknown fields when the schema forbids extras (``additionalProperties``
            false), rather than erroring;
          - coerce obvious type mismatches (e.g. "993" -> 993, scalar -> [scalar]).
        A genuinely missing *required* field still raises, since the model needs to
        supply it (returned as a FAILED outcome so it can self-correct on retry).
        Returns the repaired argument dict to use for execution.
        """
        if not schema:
            return arguments
        if schema.get("type") == "object" and not isinstance(arguments, dict):
            raise ToolValidationError("arguments must be an object")
        if not isinstance(arguments, dict):
            return arguments
        for field in schema.get("required", []):
            if field not in arguments:
                raise ToolValidationError(f"missing required argument: {field}")
        properties = schema.get("properties", {})
        additional_properties = schema.get("additionalProperties", True)
        repaired: dict[str, Any] = {}
        for key, value in arguments.items():
            if key not in properties:
                if additional_properties:
                    repaired[key] = value
                else:
                    logger.debug(
                        "Tool arg repair: ignoring unknown argument %r (valid: %s)",
                        key,
                        sorted(properties),
                    )
                continue
            repaired[key] = self._coerce_value(value, properties[key].get("type"))
        return repaired

    def _coerce_value(self, value: Any, expected_type: str | None) -> Any:
        """Best-effort repair of a value toward the schema's declared type."""
        if expected_type is None or self._value_matches_type(value, expected_type):
            return value
        try:
            if expected_type == "integer":
                if isinstance(value, bool):
                    return value
                if isinstance(value, str) and value.strip().lstrip("-").isdigit():
                    return int(value.strip())
                if isinstance(value, float) and value.is_integer():
                    return int(value)
            elif expected_type == "number":
                if isinstance(value, str):
                    return float(value.strip())
            elif expected_type == "boolean":
                if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
                    return value.strip().lower() == "true"
            elif expected_type == "array":
                if not isinstance(value, list):
                    return [value]
        except (ValueError, TypeError):
            return value
        return value

    def _value_matches_type(self, value: Any, expected_type: str) -> bool:
        if expected_type == "string":
            return isinstance(value, str)
        if expected_type == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if expected_type == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if expected_type == "boolean":
            return isinstance(value, bool)
        if expected_type == "array":
            return isinstance(value, list)
        if expected_type == "object":
            return isinstance(value, dict)
        return True

    async def _execute_tool(
        self,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> Any:
        executor = self._executors.get((definition.tenant_id, definition.name))
        if executor is None:
            raise ToolUnavailableError(f"no executor registered for {definition.name}")

        async def invoke() -> Any:
            if inspect.iscoroutinefunction(executor):
                return await executor(arguments, context)
            result = await asyncio.to_thread(executor, arguments, context)
            if inspect.isawaitable(result):
                return await result
            return result

        try:
            return await asyncio.wait_for(invoke(), timeout=definition.timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"tool {definition.name} timed out") from exc

    def _normalize_result(self, raw_result: Any) -> ToolResult:
        # Only a *genuine* envelope is unwrapped: a ToolResult, a dict marked with
        # TOOL_RESULT_ENVELOPE_MARKER, or a dict carrying exactly ToolResult's full key set
        # (a serialised ToolResult). Matching on *any* of those keys turned ordinary results
        # like {"message": "hi"} or {"data": [...], "count": 2} into invalid envelopes
        # (extra="forbid") and failed the call.
        if isinstance(raw_result, ToolResult):
            return raw_result
        if isinstance(raw_result, dict) and _is_tool_result_envelope(raw_result):
            return ToolResult.model_validate(
                {key: value for key, value in raw_result.items() if key != TOOL_RESULT_ENVELOPE_MARKER}
            )
        return ToolResult(success=True, data=raw_result)

    def _extract_result_images(self, result: ToolResult) -> tuple[ToolResult, list[str]]:
        """Pull base64 image data URLs out of ``result.data`` for model delivery.

        Returns the result with each image data URL replaced by a compact marker
        (so events/persistence stay small) plus the ordered list of original data
        URLs. Non-image results pass through untouched.
        """
        if not result.success or result.data is None:
            return result, []
        collected: list[str] = []
        compacted = self._compact_images(result.data, collected)
        if not collected:
            return result, []
        return result.model_copy(update={"data": compacted}), collected

    def _compact_images(self, node: Any, collected: list[str]) -> Any:
        if isinstance(node, str):
            match = _IMAGE_DATA_URL_RE.match(node)
            if match is None:
                return node
            collected.append(node)
            approx_bytes = (len(match.group(2).replace("\n", "").replace("\r", "")) * 3) // 4
            return (
                f"<image {match.group(1)}, ~{approx_bytes} bytes — "
                f"delivered to model as tool image #{len(collected)}>"
            )
        if isinstance(node, list):
            return [self._compact_images(item, collected) for item in node]
        if isinstance(node, dict):
            return {key: self._compact_images(value, collected) for key, value in node.items()}
        return node

    def _binary_content_from_data_urls(self, data_urls: list[str]) -> list[BinaryContent]:
        content: list[BinaryContent] = []
        for url in data_urls:
            match = _IMAGE_DATA_URL_RE.match(url)
            if match is None:
                continue
            try:
                raw = base64.b64decode(match.group(2), validate=False)
            except (binascii.Error, ValueError):
                continue
            content.append(BinaryContent(data=raw, media_type=match.group(1)))
        return content

    async def _store_large_result_if_needed(
        self, conversation: ConversationRecord, result: ToolResult, *, tool_name: str | None = None
    ) -> ToolResult:
        # Structured results the UI consumes directly (the search results pane reads
        # `results` off the tool.call_completed event) must never be swapped for a
        # string preview — that left the pane on "No matches yet" while the agent
        # summarised hits it could see. The search service already bounds its own size.
        if tool_name and tool_name in STRUCTURED_RESULT_TOOLS:
            return result
        payload = json.dumps(result.data, sort_keys=True, default=str).encode("utf-8") if result.data is not None else b""
        limit = DOCUMENT_RESULT_MAX_BYTES if tool_name in DOCUMENT_RESULT_TOOLS else MAX_INLINE_TOOL_RESULT_BYTES
        if len(payload) <= limit:
            return result
        artifact_id = generate_event_id()
        await self._persistence.create_artifact(
            ArtifactRecord(
                id=artifact_id,
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="tool_result",
                content={"tool_result": result.data},
            )
        )
        # The model gets a short, readable path to the whole result (pretty-printed so
        # file.read can page it by lines), never the artifact's id: an opaque id with no
        # tool that reads it sent agents guessing at file.read and attachment tools.
        pretty = json.dumps(result.data, indent=2, sort_keys=True, default=str)
        path = await self._write_result_file(conversation, tool_name or "tool", pretty)
        # A long multi-line text field (program.get's `text`, a rendered document) is one line in
        # JSON; save it on its own too so it reads by its real lines.
        texts: dict[str, str] = {}
        if isinstance(result.data, dict):
            for key, value in sorted(result.data.items()):
                if isinstance(value, str) and "\n" in value and len(value) > 2000:
                    stem = path.rsplit(".json", 1)[0]
                    texts[key] = await self._write_result_file(
                        conversation, tool_name or "tool", value, path=f"{stem}.{key}.md", mime_type="text/markdown"
                    )
        # About half the cap: escaping newlines and quotes grows the text when it is sent.
        preview = pretty[: MAX_INLINE_TOOL_RESULT_BYTES // 2]
        preview = preview[: preview.rfind("\n") + 1] or preview
        lines = pretty.count("\n") + 1
        return result.model_copy(
            update={
                "data": {
                    "preview": preview,
                    "full_result": path,
                    **({"text_fields": texts} if texts else {}),
                    "size_bytes": len(pretty.encode("utf-8")),
                    "lines": lines,
                    "how_to_read": (
                        f"The result was too long to show whole; the preview above is its start. "
                        f"Read the rest with file.read(ref='{path}', lines='1-200'), then the "
                        "`next_lines` range it returns."
                        + (
                            " Long text fields are saved on their own, readable line by line: "
                            + ", ".join(f"{key} -> {ref}" for key, ref in texts.items())
                            + "."
                            if texts
                            else ""
                        )
                    ),
                },
                "artifact_id": artifact_id,
                "truncated": True,
            }
        )

    async def _write_result_file(
        self,
        conversation: ConversationRecord,
        tool_name: str,
        text: str,
        *,
        path: str | None = None,
        mime_type: str = "application/json",
    ) -> str:
        """Save an oversized tool result as /workspace/results/<tool>-<n>.json (or at ``path``)
        and return the path."""
        from automailic.domain import FileRecord  # noqa: PLC0415

        if path is None:
            prefix = "/workspace/results/"
            stem = re.sub(r"[^a-z0-9._-]+", "-", tool_name.lower()).strip("-") or "tool"
            existing = await self._persistence.list_files_by_conversation(conversation.tenant_id, conversation.id)
            taken = {getattr(record, "path", "") for record in existing}
            number = 1 + sum(
                1 for known in taken if known.startswith(f"{prefix}{stem}-") and known.endswith(".json")
            )
            path = f"{prefix}{stem}-{number}.json"
            while path in taken:
                number += 1
                path = f"{prefix}{stem}-{number}.json"
        data = text.encode("utf-8")
        await self._persistence.create_file(
            FileRecord(
                id=generate_event_id(),
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                path=path,
                version=1,
                blob_ref=await self._persistence.put_blob(conversation.tenant_id, data),
                filename=path.rsplit("/", 1)[-1],
                mime_type=mime_type,
                size_bytes=len(data),
                kind="generated",
                state="current",
                provenance={"tool_result": tool_name},
            )
        )
        return path

    def _email_metadata(self, message: MessageRecord | None) -> dict[str, Any] | None:
        """The inbound email object exposed to tool executors (US-ER-F01/F03)."""
        if message is None:
            return None
        return {
            "message_id": message.message_id,
            "conversation_id": message.conversation_id,
            "from_address": message.from_address,
            "to": list(message.to),
            "cc": list(message.cc),
            "subject": message.subject,
            "date": message.date.isoformat(),
            "in_reply_to": message.in_reply_to,
            "snippet": message.snippet,
            "headers": dict(message.headers),
        }

    def _matches_any_pattern(self, value: str, patterns: list[str]) -> bool:
        if not patterns:
            return False
        return any(fnmatch.fnmatch(value, pattern) for pattern in patterns)

    async def _resolve_conversation(self, conversation_id: str) -> ConversationRecord:
        for tenant in await self._persistence.list_tenants():
            try:
                return await self._persistence.get_conversation(tenant.id, conversation_id)
            except PersistenceNotFoundError:
                continue
        raise PersistenceNotFoundError("Conversation")

    async def _build_approval_preview(
        self,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ApprovalPreview | None:
        """Run the tool's ``approval_preview`` hook, if any.

        ``ToolValidationError`` propagates (the call can't run as proposed); any other
        failure degrades to "no preview" — the reviewer still sees the raw arguments.
        """
        hook = definition.approval_preview
        if hook is None:
            # file inputs: a gated call that sends conversation files gets a generic preview.
            return _file_input_approval_preview(
                definition, arguments, context.metadata.get("file_inputs"), context.metadata.get("file_send")
            )
        try:
            result = hook(dict(arguments), context)
            if inspect.isawaitable(result):
                result = await result
        except ToolValidationError:
            raise
        except Exception:  # noqa: BLE001 - a preview failure must never block the approval itself
            logger.warning("approval preview for %s failed", definition.name, exc_info=True)
            return None
        if result is None or isinstance(result, ApprovalPreview):
            return result
        return ApprovalPreview.model_validate(result)

    @staticmethod
    def _approval_preview_fits(preview: dict[str, Any], arguments: dict[str, Any]) -> bool:
        """A preview rides on ``tool.call_blocked`` next to the arguments; both must fit."""
        try:
            preview_bytes = len(json.dumps(preview, sort_keys=True, default=str).encode("utf-8"))
            argument_bytes = len(json.dumps(arguments, sort_keys=True, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            return False
        return preview_bytes <= MAX_APPROVAL_PREVIEW_BYTES and preview_bytes + argument_bytes <= 60 * 1024

    # --- file inputs (see the module-level "file inputs" section) ------------------------

    def set_file_input_resolver(self, resolver: FileInputResolver | None) -> None:
        """Install how ``{"file_ref"}`` tool inputs resolve to exact bytes (the file tools do)."""
        self._file_input_resolver = resolver

    # --- file send policy (see the module-level "file send policy" section) --------------

    def set_file_send_policy_resolver(self, resolver: FileSendPolicyResolver | None) -> None:
        """Install where outside tools' file policies are read from (setup/file_policy.py)."""
        self._file_send_policy_resolver = resolver

    # --- policy checks (see the module-level "policy checks" section) --------------------

    def set_policy_check_runner(self, runner: PolicyCheckRunner | None) -> None:
        """Install how a policy ``check`` is asked of the decision model (bootstrap does)."""
        self._policy_check_runner = runner

    async def _run_policy_checks(
        self,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        checks: list[Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Ask each check about the action this call will take. Returns (every result, the
        first one not met — or None when all hold). A check that cannot run is not met."""
        preview: dict[str, Any] | None = None
        if definition.approval_preview is not None:
            try:
                approval = await self._build_approval_preview(definition, arguments, context)
                preview = approval.preview if approval is not None else None
            except Exception:  # noqa: BLE001 - fall back to the raw arguments
                preview = None
        text = policy_check_text(definition.name, arguments, preview)
        results: list[dict[str, Any]] = []
        for check in checks:
            probability: float | None = None
            if self._policy_check_runner is not None:
                try:
                    probability = await self._policy_check_runner(context.tenant_id, check.statement, text)
                except Exception:  # noqa: BLE001 - a check that cannot run holds the call (fail closed)
                    logger.warning("policy check for %s could not run", definition.name, exc_info=True)
                    probability = None
            needed = check.min_confidence
            result: dict[str, Any] = {
                "tool": check.tool,
                "check": check.statement,
                "min_confidence": needed,
                "probability": probability,
                "met": probability is not None and probability >= needed,
            }
            if probability is None:
                result["reason"] = f"check could not run (no decision model answered): {check.statement}"
            elif not result["met"]:
                result["reason"] = (
                    f"check not met ({round(probability * 100)}% sure, needs {round(needed * 100)}%): {check.statement}"
                )
            results.append(result)
            if not result["met"]:
                return results, result
        return results, None

    async def file_send_policy(self, tenant_id: str, definition: ToolDefinition) -> FileSendPolicy:
        """The explicit operator decisions about files for one outside tool (the approval gate
        and the Connections screen). Unreadable or not installed → nothing allowed (ask)."""
        resolver = self._file_send_policy_resolver
        if resolver is None:
            return FileSendPolicy()
        try:
            policy = await resolver(tenant_id, definition)
        except Exception:  # noqa: BLE001 - an unreadable policy asks (fail closed)
            logger.warning("file send policy for %s/%s unreadable; asking", tenant_id, definition.name, exc_info=True)
            return FileSendPolicy()
        return policy if isinstance(policy, FileSendPolicy) else FileSendPolicy()

    def _set_aside_file_inputs(
        self, definition: ToolDefinition, arguments: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[FileInputPosition, dict[str, Any]]]:
        """Swap each ``{"file_ref"}`` at a file-capable parameter for a placeholder so the
        other arguments validate normally; returns the refs by position (canonical form)."""
        paths = file_input_paths(definition.parameters)
        if not paths or not isinstance(arguments, dict):
            return arguments, {}
        working = arguments
        refs: dict[FileInputPosition, dict[str, Any]] = {}
        for position, value, label in _file_input_values(arguments, paths):
            ref = _as_file_ref(value, label)
            if ref is None:
                continue
            refs[position] = ref
            working = _with_file_input(working, position, _FILE_INPUT_PLACEHOLDER)
        return working, refs

    @staticmethod
    def _restore_file_inputs(
        arguments: dict[str, Any], refs: dict[FileInputPosition, dict[str, Any]]
    ) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            return arguments
        for position, ref in refs.items():
            arguments = _with_file_input(arguments, position, ref)
        return arguments

    async def _resolve_file_input(self, context: ToolExecutionContext, ref: dict[str, Any]) -> ResolvedFileInput:
        resolver = self._file_input_resolver
        if resolver is None:
            raise ToolValidationError('file inputs ({"file_ref": …}) are not available in this runtime')
        return await resolver(context, dict(ref))

    async def _pin_file_inputs(
        self,
        arguments: dict[str, Any],
        refs: dict[FileInputPosition, dict[str, Any]],
        context: ToolExecutionContext,
        *,
        defer_errors: bool,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[tuple[Any, Any, Any], bytes]]:
        """Pin each ref to ``{"file_ref", "version"?, "sha256"}``. Returns the pinned
        arguments, preview entries ``{"argument", "chip"}`` and the resolved bytes by pin.

        ``defer_errors`` (an approved resume): keep an existing pin as-is and leave any
        failure to execution, where it is re-verified and recorded as a failed call.
        """
        entries: list[dict[str, Any]] = []
        cache: dict[tuple[Any, Any, Any], bytes] = {}
        for position, ref in refs.items():
            if defer_errors and ref.get("sha256"):
                continue
            try:
                resolved = await self._resolve_file_input(context, ref)
            except ToolValidationError:
                if defer_errors:
                    continue
                raise
            arguments = _with_file_input(arguments, position, dict(resolved.pin))
            entries.append({"argument": _position_label(position), "chip": dict(resolved.chip)})
            cache[_file_pin_key(resolved.pin)] = resolved.data
        return arguments, entries, cache

    async def _materialize_file_inputs(
        self,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        cache: dict[tuple[Any, Any, Any], bytes],
    ) -> tuple[dict[str, Any], list[str]]:
        """The executor's copy of the arguments: every file ref → base64 of its pinned bytes
        (version + sha256 re-verified unless resolved moments ago in this same call)."""
        execution = arguments
        payloads: list[str] = []
        for position, value, label in _file_input_values(arguments, file_input_paths(definition.parameters)):
            if not isinstance(value, dict):
                continue
            ref = _as_file_ref(value, label)
            if ref is None:
                continue
            data = cache.get(_file_pin_key(ref)) if ref.get("sha256") else None
            if data is None:
                data = (await self._resolve_file_input(context, ref)).data
            encoded = base64.b64encode(data).decode("ascii")
            execution = _with_file_input(execution, position, encoded)
            payloads.append(encoded)
        return execution, payloads


def _document_for_model(data: dict[str, Any]) -> str:
    """A document tool's result as the model reads it: a few status lines, then the document
    itself with real line breaks (a JSON string would show every newline as an escape)."""
    lines: list[str] = []
    for key in ("scope", "title"):
        if data.get(key):
            lines.append(f"{key}: {data[key]}")
    if "can_edit" in data:
        lines.append(f"can_edit: {'yes' if data.get('can_edit') else 'no'}")
    for key in ("errors", "warnings"):
        values = data.get(key) or []
        lines.append(f"{key}: " + ("; ".join(str(value) for value in values) if values else "none"))
    programs = data.get("programs") or []
    if programs:
        described = [
            f"{entry.get('scope')} ({entry.get('step_count', 0)} steps)" for entry in programs if isinstance(entry, dict)
        ]
        lines.append("programs: " + ", ".join(described))
    return "\n".join(lines) + "\n\n" + str(data["text"])
