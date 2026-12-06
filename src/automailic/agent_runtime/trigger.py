"""TriggerMixin for AgentRuntime."""

from __future__ import annotations

import logging

from automailic.conversation_manager import WakeTrigger
from automailic.domain import AgentRunRecord, AgentRunState, ConversationRecord, QueuedTriggerRecord, utc_now
from automailic.events import AgentRunFailedPayload, Event, EventSource, EventType, create_event, generate_event_id
from automailic.persistence.base import LockContentionError
from automailic.agent_runtime.models import AgentExecutionResult, AgentExecutionStatus, DraftEditResult

logger = logging.getLogger(__name__)

#: Triggers bound to one specific parked tool call (by request id in the event): each
#: must run, in order. Coalescing them away left the other runs parked forever with
#: their approval recorded as granted but the action never executed.
_NON_COALESCING_TRIGGERS = frozenset(
    {WakeTrigger.APPROVAL_RESOLVED.value, WakeTrigger.SECURE_INPUT_PROVIDED.value}
)


def _plan_drained_triggers(drained: list[QueuedTriggerRecord]) -> list[QueuedTriggerRecord]:
    """Every approval/secure-input resolution in arrival order, then the latest of the
    remaining (ambient) triggers, if any."""
    must_run = [record for record in drained if str(record.trigger) in _NON_COALESCING_TRIGGERS]
    ambient = [record for record in drained if str(record.trigger) not in _NON_COALESCING_TRIGGERS]
    return must_run + ambient[-1:]

class TriggerMixin:
    async def edit_draft(
        self,
        tenant_id: str,
        *,
        instruction: str,
        subject: str,
        body_html: str,
        scope: str = "body",
    ) -> DraftEditResult:
        """T07.E2: one-shot AI edit of a compose draft. Runs the draft-scoped model
        call (no conversation, no timeline events) and returns the rewritten draft.
        ``scope='selection'`` edits only the supplied snippet."""
        return await self._model_runner.edit_draft(  # type: ignore[attr-defined]
            tenant_id=tenant_id,
            instruction=instruction,
            subject=subject,
            body_html=body_html,
            scope=scope,
        )

    async def handle_trigger(
        self,
        tenant_id: str,
        conversation_id: str,
        trigger: WakeTrigger,
        trigger_event: Event,
    ) -> AgentExecutionResult:
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        # USER_VIEW is an ambient, content-free re-wake ("the operator is looking at
        # this conversation") that the UI emits repeatedly. While a run is parked in
        # WAITING_APPROVAL, re-running on it re-plans from the same state and re-proposes
        # the same tool call — stacking duplicate approval cards and orphaning the
        # earlier ones. Suppress it: a view carries no new information, so there is
        # nothing for a fresh run to act on until the pending decision resolves. The
        # view is durably enqueued and drained+coalesced after the approval resolves.
        # Discrete triggers (a new email, a user chat message, a button) are NOT
        # suppressed — they each carry new intent and may legitimately start their own
        # run that parks on its own approval.
        if trigger == WakeTrigger.USER_VIEW:
            waiting_run = await self._latest_waiting_run(tenant_id, conversation_id)
            if waiting_run is not None:
                await self._persistence.enqueue_trigger(
                    QueuedTriggerRecord(
                        id=generate_event_id(),
                        tenant_id=tenant_id,
                        conversation_id=conversation_id,
                        trigger=trigger.value,
                        event=trigger_event.to_dict(),
                    )
                )
                pending = await self._persistence.list_queued_triggers(tenant_id, conversation_id)
                return AgentExecutionResult(
                    status=AgentExecutionStatus.WAITING_APPROVAL,
                    run_id=waiting_run.id,
                    conversation_id=conversation_id,
                    trigger=trigger,
                    queued_triggers=len(pending),
                )
        # Each handle_trigger invocation presents a unique lock holder. The lock only
        # contends when the holder *differs*, so a constant holder (the old
        # "agent-runtime") never excluded one agent run from another — two concurrent
        # triggers (e.g. an HTTP approval and a mail-poll) both re-acquired and ran
        # interleaved, and the durable enqueue/coalesce path below was dead code. A
        # per-invocation token makes that contention real, intra- and inter-process.
        lock_holder = f"agent-runtime:{generate_event_id()}"
        try:
            await self._persistence.acquire_lock(
                tenant_id,
                conversation_id,
                holder=lock_holder,
                ttl_ms=self._config.lock_ttl_ms,
            )
        except LockContentionError:
            # T01.6: durably queue the trigger so it survives across workers/process
            # crashes. The current holder (which may be a different process) drains
            # and re-dispatches it on release.
            await self._persistence.enqueue_trigger(
                QueuedTriggerRecord(
                    id=generate_event_id(),
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    trigger=trigger.value,
                    event=trigger_event.to_dict(),
                )
            )
            # Self-heal the lost-wakeup race: if the holder released between our
            # failed acquire and the enqueue above, no one else will drain. Try to
            # grab the lock now and, if we win it, drain+run inline instead of
            # leaving the trigger stranded.
            try:
                await self._persistence.acquire_lock(
                    tenant_id,
                    conversation_id,
                    holder=lock_holder,
                    ttl_ms=self._config.lock_ttl_ms,
                )
            except LockContentionError:
                pending = await self._persistence.list_queued_triggers(tenant_id, conversation_id)
                latest_waiting = await self._latest_waiting_run(tenant_id, conversation_id)
                return AgentExecutionResult(
                    status=AgentExecutionStatus.QUEUED,
                    run_id=latest_waiting.id if latest_waiting is not None else generate_event_id(),
                    conversation_id=conversation_id,
                    trigger=trigger,
                    queued_triggers=len(pending),
                )
            # We acquired the lock: run the first planned trigger now and put the rest
            # back so the tail drain below processes them after this run releases.
            plan = _plan_drained_triggers(
                await self._persistence.drain_queued_triggers(tenant_id, conversation_id)
            )
            if plan:
                first, rest = plan[0], plan[1:]
                trigger = WakeTrigger(first.trigger)
                trigger_event = Event.from_dict(first.event)
                for record in rest:
                    await self._persistence.enqueue_trigger(record)

        started_at = utc_now()
        run = await self._prepare_run(conversation, trigger, trigger_event)
        await self._emit_lock_event(tenant_id, conversation_id, run.id, acquired=True)
        # Evaluate rules up front (this is side-effect free) so a rule-assigned
        # model is reflected in the run_started event and reused by _execute_run.
        rule_evaluation, latest_message_id = await self._evaluate_runtime_rules(conversation)
        assigned_model = (
            rule_evaluation.merged_effects.assign_model if rule_evaluation is not None else None
        )
        await self._emit_run_started_event(
            tenant_id, conversation, run, trigger, trigger_event, model_override=assigned_model
        )
        try:
            execution = await self._execute_run(
                tenant_id,
                conversation,
                run,
                trigger,
                trigger_event,
                lock_holder=lock_holder,
                rule_evaluation=rule_evaluation,
                latest_message_id=latest_message_id,
            )
        except Exception as exc:
            logger.exception(
                "Agent run failed: conversation_id=%s run_id=%s",
                conversation_id,
                run.id,
            )
            await self._persistence.update_agent_run(
                tenant_id,
                run.id,
                {"state": AgentRunState.FAILED, "completed_at": utc_now(), "error": str(exc)},
            )
            await self._conversation_manager.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.AGENT_RUN_FAILED,
                    EventSource(kind="system", identity="agent-runtime"),
                    AgentRunFailedPayload(
                        run_id=run.id,
                        error_code=type(exc).__name__,
                        error_message=str(exc),
                        recoverable=False,
                        retry_scheduled=False,
                    ),
                ),
                dispatch_wake=False,
            )
            execution = AgentExecutionResult(
                status=AgentExecutionStatus.FAILED,
                run_id=run.id,
                conversation_id=conversation_id,
                trigger=trigger,
            )
        finally:
            # Always release the lock once this invocation stops executing — including
            # when the run parks in WAITING_APPROVAL. A parked run is durable persisted
            # state, not live execution: the parked tool call lives in the run record
            # and the approval-resume is a *fresh* handle_trigger that re-acquires the
            # lock and reuses the waiting run via _latest_waiting_run. Holding the lock
            # across the wait was both meaningless (the 5-minute TTL expires it long
            # before a human approves) and, with per-invocation holders, would deadlock
            # the resume — its new token could never re-acquire a lock still pinned by a
            # finished invocation. release_lock is a no-op if our lock already expired
            # and another run took it, so we never stomp a peer's lock.
            await self._persistence.release_lock(tenant_id, conversation_id, holder=lock_holder)
            await self._emit_lock_event(tenant_id, conversation_id, run.id, acquired=False, started_at=started_at)
            await self._update_conversation_run_state(
                conversation,
                current_agent_run_id=None,
                last_agent_run_at=utc_now(),
            )
            # T01.6: drain durably-queued triggers (claimed atomically so a peer worker
            # can't double-process them). This is the tail of the contention path the
            # holder-token fix above revives: a trigger that lost the race while this
            # run held the lock now gets processed once we release. Approval resolutions
            # each resume their own parked call, so every one runs; ambient triggers
            # (mail, chat, view) coalesce to the latest since a run reads the whole thread.
            plan = _plan_drained_triggers(
                await self._persistence.drain_queued_triggers(tenant_id, conversation_id)
            )
            for record in plan:
                follow_up = await self.handle_trigger(
                    record.tenant_id,
                    record.conversation_id,
                    WakeTrigger(record.trigger),
                    Event.from_dict(record.event),
                )
                execution.queued_triggers = follow_up.queued_triggers
        return execution

    async def _prepare_run(
        self, conversation: ConversationRecord, trigger: WakeTrigger, trigger_event: Event
    ) -> AgentRunRecord:
        # An approval resolves a *specific* parked tool call. Resume the waiting run
        # whose pending call matches the resolved request_id — NOT merely the most
        # recent waiting run. Picking by recency stranded the older run when two
        # approvals resolved out of order (it would never resume, and its tool would
        # be driven by the wrong approval). Matching by id keeps each approval bound to
        # the run that requested it.
        waiting_run: AgentRunRecord | None = None
        if trigger == WakeTrigger.APPROVAL_RESOLVED:
            request_id = self._approval_event_request_id(trigger_event)
            if request_id is not None:
                waiting_run = await self._waiting_run_for_approval(
                    conversation.tenant_id, conversation.id, request_id
                )
        if waiting_run is not None:
            run = await self._persistence.update_agent_run(
                conversation.tenant_id,
                waiting_run.id,
                {"state": AgentRunState.RUNNING},
            )
        else:
            run = await self._persistence.create_agent_run(
                AgentRunRecord(
                    id=generate_event_id(),
                    tenant_id=conversation.tenant_id,
                    conversation_id=conversation.id,
                    state=AgentRunState.RUNNING,
                    trigger=trigger,
                    stats={"turns": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0},
                )
            )
        await self._update_conversation_run_state(
            conversation,
            current_agent_run_id=run.id,
            last_agent_run_at=utc_now(),
        )
        return run

