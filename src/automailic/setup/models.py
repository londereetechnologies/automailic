"""Pydantic models and module constants for the setup/config tooling."""

from __future__ import annotations

import logging
import re

from automailic.domain import utc_now
from automailic.prompt_assembly import PromptTemplateType
from automailic.rules import RuleDefinition
from automailic.runtime_bootstrap import AgentRuntimeBootstrapSummary
from automailic.tool_framework import ToolCategory
from datetime import datetime
from enum import StrEnum
from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Any, Literal

logger = logging.getLogger(__name__)

SENSITIVE_FIELD_RE = re.compile(
    r"(^|[_-])(password|secret|token|api[_-]?key|private[_-]?key|client[_-]?secret|refresh[_-]?token|access[_-]?token)([_-]|$)",
    re.IGNORECASE,
)

# Config/setup tools normally get ADMIN_TOOL_TAG (hidden until an admin-mode handoff in
# mail threads). These are the exceptions: tools a normal mail-thread agent must reach
# without escalating to admin mode.
#
# - skills.activate: loading a mail-action skill (Unsubscribe, Block Spam) is not a
#   configuration change, and gating it behind admin forced the agent to enter admin mode
#   just to gain ordinary mail tools.
# - rules.*: managing automation rules is a first-class agent capability, not an admin-only
#   chore. A user asking the in-thread agent to fix or add a sorting rule (e.g. "this rule
#   files to 'Junk' but my folder is 'Junk Email'") must be able to. These still surface
#   only when a skill activates them (they stay SKILL_GATED — see builtin.automation_rules),
#   so they aren't in every turn's tool list; activating the Automation Rules skill is the
#   deliberate, visible step that unlocks them. Note the rule's *scope* (GLOBAL/MAILBOX/USER)
#   still governs what the change affects — un-gating here only controls tool visibility, not
#   write authority.
MAIL_THREAD_CONFIG_TOOLS = frozenset(
    {
        "skills.activate",
        # program.*: the automation program is a first-class agent capability, not an
        # admin-only chore. Skill-gated (builtin.automation_rules) and authority-checked by
        # scope (the org program needs org_admin; your own mailbox program is yours).
        "program.get",
        "program.put",
        "program.upsert_step",
        "program.remove_step",
        "program.explain",
    }
)

# The hidden system mailbox backs non-mail (config/chat) conversations. A real
# email connection must never land on it. Kept in sync with cli.py / api/app.py.
SYSTEM_MAILBOX_ID = "__system__"
# Single-user deployments host exactly one real mailbox; this is its stable id.
PRIMARY_MAILBOX_ID = "primary"
# Config-key prefix under which each tenant's ClassifierSpec is persisted, so the
# runtime classification pass can read dependency gates and class sets.
CLASSIFIER_SPEC_PREFIX = "classifier.spec."


class SetupModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SecureInputStatus(StrEnum):
    PENDING = "pending"
    PROVIDED = "provided"


class SecureFieldSpec(SetupModel):
    name: str
    description: str
    required: bool = True

    @model_validator(mode="before")
    @classmethod
    def _accept_label(cls, data: Any) -> Any:
        """Accept ``label`` as a synonym for ``description``, and default it from the name.

        Models naturally call the form's caption a "label"; rejecting it failed the whole
        mailbox configuration over a cosmetic field.
        """
        if not isinstance(data, dict):
            return data
        data = dict(data)
        label = data.pop("label", None)
        if not data.get("description"):
            fallback = label or str(data.get("name") or "").replace("_", " ").strip().capitalize()
            if fallback:
                data["description"] = fallback
        return data


class SecureInputRequestRecord(SetupModel):
    id: str
    tenant_id: str
    field_name: str
    description: str
    target_config_key: str
    bundle_key: str | None = None
    conversation_id: str | None = None
    status: SecureInputStatus = SecureInputStatus.PENDING
    required: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    provided_at: datetime | None = None


class SecureSecretBundleDraft(SetupModel):
    id: str
    tenant_id: str
    target_config_key: str
    kind: str
    values: dict[str, Any] = Field(default_factory=dict)
    pending_fields: list[str] = Field(default_factory=list)
    conversation_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class MailboxConfigurationRequest(SetupModel):
    mailbox_id: str
    provider: str | None = None
    driver_config: dict[str, Any] = Field(default_factory=dict)
    credential_kind: str | None = None
    credential_values: dict[str, Any] = Field(default_factory=dict)
    secret_fields: list[SecureFieldSpec] = Field(default_factory=list)
    credential_ref: str | None = None


class SkillDefinition(SetupModel):
    id: str
    tenant_id: str
    name: str
    description: str | None = None
    instructions: str
    triggers: list[dict[str, Any] | str] = Field(default_factory=list)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    # Tool-name globs / MCP-server ids this skill enables when active (WS-T4, design §4.3).
    activates: list[str] = Field(default_factory=list)
    enabled: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ChangeSetStatus(StrEnum):
    DRAFT = "draft"
    COMMITTED = "committed"
    ROLLED_BACK = "rolled_back"


class SkillDraft(SetupModel):
    """A skill plus the rule that activates it (US-SDA-F02 / US-QAF-03)."""

    skill: SkillDefinition
    activation_rule: RuleDefinition | None = None


class PromptOverlayDraft(SetupModel):
    id: str
    name: str
    content: str
    type: PromptTemplateType = PromptTemplateType.TENANT_OVERLAY
    scope: dict[str, Any] = Field(default_factory=dict)


class ToolBindingDraft(SetupModel):
    tool_id: str
    scope_type: str = "global"
    scope_id: str = "*"
    enabled: bool = True


class ApprovalDefaultDraft(SetupModel):
    tool_id: str
    requires_approval: bool
    rationale: str = ""


# --- workflow bundles (setup/workflows.py) ---
class ProgramStepDraft(SetupModel):
    """One automation-program step a change-set adds, or replaces by name (program-native
    change-sets / workflows). Applied through the program compiler, like program.upsert_step."""

    name: str
    # The step body: {when, unless, do, description, enabled, dry_run, ...}.
    step: dict[str, Any]
    # 'org' | 'mailbox:<id>'; None = the proposer's own mailbox program. Propose stores the
    # resolved ref, so activation writes exactly the program that was reviewed.
    scope: str | None = None
    after: str | None = None
    before: str | None = None


# How a workflow's replies go out: each waits for the operator's approval (`replies: draft`),
# or they are sent automatically (`replies: send`).
WorkflowReplyMode = Literal["approve_each", "automatic"]
# --- end workflow bundles ---


class AutomationChangeSet(SetupModel):
    """A coordinated, reviewable bundle of config changes (US-QAF-03/05)."""

    id: str
    tenant_id: str
    name: str
    description: str | None = None
    status: ChangeSetStatus = ChangeSetStatus.DRAFT
    provenance: dict[str, Any] = Field(default_factory=dict)
    rules: list[RuleDefinition] = Field(default_factory=list)
    skills: list[SkillDraft] = Field(default_factory=list)
    prompt_overlays: list[PromptOverlayDraft] = Field(default_factory=list)
    tool_bindings: list[ToolBindingDraft] = Field(default_factory=list)
    approval_defaults: list[ApprovalDefaultDraft] = Field(default_factory=list)
    # --- workflow bundles (setup/workflows.py) ---
    # "workflow" = proposed with workflow.propose (listed by workflow.list).
    kind: Literal["change_set", "workflow"] = "change_set"
    # Plain-language bullets for the operator (shown on the go-live approval card).
    summary: list[str] = Field(default_factory=list)
    reply_mode: WorkflowReplyMode | None = None
    program_steps: list[ProgramStepDraft] = Field(default_factory=list)
    # Compiler warnings from the last propose (accepted, reported).
    warnings: list[str] = Field(default_factory=list)
    committed_at: datetime | None = None
    approved_by: str | None = None
    approval_request_id: str | None = None
    # Set while a committed workflow is paused (its steps disabled).
    paused_at: datetime | None = None
    # --- end workflow bundles ---
    created_by: str = "user"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ExampleCorpus(SetupModel):
    """A real conversation loaded into the config context for teaching (US-QAF-01)."""

    id: str
    tenant_id: str
    conversation_id: str
    subject: str
    participants: list[str] = Field(default_factory=list)
    message_count: int = 0
    event_types: list[str] = Field(default_factory=list)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    provenance: dict[str, Any] = Field(default_factory=dict)
    created_by: str = "config-agent"
    created_at: datetime = Field(default_factory=utc_now)


class RequirementsArtifact(SetupModel):
    """A structured, versioned capture of the operator's process (US-QAF-02)."""

    id: str
    tenant_id: str
    name: str
    fields: dict[str, Any] = Field(default_factory=dict)
    version: int = 1
    source: dict[str, Any] = Field(default_factory=dict)
    created_by: str = "user"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class IngestedDocument(SetupModel):
    """A document ingested into a config session as a source artifact (US-SDA-F01)."""

    id: str
    tenant_id: str
    filename: str | None = None
    mime_type: str = "text/plain"
    content: str = ""
    char_count: int = 0
    truncated: bool = False
    provenance: dict[str, Any] = Field(default_factory=dict)
    created_by: str = "config-agent"
    created_at: datetime = Field(default_factory=utc_now)


class ManagedToolManifest(SetupModel):
    id: str
    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    category: ToolCategory = ToolCategory.CUSTOM
    side_effects: bool = False
    requires_approval: bool | None = None
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    # A *custom* tool needs something to run. The only executable forms this product
    # hosts are declarative (see custom_tools.py): a ``template`` rendered over the
    # arguments, or a constant ``output``. MCP-server tools carry no body (the server
    # executes them). A custom manifest with neither is rejected at registration —
    # previously it was stored DEGRADED with no executor and could never be called.
    kind: str | None = None
    template: str | None = None
    output: Any | None = None
    output_key: str = "result"

    @property
    def has_declarative_body(self) -> bool:
        return bool(self.template) or self.output is not None


class McpTransport(StrEnum):
    STDIO = "stdio"
    HTTP = "http"  # streamable HTTP
    SSE = "sse"  # legacy HTTP+SSE
    WEBSOCKET = "websocket"


# HTTP header names that carry credentials even though SENSITIVE_FIELD_RE doesn't match
# them (it does match e.g. X-Api-Key). Their values are collected via secure input.
SENSITIVE_HEADER_NAMES = frozenset({"authorization", "proxy-authorization", "cookie"})


def is_sensitive_header(name: str) -> bool:
    return name.strip().lower() in SENSITIVE_HEADER_NAMES or bool(SENSITIVE_FIELD_RE.search(name))


class McpEnvVarSpec(SetupModel):
    value: str | None = None
    secret_ref: str | None = None
    secure_field: SecureFieldSpec | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> McpEnvVarSpec:
        provided = [self.value is not None, self.secret_ref is not None, self.secure_field is not None]
        if sum(provided) != 1:
            raise ValueError("exactly one of value, secret_ref, or secure_field must be set")
        return self


# --- mcp oauth ---
class McpAuthConfig(SetupModel):
    """How a remote (http/sse) MCP server authenticates: the MCP OAuth sign-in flow
    (docs/mcp-oauth.md). Everything is optional — endpoints and scopes are discovered from
    the server (RFC 9728 / RFC 8414) and a client is registered dynamically (RFC 7591) when
    the server allows it; set ``client_id`` (+ ``client_secret`` as a secret ref / secure
    field, never a literal) for servers that need a pre-registered app."""

    type: Literal["oauth"] = "oauth"
    client_id: str | None = None
    client_secret: McpEnvVarSpec | None = None
    scopes: list[str] = Field(default_factory=list)
    # Skip protected-resource discovery and use this authorization server (issuer URL).
    authorization_server: str | None = None
    # RFC 8707 resource indicator override (default: the canonical MCP server URL).
    resource: str | None = None

    @model_validator(mode="after")
    def _validate_auth(self) -> McpAuthConfig:
        self.scopes = list(dict.fromkeys(token for item in self.scopes for token in str(item).split() if token))
        for label, url in (("authorization_server", self.authorization_server), ("resource", self.resource)):
            if url is not None and not re.match(r"^https?://[^\s/?#]+", url):
                raise ValueError(f"auth.{label} must be an http(s) URL")
        if self.client_secret is not None and self.client_id is None:
            raise ValueError("auth.client_secret needs auth.client_id")
        return self
# --- end mcp oauth ---


class McpServerManifest(SetupModel):
    id: str
    tenant_id: str = ""
    name: str
    transport: McpTransport
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    # Working directory for a stdio server (absolute; validated by mcp_sandbox at launch).
    cwd: str | None = None
    url: str | None = None
    env: dict[str, McpEnvVarSpec] = Field(default_factory=dict)
    # Request headers for http/sse servers. Same value sources as ``env``; credentials
    # (Authorization, X-Api-Key, …) must be secret refs / secure fields, never literals.
    headers: dict[str, McpEnvVarSpec] = Field(default_factory=dict)
    tools: list[ManagedToolManifest] = Field(default_factory=list)
    enabled: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)
    # --- mcp oauth --- (http/sse only; see McpAuthConfig and docs/mcp-oauth.md)
    auth: McpAuthConfig | None = None
    # What people see instead of the id (else the server's own RFC 9728 resource_name, else
    # the prettified id — automailic.mcp_oauth.display_name_for).
    display_name: str | None = None
    # --- mcp oauth: per-user connections --- (docs/mcp-oauth.md "Per-user connections")
    # "workspace": one sign-in shared by everyone (the agency's CMS, a Figma team).
    # "per_user": each person signs in with their own account (their Drive, calendar, mail);
    # tools always act with the sign-in of the person who owns the conversation.
    connection: Literal["workspace", "per_user"] = "workspace"
    # --- end mcp oauth ---
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def _validate_transport(self) -> McpServerManifest:
        if self.transport == McpTransport.STDIO and not self.command:
            raise ValueError("command is required for stdio MCP servers")
        if self.transport in {McpTransport.HTTP, McpTransport.SSE, McpTransport.WEBSOCKET} and not self.url:
            raise ValueError("url is required for remote MCP servers")
        # --- mcp oauth ---
        if self.auth is not None and self.transport == McpTransport.STDIO:
            raise ValueError("auth (OAuth sign-in) only applies to http/sse MCP servers")
        if self.connection == "per_user" and self.transport == McpTransport.STDIO:
            raise ValueError("connection 'per_user' needs a sign-in, which only hosted (http/sse) MCP servers have")
        # --- end mcp oauth ---
        return self


class ToolRegistrationManifest(SetupModel):
    type: Literal["mcp_server", "custom"]
    server: McpServerManifest | None = None
    tool: ManagedToolManifest | None = None

    @model_validator(mode="after")
    def _validate_branch(self) -> ToolRegistrationManifest:
        if self.type == "mcp_server" and self.server is None:
            raise ValueError("server is required when type=mcp_server")
        if self.type == "custom" and self.tool is None:
            raise ValueError("tool is required when type=custom")
        return self


class SetupStatus(SetupModel):
    setup_complete: bool
    agent_runtime_bootstrap: AgentRuntimeBootstrapSummary | None = None
    mailboxes: list[dict[str, Any]] = Field(default_factory=list)
    pending_secure_inputs: list[dict[str, Any]] = Field(default_factory=list)
    skills: list[dict[str, Any]] = Field(default_factory=list)
    mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    registered_tools: list[dict[str, Any]] = Field(default_factory=list)
    # Live automation rules. Lets the config-aware agent tell whether the tenant has
    # set up any automation yet, so it can proactively offer a first useful rule (e.g.
    # the spam/scam cleanup walkthrough) once the mailbox is connected.
    rules: list[dict[str, Any]] = Field(default_factory=list)
    # The first-rule tutorial and the "setup complete" switch (setup/onboarding.py): once the
    # tutorial is completed or declined, recommend marking setup complete until it is.
    onboarding: dict[str, Any] = Field(default_factory=dict)
