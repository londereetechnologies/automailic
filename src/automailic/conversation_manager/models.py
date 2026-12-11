"""Models and module constants for the conversation manager."""

from __future__ import annotations

import logging
import logging
import re

from automailic.domain import AutomationMode, ConversationState
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from enum import StrEnum
from pydantic import BaseModel, ConfigDict, Field

HTML_TAG_RE = re.compile(r"<[^>]+>")

logger = logging.getLogger(__name__)

# A caller-supplied async hook that fetches an attachment's bytes by attachment id
# (bound to the driver). Used to resolve ``cid:`` inline images at ingest.
AttachmentFetcher = Callable[[str], Awaitable[bytes]]

# Default ceiling for an opt-in remote inline-image fetch.
DEFAULT_REMOTE_IMAGE_MAX_BYTES = 5_000_000


class ManagerModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConversationFilters(ManagerModel):
    state: ConversationState | None = None
    mailbox_id: str | None = None
    automation_mode: AutomationMode | None = None
    has_pending_approvals: bool | None = None
    participant: str | None = None
    label: str | None = None
    last_activity_after: datetime | None = None
    last_activity_before: datetime | None = None
    limit: int | None = None
    # WS2 (US-UMT-F03): folder filter (mail only) and kind filter (mail vs chat/non-mail).
    folder: str | None = None
    kind: str | None = None  # "mail" | "chat"
    system_mailbox_id: str = "__system__"


class MailSummaryFields(ManagerModel):
    """Net-new ConversationSummary thread-grouping fields (WS0 §2 / WS2 US-UMT-F03)."""

    folder: str | None = None
    message_count: int = 0
    unread_count: int = 0
    # Count of agent responses (`chat.agent`) since the thread was last viewed —
    # the "unread agent message" signal, distinct from unread inbound mail.
    agent_unread: int = 0
    flagged: bool = False
    important: bool = False
    primary_participant: str | None = None
    snippet: str | None = None
    # The newest received message's model-written previews (message_digest.py), if any.
    summary: str | None = None
    brief: str | None = None
    # Who took the most recent turn: "mail" (inbound email), "agent" (agent reply),
    # or "user" (operator chat). Drives the read-state dot's outline color.
    last_turn: str | None = None


class InactivityPolicy(ManagerModel):
    pause_after: timedelta | None = None
    complete_after: timedelta | None = None
    archive_after: timedelta | None = None


class ConversationIngestionResult(ManagerModel):
    conversation_id: str
    created: bool = False
    deduplicated: bool = False
    # A fan-out copy of an already-seen message identity arrived in a new mailbox: we
    # attached a MailboxView (and the copy's provider ref) to the canonical
    # conversation rather than dropping it. The shared run is not re-triggered.
    view_added: bool = False
    state_changed: bool = False
    wake_requested: bool = False
    matched_rules: list[str] = Field(default_factory=list)


class WakeTrigger(StrEnum):
    NEW_EMAIL = "message_received"
    USER_VIEW = "user_view"
    USER_CHAT = "user_chat"
    BUTTON = "button"
    APPROVAL_RESOLVED = "approval_resolved"
    SECURE_INPUT_PROVIDED = "secure_input_provided"
    MAILBOX_CONNECTED = "mailbox_connected"
    RULE_FORCED = "rule_forced"
    MANUAL_INVOKE = "manual_invoke"
    # A task delegated to a local Claude Code finished or failed (docs/claude-code-bridge.md).
    # Automated, like NEW_EMAIL — deliberately NOT in USER_INITIATED_WAKE_TRIGGERS.
    BRIDGE_TASK = "bridge_task"
    # --- mcp oauth --- A hosted MCP server sign-in completed out-of-band in the browser
    # (docs/mcp-oauth.md). Like MAILBOX_CONNECTED: automated, NOT user-initiated.
    MCP_OAUTH_CONNECTED = "mcp_oauth_connected"
    # --- end mcp oauth ---


# Triggers where a human is acting in the conversation right now — a chat message, a view,
# a button, a manual invoke, or the continuation of one of those after an approval / secure
# input was supplied. The complement (NEW_EMAIL, RULE_FORCED, MAILBOX_CONNECTED) is an
# automated wake with no human at the keyboard. The admin-mode handoff is offered ONLY on
# user-initiated turns: you never escalate a conversation into configuration mode off the
# back of an inbound email or a forced rule pass.
USER_INITIATED_WAKE_TRIGGERS: frozenset[WakeTrigger] = frozenset(
    {
        WakeTrigger.USER_VIEW,
        WakeTrigger.USER_CHAT,
        WakeTrigger.BUTTON,
        WakeTrigger.MANUAL_INVOKE,
        WakeTrigger.APPROVAL_RESOLVED,
        WakeTrigger.SECURE_INPUT_PROVIDED,
    }
)
