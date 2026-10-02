"""ToolTurnMixin for AgentRuntime."""

from __future__ import annotations

import logging

from automailic.conversation_manager import WakeTrigger
from automailic.domain import AgentRunRecord, AgentRunState, ConversationRecord, utc_now
from automailic.events import AgentCheckpointPayload, AgentResponseDeltaPayload, AgentRunCancelledPayload, AgentRunCompletedPayload, Event, EventSource, EventType, create_event, generate_event_id, get_event_bus
from automailic.prompt_assembly import PromptAssemblyResult
from automailic.tool_framework import ToolDefinition, ToolInvocationOutcome, ToolInvocationStatus
from automailic.agent_runtime.models import AgentExecutionResult, AgentExecutionStatus, AgentModelResponse, StreamingModelRunner

logger = logging.getLogger(__name__)

class ToolTurnMixin:
    async def _pause_for_approval(
        self,
        conversation: ConversationRecord,
        run: AgentRunRecord,
        outcome: ToolInvocationOutcome,
        turns: int,
    ) -> AgentExecutionResult:
        updated = await self._persistence.update_agent_run(
            conversation.tenant_id,
            run.id,
            {
                "state": AgentRunState.WAITING_APPROVAL,
                "metadata": {
                    **run.metadata,
                    "pending_tool_call": {
                        "tool_name": outcome.tool_name,
                        "call_id": outcome.call_id,
                        "approval_request_id": outcome.approval_request_id,
                        "arguments": dict(outcome.arguments),
                    },
                },
            },
        )
        await self._checkpoint(
            conversation,
            updated,
            turns,
            state_summary="awaiting approval",
        )
        return AgentExecutionResult(
            status=AgentExecutionStatus.WAITING_APPROVAL,
            run_id=run.id,
            conversation_id=conversation.id,
            trigger=WakeTrigger.APPROVAL_RESOLVED,
            turns=turns,
        )

    async def _resume_pending_tool(self, run: AgentRunRecord, trigger_event: Event) -> ToolInvocationOutcome:
        pending = dict(run.metadata.get("pending_tool_call", {}))
        tool_name = pending["tool_name"]
        approval_request_id = pending.get("approval_request_id")
        # Defensive guard (belt-and-suspenders to _prepare_run's id-matched selection):
        # never let one approval drive a different approval's parked tool. If the
        # resolved request_id doesn't match the call this run parked on, fail loudly
        # rather than firing the wrong side-effecting tool with the wrong grant.
        resolved_request_id = self._approval_event_request_id(trigger_event)
        if (
            approval_request_id is not None
            and resolved_request_id is not None
            and resolved_request_id != approval_request_id
        ):
            raise RuntimeError(
                "approval resume mismatch: run "
                f"{run.id} parked on approval {approval_request_id} but a resolution for "
                f"{resolved_request_id} was delivered — refusing to fire {tool_name}"
            )
        if trigger_event.type == EventType.APPROVAL_DENIED:
            return ToolInvocationOutcome(
                status=ToolInvocationStatus.COMPLETED,
                tool_name=tool_name,
                call_id=pending.get("call_id", generate_event_id()),
                result=None,
            )
        arguments = dict(pending.get("arguments", {}))
        if trigger_event.type == EventType.APPROVAL_MODIFIED:
            payload = trigger_event.payload.model_dump(mode="json")
            arguments.update(payload.get("modifications", {}))
        return await self._tool_registry.invoke_tool(
            run.conversation_id,
            run.id,
            tool_name,
            arguments,
            approval_request_id=approval_request_id,
            call_id=pending.get("call_id"),
        )

    async def _update_run_after_tool(
        self, run: AgentRunRecord, outcome: ToolInvocationOutcome
    ) -> AgentRunRecord:
        stats = dict(run.stats)
        stats["tool_calls"] = int(stats.get("tool_calls", 0)) + 1
        metadata = dict(run.metadata)
        if outcome.status != ToolInvocationStatus.PENDING_APPROVAL:
            metadata.pop("pending_tool_call", None)
        else:
            metadata["pending_tool_call"] = {
                "tool_name": outcome.tool_name,
                "call_id": outcome.call_id,
                "approval_request_id": outcome.approval_request_id,
                "arguments": dict(outcome.arguments),
            }
        return await self._persistence.update_agent_run(
            run.tenant_id,
            run.id,
            {"stats": stats, "metadata": metadata},
        )

    async def _checkpoint(
        self,
        conversation: ConversationRecord,
        run: AgentRunRecord,
        turns: int,
        *,
        state_summary: str,
    ) -> AgentRunRecord:
        stats = dict(run.stats)
        stats["turns"] = turns
        updated = await self._persistence.update_agent_run(conversation.tenant_id, run.id, {"stats": stats})
        await self._conversation_manager.append_event(
            conversation.tenant_id,
            conversation.id,
            create_event(
                conversation.id,
                EventType.AGENT_CHECKPOINT,
                EventSource(kind="agent", identity=run.id),
                AgentCheckpointPayload(
                    run_id=run.id,
                    checkpoint_number=turns,
                    state_summary=state_summary,
                    tokens_so_far=int(stats.get("input_tokens", 0)) + int(stats.get("output_tokens", 0)),
                    tools_called_so_far=int(stats.get("tool_calls", 0)),
                    input_tokens=int(stats.get("input_tokens", 0)),
                    output_tokens=int(stats.get("output_tokens", 0)),
                ),
            ),
            dispatch_wake=False,
        )
        return updated

    async def _complete_run(
        self,
        conversation: ConversationRecord,
        run: AgentRunRecord,
        trigger: WakeTrigger,
        final_text: str | None,
        turns: int,
    ) -> AgentExecutionResult:
        run_completed_at = utc_now()
        completed = await self._persistence.update_agent_run(
            conversation.tenant_id,
            run.id,
            {"state": AgentRunState.COMPLETED, "completed_at": run_completed_at},
        )
        stats = completed.stats
        duration_ms = int((run_completed_at - run.started_at).total_seconds() * 1000)
        await self._conversation_manager.append_event(
            conversation.tenant_id,
            conversation.id,
            create_event(
                conversation.id,
                EventType.AGENT_RUN_COMPLETED,
                EventSource(kind="agent", identity=run.id),
                AgentRunCompletedPayload(
                    run_id=run.id,
                    duration_ms=duration_ms,
                    turns=turns,
                    tool_calls=int(stats.get("tool_calls", 0)),
                    tokens_used=int(stats.get("input_tokens", 0)) + int(stats.get("output_tokens", 0)),
                    outcome="completed",
                    pending_approvals=conversation.pending_approvals,
                    input_tokens=int(stats.get("input_tokens", 0)),
                    output_tokens=int(stats.get("output_tokens", 0)),
                ),
            ),
            dispatch_wake=False,
        )
        return AgentExecutionResult(
            status=AgentExecutionStatus.COMPLETED,
            run_id=run.id,
            conversation_id=conversation.id,
            trigger=trigger,
            turns=turns,
            final_text=final_text,
        )

    async def _emit_cancelled_run(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        run: AgentRunRecord,
        trigger: WakeTrigger,
        final_text: str | None,
        turns: int,
        *,
        cancelled_by: str = "api",
    ) -> AgentExecutionResult:
        """Emit AGENT_RUN_CANCELLED event and mark the run as CANCELLED (T02.2)."""
        await self._persistence.update_agent_run(
            tenant_id,
            run.id,
            {"state": AgentRunState.CANCELLED, "completed_at": utc_now()},
        )
        await self._conversation_manager.append_event(
            tenant_id,
            conversation.id,
            create_event(
                conversation.id,
                EventType.AGENT_RUN_CANCELLED,
                EventSource(kind="system", identity="agent-runtime"),
                AgentRunCancelledPayload(
                    run_id=run.id,
                    cancelled_by=cancelled_by,
                    turns_completed=turns,
                ),
            ),
            dispatch_wake=False,
        )
        return AgentExecutionResult(
            status=AgentExecutionStatus.FAILED,
            run_id=run.id,
            conversation_id=conversation.id,
            trigger=trigger,
            turns=turns,
            final_text=final_text,
        )


    async def _run_model_turn(
        self,
        assembly: PromptAssemblyResult,
        *,
        conversation: ConversationRecord,
        run_id: str,
        tool_definitions: list[ToolDefinition],
        model_override: str | None,
        force_tool: str | None = None,
    ) -> AgentModelResponse:
        """Run one model turn, streaming token deltas to the SSE bus when enabled.

        Falls back to the plain ``run()`` path when streaming is disabled or the
        runner doesn't implement ``run_stream`` — so non-streaming runners and the
        approval-pause flow are unaffected (T02.6).
        """
        # Pass force_tool only when set so model runners that don't accept it (test
        # doubles, future runners) are unaffected on the common unforced path.
        force_kw = {"force_tool": force_tool} if force_tool else {}
        if not (self._config.stream_tokens and isinstance(self._model_runner, StreamingModelRunner)):
            return await self._model_runner.run(
                assembly,
                conversation=conversation,
                run_id=run_id,
                tool_definitions=tool_definitions,
                model_override=model_override,
                **force_kw,
            )

        bus = get_event_bus()
        final: AgentModelResponse | None = None
        index = 0
        async for chunk in self._model_runner.run_stream(
            assembly,
            conversation=conversation,
            run_id=run_id,
            tool_definitions=tool_definitions,
            model_override=model_override,
            **force_kw,
        ):
            if isinstance(chunk, AgentModelResponse):
                final = chunk
                continue
            if not chunk:
                continue
            # Ephemeral: published to live subscribers only, never persisted. The
            # delta carries no sequence, so it can't perturb the SSE resume cursor.
            bus.publish(
                create_event(
                    conversation.id,
                    EventType.AGENT_RESPONSE_DELTA,
                    EventSource(kind="agent", identity=run_id),
                    AgentResponseDeltaPayload(run_id=run_id, delta=chunk, index=index),
                )
            )
            index += 1
        if final is None:
            raise RuntimeError("run_stream did not yield a terminal AgentModelResponse")
        return final

    async def _accumulate_usage(
        self, run: AgentRunRecord, response: AgentModelResponse
    ) -> AgentRunRecord:
        stats = dict(run.stats)
        stats["input_tokens"] = int(stats.get("input_tokens", 0)) + response.input_tokens
        stats["output_tokens"] = int(stats.get("output_tokens", 0)) + response.output_tokens
        return await self._persistence.update_agent_run(run.tenant_id, run.id, {"stats": stats})

