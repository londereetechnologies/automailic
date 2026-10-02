"""ExecutionMixin for AgentRuntime."""

from __future__ import annotations

import logging
import asyncio

from automailic.conversation_manager import WakeTrigger
from automailic.domain import AgentRunRecord, ConversationRecord, SEARCH_TOOL_NAMES, is_search_conversation
from automailic.events import AgentReasoningPayload, AgentResponsePayload, Event, EventSource, EventType, SystemNotePayload, create_event
from automailic.rules import RuleEvaluationResult
from automailic.tool_framework import ToolInvocationStatus
from automailic.agent_runtime.models import AgentExecutionResult

logger = logging.getLogger(__name__)

class ExecutionMixin:
    async def _execute_run(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        run: AgentRunRecord,
        trigger: WakeTrigger,
        trigger_event: Event,
        *,
        lock_holder: str,
        rule_evaluation: RuleEvaluationResult | None = None,
        latest_message_id: str | None = None,
    ) -> AgentExecutionResult:
        current_run = run
        turns = int(current_run.stats.get("turns", 0))
        latest_text: str | None = None
        if rule_evaluation is None and latest_message_id is None:
            rule_evaluation, latest_message_id = await self._evaluate_runtime_rules(conversation)
        assigned_model = (
            rule_evaluation.merged_effects.assign_model if rule_evaluation is not None else None
        )
        if current_run.metadata.get("pending_tool_call") and trigger == WakeTrigger.APPROVAL_RESOLVED:
            pending_outcome = await self._resume_pending_tool(current_run, trigger_event)
            current_run = await self._update_run_after_tool(current_run, pending_outcome)
            if pending_outcome.status == ToolInvocationStatus.PENDING_APPROVAL:
                return await self._pause_for_approval(conversation, current_run, pending_outcome, turns)
            # T02.3: dispatch any sibling tool calls that were deferred when the
            # approval gate fired mid-turn.  We clear the list as we go so a
            # second pause inside the deferred batch persists only its own tail.
            deferred = list(current_run.metadata.get("deferred_tool_calls", []))
            if deferred:
                cleared_meta = {**current_run.metadata}
                cleared_meta.pop("deferred_tool_calls", None)
                current_run = await self._persistence.update_agent_run(
                    current_run.tenant_id, current_run.id, {"metadata": cleared_meta}
                )
                for d_idx, deferred_call in enumerate(deferred):
                    d_outcome = await self._tool_registry.invoke_tool(
                        conversation.id,
                        current_run.id,
                        deferred_call["tool_name"],
                        deferred_call.get("arguments", {}),
                        call_id=deferred_call.get("call_id"),
                    )
                    current_run = await self._update_run_after_tool(current_run, d_outcome)
                    if d_outcome.status == ToolInvocationStatus.PENDING_APPROVAL:
                        # Another call in the deferred batch needs approval; save its
                        # own tail and pause again.
                        tail = deferred[d_idx + 1 :]
                        if tail:
                            tail_meta = {**current_run.metadata, "deferred_tool_calls": tail}
                            current_run = await self._persistence.update_agent_run(
                                current_run.tenant_id, current_run.id, {"metadata": tail_meta}
                            )
                        return await self._pause_for_approval(conversation, current_run, d_outcome, turns)
            turns = int(current_run.stats.get("turns", 0))

        # A step-run tool that is itself skill-gated is unlocked inside
        # _apply_forced_rule_tool (see _ensure_forced_tool_reachable).
        conversation, current_run, waiting_result = await self._apply_forced_rule_tool(
            tenant_id,
            conversation,
            current_run,
            trigger_event,
            turns,
            rule_evaluation,
            latest_message_id=latest_message_id,
        )
        if waiting_result is not None:
            return waiting_result

        conversation = await self._apply_program_activations(tenant_id, conversation, rule_evaluation)
        conversation = await self._apply_routing_effect(
            tenant_id, conversation, current_run.id, rule_evaluation, latest_message_id=latest_message_id
        )
        conversation, rule_evaluation = await self._apply_start_global_orchestration(
            tenant_id, conversation, rule_evaluation, latest_message_id=latest_message_id
        )

        # Search agent — opening turn: the FIRST user message gets ONLY search.query and is
        # FORCED to call it (the model still authors the query args), so the search agent
        # opens with a guaranteed search instead of "would you like me to search?". Follow-up
        # messages get the full search bundle (retrieve/reveal) for RAG Q&A. Marked once per
        # conversation so later messages aren't constrained.
        search_opening = (
            is_search_conversation(conversation)
            and trigger == WakeTrigger.USER_CHAT
            and not conversation.metadata.get("search_opened")
        )
        if search_opening:
            conversation = await self._persistence.upsert_conversation(
                conversation.model_copy(
                    update={"metadata": {**conversation.metadata, "search_opened": True}}
                )
            )

        while turns < self._config.max_turns:
            # T02.2: cooperative cancellation — check between turns.
            if self._cancel_flags.pop(conversation.id, False):
                return await self._emit_cancelled_run(
                    tenant_id, conversation, current_run, trigger, latest_text, turns
                )
            if self._config.renew_lock_every_turn:
                await self._persistence.renew_lock(
                    tenant_id,
                    conversation.id,
                    holder=lock_holder,
                    ttl_ms=self._config.lock_ttl_ms,
                )
            tool_definitions = await self._tool_registry.get_tools_for_conversation(
                tenant_id, conversation.id, trigger=trigger
            )
            is_search = is_search_conversation(conversation)
            if is_search:
                # US-AIS-F05 guardrail: the ephemeral search agent loads ONLY the search
                # tools — no compose/send/mutate. A search conversation lives on the
                # privileged `__system__` mailbox, which would otherwise expose the full
                # config/admin tool surface; restrict it to the search bundle here so a
                # search can never take an outbound action. On the opening turn it is
                # narrowed further to just search.query (+ forced below) so the agent's
                # first act is a search, not chatter; follow-up turns get the full bundle
                # (retrieve/reveal) for RAG Q&A.
                allowed = {"search.query"} if (search_opening and turns == 0) else set(SEARCH_TOOL_NAMES)
                tool_definitions = [
                    definition
                    for definition in tool_definitions
                    if definition.name in allowed
                ]
            setup_status = None
            skill_catalog = None
            # The search conversation also lives on `__system__`, but it is NOT an
            # onboarding surface: injecting the config-awareness preamble + setup status
            # would steer the search agent into greeting/onboarding/config talk instead of
            # sifting messages (its one job). Skip both the setup status and the skill
            # catalog for search — it loads only the search bundle and never activates skills.
            if self._setup_service is not None and not is_search:
                mailbox = await self._persistence.get_mailbox(tenant_id, conversation.mailbox_id)
                if mailbox.settings.get("system_mailbox"):
                    status = await self._setup_service.get_status(tenant_id)
                    setup_status = status.model_dump(mode="json")
                skill_catalog = await self._build_skill_catalog(tenant_id)
            assembly = await self._prompt_assembler.assemble(
                tenant_id,
                conversation.id,
                tool_definitions=tool_definitions,
                rule_evaluation=rule_evaluation,
                context_window_tokens=self._config.context_window_tokens,
                reserved_output_tokens=self._config.reserved_output_tokens,
                setup_status=setup_status,
                skill_catalog=skill_catalog,
            )
            # Run the model turn as a cancellable task so cancel_run() can abort the
            # in-flight call immediately (T02.2). A CancelledError raised because the
            # user pressed Stop (flag set) ends the run as cancelled; any other
            # cancellation (whole-run teardown) propagates unchanged.
            turn_task = asyncio.ensure_future(
                self._run_model_turn(
                    assembly,
                    conversation=conversation,
                    run_id=current_run.id,
                    tool_definitions=tool_definitions,
                    model_override=assigned_model,
                    force_tool="search.query" if (search_opening and turns == 0) else None,
                )
            )
            self._active_turn_tasks[conversation.id] = turn_task
            try:
                response = await turn_task
            except asyncio.CancelledError:
                if self._cancel_flags.pop(conversation.id, False):
                    return await self._emit_cancelled_run(
                        tenant_id, conversation, current_run, trigger, latest_text, turns
                    )
                raise
            finally:
                self._active_turn_tasks.pop(conversation.id, None)
            current_run = await self._accumulate_usage(current_run, response)

            # T02.2: if cancellation was requested while the model was generating,
            # discard this turn's output and stop now instead of emitting it. The
            # between-turns check above only fires before the *next* turn, so a
            # single-turn run (the common chat reply) would otherwise emit its
            # response before the flag is ever read — making Stop look inert.
            if self._cancel_flags.pop(conversation.id, False):
                return await self._emit_cancelled_run(
                    tenant_id, conversation, current_run, trigger, latest_text, turns
                )

            if response.reasoning and self._config.emit_reasoning:
                await self._conversation_manager.append_event(
                    tenant_id,
                    conversation.id,
                    create_event(
                        conversation.id,
                        EventType.AGENT_REASONING,
                        EventSource(kind="agent", identity=current_run.id),
                        AgentReasoningPayload(run_id=current_run.id, reasoning=response.reasoning),
                    ),
                    dispatch_wake=False,
                )

            if response.text:
                latest_text = response.text
                await self._conversation_manager.append_event(
                    tenant_id,
                    conversation.id,
                    create_event(
                        conversation.id,
                        EventType.AGENT_RESPONSE,
                        EventSource(kind="agent", identity=current_run.id),
                        AgentResponsePayload(
                            text=response.text,
                            references=[trigger_event.id],
                            model_used=response.model_name,
                            token_usage=response.input_tokens + response.output_tokens,
                            latency_ms=response.latency_ms,
                        ),
                    ),
                    dispatch_wake=False,
                )

            if response.pending_tool_outcome is not None:
                return await self._pause_for_approval(conversation, current_run, response.pending_tool_outcome, turns)

            if not response.tool_calls and not response.toolset_changed:
                turns += 1
                current_run = await self._checkpoint(conversation, current_run, turns, state_summary="run complete")
                return await self._complete_run(conversation, current_run, trigger, latest_text, turns)
            # toolset_changed: fall through — the next iteration rebuilds the tool list
            # (and the agent) so the tools just unlocked are actually callable.

            for idx, tool_call in enumerate(response.tool_calls):
                outcome = await self._tool_registry.invoke_tool(
                    conversation.id,
                    current_run.id,
                    tool_call.tool_name,
                    tool_call.arguments,
                    call_id=tool_call.call_id,
                )
                current_run = await self._update_run_after_tool(current_run, outcome)
                if outcome.status == ToolInvocationStatus.PENDING_APPROVAL:
                    # T02.3: preserve sibling tool calls that have not yet been
                    # dispatched so they are executed after the approval resolves.
                    # We store them in run metadata alongside the pending_tool_call
                    # and dispatch them first in the APPROVAL_RESOLVED resume path.
                    remaining = response.tool_calls[idx + 1 :]
                    if remaining:
                        deferred = [
                            {
                                "tool_name": tc.tool_name,
                                "arguments": dict(tc.arguments),
                                "call_id": tc.call_id,
                            }
                            for tc in remaining
                        ]
                        meta = {**current_run.metadata, "deferred_tool_calls": deferred}
                        current_run = await self._persistence.update_agent_run(
                            current_run.tenant_id, current_run.id, {"metadata": meta}
                        )
                    return await self._pause_for_approval(conversation, current_run, outcome, turns)
                # T02.2: cooperative cancellation — check after each tool dispatch.
                if self._cancel_flags.pop(conversation.id, False):
                    return await self._emit_cancelled_run(
                        tenant_id, conversation, current_run, trigger, latest_text, turns
                    )

            turns += 1
            current_run = await self._checkpoint(
                conversation,
                current_run,
                turns,
                state_summary=f"completed turn {turns}",
            )
            # Runaway guard on the run's cumulative tokens (see AgentRuntimeConfig.max_token_budget).
            if current_run.stats.get("input_tokens", 0) + current_run.stats.get("output_tokens", 0) > self._config.max_token_budget:
                await self._conversation_manager.append_event(
                    tenant_id,
                    conversation.id,
                    create_event(
                        conversation.id,
                        EventType.SYSTEM_NOTE,
                        EventSource(kind="system", identity="agent-runtime"),
                        SystemNotePayload(
                            category="budget",
                            message=(
                                f"Stopped this run: it used more than {self._config.max_token_budget:,} tokens "
                                "(the per-run safety limit)."
                            ),
                        ),
                    ),
                    dispatch_wake=False,
                )
                return await self._complete_run(conversation, current_run, trigger, latest_text, turns)

        await self._conversation_manager.append_event(
            tenant_id,
            conversation.id,
            create_event(
                conversation.id,
                EventType.SYSTEM_NOTE,
                EventSource(kind="system", identity="agent-runtime"),
                SystemNotePayload(
                    category="turn_limit",
                    message="Run stopped after reaching the configured turn limit.",
                ),
            ),
            dispatch_wake=False,
        )
        return await self._complete_run(conversation, current_run, trigger, latest_text, turns)

