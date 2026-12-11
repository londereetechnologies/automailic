"""Pydantic-AI model runners (the LLM call boundary for the agent runtime)."""

from __future__ import annotations

import os

from urllib.parse import urlparse

import logging
import time

from automailic.classifier import ClassifySpec, classifier_instructions, classifier_output_model, output_to_tags
from automailic.domain import ConversationRecord
from automailic.message_digest import DIGEST_SYSTEM_PROMPT, MessageDigest
from automailic.model_inputs import ANTHROPIC_FAMILY, ModelFamily, OPENAI_FAMILY, render_user_prompt
from automailic.persistence.base import AsyncPersistenceDriver
from automailic.prompt_assembly import PromptAssemblyResult
from automailic.runtime_bootstrap import AGENT_RUNTIME_CONFIG_KEY, AgentRuntimeBootstrapConfig, AgentRuntimeProvider
from automailic.tool_framework import ToolApprovalPendingError, ToolDefinition, ToolRegistry, ToolsetChangedError, provider_safe_tool_name
from pydantic_ai import Agent, capture_run_messages
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.tool_manager import ToolManager
from typing import Any, AsyncIterator
import dataclasses
from pydantic_ai.capabilities import AbstractCapability
from automailic.agent_runtime.models import AgentModelResponse, DRAFT_EDIT_SELECTION_SYSTEM, DRAFT_EDIT_SYSTEM, DraftEditResult


def _finish_parallel_calls():
    """Let every tool call in a turn finish before the turn can end.

    A call that ends the turn early — skills.activate (ToolsetChangedError) or one that
    waits for approval (ToolApprovalPendingError) — made pydantic-ai cancel the calls
    running beside it: their work was lost, their timeline cards stayed "running" forever,
    and a side-effecting one was left half-done. This mode still runs them in parallel but
    raises only once all have returned, so each records its result (the next turn reads it
    from the event log)."""
    return ToolManager.parallel_execution_mode("parallel_ordered_events")


@dataclasses.dataclass
class _ForceFirstToolChoice(AbstractCapability):
    """Force the model to call exactly ``tool_name`` on the FIRST model request of a run,
    then revert to normal tool choice so it can read the result and answer.

    Used to make the inbox-search agent's opening turn a guaranteed ``search.query`` call —
    with the model's OWN crafted arguments — instead of letting it open with "would you like
    me to search?". pydantic-ai forbids a *static* required/list ``tool_choice`` (it would
    force a tool call on every step and the run could never produce a final answer);
    adjusting ``tool_choice`` per-step from this hook is the sanctioned way to force only the
    first step. A fresh instance per run fires exactly once (its first request)."""

    tool_name: str

    def __post_init__(self) -> None:
        self._fired = False

    async def before_model_request(self, ctx, request_context):  # noqa: ANN001 (pydantic-ai types)
        if getattr(self, "_fired", False):
            return request_context
        self._fired = True
        settings = dict(request_context.model_settings or {})
        settings["tool_choice"] = [self.tool_name]
        return dataclasses.replace(request_context, model_settings=settings)


# Output budget for one agent model response. Unset, the provider's default applies (4096
# for Anthropic through pydantic-ai), which a turn that rewrites a program step by step
# (reasoning plus a long tool call) runs out of before it writes anything.
AGENT_MAX_TOKENS_ENV = "AUTOMAILIC_AGENT_MAX_TOKENS"
DEFAULT_AGENT_MAX_TOKENS = 16_000


# Admin mode (an operator-approved config session: rewriting programs, skills, settings)
# gets a much larger budget. The Anthropic SDK refuses a non-streaming request whose
# max_tokens implies more than ten minutes unless a timeout is passed, so one goes with it.
ADMIN_MAX_TOKENS = 128_000
ADMIN_REQUEST_TIMEOUT_SECONDS = 60 * 60


def agent_max_output_tokens() -> int:
    raw = os.environ.get(AGENT_MAX_TOKENS_ENV, "").strip()
    try:
        return max(1024, int(raw)) if raw else DEFAULT_AGENT_MAX_TOKENS
    except ValueError:
        return DEFAULT_AGENT_MAX_TOKENS


@dataclasses.dataclass
class _OutputBudget(AbstractCapability):
    """Before every model request, size the output budget to the conversation's mode: the
    default, or ADMIN_MAX_TOKENS while admin (or audit) mode is on. Checked per request
    because admin.enter switches it on partway through a run."""

    persistence: Any
    tenant_id: str
    conversation_id: str

    async def before_model_request(self, ctx, request_context):  # noqa: ANN001 (pydantic-ai types)
        from automailic.tool_framework import conversation_admin_mode_active  # noqa: PLC0415

        admin = False
        try:
            conversation = await self.persistence.get_conversation(self.tenant_id, self.conversation_id)
            admin = conversation_admin_mode_active(conversation)
        except Exception:  # noqa: BLE001 - an unreadable conversation keeps the default budget
            admin = False
        settings = dict(request_context.model_settings or {})
        if admin:
            settings["max_tokens"] = ADMIN_MAX_TOKENS
            settings.setdefault("timeout", ADMIN_REQUEST_TIMEOUT_SECONDS)
        else:
            settings["max_tokens"] = agent_max_output_tokens()
        return dataclasses.replace(request_context, model_settings=settings)


def _run_caps(tool_registry: Any, conversation: Any, force_tool: str | None) -> list[AbstractCapability]:
    caps: list[AbstractCapability] = list(_force_tool_caps(force_tool) or [])
    persistence = getattr(tool_registry, "_persistence", None)
    if persistence is not None and conversation is not None:
        caps.append(_OutputBudget(persistence, conversation.tenant_id, conversation.id))
    return caps


def _captured_usage(messages: list[Any], start: int) -> tuple[int, int]:
    """(input, output) tokens of the model responses a run added to a ``capture_run_messages``
    list after index ``start``. A run that ends in ``ToolApprovalPendingError`` or
    ``ToolsetChangedError`` raises out of ``agent.run`` and never yields ``result.usage``, so
    this is how its model requests are still counted. Only messages appended after entry
    count: when the capture context is an outer run's (a nested run dispatched inline from a
    tool), pydantic-ai gives this run a fresh list and nothing is appended here."""
    input_tokens = output_tokens = 0
    for message in messages[start:]:
        if isinstance(message, ModelResponse):
            usage = message.usage
            input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
            output_tokens += int(getattr(usage, "output_tokens", 0) or 0)
    return input_tokens, output_tokens


def _force_tool_caps(force_tool: str | None) -> list[AbstractCapability] | None:
    """pydantic-ai ``capabilities`` that force ``force_tool`` on the first model request.

    Tools are advertised under a provider-safe alias (``search.query`` → ``search_query``,
    see ``tool_framework._provider_safe_tool_name``); ``tool_choice`` must name that alias
    or the provider rejects the request ("Invalid tool names in tool_choice").
    """
    if not force_tool:
        return None
    return [_ForceFirstToolChoice(provider_safe_tool_name(force_tool))]

# Agent / AnthropicModel / AnthropicProvider are resolved off the package at call time
# (via ``_ar``) so tests can monkeypatch them on ``automailic.agent_runtime`` — the patch
# point predates this module split. The direct imports above keep annotations resolvable.
from automailic import agent_runtime as _ar

logger = logging.getLogger(__name__)

class PydanticAIModelRunner:
    def __init__(
        self,
        model: Any,
        tool_registry: ToolRegistry,
        *,
        model_family: ModelFamily = OPENAI_FAMILY,
    ) -> None:
        self._model = model
        self._tool_registry = tool_registry
        # Model-family capability gate (§10 / WS-ER-F). Defaults to the OpenAI
        # behaviour (no image tool results); WS-ER-H flips this to the Anthropic
        # family when that provider lands.
        self._model_family = model_family

    def _resolve_model(self, model_override: str | None) -> Any:
        """Return the model to use for this run.

        When *model_override* is set and the backing model is a provider-aware
        pydantic-ai model (OpenAI or Anthropic), rebuild it with the override
        name but the same provider so the rule-assigned model is actually used.
        For models that don't expose a provider (e.g. ``TestModel`` in tests)
        the original model is returned unchanged; callers should reflect the
        requested override in the ``model_name`` field of the response.
        """
        if not model_override:
            return self._model
        if isinstance(self._model, OpenAIChatModel):
            provider = getattr(self._model, "_provider", None) or getattr(self._model, "provider", None)
            if provider is not None:
                return OpenAIChatModel(model_override, provider=provider)
        if isinstance(self._model, _ar.AnthropicModel):
            provider = getattr(self._model, "_provider", None) or getattr(self._model, "provider", None)
            if provider is not None:
                return _ar.AnthropicModel(model_override, provider=provider)
        # Fallback: model doesn't expose its provider (e.g. TestModel).
        # Return the original model unchanged; the override is still recorded
        # in the response's model_name so the event log reflects intent.
        return self._model

    async def run(
        self,
        assembly: PromptAssemblyResult,
        *,
        conversation: ConversationRecord,
        run_id: str,
        tool_definitions: list[ToolDefinition],
        model_override: str | None = None,
        force_tool: str | None = None,
    ) -> AgentModelResponse:
        # Honor a rule-assigned model_override (T02.4): if the backing model is a
        # provider-aware pydantic-ai model, _resolve_model rebuilds it with the
        # override name but the same provider. For TestModel (used in tests and the
        # in-process path without a live API key), the original model is kept and
        # the override is reflected in the response model_name only.
        #
        # WS-ER-F note on the tool-result-image indirection (§10): this in-process
        # path drives pydantic-ai's OWN agent loop (``agent.run_sync``). pydantic-ai
        # builds and sends the tool-result messages internally — our executors
        # (tool_framework._make_pydantic_ai_executor) just return result data — so
        # we cannot interpose the "see next user turn" + trailing-user-image
        # rewrite from inside this loop without forking pydantic-ai's message
        # construction. The transform is therefore implemented as a pure,
        # well-tested function — automailic.model_inputs.render_tool_result_batch,
        # parameterised by self._model_family — and is the documented seam a future
        # message-list-building runner (or the Anthropic-native path, WS-ER-H) calls
        # when it owns tool-result message construction. We deliberately do NOT
        # fake the indirection into the event log.
        effective_model = self._resolve_model(model_override)
        tools = await self._tool_registry.build_pydantic_ai_tools(
            conversation.tenant_id,
            conversation.id,
            run_id,
        )
        agent = _ar.Agent(
            effective_model,
            output_type=str,
            system_prompt=assembly.system_prompt,
            tools=tools,
            defer_model_check=True,
            model_settings={"max_tokens": agent_max_output_tokens()},
        )
        # Render timeline turns → model inputs (WS-ER-F). When the assembled
        # turns carry image ContentParts, this returns a pydantic-ai multimodal
        # list (text + BinaryContent/ImageUrl) so images actually reach the
        # model; otherwise it falls back to the flat string the runner has
        # always passed (no behaviour change for text-only conversations). The
        # tool-result-image indirection (§10) is rendered by
        # automailic.model_inputs.render_tool_result_batch — see the WS-ER-F note
        # below for why it is a separate pure transform here rather than inline.
        if assembly.turns:
            prompt: Any = render_user_prompt(assembly.turns, fallback=assembly.user_prompt or "Continue")
        else:
            prompt = assembly.user_prompt or "Continue"
        started = time.monotonic()
        # Preferred model name: override > model-reported name > str(model).
        # When a provider-aware model is rebuilt for the override, effective_model
        # already carries the right name; for TestModel fallbacks we use the
        # requested override string directly so the event log reflects intent.
        effective_model_name = model_override or str(effective_model)
        # The run's messages, so a run that stops early (approval gate, new toolset) still
        # reports the usage of the model requests it made (see _captured_usage).
        with capture_run_messages() as captured:
            captured_from = len(captured)
            try:
                # Native async run (not run_sync-in-a-thread) so the call is preemptible:
                # cancelling the awaiting task aborts the in-flight HTTP request (T02.2).
                caps = _run_caps(self._tool_registry, conversation, force_tool)
                with _finish_parallel_calls():
                    result = await agent.run(prompt, **({"capabilities": caps} if caps else {}))
            except ToolApprovalPendingError as exc:
                input_tokens, output_tokens = _captured_usage(captured, captured_from)
                return AgentModelResponse(
                    model_name=effective_model_name,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    pending_tool_outcome=exc.outcome,
                )
            except ToolsetChangedError:
                input_tokens, output_tokens = _captured_usage(captured, captured_from)
                return AgentModelResponse(
                    model_name=effective_model_name,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    toolset_changed=True,
                )
        response = result.response
        text_parts = [getattr(part, "content", "") for part in response.parts]
        usage = result.usage
        return AgentModelResponse(
            text="\n".join(part for part in text_parts if part),
            model_name=model_override or response.model_name or str(effective_model),
            input_tokens=getattr(usage, "input_tokens", 0),
            output_tokens=getattr(usage, "output_tokens", 0),
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    async def run_stream(
        self,
        assembly: PromptAssemblyResult,
        *,
        conversation: ConversationRecord,
        run_id: str,
        tool_definitions: list[ToolDefinition],
        model_override: str | None = None,
        force_tool: str | None = None,
    ) -> AsyncIterator[str | AgentModelResponse]:
        """Token-streaming variant of :meth:`run` (T02.6).

        Yields incremental text deltas as pydantic-ai produces the final response,
        then yields one terminal :class:`AgentModelResponse`. Tool calls run inside
        pydantic-ai's own loop (as in :meth:`run`); a pending approval surfaces as a
        terminal response carrying ``pending_tool_outcome`` and no deltas.
        """
        effective_model = self._resolve_model(model_override)
        tools = await self._tool_registry.build_pydantic_ai_tools(
            conversation.tenant_id,
            conversation.id,
            run_id,
        )
        agent = _ar.Agent(
            effective_model,
            output_type=str,
            system_prompt=assembly.system_prompt,
            tools=tools,
            defer_model_check=True,
            model_settings={"max_tokens": agent_max_output_tokens()},
        )
        if assembly.turns:
            prompt: Any = render_user_prompt(assembly.turns, fallback=assembly.user_prompt or "Continue")
        else:
            prompt = assembly.user_prompt or "Continue"
        started = time.monotonic()
        effective_model_name = model_override or str(effective_model)
        with capture_run_messages() as captured:  # usage of a run that stops early (see run())
            captured_from = len(captured)
            try:
                caps = _run_caps(self._tool_registry, conversation, force_tool)
                with _finish_parallel_calls():
                    async with agent.run_stream(prompt, **({"capabilities": caps} if caps else {})) as result:
                        async for delta in result.stream_text(delta=True):
                            yield delta
                        output = await result.get_output()
                        usage = result.usage
            except ToolApprovalPendingError as exc:
                input_tokens, output_tokens = _captured_usage(captured, captured_from)
                yield AgentModelResponse(
                    model_name=effective_model_name,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    pending_tool_outcome=exc.outcome,
                )
                return
            except ToolsetChangedError:
                input_tokens, output_tokens = _captured_usage(captured, captured_from)
                yield AgentModelResponse(
                    model_name=effective_model_name,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    toolset_changed=True,
                )
                return
        yield AgentModelResponse(
            text=output,
            model_name=model_override or getattr(result, "model_name", None) or str(effective_model),
            input_tokens=getattr(usage, "input_tokens", 0),
            output_tokens=getattr(usage, "output_tokens", 0),
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    async def classify(
        self,
        *,
        tenant_id: str,
        message_text: str,
        classifier: ClassifySpec,
        model_override: str | None = None,
    ) -> list[str]:
        """Forced, tool-free classification: a structured-output model call whose
        output is constrained to the classifier's tags. Returns the selected tags."""
        del tenant_id, model_override  # model is bound at construction for this in-process runner
        output_model = classifier_output_model(classifier)
        agent = _ar.Agent(
            self._model,
            output_type=output_model,
            system_prompt=classifier_instructions(classifier),
            defer_model_check=True,
        )
        result = await agent.run(message_text)
        return output_to_tags(classifier, result.output)

    async def edit_draft(
        self,
        *,
        tenant_id: str,
        instruction: str,
        subject: str,
        body_html: str,
        scope: str = "body",
    ) -> DraftEditResult:
        """One-shot, tool-free AI edit of a compose draft (T07.E2): rewrite the subject
        and body per an instruction. No conversation, no events — the draft-scoped agent.
        ``scope='selection'`` edits a selected snippet and returns only that snippet."""
        del tenant_id  # model is bound at construction for this in-process runner
        selection = scope == "selection"
        agent = _ar.Agent(
            self._model,
            output_type=DraftEditResult,
            system_prompt=DRAFT_EDIT_SELECTION_SYSTEM if selection else DRAFT_EDIT_SYSTEM,
            defer_model_check=True,
        )
        if selection:
            prompt = (
                f"Instruction:\n{instruction}\n\n"
                f"Selected snippet (HTML):\n{body_html or '(empty)'}"
            )
        else:
            prompt = (
                f"Instruction:\n{instruction}\n\n"
                f"Current subject:\n{subject or '(none)'}\n\n"
                f"Current body (HTML):\n{body_html or '(empty)'}"
            )
        result = await agent.run(prompt)
        return result.output

    async def summarize_message(self, *, tenant_id: str, prompt: str) -> MessageDigest:
        """One-shot, tool-free digest of an email (``message_digest.py``): a summary and a
        brief. The email is passed as data; the output is only those two strings."""
        del tenant_id  # model is bound at construction for this in-process runner
        agent = _ar.Agent(
            self._model,
            output_type=MessageDigest,
            system_prompt=DIGEST_SYSTEM_PROMPT,
            defer_model_check=True,
        )
        result = await agent.run(prompt)
        return result.output


def _is_anthropic_endpoint(base_url: str | None) -> bool:
    """True for Anthropic's own API host (with or without the ``/v1`` compat suffix)."""
    if not base_url:
        return False
    host = urlparse(base_url.strip()).netloc.lower().split("@")[-1].split(":")[0]
    return host == "api.anthropic.com" or host.endswith(".anthropic.com")


class ConfiguredPydanticAIModelRunner:
    def __init__(self, persistence: AsyncPersistenceDriver, tool_registry: ToolRegistry) -> None:
        self._persistence = persistence
        self._tool_registry = tool_registry

    async def run(
        self,
        assembly: PromptAssemblyResult,
        *,
        conversation: ConversationRecord,
        run_id: str,
        tool_definitions: list[ToolDefinition],
        model_override: str | None = None,
        force_tool: str | None = None,
    ) -> AgentModelResponse:
        model, family = await self._build_model(conversation.tenant_id, model_override=model_override)
        return await PydanticAIModelRunner(model, self._tool_registry, model_family=family).run(
            assembly,
            conversation=conversation,
            run_id=run_id,
            tool_definitions=tool_definitions,
            force_tool=force_tool,
        )

    async def classify(
        self,
        *,
        tenant_id: str,
        message_text: str,
        classifier: ClassifySpec,
        model_override: str | None = None,
    ) -> list[str]:
        model, family = await self._build_model(tenant_id, model_override=model_override)
        return await PydanticAIModelRunner(model, self._tool_registry, model_family=family).classify(
            tenant_id=tenant_id, message_text=message_text, classifier=classifier
        )

    async def edit_draft(
        self,
        *,
        tenant_id: str,
        instruction: str,
        subject: str,
        body_html: str,
        scope: str = "body",
    ) -> DraftEditResult:
        model, family = await self._build_model(tenant_id)
        return await PydanticAIModelRunner(model, self._tool_registry, model_family=family).edit_draft(
            tenant_id=tenant_id, instruction=instruction, subject=subject, body_html=body_html, scope=scope
        )

    async def summarize_message(self, *, tenant_id: str, prompt: str) -> MessageDigest:
        model, family = await self._build_model(tenant_id)
        return await PydanticAIModelRunner(model, self._tool_registry, model_family=family).summarize_message(
            tenant_id=tenant_id, prompt=prompt
        )

    async def _build_model(
        self, tenant_id: str, *, model_override: str | None = None
    ) -> tuple[OpenAIChatModel | AnthropicModel, ModelFamily]:
        raw_definition = await self._persistence.get_config(tenant_id, AGENT_RUNTIME_CONFIG_KEY)
        if raw_definition is None:
            raise RuntimeError("Agent runtime bootstrap is not configured for this tenant")
        definition = AgentRuntimeBootstrapConfig.model_validate(raw_definition)
        raw_secret = await self._persistence.get_config(tenant_id, definition.secret_ref)
        api_key = raw_secret.strip() if isinstance(raw_secret, str) else ""
        if not definition.enabled:
            raise RuntimeError("Agent runtime bootstrap is disabled for this tenant")
        if not api_key:
            raise RuntimeError("Agent runtime API key is not configured for this tenant")
        if definition.provider == AgentRuntimeProvider.OPENAI_COMPATIBLE and _is_anthropic_endpoint(
            definition.base_url
        ):
            # The setup wizard stores Anthropic as "openai_compatible" pointed at
            # api.anthropic.com/v1 (the compat shim). Talk the native Messages API
            # instead: it is the first-class path (prompt caching, image tool
            # results, thinking) and the compat shim is strictly a subset of it.
            native_provider = _ar.AnthropicProvider(api_key=api_key)
            native_model = _ar.AnthropicModel(model_override or definition.model, provider=native_provider)
            return native_model, ANTHROPIC_FAMILY
        if definition.provider == AgentRuntimeProvider.OPENAI_COMPATIBLE:
            provider = OpenAIProvider(base_url=definition.base_url, api_key=api_key)
            # A rule may dynamically assign a cheaper/more expensive model per run
            # (RuleEffects.assign_model); fall back to the configured default.
            # The OpenAI-compatible family does NOT support image tool results
            # (§10); the ANTHROPIC branch below maps to a family with
            # supports_image_tool_results=True so images travel in tool results
            # directly (WS-ER-H).
            model = OpenAIChatModel(model_override or definition.model, provider=provider)
            return model, OPENAI_FAMILY
        if definition.provider == AgentRuntimeProvider.ANTHROPIC:
            provider_anthropic = _ar.AnthropicProvider(api_key=api_key)
            # Honor a rule-assigned model override (RuleEffects.assign_model) the
            # same way the OpenAI branch does; fall back to the configured default.
            model_anthropic = _ar.AnthropicModel(model_override or definition.model, provider=provider_anthropic)
            return model_anthropic, ANTHROPIC_FAMILY
        raise RuntimeError(f"Unsupported agent runtime provider {definition.provider!r}")
