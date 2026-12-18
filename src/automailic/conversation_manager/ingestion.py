"""IngestionMixin for ConversationManager."""

from __future__ import annotations

import logging
from typing import Any

from automailic.domain import ConversationState
from automailic.email import RawMessage
from automailic.events import Event, EventSource, create_email_received_event
from automailic.identity import ParentConversationRef, compute_conversation_id, parse_threading_headers
from automailic.persistence.base import PersistenceNotFoundError
from automailic.conversation_manager.models import AttachmentFetcher, ConversationIngestionResult

logger = logging.getLogger(__name__)

class IngestionMixin:
    async def ingest_message(
        self,
        mailbox_id: str,
        raw_message: RawMessage,
        *,
        attachment_fetcher: AttachmentFetcher | None = None,
        backfill: bool = False,
        background_wake: bool = False,
        tenant_id: str | None = None,
    ) -> ConversationIngestionResult:
        """Ingest one message into its conversation.

        ``backfill=True`` is the historical-sync mode (mail that predates the watch):
        the message is stored, threaded and indexed exactly as live mail is, but no
        rules are evaluated, no agent wake is dispatched and a paused/completed thread
        is not resumed. Automation applies to what arrives from now on, not to history.

        By default the agent turn the message wakes runs before this returns. With
        ``background_wake`` it runs as a task (a few at a time, see
        ``mail_agent_concurrency``) and this returns once the message is stored, so the
        mail watcher reads the next message instead of waiting minutes per turn.
        """
        mailbox = await self._resolve_mailbox(mailbox_id, tenant_id=tenant_id)
        headers = self._normalized_headers(raw_message)
        threading = parse_threading_headers(headers)
        existing_by_message = await self.get_conversation_by_message_id(mailbox.tenant_id, threading.message_id)
        if existing_by_message is not None:
            # Same message identity already seen. If this copy is in a mailbox we
            # haven't recorded a view for, it's a distribution-list fan-out: attach a
            # MailboxView (+ the copy's provider ref) to the one canonical conversation
            # instead of dropping it. The shared run is not re-triggered.
            view_added = await self._attach_fanout_copy(
                existing_by_message, mailbox, raw_message, threading.message_id
            )
            return ConversationIngestionResult(
                conversation_id=existing_by_message.id,
                deduplicated=True,
                view_added=view_added,
            )

        # Pre-resolve every candidate ancestor (References, oldest→newest, plus
        # In-Reply-To) against what we've stored, so compute_conversation_id can key on
        # the oldest *known* one. dict.get becomes the lookup it calls per candidate.
        candidate_ancestor_ids = list(threading.references)
        if threading.in_reply_to and threading.in_reply_to not in candidate_ancestor_ids:
            candidate_ancestor_ids.append(threading.in_reply_to)
        known_ancestors: dict[str, ParentConversationRef] = {}
        for ancestor_id in candidate_ancestor_ids:
            ref = await self._parent_lookup(mailbox.tenant_id, ancestor_id)
            if ref is not None:
                known_ancestors[ancestor_id] = ref
        subject_candidates = await self._subject_candidates(mailbox.tenant_id)

        resolution = compute_conversation_id(
            threading,
            parent_lookup=known_ancestors.get if known_ancestors else None,
            subject_candidates=subject_candidates,
        )
        payload = self._email_received_payload(threading, raw_message)
        email_event = create_email_received_event(
            resolution.conversation_id,
            payload.model_dump(mode="json"),
            source=EventSource(kind="driver", identity=mailbox.provider),
        )
        message_record = self._message_record(mailbox, threading, raw_message, resolution.conversation_id)

        try:
            conversation = await self._persistence.get_conversation(mailbox.tenant_id, resolution.conversation_id)
            created = False
        except PersistenceNotFoundError:
            conversation = None
            created = True

        rule_evaluation = (
            None
            if backfill
            else await self._evaluate_message_rules(
                mailbox.tenant_id,
                payload,
                raw_message,
                conversation,
                mailbox_id=mailbox.id,
            )
        )
        if rule_evaluation is not None and rule_evaluation.produced_tags:
            message_record = message_record.model_copy(
                update={"tags": list(dict.fromkeys([*message_record.tags, *rule_evaluation.produced_tags]))}
            )
        if rule_evaluation is not None and rule_evaluation.classifications:
            # How sure each classifier was on arrival, so program.explain can say it later.
            message_record = message_record.model_copy(
                update={
                    "metadata": {
                        **message_record.metadata,
                        "classifications": {
                            name: outcome.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
                            for name, outcome in rule_evaluation.classifications.items()
                        },
                    }
                }
            )

        # T-A.1: Run the metadata message-class classifier and cache the result.
        message_class, message_record = await self._apply_message_class_classifier(
            mailbox, message_record
        )

        message_record = await self._enrich_email_representation(
            message_record,
            raw_message,
            threading,
            resolution.conversation_id,
            mailbox.tenant_id,
            rule_evaluation,
            attachment_fetcher=attachment_fetcher,
        )

        if not backfill:
            # Before the message is stored: from then on the mail watch moves past it.
            await self._record_pending_arrival(
                mailbox, raw_message, message_record.message_id, resolution.conversation_id, rule_evaluation
            )

        if created:
            conversation = await self.create_conversation(
                mailbox.id,
                resolution.root_message_id,
                email_event,
                message_record=message_record,
                rule_evaluation=rule_evaluation,
                dispatch_wake=not backfill and not background_wake,
                tenant_id=mailbox.tenant_id,
            )
            if not backfill:
                self._schedule_message_digest(message_record)
            # Wire orchestration mode: promote based on the message class.
            conversation = await self._promote_orchestration_mode(
                mailbox.tenant_id, conversation, message_class
            )
            if not backfill:
                await self._finish_arrival(
                    mailbox,
                    raw_message,
                    message_record.message_id,
                    conversation.id,
                    email_event,
                    rule_evaluation,
                    background_wake=background_wake,
                )
            return ConversationIngestionResult(
                conversation_id=conversation.id,
                created=True,
                wake_requested=False if backfill else self._should_wake(conversation, email_event),
                matched_rules=list(rule_evaluation.matched_rule_ids if rule_evaluation else []),
            )

        assert conversation is not None
        state_changed = False
        if not backfill and conversation.state in {ConversationState.PAUSED, ConversationState.COMPLETED}:
            conversation = await self.resume_conversation(
                mailbox.tenant_id,
                conversation.id,
                resumed_by="email-received",
                dispatch_wake=False,
            )
            state_changed = True
        await self._persistence.upsert_message(message_record)
        await self._run_message_index_hook(message_record)
        if not backfill:
            self._schedule_message_digest(message_record)
        # A reply threading into an existing conversation may arrive in a mailbox that
        # has no view yet (e.g. someone newly on the thread) — ensure one exists.
        await self._ensure_mailbox_view(mailbox.tenant_id, conversation.id, mailbox.id)
        conversation = await self._refresh_conversation_from_message(
            conversation,
            payload,
            rule_evaluation,
        )
        # Wire orchestration mode: promote based on the message class.
        conversation = await self._promote_orchestration_mode(
            mailbox.tenant_id, conversation, message_class
        )
        await self.append_event(
            mailbox.tenant_id,
            conversation.id,
            email_event,
            dispatch_wake=not backfill and not background_wake,
        )
        await self._append_rule_fired_events(mailbox.tenant_id, conversation.id, rule_evaluation, email_event)
        if not backfill:
            await self._finish_arrival(
                mailbox,
                raw_message,
                message_record.message_id,
                conversation.id,
                email_event,
                rule_evaluation,
                background_wake=background_wake,
            )
        return ConversationIngestionResult(
            conversation_id=conversation.id,
            created=False,
            state_changed=state_changed,
            wake_requested=False if backfill else self._should_wake(conversation, email_event),
            matched_rules=list(rule_evaluation.matched_rule_ids if rule_evaluation else []),
        )


    async def _finish_arrival(
        self,
        mailbox: Any,
        raw_message: RawMessage,
        message_id: str,
        conversation_id: str,
        email_event: Event,
        rule_evaluation: Any,
        *,
        background_wake: bool,
    ) -> None:
        """A program's ``move:`` for the arrived message, after the agent's turn on it: the
        turn works on the message where it arrived (a Graph message's id changes when it
        moves). Inline ingest has already run that turn. With ``background_wake`` the turn
        runs now as a task and the move follows it there."""

        async def move() -> None:
            await self._complete_arrival(mailbox, raw_message, message_id, conversation_id, rule_evaluation)

        if background_wake and self._wake_dispatcher is not None:
            conversation = await self._persistence.get_conversation(mailbox.tenant_id, conversation_id)
            if self._should_wake(conversation, email_event):
                self._spawn_background_wake(
                    mailbox.tenant_id, conversation_id, email_event, limited=True, then=move
                )
                return
        await move()
