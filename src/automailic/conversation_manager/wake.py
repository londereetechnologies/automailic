"""WakeMixin for ConversationManager."""

from __future__ import annotations

import inspect
import logging
from functools import partial

from automailic.domain import AgentRunState, AutomationMode, ConversationRecord, ConversationState, utc_now
from automailic.events import AgentRunFailedPayload, ApprovalDeniedPayload, ApprovalExpiredPayload, ApprovalGrantedPayload, ApprovalModifiedPayload, Event, EventSource, EventType, create_event
from automailic.persistence.base import InvalidStateError
from automailic.rules import AutomationStartPolicy
from datetime import datetime, timedelta
from typing import Any
from automailic.conversation_manager.models import WakeTrigger

logger = logging.getLogger(__name__)


# Events a person causes directly. They wake a conversation even when the program has
# turned its assistant off; only automated triggers (mail arriving, a view, a schedule)
# are suppressed then.
_HUMAN_WAKES = frozenset(
    {
        EventType.USER_CHAT,
        EventType.APPROVAL_GRANTED,
        EventType.APPROVAL_MODIFIED,
        EventType.APPROVAL_DENIED,
        EventType.SECURE_INPUT_PROVIDED,
    }
)

class WakeMixin:
    async def _transition_conversation(
        self,
        tenant_id: str,
        conversation_id: str,
        new_state: ConversationState,
        event: Event,
        *,
        dispatch_wake: bool,
    ) -> ConversationRecord:
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        allowed = {
            ConversationState.CREATED: {ConversationState.ACTIVE},
            ConversationState.ACTIVE: {ConversationState.PAUSED, ConversationState.COMPLETED},
            ConversationState.PAUSED: {ConversationState.ACTIVE, ConversationState.COMPLETED},
            ConversationState.COMPLETED: {ConversationState.ACTIVE, ConversationState.ARCHIVED},
            ConversationState.ARCHIVED: {ConversationState.ACTIVE},
        }
        if new_state not in allowed[conversation.state]:
            raise InvalidStateError(f"invalid transition {conversation.state} -> {new_state}")
        now = utc_now()
        updates: dict[str, Any] = {"state": new_state, "last_activity_at": now}
        if new_state == ConversationState.ACTIVE:
            updates.update({"paused_at": None, "completed_at": None, "archived_at": None})
        elif new_state == ConversationState.PAUSED:
            updates["paused_at"] = now
        elif new_state == ConversationState.COMPLETED:
            updates["completed_at"] = now
        elif new_state == ConversationState.ARCHIVED:
            updates["archived_at"] = now
        conversation = await self._persistence.upsert_conversation(conversation.model_copy(update=updates))
        await self.append_event(tenant_id, conversation_id, event, dispatch_wake=dispatch_wake)
        return await self._persistence.get_conversation(tenant_id, conversation_id)

    def _conversation_update_for_event(
        self, conversation: ConversationRecord, event: Event
    ) -> ConversationRecord | None:
        update: dict[str, Any] = {}
        if event.type == EventType.APPROVAL_REQUESTED:
            update["pending_approvals"] = conversation.pending_approvals + 1
        elif event.type in {
            EventType.APPROVAL_GRANTED,
            EventType.APPROVAL_DENIED,
            EventType.APPROVAL_MODIFIED,
            EventType.APPROVAL_EXPIRED,
        }:
            update["pending_approvals"] = max(0, conversation.pending_approvals - 1)
        if not update:
            return None
        return conversation.model_copy(update=update)

    def _approval_request_id(self, event: Event) -> str:
        payload_map = event.payload.model_dump(mode="json")
        if event.type == EventType.APPROVAL_GRANTED:
            return ApprovalGrantedPayload.model_validate(payload_map).request_id
        if event.type == EventType.APPROVAL_DENIED:
            return ApprovalDeniedPayload.model_validate(payload_map).request_id
        if event.type == EventType.APPROVAL_MODIFIED:
            return ApprovalModifiedPayload.model_validate(payload_map).request_id
        return ApprovalExpiredPayload.model_validate(payload_map).request_id

    async def _dispatch_wake(self, tenant_id: str, conversation_id: str, trigger: WakeTrigger, event: Event) -> None:
        if self._wake_dispatcher is not None:
            result = self._wake_dispatcher(tenant_id, conversation_id, trigger, event)
            if inspect.isawaitable(result):
                await result

    def _should_wake(self, conversation: ConversationRecord, event: Event) -> bool:
        if conversation.state != ConversationState.ACTIVE:
            return False
        # T-C.5: non-actionable conversations (the program turned the assistant off) do not
        # trigger automated runs, but the human can still reach the agent: their own chat
        # message, or their answer to a card the agent is waiting on, always wakes it.
        if getattr(conversation, "non_actionable", False):
            return event.type in _HUMAN_WAKES
        # Domain 13: a CONTAINED conversation (flagged jailbreak/prompt-injection) is frozen to
        # AUTOMATION but still reachable by the human: only a USER_CHAT turn can wake it — every
        # automated trigger (mail arriving, view, scheduled/automation starts, approval flow)
        # stays frozen so the agent never acts on a poisoned thread on its own. The user turn is
        # itself gated in the UI behind an explicit "this thread may be poisoned" warning before
        # the turn is submitted (see `contained` surfacing in the conversation representation).
        if getattr(conversation, "contained", False):
            return event.type == EventType.USER_CHAT
        if event.type == EventType.EMAIL_RECEIVED:
            return (
                conversation.automation_mode != AutomationMode.MANUAL
                and self._initialization_policy_for_conversation(conversation)
                == AutomationStartPolicy.MESSAGE_RECEIVED
            )
        if event.type == EventType.CONVERSATION_VIEWED:
            # USER_VIEW is an *initialization* policy: the first time the user opens the
            # thread the agent starts. It carries no new information after that, so it
            # never re-wakes a conversation the agent has already run in — otherwise every
            # agent reply re-armed the client's view POST and the two looped forever.
            return (
                conversation.automation_mode != AutomationMode.MANUAL
                and self._initialization_policy_for_conversation(conversation)
                == AutomationStartPolicy.USER_VIEW
                and conversation.last_agent_run_at is None
                and conversation.current_agent_run_id is None
            )
        if event.type == EventType.USER_CHAT:
            return True
        if event.type == EventType.AUTOMATION_START_REQUESTED:
            return True
        if event.type in {
            EventType.APPROVAL_GRANTED,
            EventType.APPROVAL_MODIFIED,
            EventType.APPROVAL_DENIED,
        }:
            return True
        # A provided secret (e.g. a mailbox password / Graph client secret) resumes the
        # agent so it can react — verify the connection, continue setup — without the
        # user having to prompt it again.
        if event.type == EventType.SECURE_INPUT_PROVIDED:
            return True
        # A dropped file finished processing (e.g. a backup import) — resume the agent so it
        # can react to the result and continue the conversation, mirroring secure-input.
        if event.type == EventType.FILE_DROP_FULFILLED:
            return True
        # A mailbox going live (e.g. delegated Microsoft sign-in completing in the UI)
        # resumes the agent so it can confirm and continue onboarding — the browser
        # finishes the sign-in out-of-band, so this is the only signal the agent gets.
        if event.type == EventType.MAILBOX_CONNECTED:
            return True
        # Claude Code bridge: a delegated task reached a terminal state (its outputs are in
        # the workspace, or it failed) — resume the agent that delegated it, mirroring the
        # file-drop fulfilment above. A contained thread stays frozen (handled earlier).
        if event.type in {EventType.BRIDGE_TASK_COMPLETED, EventType.BRIDGE_TASK_FAILED}:
            return True
        # --- mcp oauth --- The operator finished signing in to a hosted MCP server in a
        # popup: resume the agent that asked for it (it was told to stop and wait).
        if event.type == EventType.MCP_OAUTH_CONNECTED:
            return True
        # --- end mcp oauth ---
        return False

    def _wake_trigger_for_event(self, event: Event) -> WakeTrigger:
        if event.type == EventType.CONVERSATION_VIEWED:
            return WakeTrigger.USER_VIEW
        if event.type == EventType.USER_CHAT:
            return WakeTrigger.USER_CHAT
        if event.type == EventType.AUTOMATION_START_REQUESTED:
            return WakeTrigger.BUTTON
        if event.type in {
            EventType.APPROVAL_GRANTED,
            EventType.APPROVAL_MODIFIED,
            EventType.APPROVAL_DENIED,
        }:
            return WakeTrigger.APPROVAL_RESOLVED
        if event.type in {EventType.SECURE_INPUT_PROVIDED, EventType.FILE_DROP_FULFILLED}:
            return WakeTrigger.SECURE_INPUT_PROVIDED
        if event.type == EventType.MAILBOX_CONNECTED:
            return WakeTrigger.MAILBOX_CONNECTED
        if event.type == EventType.RULE_FIRED:
            return WakeTrigger.RULE_FORCED
        # Claude Code bridge (automated, not user-initiated).
        if event.type in {EventType.BRIDGE_TASK_COMPLETED, EventType.BRIDGE_TASK_FAILED}:
            return WakeTrigger.BRIDGE_TASK
        # --- mcp oauth ---
        if event.type == EventType.MCP_OAUTH_CONNECTED:
            return WakeTrigger.MCP_OAUTH_CONNECTED
        # --- end mcp oauth ---
        return WakeTrigger.NEW_EMAIL

    async def reconcile_pending_wakes(self, tenant_id: str, *, background: bool = False) -> list[str]:
        """Re-dispatch wakes orphaned by a crash (WS-MW / roadmap T01.7).

        The wake is dispatched in-process and fire-and-forget; the event log is
        durable but a crash between appending a wake-eligible event and running
        the agent turn drops that turn forever. Run once at startup (before live
        polling, with the ``wake_dispatcher`` set): find ACTIVE conversations
        *owed a turn* and re-dispatch.

        "Owed a turn" is conservative: the latest wake-eligible event has **no
        ``agent.run_started`` after it** — i.e. the wake was lost before the
        runtime ever picked it up. A run that started but didn't finish is left
        alone: re-running a partially-executed turn could duplicate side effects
        (a sent reply); resuming such a run is a separate concern. Idempotent — a
        conversation that already got its run is never re-triggered, so repeated
        startups are safe. Returns the ids re-dispatched.

        ``background`` runs the owed turns as tasks sharing the mail-agent slots, so
        startup doesn't wait for them one after another.
        """
        if self._wake_dispatcher is None:
            return []
        reconciled: list[str] = []
        for conversation in await self._persistence.list_conversations(
            tenant_id, state=ConversationState.ACTIVE
        ):
            owed = await self._pending_wake_for(tenant_id, conversation)
            if owed is None:
                continue
            wake_event, trigger = owed
            # The program's arrival work (a move, say) follows the turn, as on arrival.
            arrivals = partial(self.resume_pending_arrivals, tenant_id, conversation_id=conversation.id)
            if background:
                self._spawn_background_wake(
                    tenant_id, conversation.id, wake_event, limited=True, then=arrivals
                )
            else:
                await self._dispatch_wake(tenant_id, conversation.id, trigger, wake_event)
                await arrivals()
            reconciled.append(conversation.id)
        return reconciled

    async def reap_stale_runs(
        self,
        tenant_id: str,
        *,
        stale_after: timedelta = timedelta(minutes=15),
        now: datetime | None = None,
    ) -> list[str]:
        """Fail orphaned ``RUNNING`` runs so a crashed turn can't pin a conversation
        forever (roadmap T01.8 / Finding #4).

        A live run holds and *renews* the conversation lock every turn (TTL 5 min). So
        a run still marked ``RUNNING`` while **no lock is held** has no live executor —
        the process died mid-turn (classically: crashed during an approval resume,
        after the tool's side effect fired but before the run completed). Such a run is
        never re-dispatched — re-running could duplicate a side effect (a sent reply),
        which is exactly why ``reconcile_pending_wakes`` leaves started runs alone — so
        here we only mark it ``FAILED`` and clear the dangling ``current_agent_run_id``.
        That unblocks the conversation and surfaces the failure (``AGENT_RUN_FAILED``)
        without re-executing anything. ``stale_after`` guards the brief, legitimate
        windows (a single >5 min model turn between lock renewals). Run at startup
        alongside :meth:`reconcile_pending_wakes`; idempotent. Returns the run ids reaped.
        """
        now = now or utc_now()
        reaped: list[str] = []
        for conversation in await self._persistence.list_conversations(tenant_id):
            # A held lock means a live executor — leave it be.
            if await self._persistence.inspect_lock(tenant_id, conversation.id) is not None:
                continue
            for run in await self._persistence.list_runs(tenant_id, conversation.id):
                if run.state != AgentRunState.RUNNING:
                    continue
                if now - run.started_at < stale_after:
                    continue
                await self._persistence.update_agent_run(
                    tenant_id,
                    run.id,
                    {
                        "state": AgentRunState.FAILED,
                        "completed_at": now,
                        "error": "reaped: orphaned RUNNING run (executor crashed mid-execution)",
                    },
                )
                await self.append_event(
                    tenant_id,
                    conversation.id,
                    create_event(
                        conversation.id,
                        EventType.AGENT_RUN_FAILED,
                        EventSource(kind="system", identity="run-reaper"),
                        AgentRunFailedPayload(
                            run_id=run.id,
                            error_code="RunReaped",
                            error_message=(
                                "orphaned RUNNING run reaped: no lock held and run exceeded "
                                "max duration without completing"
                            ),
                            recoverable=False,
                            retry_scheduled=False,
                        ),
                    ),
                    dispatch_wake=False,
                )
                fresh = await self._persistence.get_conversation(tenant_id, conversation.id)
                if fresh.current_agent_run_id == run.id:
                    await self._persistence.upsert_conversation(
                        fresh.model_copy(update={"current_agent_run_id": None})
                    )
                reaped.append(run.id)
        return reaped

    async def _pending_wake_for(
        self, tenant_id: str, conversation: ConversationRecord
    ) -> tuple[Event, WakeTrigger] | None:
        events = await self._persistence.list_events(tenant_id, conversation.id)
        wake_event: Event | None = None
        wake_index = -1
        # Latest wake-eligible event, reusing the exact live wake policy.
        for index in range(len(events) - 1, -1, -1):
            if self._should_wake(conversation, events[index]):
                wake_event = events[index]
                wake_index = index
                break
        if wake_event is None:
            return None
        # An agent turn already started after the wake ⇒ not owed (don't double-run).
        for later in events[wake_index + 1:]:
            if later.type in {
                EventType.AGENT_RUN_STARTED,
                EventType.AGENT_RUN_COMPLETED,
                EventType.AGENT_RESPONSE,
            }:
                return None
        return wake_event, self._wake_trigger_for_event(wake_event)

    def _initialization_policy_for_conversation(self, conversation: ConversationRecord) -> AutomationStartPolicy:
        raw_value = conversation.metadata.get("initialization_policy")
        if raw_value is None:
            return AutomationStartPolicy.USER_INPUT
        return AutomationStartPolicy(raw_value)

