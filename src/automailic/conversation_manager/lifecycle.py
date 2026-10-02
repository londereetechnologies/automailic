"""LifecycleMixin for ConversationManager."""

from __future__ import annotations

import logging

from automailic.domain import ConversationRecord, ConversationState, utc_now
from automailic.events import ConversationArchivedPayload, ConversationCompletedPayload, ConversationPausedPayload, ConversationResumedPayload, EventSource, EventType, create_event
from datetime import datetime
from automailic.conversation_manager.models import InactivityPolicy

logger = logging.getLogger(__name__)

class LifecycleMixin:
    async def pause_conversation(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        reason: str,
        paused_by: str,
        dispatch_wake: bool = False,
    ) -> ConversationRecord:
        return await self._transition_conversation(
            tenant_id,
            conversation_id,
            ConversationState.PAUSED,
            create_event(
                conversation_id,
                EventType.CONVERSATION_PAUSED,
                EventSource(kind="system", identity=paused_by),
                ConversationPausedPayload(reason=reason, paused_by=paused_by),
            ),
            dispatch_wake=dispatch_wake,
        )

    async def resume_conversation(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        resumed_by: str,
        dispatch_wake: bool = False,
    ) -> ConversationRecord:
        return await self._transition_conversation(
            tenant_id,
            conversation_id,
            ConversationState.ACTIVE,
            create_event(
                conversation_id,
                EventType.CONVERSATION_RESUMED,
                EventSource(kind="system", identity=resumed_by),
                ConversationResumedPayload(resumed_by=resumed_by),
            ),
            dispatch_wake=dispatch_wake,
        )

    async def complete_conversation(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        reason: str,
        summary: str | None = None,
    ) -> ConversationRecord:
        return await self._transition_conversation(
            tenant_id,
            conversation_id,
            ConversationState.COMPLETED,
            create_event(
                conversation_id,
                EventType.CONVERSATION_COMPLETED,
                EventSource(kind="system", identity="conversation-manager"),
                ConversationCompletedPayload(reason=reason, summary=summary),
            ),
            dispatch_wake=False,
        )

    async def archive_conversation(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        reason: str,
    ) -> ConversationRecord:
        return await self._transition_conversation(
            tenant_id,
            conversation_id,
            ConversationState.ARCHIVED,
            create_event(
                conversation_id,
                EventType.CONVERSATION_ARCHIVED,
                EventSource(kind="system", identity="conversation-manager"),
                ConversationArchivedPayload(reason=reason),
            ),
            dispatch_wake=False,
        )

    async def apply_inactivity_policy(
        self,
        tenant_id: str,
        policy: InactivityPolicy,
        *,
        now: datetime | None = None,
    ) -> list[ConversationRecord]:
        now = now or utc_now()
        changed: list[ConversationRecord] = []
        for conversation in await self._persistence.list_conversations(tenant_id):
            if conversation.pending_approvals > 0:
                continue
            age = now - conversation.last_activity_at
            if (
                conversation.state == ConversationState.ACTIVE
                and policy.pause_after is not None
                and age >= policy.pause_after
            ):
                changed.append(
                    await self.pause_conversation(
                        tenant_id,
                        conversation.id,
                        reason="inactivity timeout",
                        paused_by="scheduler",
                    )
                )
                continue
            if (
                conversation.state == ConversationState.PAUSED
                and policy.complete_after is not None
                and age >= policy.complete_after
            ):
                changed.append(
                    await self.complete_conversation(
                        tenant_id,
                        conversation.id,
                        reason="inactivity timeout",
                    )
                )
                continue
            if (
                conversation.state == ConversationState.COMPLETED
                and policy.archive_after is not None
                and age >= policy.archive_after
            ):
                changed.append(
                    await self.archive_conversation(
                        tenant_id,
                        conversation.id,
                        reason="retention policy",
                    )
                )
        return changed

