"""Models, protocols, and prompt constants for the agent runtime."""

from __future__ import annotations

import logging

from automailic.conversation_manager import WakeTrigger
from automailic.domain import ConversationRecord
from automailic.prompt_assembly import PromptAssemblyResult
from automailic.tool_framework import ToolDefinition, ToolInvocationOutcome
from enum import StrEnum
from pydantic import BaseModel, ConfigDict, Field
from typing import Any, AsyncIterator, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

class RuntimeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentExecutionStatus(StrEnum):
    COMPLETED = "completed"
    WAITING_APPROVAL = "waiting_approval"
    QUEUED = "queued"
    FAILED = "failed"


class AgentToolCall(RuntimeModel):
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    call_id: str | None = None


class AgentModelResponse(RuntimeModel):
    text: str | None = None
    tool_calls: list[AgentToolCall] = Field(default_factory=list)
    model_name: str = "unknown"
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    reasoning: str | None = None
    pending_tool_outcome: ToolInvocationOutcome | None = None
    # The turn ended early because a tool changed the conversation's toolset; the outer
    # loop must run another turn with a rebuilt agent rather than complete the run.
    toolset_changed: bool = False


class AgentRuntimeConfig(RuntimeModel):
    max_turns: int = 25
    lock_ttl_ms: int = 5 * 60 * 1000
    reserved_output_tokens: int = 4_096
    # Modern models (GPT-5.x, Claude Sonnet/Opus) have 128k+ context windows. The
    # old 8k default was far too small: on a privileged config conversation the
    # system prompt (tool list + setup status + skill catalog) alone exceeded it,
    # zeroing the turn budget so the user's own messages were dropped and the agent
    # appeared to "see nothing" and re-greet. Size the budget for real models.
    context_window_tokens: int = 128_000
    # Per-run runaway/cost guard, not a context limit (context_window_tokens fits the
    # prompt). It counts the run's CUMULATIVE input + output tokens: every model request,
    # across approval pauses and resumes. Each request re-sends the whole context, so an
    # ordinary multi-step run (a quote: 10-30 requests over a 20-40k-token context) adds up
    # to 200k-600k, which the old 128k budget stopped mid-task. 1M clears that with headroom
    # (~50 requests at 20k), yet stops a looping run within ~8 requests at a full 128k
    # context and bounds what a single run can spend.
    max_token_budget: int = 1_000_000
    emit_reasoning: bool = False
    renew_lock_every_turn: bool = True
    # T02.6: when True and the model runner supports run_stream(), partial agent
    # text is published as ephemeral AGENT_RESPONSE_DELTA events to the SSE bus as
    # it generates, then coalesced into the durable AGENT_RESPONSE. Off by default
    # (stretch); enabling it has no effect for runners without streaming support.
    stream_tokens: bool = False


class AgentExecutionResult(RuntimeModel):
    status: AgentExecutionStatus
    run_id: str
    conversation_id: str
    trigger: WakeTrigger
    turns: int = 0
    final_text: str | None = None
    queued_triggers: int = 0


@runtime_checkable
class AgentModelRunner(Protocol):
    async def run(
        self,
        assembly: PromptAssemblyResult,
        *,
        conversation: ConversationRecord,
        run_id: str,
        tool_definitions: list[ToolDefinition],
        model_override: str | None = None,
    ) -> AgentModelResponse: ...


@runtime_checkable
class StreamingModelRunner(Protocol):
    """Optional capability for token-level streaming (T02.6).

    ``run_stream`` is an async generator that yields incremental text deltas
    (``str``) as the model produces them, then yields exactly one terminal
    :class:`AgentModelResponse` as its final item. The concatenation of the
    yielded deltas must equal the terminal response's ``text``.
    """

    def run_stream(
        self,
        assembly: PromptAssemblyResult,
        *,
        conversation: ConversationRecord,
        run_id: str,
        tool_definitions: list[ToolDefinition],
        model_override: str | None = None,
    ) -> AsyncIterator[str | AgentModelResponse]: ...


class DraftEditResult(BaseModel):
    """Structured output of a one-shot compose-draft edit (T07.E2)."""

    subject: str
    body_html: str


DRAFT_EDIT_SYSTEM = (
    "You edit a single email draft inside a compose window. You are given the current "
    "subject and body (HTML) and an instruction. Apply ONLY what the instruction asks and "
    "change nothing else — preserve the wording, facts, names, and the existing line and "
    "paragraph structure. Do NOT add, remove, merge, or re-wrap paragraphs, and never wrap "
    "inline text or single words in <p> or <div>. Use inline tags for formatting: span, "
    "strong, em, u, a — with a style attribute for fonts/colors/sizes, e.g. "
    "<span style=\"font-family: 'Comic Sans MS', cursive\">…</span> or "
    "<span style=\"color: #b91c1c\">…</span>. Use <p> only where the input already separated "
    "paragraphs, and <br> for a single line break. Return the full updated subject and body "
    "as clean HTML. Never invent recipients and never send the message. No commentary, "
    "explanations, or markdown code fences — return only the edited draft."
)

# Editing a user-selected snippet (not the whole body): the result must be ONLY the
# edited snippet so it can be spliced back in place.
DRAFT_EDIT_SELECTION_SYSTEM = (
    "You edit a SELECTED SNIPPET cut from an email draft. You are given the snippet's HTML "
    "and an instruction. Return ONLY the edited snippet as clean inline HTML — no greeting, "
    "no closing, no surrounding paragraphs, nothing outside the snippet, and do not wrap it "
    "in <p>. Allowed tags: span, strong, em, u, a, br. For fonts, colors, and sizes use a "
    "style attribute — e.g. <span style=\"font-family: 'Comic Sans MS', cursive\">…</span>. "
    "Apply only what the instruction asks; preserve the wording and meaning otherwise. Put "
    "the edited snippet in body_html and leave subject empty. No commentary or code fences."
)
