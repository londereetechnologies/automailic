"""CrudMixin for ConversationManager."""

from __future__ import annotations

import logging

from automailic.domain import ConversationRecord, ConversationState, MessageRecord, is_search_conversation
from automailic.events import ConversationCreatedPayload, Event, EventSource, EventType, create_event
from automailic.persistence.base import PersistenceNotFoundError
from automailic.rules import RuleEvaluationResult
from automailic.conversation_manager.models import ConversationFilters

logger = logging.getLogger(__name__)

class CrudMixin:
    async def create_conversation(
        self,
        mailbox_id: str,
        root_message_id: str,
        initial_email_event: Event,
        *,
        message_record: MessageRecord,
        rule_evaluation: RuleEvaluationResult | None = None,
        dispatch_wake: bool = True,
        tenant_id: str | None = None,
    ) -> ConversationRecord:
        mailbox = await self._resolve_mailbox(mailbox_id, tenant_id=tenant_id)
        try:
            return await self._persistence.get_conversation(mailbox.tenant_id, initial_email_event.conversation_id)
        except PersistenceNotFoundError:
            pass

        payload = self._require_email_payload(initial_email_event)
        default_mode = await self._get_default_automation_mode(mailbox.tenant_id)
        effective_mode = (
            rule_evaluation.merged_effects.automation_mode
            if rule_evaluation and rule_evaluation.merged_effects.automation_mode is not None
            else default_mode
        )
        conversation = ConversationRecord(
            id=initial_email_event.conversation_id,
            tenant_id=mailbox.tenant_id,
            mailbox_id=mailbox.id,
            state=ConversationState.ACTIVE,
            automation_mode=effective_mode,
            root_message_id=root_message_id,
            subject=payload.subject,
            participants=sorted(self._participants_from_payload(payload)),
            labels=sorted(
                set(payload.labels)
                | set(rule_evaluation.merged_effects.set_label if rule_evaluation else [])
                | set(
                    rule_evaluation.merged_effects.route.applied_labels()
                    if rule_evaluation and rule_evaluation.merged_effects.route is not None
                    else []
                )
            ),
            rules_applied=list(rule_evaluation.matched_rule_ids if rule_evaluation else []),
            active_tools=list(rule_evaluation.merged_effects.enable_tools if rule_evaluation else []),
            active_skills=list(rule_evaluation.merged_effects.assign_skill if rule_evaluation else []),
            primary_contact=payload.from_address,
            # Domain 13 — apply the stop/freeze effects AT CREATION so the very first wake for
            # this message (dispatched below) is suppressed. A new junk/jailbreak thread must
            # not get one free agent run before the flag lands.
            non_actionable=bool(rule_evaluation and rule_evaluation.merged_effects.stop_automation),
            contained=bool(rule_evaluation and rule_evaluation.merged_effects.contain),
            metadata=self._conversation_metadata_with_rule_effects({}, rule_evaluation),
        )
        await self._persistence.upsert_conversation(conversation)
        await self._persistence.upsert_message(message_record)
        await self._run_message_index_hook(message_record)
        await self._ensure_mailbox_view(mailbox.tenant_id, conversation.id, mailbox.id)
        await self.append_event(
            mailbox.tenant_id,
            conversation.id,
            create_event(
                conversation.id,
                EventType.CONVERSATION_CREATED,
                EventSource(kind="system", identity="conversation-manager"),
                ConversationCreatedPayload(
                    conversation_type="email_thread",
                    initial_message_id=payload.message_id,
                    mailbox_id=mailbox.id,
                    automation_mode=conversation.automation_mode,
                ),
            ),
            dispatch_wake=False,
        )
        await self.append_event(
            mailbox.tenant_id,
            conversation.id,
            initial_email_event,
            dispatch_wake=dispatch_wake,
        )
        await self._append_rule_fired_events(mailbox.tenant_id, conversation.id, rule_evaluation, initial_email_event)
        return await self._persistence.get_conversation(mailbox.tenant_id, conversation.id)

    async def get_conversation(self, tenant_id: str, conversation_id: str) -> ConversationRecord:
        return await self._persistence.get_conversation(tenant_id, conversation_id)

    async def get_conversation_by_message_id(
        self, tenant_id: str, message_id: str
    ) -> ConversationRecord | None:
        return await self._persistence.find_conversation_by_message_id(tenant_id, message_id)

    async def get_conversation_by_provider_id(
        self, tenant_id: str, provider: str, provider_id: str
    ) -> ConversationRecord | None:
        message = await self.get_message_by_provider_id(tenant_id, provider, provider_id)
        if message is None:
            return None
        try:
            return await self._persistence.get_conversation(tenant_id, message.conversation_id)
        except PersistenceNotFoundError:
            return None

    async def get_message_by_provider_id(
        self, tenant_id: str, provider: str, provider_id: str
    ) -> MessageRecord | None:
        """The stored message a provider's message id refers to, or None if not ingested."""
        # Indexed path (SQLite keeps a provider-ref index); the scan below is only for
        # drivers without it.
        finder = getattr(self._persistence, "find_message_by_provider_ref", None)
        if finder is not None:
            try:
                return await finder(tenant_id, provider, provider_id)
            except (AttributeError, NotImplementedError):
                pass
        for conversation in await self._persistence.list_conversations(tenant_id):
            for message in await self._persistence.list_messages_by_conversation(tenant_id, conversation.id):
                if any(
                    ref.provider == provider and ref.provider_message_id == provider_id
                    for ref in message.provider_refs
                ):
                    return message
        return None

    async def list_conversations(
        self, tenant_id: str, filters: ConversationFilters | None = None
    ) -> list[ConversationRecord]:
        filters = filters or ConversationFilters()
        # When a post-fetch filter (kind/folder) is active, defer `limit` until after
        # filtering so post-filtering doesn't under-fetch the page.
        defer_limit = filters.kind is not None or filters.folder is not None
        conversations = await self._persistence.list_conversations(
            tenant_id,
            mailbox_id=filters.mailbox_id,
            state=filters.state,
            limit=None if defer_limit else filters.limit,
        )
        filtered: list[ConversationRecord] = []
        for conversation in conversations:
            if filters.automation_mode is not None and conversation.automation_mode != filters.automation_mode:
                continue
            if (
                filters.has_pending_approvals is not None
                and (conversation.pending_approvals > 0) != filters.has_pending_approvals
            ):
                continue
            if filters.participant is not None and filters.participant.lower() not in {
                participant.lower() for participant in conversation.participants
            }:
                continue
            if filters.label is not None and filters.label not in conversation.labels:
                continue
            if (
                filters.last_activity_after is not None
                and conversation.last_activity_at < filters.last_activity_after
            ):
                continue
            if (
                filters.last_activity_before is not None
                and conversation.last_activity_at > filters.last_activity_before
            ):
                continue
            is_mail = conversation.mailbox_id != filters.system_mailbox_id
            if filters.kind is not None:
                # Ephemeral search conversations (docs/agentic-search.md) live on the
                # `__system__` mailbox like chats, but are their own kind: excluded from
                # BOTH the `mail` and `chat` listings so they never surface in any tab.
                if is_search_conversation(conversation):
                    continue
                wanted_mail = filters.kind == "mail"
                if is_mail != wanted_mail:
                    continue
            if filters.folder is not None:
                if not is_mail:
                    continue
                folder = await self.get_conversation_folder(tenant_id, conversation.id)
                if folder != filters.folder:
                    continue
            filtered.append(conversation)
        return filtered[: filters.limit] if filters.limit is not None else filtered

    async def search_conversations(self, tenant_id: str, query: str) -> list[ConversationRecord]:
        subject_hits = await self._persistence.list_conversations(tenant_id, search=query)
        tenant_conversations = await self._persistence.list_conversations(tenant_id)
        participants_hits = [
            conversation
            for conversation in tenant_conversations
            if query.lower() in " ".join(conversation.participants).lower()
        ]
        seen: dict[str, ConversationRecord] = {}
        for conversation in [*subject_hits, *participants_hits]:
            seen[conversation.id] = conversation
        return list(seen.values())

