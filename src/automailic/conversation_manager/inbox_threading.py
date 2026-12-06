"""InboxThreadingMixin for ConversationManager."""

from __future__ import annotations

import logging

from automailic.domain import ConversationRecord, Mailbox, MailboxView, MessageClass, MessageRecord, utc_now
from automailic.email import RawMessage
from automailic.events import EmailReceivedPayload
from automailic.identity import ParentConversationRef, SubjectMatchCandidate, make_synthetic_message_id, normalize_subject
from automailic.persistence.base import PersistenceNotFoundError
from automailic.rules import AutomationStartPolicy, RuleEvaluationContext, RuleEvaluationResult
from typing import Any
from automailic.conversation_manager.models import ConversationFilters

logger = logging.getLogger(__name__)

class InboxThreadingMixin:
    def _conversation_metadata_with_rule_effects(
        self,
        current_metadata: dict[str, Any],
        rule_evaluation: RuleEvaluationResult | None,
    ) -> dict[str, Any]:
        metadata = dict(current_metadata)
        metadata.setdefault("initialization_policy", AutomationStartPolicy.USER_INPUT)
        if rule_evaluation is None:
            return metadata
        effects = rule_evaluation.merged_effects
        if rule_evaluation.produced_tags:
            metadata["tags"] = list(dict.fromkeys([*metadata.get("tags", []), *rule_evaluation.produced_tags]))
        if effects.initialization_policy is not None:
            metadata["initialization_policy"] = effects.initialization_policy
            source_rule = next(
                (rule.id for rule in rule_evaluation.matched_rules if rule.effects.initialization_policy is not None),
                None,
            )
            if source_rule is not None:
                metadata["initialization_policy_rule_id"] = source_rule
        if effects.route is not None:
            routing = effects.route.model_dump(mode="json", exclude_none=True)
            route_rule = next(
                (rule.id for rule in rule_evaluation.matched_rules if rule.effects.route is not None),
                None,
            )
            if route_rule is not None:
                routing["rule_id"] = route_rule
            metadata["routing"] = routing
        if effects.set_priority is not None:
            metadata["priority"] = effects.set_priority
            source_rule = next(
                (rule.id for rule in rule_evaluation.matched_rules if rule.effects.set_priority is not None),
                None,
            )
            if source_rule is not None:
                metadata["priority_rule_id"] = source_rule
        if effects.set_response_policy is not None:
            metadata["response_policy"] = effects.set_response_policy
            source_rule = next(
                (rule.id for rule in rule_evaluation.matched_rules if rule.effects.set_response_policy is not None),
                None,
            )
            if source_rule is not None:
                metadata["response_policy_rule_id"] = source_rule
        # Domain 13 — record WHY a thread was contained so the UI can warn the user (with the
        # offending rule's name) before they submit a new turn into a possibly-poisoned thread.
        if effects.contain:
            source_rule = next(
                (rule for rule in rule_evaluation.matched_rules if rule.effects.contain),
                None,
            )
            metadata["contained_reason"] = (
                f"Frozen by rule '{source_rule.name}' — possible jailbreak / prompt injection."
                if source_rule is not None
                else "Frozen — possible jailbreak / prompt injection."
            )
            if source_rule is not None:
                metadata["contained_rule_id"] = source_rule.id
        return metadata

    # ------------------------------------------------------------------
    # Domain 10 Lane B — Inbox plane
    # ------------------------------------------------------------------

    async def apply_inbox_pass(
        self,
        view: MailboxView,
        message: MessageRecord,
        tags: list[str] | None = None,
    ) -> MailboxView:
        """Deterministic, token-free inbox pass for one mailbox view.

        Runs the org program and this view's mailbox program against the message's
        facts (its tags, plus any ``tags`` handed in) and materialises the result onto
        the ``MailboxView``: folder placement, labels and priority flag. No model calls.
        """
        handoff_tags = list(tags or [])
        if self._rules_engine is None:
            merged_labels = list(view.labels)
            for lbl in handoff_tags:
                if lbl not in merged_labels:
                    merged_labels.append(lbl)
            updated_view = view.model_copy(update={"labels": merged_labels, "updated_at": utc_now()})
            await self._persistence.upsert_mailbox_view(updated_view)
            return updated_view

        context = RuleEvaluationContext(
            tenant_id=view.tenant_id,
            mailbox_id=view.mailbox_id,
            sender=message.from_address,
            recipients=[*message.to, *message.cc],
            subject=message.subject,
            labels=list(view.labels),
            tags=list(dict.fromkeys([*message.tags, *handoff_tags])),
            folder=view.folder,
            has_attachment=bool(message.metadata.get("has_attachment", False)),
            metadata=dict(message.metadata),
        )
        effects = (await self._rules_engine.evaluate_rules(context)).merged_effects

        updates: dict[str, Any] = {}
        if effects.route is not None and effects.route.folder is not None:
            updates["folder"] = effects.route.folder
        merged_labels = list(view.labels)
        for lbl in [*effects.set_label, *(effects.route.applied_labels() if effects.route is not None else []), *handoff_tags]:
            if lbl not in merged_labels:
                merged_labels.append(lbl)
        updates["labels"] = merged_labels
        merged_flags = list(view.flags)
        if effects.set_priority is not None:
            merged_flags = [f for f in merged_flags if not f.startswith("priority:")]
            merged_flags.append(f"priority:{effects.set_priority}")
        updates["flags"] = merged_flags
        updates["updated_at"] = utc_now()
        updated_view = view.model_copy(update=updates)
        await self._persistence.upsert_mailbox_view(updated_view)
        return updated_view

    async def fan_out_inbox_pass(
        self,
        tenant_id: str,
        conversation_id: str,
        message: MessageRecord,
        tags: list[str] | None = None,
    ) -> list[MailboxView]:
        """Run ``apply_inbox_pass`` for every view attached to the conversation."""
        views = await self._persistence.list_mailbox_views_by_conversation(tenant_id, conversation_id)
        updated: list[MailboxView] = []
        for view in views:
            updated.append(await self.apply_inbox_pass(view, message, tags))
        return updated

    async def viewer_message_class(
        self,
        message: MessageRecord,
        viewer_mailbox_id: str,
    ) -> MessageClass:
        """T-B.2: Derive the viewer-relative message class for a MailboxView.

        ``PERSONAL_INBOUND`` is a viewer-relative refinement of ``INBOUND``: the
        viewing user is explicitly a named recipient of the message (To/Cc), so the
        message is personally addressed to them.  A DL-addressed message is ``INBOUND``
        for the DL but may be ``PERSONAL_INBOUND`` for a member who is *also* named
        on To/Cc.

        This does not re-run the full metadata classifier — it refines the cached
        class stored in ``message.metadata``.
        """
        from automailic.identity import cached_message_class

        base_class = cached_message_class(message.metadata)
        # If not yet cached or not INBOUND, return as-is (None treated as no refinement possible).
        if base_class is None or base_class != MessageClass.INBOUND:
            return base_class if base_class is not None else MessageClass.INBOUND

        # Resolve the mailbox address to check if the viewer is a named recipient.
        try:
            mailbox = await self._persistence.get_mailbox(message.tenant_id, viewer_mailbox_id)
            viewer_address = mailbox.address.lower() if mailbox.address else None
        except PersistenceNotFoundError:
            return base_class

        if viewer_address is None:
            return base_class

        all_recipients = {addr.lower() for addr in (*message.to, *message.cc, *message.bcc)}
        if viewer_address in all_recipients:
            return MessageClass.PERSONAL_INBOUND
        return MessageClass.INBOUND

    async def list_conversations_for_mailbox(
        self,
        tenant_id: str,
        mailbox_id: str,
        filters: "ConversationFilters | None" = None,
    ) -> list[ConversationRecord]:
        """T-B.2: View-based conversation listing for a mailbox.

        Returns the UNION of:
        - Conversations where ``ConversationRecord.mailbox_id == mailbox_id`` (origin mailbox, existing behaviour).
        - Conversations where a ``MailboxView`` exists for ``mailbox_id`` (fan-out / DL recipient copies).

        This means non-origin DL recipients see the conversation in their own inbox
        even though they are not the origin mailbox.  The origin fallback is preserved
        so paths that haven't been updated to emit views still work.
        """
        filters = filters or ConversationFilters()

        # 1. Origin-mailbox conversations (existing path).
        # Do not propagate `limit` to the origin query — we apply it after the UNION so
        # that a limit of N returns the N most recent conversations across both sets, not
        # the first N origin conversations with view-membership conversations added after.
        origin_filter = filters.model_copy(update={"mailbox_id": mailbox_id, "limit": None})
        origin_conversations = await self.list_conversations(tenant_id, origin_filter)
        seen_ids: set[str] = {c.id for c in origin_conversations}

        # 2. View-membership conversations (fan-out copies).
        views = await self._persistence.list_mailbox_views_by_mailbox(tenant_id, mailbox_id)
        view_conversations: list[ConversationRecord] = []
        for view in views:
            if view.conversation_id in seen_ids:
                continue
            try:
                conversation = await self._persistence.get_conversation(tenant_id, view.conversation_id)
            except PersistenceNotFoundError:
                continue
            # Apply the non-mailbox_id filters from the caller's filters.
            if filters.state is not None and conversation.state != filters.state:
                continue
            if filters.automation_mode is not None and conversation.automation_mode != filters.automation_mode:
                continue
            if (
                filters.has_pending_approvals is not None
                and (conversation.pending_approvals > 0) != filters.has_pending_approvals
            ):
                continue
            if filters.participant is not None and filters.participant.lower() not in {
                p.lower() for p in conversation.participants
            }:
                continue
            if filters.label is not None and filters.label not in conversation.labels:
                continue
            seen_ids.add(view.conversation_id)
            view_conversations.append(conversation)

        combined = [*origin_conversations, *view_conversations]
        if filters.limit is not None:
            combined = combined[: filters.limit]
        return combined

    async def _resolve_mailbox(self, mailbox_id: str, *, tenant_id: str | None = None) -> Mailbox:
        """The mailbox ``mailbox_id`` — in ``tenant_id`` when given (callers that know the
        tenant must pass it: mailbox ids like ``"primary"`` repeat across tenants). Without
        a tenant, an id that exists in more than one tenant is refused rather than
        resolved to whichever tenant happens to list first."""
        if tenant_id is not None:
            return await self._persistence.get_mailbox(tenant_id, mailbox_id)
        matches = [
            mailbox
            for tenant in await self._persistence.list_tenants()
            for mailbox in await self._persistence.list_mailboxes(tenant.id)
            if mailbox.id == mailbox_id
        ]
        if not matches:
            raise PersistenceNotFoundError("Mailbox")
        if len(matches) > 1:
            raise ValueError(
                f"mailbox id {mailbox_id!r} exists in several tenants; pass tenant_id to resolve it"
            )
        return matches[0]

    async def _parent_lookup(self, tenant_id: str, message_id: str) -> ParentConversationRef | None:
        conversation = await self._persistence.find_conversation_by_message_id(tenant_id, message_id)
        if conversation is None:
            return None
        return ParentConversationRef(
            conversation_id=conversation.id,
            root_message_id=conversation.root_message_id,
        )

    async def _subject_candidates(self, tenant_id: str) -> list[SubjectMatchCandidate]:
        return [
            SubjectMatchCandidate(
                conversation_id=conversation.id,
                normalized_subject=normalize_subject(conversation.subject),
                participants=frozenset(participant.lower() for participant in conversation.participants),
            )
            for conversation in await self._persistence.list_conversations(tenant_id)
        ]

    def _normalized_headers(self, raw_message: RawMessage) -> dict[str, str]:
        headers = dict(raw_message.raw_headers)
        if raw_message.message_id and "Message-ID" not in headers and "Message-Id" not in headers:
            headers["Message-ID"] = f"<{raw_message.message_id}>"
        if "Message-ID" not in headers and "Message-Id" not in headers:
            synthetic = make_synthetic_message_id(headers, raw_message.text_body or raw_message.html_body or "")
            headers["Message-ID"] = f"<{synthetic}>"
        return headers

    def _email_received_payload(self, threading: Any, raw_message: RawMessage) -> EmailReceivedPayload:
        sender = self._first_address(raw_message.raw_headers.get("From", ""))
        return EmailReceivedPayload(
            message_id=threading.message_id,
            in_reply_to=threading.in_reply_to,
            references=list(threading.references),
            from_address=sender,
            from_name=self._first_display_name(raw_message.raw_headers.get("From", "")),
            to=self._addresses(raw_message.raw_headers.get("To", "")),
            cc=self._addresses(raw_message.raw_headers.get("Cc", "")),
            subject=threading.subject,
            date=self._message_date(raw_message),
            snippet=self._snippet(raw_message),
            attachments=[attachment.filename for attachment in raw_message.attachments],
            flags=raw_message.flags,
            labels=raw_message.labels or raw_message.folders,
        )

