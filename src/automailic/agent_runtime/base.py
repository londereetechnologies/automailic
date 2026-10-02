"""Shared state and lifecycle for AgentRuntime."""

from __future__ import annotations

import logging
import asyncio

from automailic.conversation_manager import ConversationManager, WakeTrigger
from automailic.domain import AgentRunRecord, AgentRunState, ConversationRecord, utc_now
from automailic.events import AgentRunStartedPayload, Event, EventSource, EventType, LockAcquiredPayload, LockReleasedPayload, create_event
from automailic.persistence.base import AsyncPersistenceDriver
from automailic.prompt_assembly import PromptAssembler
from automailic.rules import RulesEngine
from automailic.tool_framework import ToolRegistry
from datetime import datetime
from typing import Any
from automailic.agent_runtime.models import AgentModelRunner, AgentRuntimeConfig

logger = logging.getLogger(__name__)

class AgentRuntimeBase:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        conversation_manager: ConversationManager,
        prompt_assembler: PromptAssembler,
        tool_registry: ToolRegistry,
        model_runner: AgentModelRunner,
        *,
        rules_engine: RulesEngine | None = None,
        config: AgentRuntimeConfig | None = None,
        setup_service: Any | None = None,
    ) -> None:
        self._persistence = persistence
        self._conversation_manager = conversation_manager
        self._prompt_assembler = prompt_assembler
        self._tool_registry = tool_registry
        self._model_runner = model_runner
        self._rules_engine = rules_engine
        self._config = config or AgentRuntimeConfig()
        self._setup_service = setup_service
        # T02.2: per-conversation cancellation flags. Set by cancel_run(); checked
        # by _execute_run() between turns and after tool dispatch.
        self._cancel_flags: dict[str, bool] = {}
        # The in-flight model-turn task per conversation, so cancel_run() can abort
        # the running model call mid-flight (T02.2) rather than only at a boundary.
        self._active_turn_tasks: dict[str, asyncio.Task] = {}

    def cancel_run(self, conversation_id: str) -> bool:
        """Request cancellation of the active run for *conversation_id* (T02.2).

        Sets a flag that _execute_run() checks between turns and after tool dispatch,
        *and* cancels the in-flight model-turn task so a long single-turn generation is
        interrupted immediately (aborting the HTTP request) rather than running to
        completion. Returns True (the caller checks for an active run separately).
        """
        self._cancel_flags[conversation_id] = True
        task = self._active_turn_tasks.get(conversation_id)
        if task is not None and not task.done():
            task.cancel()
        return True

    async def _emit_run_started_event(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        run: AgentRunRecord,
        trigger: WakeTrigger,
        trigger_event: Event,
        *,
        model_override: str | None = None,
    ) -> None:
        await self._conversation_manager.append_event(
            tenant_id,
            conversation.id,
            create_event(
                conversation.id,
                EventType.AGENT_RUN_STARTED,
                EventSource(kind="agent", identity=run.id),
                AgentRunStartedPayload(
                    run_id=run.id,
                    trigger=trigger,
                    trigger_event_id=trigger_event.id,
                    model=str(model_override or getattr(self._model_runner, "_model", "custom-model-runner")),
                    execution_mode="local",
                    active_tools=conversation.active_tools,
                    active_rules=conversation.rules_applied,
                ),
            ),
            dispatch_wake=False,
        )

    async def _emit_lock_event(
        self,
        tenant_id: str,
        conversation_id: str,
        run_id: str,
        *,
        acquired: bool,
        started_at: datetime | None = None,
    ) -> None:
        event_type = EventType.LOCK_ACQUIRED if acquired else EventType.LOCK_RELEASED
        payload = (
            LockAcquiredPayload(run_id=run_id, lock_type="conversation", ttl_seconds=self._config.lock_ttl_ms // 1000)
            if acquired
            else LockReleasedPayload(
                run_id=run_id,
                held_for_ms=int((utc_now() - (started_at or utc_now())).total_seconds() * 1000),
            )
        )
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                event_type,
                EventSource(kind="system", identity="agent-runtime"),
                payload,
            ),
            dispatch_wake=False,
        )

    async def _latest_waiting_run(
        self, tenant_id: str, conversation_id: str
    ) -> AgentRunRecord | None:
        for run in await self._persistence.list_runs(tenant_id, conversation_id):
            if run.state == AgentRunState.WAITING_APPROVAL:
                return run
        return None

    async def _waiting_run_for_approval(
        self, tenant_id: str, conversation_id: str, request_id: str
    ) -> AgentRunRecord | None:
        """The waiting run whose parked tool call is gated by ``request_id`` (US: an
        approval resumes the run that requested it, regardless of how many other runs
        on the conversation are also awaiting approval)."""
        for run in await self._persistence.list_runs(tenant_id, conversation_id):
            if run.state != AgentRunState.WAITING_APPROVAL:
                continue
            pending = run.metadata.get("pending_tool_call") or {}
            if pending.get("approval_request_id") == request_id:
                return run
        return None

    @staticmethod
    def _approval_event_request_id(event: Event) -> str | None:
        """The approval ``request_id`` an APPROVAL_* event resolves, if any. All four
        approval payloads (granted/denied/modified/expired) carry ``request_id``."""
        payload = event.payload.model_dump(mode="json")
        request_id = payload.get("request_id")
        return request_id if isinstance(request_id, str) else None

    async def _update_conversation_run_state(
        self,
        conversation: ConversationRecord,
        *,
        current_agent_run_id: str | None = None,
        last_agent_run_at: datetime | None = None,
    ) -> None:
        # Re-fetch so run-state updates do not clobber metadata written during the
        # run (e.g. captured entities from a forced resolver tool).
        fresh = await self._persistence.get_conversation(conversation.tenant_id, conversation.id)
        updates: dict[str, Any] = {"current_agent_run_id": current_agent_run_id}
        if last_agent_run_at is not None:
            updates["last_agent_run_at"] = last_agent_run_at
        await self._persistence.upsert_conversation(fresh.model_copy(update=updates))
