"""OrchestrationMixin for ConversationManager."""

from __future__ import annotations

import json
import logging
from functools import partial

from automailic.alerts import AlertSeverity, AlertSource, audience_from_spec, get_alert_store, severity_from_spec
from automailic.domain import AutomationMode, ConversationRecord, Mailbox, MessageClass, MessageRecord, OrchestrationMode, resolve_orchestration_mode, utc_now
from automailic.email import RawMessage, folder_name_of
from automailic.events import EmailMovedPayload, EmailReceivedPayload, Event, EventSource, EventType, RuleDryRunPayload, RuleEscalatePayload, RuleFiredPayload, RuleNotifyPayload, create_event
from automailic.identity import apply_metadata_classifier
from automailic.persistence.base import PersistenceNotFoundError
from automailic.rules import AutomationStartPolicy, RoutingAction, RuleDefinition, RuleEvaluationContext, RuleEvaluationResult
from typing import Any

logger = logging.getLogger(__name__)

# What a program does to a message as it arrives (copy, mark, move, schedule `later:`) runs
# after the agent's turn on it, so it can outlive the ingest that decided it. Until it has
# run, it is kept here (tenant config, one key per message) so a server stopped in between
# does it at the next start instead of never (``resume_pending_arrivals``).
_PENDING_ARRIVAL_PREFIX = "arrival_pending:"


def _pending_arrival_key(conversation_id: str, message_id: str) -> str:
    return f"{_PENDING_ARRIVAL_PREFIX}{conversation_id}:{message_id}"


def _has_arrival_work(rule_evaluation: RuleEvaluationResult | None) -> bool:
    if rule_evaluation is None:
        return False
    effects = rule_evaluation.merged_effects
    route = effects.route
    moves = route is not None and route.action is RoutingAction.MOVE_TO_FOLDER and bool(route.folder)
    return bool(effects.copy_to or effects.mark or effects.later or moves)


class OrchestrationMixin:
    async def _get_default_automation_mode(self, tenant_id: str) -> AutomationMode:
        raw_value = await self._persistence.get_config(tenant_id, "automation.default_mode")
        return AutomationMode(raw_value) if raw_value is not None else AutomationMode.MANUAL

    async def _get_org_orchestration_enabled(self, tenant_id: str) -> bool:
        """Return True when the tenant has enabled organisation-scale orchestration.

        Reads ``org_orchestration_enabled`` from tenant config; defaults to False
        (individual-first baseline). Callers may also pass a mailbox-level override
        in the future (T-B.2 shared-mailbox per-mailbox override), but the per-tenant
        setting is the correct gate for Lane A.
        """
        raw_value = await self._persistence.get_config(tenant_id, "org_orchestration_enabled")
        return bool(raw_value) if raw_value is not None else False

    async def _apply_message_class_classifier(
        self,
        mailbox: Mailbox,
        message_record: MessageRecord,
    ) -> tuple[MessageClass, MessageRecord]:
        """Run the metadata message-class classifier (T-A.1) and persist the result.

        Idempotent: if ``METADATA_CLASSIFIER_VERSION`` is already in
        ``message_record.metadata["classifiers_run"]`` the cached value is returned
        and the record is not modified.

        Returns ``(MessageClass, updated_message_record)``.
        """
        # Owned-domain lookup: read from config or fall back to the mailbox's domain.
        raw_owned = await self._persistence.get_config(
            mailbox.tenant_id, "owned_domains"
        )
        if isinstance(raw_owned, list):
            owned_domains: frozenset[str] = frozenset(str(d).lower() for d in raw_owned)
        elif mailbox.address:
            # Fallback: treat the mailbox owner's domain as the sole owned domain.
            at = mailbox.address.rfind("@")
            owned_domains = frozenset([mailbox.address[at + 1:].lower()]) if at >= 0 else frozenset()
        else:
            owned_domains = frozenset()

        message_class, updated_metadata = apply_metadata_classifier(
            from_address=message_record.from_address,
            to=message_record.to,
            cc=message_record.cc,
            headers=message_record.headers,
            owned_domains=owned_domains,
            in_reply_to=message_record.in_reply_to,
            existing_metadata=dict(message_record.metadata),
        )
        # Return an updated record with the classifier result in metadata.
        # apply_metadata_classifier is idempotent: if already cached it returns the
        # same values; model_copy with the same metadata is cheap.
        return message_class, message_record.model_copy(update={"metadata": updated_metadata})

    async def activate_personal_orchestration(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        fork_global_context: bool = True,
    ) -> ConversationRecord:
        """Activate personal orchestration for a conversation (Domain 10 §5 / T-C.2).

        Sets ``orchestration_mode`` to ``PERSONAL``.  When *fork_global_context* is
        True (default), the existing ``orchestration_handoff`` from the global run is
        inherited so the personal run starts with the shared context already applied.
        When False the personal run starts fresh with no inherited context.

        Safe to call even if mode is already ``PERSONAL`` (idempotent).
        """
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        if conversation.orchestration_mode == OrchestrationMode.PERSONAL:
            return conversation
        metadata = dict(conversation.metadata)
        if not fork_global_context:
            metadata.pop("orchestration_handoff", None)
        metadata["personal_orchestration_fork"] = fork_global_context
        updated = conversation.model_copy(
            update={
                "orchestration_mode": OrchestrationMode.PERSONAL,
                "metadata": metadata,
            }
        )
        return await self._persistence.upsert_conversation(updated)

    async def start_global_orchestration(
        self,
        tenant_id: str,
        conversation_id: str,
    ) -> tuple[ConversationRecord, bool]:
        """Promote a conversation to ``ORG_SHARED`` and signal that the global run should
        launch (Domain 10 §4 / T-C.3).

        Returns ``(updated_conversation, launched)`` where *launched* is True if the
        promotion happened (mode was not already ``ORG_SHARED``), False if the
        conversation was already running org-shared orchestration.

        The caller is responsible for dispatching the actual wake/trigger to
        ``AgentRuntime`` after receiving ``launched=True``.
        """
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        if conversation.orchestration_mode == OrchestrationMode.ORG_SHARED:
            return conversation, False
        updated = conversation.model_copy(
            update={"orchestration_mode": OrchestrationMode.ORG_SHARED}
        )
        updated = await self._persistence.upsert_conversation(updated)
        return updated, True

    async def mark_non_actionable(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        reason: str | None = None,
    ) -> ConversationRecord:
        """T-C.5: Mark a conversation as non-actionable.

        A non-actionable conversation will not trigger further automation runs.
        This is a soft toggle — it can be unset by updating the conversation. The
        ``non_actionable`` flag is checked in ``_should_wake`` so automated runs are
        suppressed but the conversation remains ACTIVE (agents can still be invoked
        manually).
        """
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        metadata = dict(conversation.metadata)
        if reason:
            metadata["non_actionable_reason"] = reason
        updated = conversation.model_copy(
            update={"non_actionable": True, "metadata": metadata}
        )
        return await self._persistence.upsert_conversation(updated)

    async def set_contained(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        contained: bool,
        reason: str | None = None,
    ) -> ConversationRecord:
        """Domain 13: set or clear the security freeze on a conversation.

        Containment (from the ``contain`` rule effect) freezes the thread to AUTOMATION — every
        automated wake is suppressed so the agent never acts on a poisoned thread, while a human
        can still engage it (gated by a click-through warning). It deliberately raises NO alert:
        a jailbreak thread is junk to ignore, not an incident to escalate. This method is the
        deliberate clear (or re-set) of that flag."""
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        metadata = dict(conversation.metadata)
        if contained and reason:
            metadata["contained_reason"] = reason
        elif not contained:
            metadata.pop("contained_reason", None)
        updated = conversation.model_copy(
            update={"contained": contained, "metadata": metadata}
        )
        return await self._persistence.upsert_conversation(updated)

    async def record_outbound_metrics(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        sent_message_id: str,
        author: str | None = None,
        action_taken: str = "reply",
        latency_ms: int | None = None,
        extracted_details: dict[str, Any] | None = None,
    ) -> ConversationRecord:
        """T-C.5: Record outbound processing metrics on the canonical conversation.

        Stores response latency, action taken, extracted details (e.g. quoted price),
        and author identity in conversation metadata under ``outbound_metrics``.
        These are accumulated (not overwritten) so a thread with multiple replies
        carries a full audit trail.
        """
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        metrics_list: list[dict[str, Any]] = list(
            conversation.metadata.get("outbound_metrics", [])
        )
        entry: dict[str, Any] = {
            "message_id": sent_message_id,
            "action_taken": action_taken,
            "recorded_at": utc_now().isoformat(),
        }
        if author is not None:
            entry["author"] = author
        if latency_ms is not None:
            entry["latency_ms"] = latency_ms
        if extracted_details:
            entry["extracted_details"] = extracted_details
        metrics_list.append(entry)
        metadata = {**conversation.metadata, "outbound_metrics": metrics_list}
        return await self._persistence.upsert_conversation(
            conversation.model_copy(update={"metadata": metadata})
        )

    async def resolve_outbound_initiated_automation(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        recipients: list[str],
    ) -> ConversationRecord:
        """T-C.5: Resolve automation mode for an outbound-initiated conversation.

        When a new conversation is initiated outbound (e.g. a rep sends the first
        message), orchestration is determined by recipient classification:
        - Recipients matching a registered DL or shared-mailbox address → ``ORG_SHARED``
          (the org's shared orchestration handles the reply).
        - A single-user recipient → ``PERSONAL`` (the sender's personal run handles it).
        - Uncategorised / multiple individual recipients → no change (manual).

        This is configurable: the tenant may override the default logic via the
        ``outbound_automation_resolution`` config key. Currently only the default
        policy (recipient-type → mode) is implemented; a future version may support
        custom rules.
        """
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        # Already pinned — honour it.
        if conversation.orchestration_mode in {
            OrchestrationMode.ORG_SHARED,
            OrchestrationMode.PERSONAL,
        }:
            return conversation

        # Check if any recipient is a registered DL or shared-mailbox address.
        recipient_addresses = {addr.lower() for addr in recipients if addr}
        try:
            groups = await self._persistence.list_groups(tenant_id)
        except Exception:  # noqa: BLE001 - persistence may not support groups yet
            groups = []
        dl_addresses: set[str] = set()
        for group in groups:
            if group.email_address:
                dl_addresses.add(group.email_address.lower())

        if dl_addresses & recipient_addresses:
            # A DL/shared-mailbox recipient → promote to org-shared.
            updated = conversation.model_copy(
                update={"orchestration_mode": OrchestrationMode.ORG_SHARED}
            )
        elif len(recipients) == 1:
            # Single user recipient → personal orchestration for the sender.
            updated = conversation.model_copy(
                update={"orchestration_mode": OrchestrationMode.PERSONAL}
            )
        else:
            return conversation

        return await self._persistence.upsert_conversation(updated)

    async def _promote_orchestration_mode(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        message_class: MessageClass,
    ) -> ConversationRecord:
        """Promote ``conversation.orchestration_mode`` if the new message warrants it.

        Uses ``resolve_orchestration_mode`` (frozen Lane 0 contract). Persists only
        when the mode actually changes to avoid unnecessary writes.
        """
        org_enabled = await self._get_org_orchestration_enabled(tenant_id)
        new_mode = resolve_orchestration_mode(
            conversation.orchestration_mode,
            message_class,
            org_orchestration_enabled=org_enabled,
        )
        if new_mode == conversation.orchestration_mode:
            return conversation
        updated = conversation.model_copy(update={"orchestration_mode": new_mode})
        return await self._persistence.upsert_conversation(updated)

    async def _record_pending_arrival(
        self,
        mailbox: Any,
        raw_message: RawMessage,
        message_id: str,
        conversation_id: str,
        rule_evaluation: RuleEvaluationResult | None,
    ) -> None:
        """Keep what the program will do to this message on arrival, before the message is
        stored: once it is stored, the mail watch moves past it, and only this record says
        the work is still owed. Best effort; nothing is kept when there is nothing to do."""
        if not _has_arrival_work(rule_evaluation):
            return
        assert rule_evaluation is not None
        entry = {
            "mailbox_id": mailbox.id,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "provider_message_id": raw_message.provider_message_id,
            "folders": list(raw_message.folders),
            "folder_name": raw_message.provider_metadata.get("folder_name"),
            # Only what the arrival work reads: the merged effects, and the steps that
            # scheduled a `later:` (it is filed under the step's name). No mail content.
            "rule_evaluation": {
                "merged_effects": rule_evaluation.merged_effects.model_dump(mode="json"),
                "matched_rules": [
                    rule.model_dump(mode="json") for rule in rule_evaluation.matched_rules if rule.effects.later
                ],
            },
            "recorded_at": utc_now().isoformat(),
        }
        try:
            await self._persistence.set_config(
                mailbox.tenant_id, _pending_arrival_key(conversation_id, message_id), entry
            )
        except Exception:  # noqa: BLE001 - never let the bookkeeping break ingestion
            logger.warning("could not record the pending arrival work for %s", message_id, exc_info=True)

    async def _complete_arrival(
        self,
        mailbox: Any,
        raw_message: RawMessage,
        message_id: str,
        conversation_id: str,
        rule_evaluation: RuleEvaluationResult | None,
    ) -> None:
        """Do the program's arrival work for a message, then drop its pending record."""
        await self._apply_arrival_routing(mailbox, raw_message, message_id, conversation_id, rule_evaluation)
        if _has_arrival_work(rule_evaluation):
            try:
                await self._persistence.delete_config(
                    mailbox.tenant_id, _pending_arrival_key(conversation_id, message_id)
                )
            except Exception:  # noqa: BLE001
                logger.warning("could not clear the pending arrival work for %s", message_id, exc_info=True)

    async def resume_pending_arrivals(
        self,
        tenant_id: str,
        *,
        conversation_id: str | None = None,
        exclude: set[str] | frozenset[str] = frozenset(),
    ) -> list[str]:
        """Do the arrival work a stopped server left undone (copy, mark, move, `later:`).

        Run at start-up, after ``reconcile_pending_wakes``: a conversation it re-ran a turn
        for gets its arrival work after that turn (as on arrival), so pass those in
        ``exclude``. A record whose message was never stored is dropped: the mail watch has
        not moved past that message, so it arrives again and the program runs anew.
        Best effort per message. Returns the message ids whose work was done."""
        prefix = _PENDING_ARRIVAL_PREFIX + (f"{conversation_id}:" if conversation_id else "")
        done: list[str] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix=prefix):
            try:
                entry = await self._persistence.get_config(tenant_id, key)
                if not isinstance(entry, dict) or entry.get("conversation_id") in exclude:
                    continue
                message_id = str(entry["message_id"])
                try:
                    await self._persistence.get_message(tenant_id, message_id)
                except PersistenceNotFoundError:
                    await self._persistence.delete_config(tenant_id, key)
                    continue
                mailbox = await self._resolve_mailbox(str(entry["mailbox_id"]), tenant_id=tenant_id)
                folder_name = entry.get("folder_name")
                raw_message = RawMessage(
                    provider_message_id=str(entry["provider_message_id"]),
                    message_id=message_id,
                    folders=list(entry.get("folders") or []),
                    provider_metadata={"folder_name": folder_name} if folder_name else {},
                )
                rule_evaluation = RuleEvaluationResult.model_validate(entry["rule_evaluation"])
                await self._complete_arrival(
                    mailbox, raw_message, message_id, str(entry["conversation_id"]), rule_evaluation
                )
                done.append(message_id)
            except Exception:  # noqa: BLE001 - one bad record must not stop the rest
                logger.exception("could not resume the pending arrival work %s", key)
        if done:
            logger.info("resumed the program's arrival work for %d message(s)", len(done))
        return done

    async def _apply_arrival_routing(
        self,
        mailbox: Any,
        raw_message: RawMessage,
        message_id: str,
        conversation_id: str,
        rule_evaluation: RuleEvaluationResult | None,
    ) -> None:
        """Carry out a program's `move:` as the message arrives, so the program means
        what it says even when no agent run follows (e.g. `assistant: off`). Best
        effort: on failure the move is left to the next agent run, as before."""
        if rule_evaluation is None:
            return
        effects = rule_evaluation.merged_effects
        provider_id: str | None = raw_message.provider_message_id
        # Copies first, from where the message arrived; it stays there (a later move takes it on).
        if effects.copy_to and self._copy is not None:
            for folder in effects.copy_to:
                try:
                    await self._copy(mailbox.tenant_id, mailbox.id, raw_message.provider_message_id, folder)
                except Exception:  # noqa: BLE001 - never let a provider hiccup break ingestion
                    logger.warning("program copy of %s to %r failed", message_id, folder, exc_info=True)
        # Flags next, before a move changes the message's id.
        marks = {
            {"read": "read", "unread": "read", "flagged": "starred", "unflagged": "starred"}[word]: word in ("read", "flagged")
            for word in effects.mark
        }
        if marks and self._mark is not None:
            try:
                await self._mark(mailbox.tenant_id, mailbox.id, raw_message.provider_message_id, marks)
            except Exception:  # noqa: BLE001 - never let a provider hiccup break ingestion
                logger.warning("program mark of %s as %s failed", message_id, effects.mark, exc_info=True)
        route = effects.route
        moved = False
        if self._route is not None and route is not None and route.action is RoutingAction.MOVE_TO_FOLDER and route.folder:
            current = folder_name_of(raw_message)
            if current is None or current.strip().lower() != route.folder.strip().lower():
                try:
                    provider_id = await self._route(mailbox.tenant_id, mailbox.id, raw_message.provider_message_id, route.folder)
                    moved = True
                except Exception:  # noqa: BLE001 - never let a provider hiccup break ingestion
                    logger.warning(
                        "program move of %s to %r failed; the next agent run will retry", message_id, route.folder,
                        exc_info=True,
                    )
                    provider_id = None
        await self._schedule_later(mailbox, provider_id, message_id, conversation_id, rule_evaluation)
        if not moved:
            return
        conversation = await self._persistence.get_conversation(mailbox.tenant_id, conversation_id)
        applied = list(conversation.metadata.get("applied_routing", []))
        signature = f"route:{message_id}:{route.action}"
        if signature not in applied:
            await self._persistence.upsert_conversation(
                conversation.model_copy(
                    update={"metadata": {**conversation.metadata, "applied_routing": [*applied, signature]}}
                )
            )
        try:
            message = await self._persistence.get_message(mailbox.tenant_id, message_id)
            await self._persistence.upsert_message(
                message.model_copy(update={"metadata": {**message.metadata, "folder": route.folder}})
            )
        except Exception:  # noqa: BLE001
            logger.debug("could not record the new folder of %s", message_id, exc_info=True)
        # The conversation summary reads the thread's folder from the event stream: record the
        # move as the same `email.moved` event the email.move tool and the mail API's move
        # append — unless the thread already shows it (an inline agent run's email.move).
        try:
            shown = await self.get_conversation_folder(mailbox.tenant_id, conversation_id)
            if (shown or "").strip().lower() != route.folder.strip().lower():
                await self.append_event(
                    mailbox.tenant_id,
                    conversation_id,
                    create_event(
                        conversation_id,
                        EventType.EMAIL_MOVED,
                        EventSource(kind="system", identity="rules-engine"),
                        EmailMovedPayload(message_id=message_id, from_folder=current or "unknown", to_folder=route.folder),
                    ),
                    dispatch_wake=False,
                )
        except Exception:  # noqa: BLE001 - the move is done; only the thread's record of it failed
            logger.warning("could not record the program move of %s on its thread", message_id, exc_info=True)

    async def _schedule_later(
        self,
        mailbox: Any,
        provider_id: str | None,
        message_id: str,
        conversation_id: str,
        rule_evaluation: RuleEvaluationResult,
    ) -> None:
        """Queue each `later:` of the steps that fired, against where the message is now."""
        entries = rule_evaluation.merged_effects.later
        if not entries or self._delayed_actions is None:
            return
        if provider_id is None:
            logger.warning("program later: can't tell where %s went after its move; nothing scheduled", message_id)
            return
        for entry in entries:
            step = next(
                (rule.name for rule in rule_evaluation.matched_rules if entry in rule.effects.later), None
            )
            signature = f"{step or '-'}:{json.dumps(entry, sort_keys=True)}"
            try:
                await self._delayed_actions.schedule(
                    mailbox.tenant_id,
                    mailbox.id,
                    provider_id,
                    after_seconds=int(entry["after"]),
                    actions=list(entry["do"]),
                    signature=signature,
                    message_id=message_id,
                    conversation_id=conversation_id,
                    step=step,
                )
            except Exception:  # noqa: BLE001 - never let the scheduler break ingestion
                logger.warning("program later: couldn't schedule %s for %s", entry, message_id, exc_info=True)

    async def _evaluate_message_rules(
        self,
        tenant_id: str,
        payload: EmailReceivedPayload,
        raw_message: RawMessage,
        conversation: ConversationRecord | None,
        *,
        mailbox_id: str | None = None,
    ) -> RuleEvaluationResult | None:
        """The message-arrival program run: org program, then this mailbox's program,
        with inline classifiers live (when a model is configured)."""
        if self._rules_engine is None:
            return None
        default_mode = conversation.automation_mode if conversation else await self._get_default_automation_mode(tenant_id)
        body = raw_message.text_body or raw_message.html_body or ""
        message_text = f"Subject: {payload.subject or ''}\n\n{body}".strip()[:20_000]
        return await self._rules_engine.run_programs(
            RuleEvaluationContext(
                tenant_id=tenant_id,
                mailbox_id=mailbox_id,
                message_text=message_text if self._classify is not None else "",
                sender=payload.from_address,
                recipients=[*payload.to, *payload.cc],
                subject=payload.subject,
                # Programs see real labels and the folder's NAME (Graph reports an opaque id).
                labels=list(raw_message.labels),
                tags=list(conversation.metadata.get("tags", [])) if conversation else [],
                folder=folder_name_of(raw_message),
                has_attachment=bool(raw_message.attachments),
                attachment_types=[attachment.mime_type for attachment in raw_message.attachments],
                thread_length=(conversation.message_count + 1) if conversation else 1,
                automation_mode=default_mode,
                event_timestamp=payload.date,
                conversation_created_at=conversation.created_at if conversation else None,
                wake_source=AutomationStartPolicy.MESSAGE_RECEIVED,
            ),
            mailbox_id=mailbox_id,
            classify=partial(self._classify, tenant_id=tenant_id) if self._classify is not None else None,
        )

    async def _refresh_conversation_from_message(
        self,
        conversation: ConversationRecord,
        payload: EmailReceivedPayload,
        rule_evaluation: RuleEvaluationResult | None,
    ) -> ConversationRecord:
        conversation = await self._persistence.get_conversation(conversation.tenant_id, conversation.id)
        updates: dict[str, Any] = {
            "participants": sorted(
                {participant.lower() for participant in conversation.participants}
                | {participant.lower() for participant in self._participants_from_payload(payload)}
            ),
            "subject": payload.subject or conversation.subject,
        }
        if rule_evaluation is not None:
            if rule_evaluation.merged_effects.automation_mode is not None:
                updates["automation_mode"] = rule_evaluation.merged_effects.automation_mode
            # Domain 13 — soft stop: don't keep automating a thread a rule has disposed of
            # (e.g. spam routed to Junk). Latches the existing non_actionable flag; no alert.
            if rule_evaluation.merged_effects.stop_automation:
                updates["non_actionable"] = True
            # Domain 13 — security freeze. Latches on; only an operator clears it (so a later
            # benign message can't silently un-contain a thread flagged for prompt injection).
            if rule_evaluation.merged_effects.contain:
                updates["contained"] = True
            updates["rules_applied"] = list(
                dict.fromkeys([*conversation.rules_applied, *rule_evaluation.matched_rule_ids])
            )
            updates["active_tools"] = list(
                dict.fromkeys(
                    [
                        tool
                        for tool in [
                            *conversation.active_tools,
                            *rule_evaluation.merged_effects.enable_tools,
                        ]
                        if tool not in rule_evaluation.merged_effects.disable_tools
                    ]
                )
            )
            updates["active_skills"] = list(
                dict.fromkeys(
                    [*conversation.active_skills, *rule_evaluation.merged_effects.assign_skill]
                )
            )
            route_labels = (
                rule_evaluation.merged_effects.route.applied_labels()
                if rule_evaluation.merged_effects.route is not None
                else []
            )
            updates["labels"] = list(
                dict.fromkeys(
                    [*conversation.labels, *rule_evaluation.merged_effects.set_label, *route_labels]
                )
            )
            updates["metadata"] = self._conversation_metadata_with_rule_effects(
                dict(conversation.metadata),
                rule_evaluation,
            )
        return await self._persistence.upsert_conversation(conversation.model_copy(update=updates))

    async def _append_rule_fired_events(
        self,
        tenant_id: str,
        conversation_id: str,
        rule_evaluation: RuleEvaluationResult | None,
        trigger_event: Event,
    ) -> None:
        if rule_evaluation is None:
            return
        trace_by_rule_id = {trace.rule_id: trace for trace in rule_evaluation.trace if trace.matched}
        rules_source = EventSource(kind="system", identity="rules-engine")

        # Process live (non-dry_run) matched rules.
        for rule in rule_evaluation.matched_rules:
            trace = trace_by_rule_id.get(rule.id)
            if trace is None:
                continue
            await self.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.RULE_FIRED,
                    rules_source,
                    RuleFiredPayload(
                        rule_id=rule.id,
                        rule_name=rule.name,
                        match_reason="; ".join(trace.reasons),
                        effects_applied=sorted(rule.effects.model_dump(exclude_none=True).keys()),
                        trigger_event_id=trigger_event.id,
                    ),
                ),
                dispatch_wake=False,
            )
            # Emit a RULE_NOTIFY event for each notify entry so operators/integrations
            # can observe them without polling conversation state.
            for notify_entry in rule.effects.notify:
                await self.append_event(
                    tenant_id,
                    conversation_id,
                    create_event(
                        conversation_id,
                        EventType.RULE_NOTIFY,
                        rules_source,
                        RuleNotifyPayload(
                            rule_id=rule.id,
                            rule_name=rule.name,
                            notify_spec=notify_entry,
                            trigger_event_id=trigger_event.id,
                        ),
                    ),
                    dispatch_wake=False,
                )
                # Domain 13 — project the notify into the cross-conversation alert stream so
                # it reaches the operator's Attention surface, not just this buried timeline.
                self._raise_rule_alert(
                    tenant_id,
                    conversation_id,
                    rule,
                    trigger_event,
                    notify_entry,
                    kind="rule_notify",
                    default_severity=AlertSeverity.NOTICE,
                )
            # Emit a RULE_ESCALATE event when the rule specifies an escalate target.
            if rule.effects.escalate is not None:
                await self.append_event(
                    tenant_id,
                    conversation_id,
                    create_event(
                        conversation_id,
                        EventType.RULE_ESCALATE,
                        rules_source,
                        RuleEscalatePayload(
                            rule_id=rule.id,
                            rule_name=rule.name,
                            escalate_spec=rule.effects.escalate,
                            trigger_event_id=trigger_event.id,
                        ),
                    ),
                    dispatch_wake=False,
                )
                # Domain 13 — an escalate defaults to "needs you" (warning) severity.
                self._raise_rule_alert(
                    tenant_id,
                    conversation_id,
                    rule,
                    trigger_event,
                    rule.effects.escalate,
                    kind="rule_escalate",
                    default_severity=AlertSeverity.WARNING,
                )
            # Domain 13 — `contain` deliberately raises NO alert. A jailbreak/prompt-injection
            # thread is junk to be ignored, not an incident to escalate: surfacing it on the
            # Attention stream would hand the attacker visibility and pull a human into the
            # poisoned thread — the opposite of containment. It just freezes silently (the
            # conversation flag is set in the apply step); the only affordance is the
            # click-through warning if a human chooses to engage it.
            # Increment fire_count for every live match and persist it.
            if self._rules_engine is not None:
                await self._rules_engine.increment_fire_count(tenant_id, rule.id)

        # Process dry_run matched rules — emit RULE_DRY_RUN but do NOT apply effects.
        # Dry_run rules still count as matched for fire_count purposes (they fired;
        # only their effects were suppressed).
        for rule in rule_evaluation.dry_run_rules:
            trace = trace_by_rule_id.get(rule.id)
            if trace is None:
                continue
            await self.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.RULE_DRY_RUN,
                    rules_source,
                    RuleDryRunPayload(
                        rule_id=rule.id,
                        rule_name=rule.name,
                        match_reason="; ".join(trace.reasons),
                        effects_would_apply=sorted(rule.effects.model_dump(exclude_none=True).keys()),
                        trigger_event_id=trigger_event.id,
                    ),
                ),
                dispatch_wake=False,
            )
            if self._rules_engine is not None:
                await self._rules_engine.increment_fire_count(tenant_id, rule.id)

    def _raise_rule_alert(
        self,
        tenant_id: str,
        conversation_id: str,
        rule: "RuleDefinition",
        trigger_event: Event,
        spec: dict[str, Any],
        *,
        kind: str,
        default_severity: AlertSeverity,
    ) -> None:
        """Project a rule notify/escalate effect into the cross-conversation alert store
        (Domain 13). Best-effort: raising an alert must never break rule processing. Deduped
        per (rule, conversation) so a chatty rule shows "12×", not twelve rows."""
        try:
            get_alert_store().raise_alert(
                tenant_id=tenant_id,
                audience=audience_from_spec(spec),
                severity=severity_from_spec(spec, default_severity),
                category=kind,
                dedup_key=f"{kind}:{rule.id}:{conversation_id}",
                source=AlertSource(
                    kind=kind,
                    conversation_id=conversation_id,
                    rule_id=rule.id,
                    event_id=trigger_event.id,
                ),
                title=str(spec.get("message") or spec.get("reason") or spec.get("title") or rule.name),
                reason=str(spec.get("reason") or spec.get("message") or ""),
                # Token-bucket per rule so a misfiring one collapses into a throttle summary
                # instead of flooding the stream across many conversations (US-BUDGET-03).
                budget_key=rule.id,
            )
        except Exception:  # noqa: BLE001 — alerting is best-effort, never break rules
            logger.debug("rule %s alert (%s) failed", rule.id, kind, exc_info=True)
