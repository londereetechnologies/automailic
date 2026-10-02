"""ChangeSetMixin for SetupService."""

from __future__ import annotations

import logging

from automailic.authz import ALLOW_USER_TOOLS_DECLARATIVE_ONLY, ALLOW_USER_TOOLS_NONE, ALLOW_USER_TOOLS_SETTING_KEY, PERMISSION_CONFIG_GLOBAL, can_write_scope, config_mailbox_permission, effective_allow_user_tools_policy, mailbox_admin_role, required_permission_for_scope
from automailic.domain import ConversationRecord, MessageRecord, RuleScope, RuleScopeKind, utc_now
from automailic.events import EventType, generate_event_id
from automailic.persistence.base import PersistenceNotFoundError
from automailic.prompt_assembly import PromptTemplate
from automailic.rules import AutomationStartPolicy, RuleDefinition, RuleEffects, RuleEvaluationContext, RuleMatchConditions, step_id_for
from automailic.tool_framework import ToolValidationError
from typing import Any
from automailic.setup.models import AutomationChangeSet, ChangeSetStatus, ExampleCorpus, IngestedDocument, PromptOverlayDraft, RequirementsArtifact, SkillDefinition, SkillDraft, ToolBindingDraft

logger = logging.getLogger(__name__)

class ChangeSetMixin:
    async def summarize_run_provenance(self, tenant_id: str, conversation_id: str) -> dict[str, Any]:
        """Identify the rules/skills responsible for a conversation's behavior (US-QAF-12)."""
        events = await self._persistence.list_events(tenant_id, conversation_id)
        fired: dict[str, dict[str, Any]] = {}
        skills: dict[str, dict[str, Any]] = {}
        for event in events:
            payload = event.payload
            if event.type == EventType.RULE_FIRED:
                fired[payload.rule_id] = {
                    "rule_id": payload.rule_id,
                    "rule_name": payload.rule_name,
                    "effects_applied": list(payload.effects_applied),
                }
            elif event.type == EventType.SKILL_ACTIVATED:
                skills[payload.skill_id] = {"skill_id": payload.skill_id, "skill_name": payload.skill_name}
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        return {
            "conversation_id": conversation_id,
            "fired_rules": list(fired.values()),
            "activated_skills": list(skills.values()),
            "prompt_templates": [f"skill.instructions.{skill_id}" for skill_id in conversation.active_skills],
        }

    async def propose_debrief_changeset(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        rule_updates: list[dict[str, Any]],
        actor: str,
        prompt_overlays: list[dict[str, Any]] | None = None,
        change_set_id: str | None = None,
    ) -> dict[str, Any]:
        """Propose edits scoped to exactly the rules/prompts that drove a run (US-QAF-12)."""
        provenance = await self.summarize_run_provenance(tenant_id, conversation_id)
        fired_ids = {rule["rule_id"] for rule in provenance["fired_rules"]}
        rules: list[RuleDefinition] = []
        for update in rule_updates:
            rule_id = update.get("rule_id")
            if rule_id not in fired_ids:
                raise ToolValidationError(
                    f"rule {rule_id!r} did not fire in this run; debrief is scoped to responsible rules"
                )
            current = await self._rules_engine.get_rule(tenant_id, rule_id)
            raw = current.model_dump(mode="json")
            raw.update(update.get("changes", {}))
            raw["updated_at"] = utc_now().isoformat()
            rules.append(RuleDefinition.model_validate(raw))
        change_set = AutomationChangeSet(
            id=change_set_id or f"debrief_{conversation_id}",
            tenant_id=tenant_id,
            name="Debrief refinement",
            description="Refine the rules/prompts responsible for the observed run.",
            provenance={"conversation_id": conversation_id, "fired_rules": sorted(fired_ids)},
            rules=rules,
            prompt_overlays=[PromptOverlayDraft.model_validate(overlay) for overlay in (prompt_overlays or [])],
        )
        return await self.propose_change_set(tenant_id, change_set, actor=actor)

    async def load_example_conversation(
        self,
        tenant_id: str,
        *,
        conversation_id: str | None = None,
        subject: str | None = None,
        actor: str = "config-agent",
        max_messages: int = 50,
    ) -> dict[str, Any]:
        """Load a real conversation into the config context as a teaching corpus (US-QAF-01)."""
        conversation = await self._resolve_example_conversation(tenant_id, conversation_id, subject)
        messages = await self._persistence.list_messages_by_conversation(tenant_id, conversation.id)
        events = await self._persistence.list_events(tenant_id, conversation.id)
        corpus = ExampleCorpus(
            id=f"example_{conversation.id}",
            tenant_id=tenant_id,
            conversation_id=conversation.id,
            subject=conversation.subject,
            participants=list(conversation.participants),
            message_count=len(messages),
            event_types=sorted({str(event.type) for event in events}),
            messages=[self._message_brief(message) for message in messages[:max_messages]],
            provenance={
                "loaded_by": actor,
                "loaded_at": utc_now().isoformat(),
                "source": "conversation_id" if conversation_id else "subject_search",
            },
            created_by=actor,
        )
        await self._persistence.set_config(
            tenant_id, self._example_key(corpus.id), corpus.model_dump(mode="json")
        )
        return self._example_summary(corpus)

    async def get_example(self, tenant_id: str, example_id: str) -> ExampleCorpus:
        raw = await self._persistence.get_config(tenant_id, self._example_key(example_id))
        if raw is None:
            raise PersistenceNotFoundError("ExampleCorpus")
        return ExampleCorpus.model_validate(raw)

    async def save_requirements(
        self,
        tenant_id: str,
        name: str,
        fields: dict[str, Any],
        *,
        requirements_id: str | None = None,
        source: dict[str, Any] | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        """Persist a structured requirements artifact, versioning on update (US-QAF-02)."""
        requirements_id = requirements_id or f"req_{generate_event_id()}"
        existing = await self._persistence.get_config(tenant_id, self._requirements_key(requirements_id))
        if existing is not None:
            previous = RequirementsArtifact.model_validate(existing)
            artifact = previous.model_copy(
                update={
                    "name": name,
                    "fields": fields,
                    "version": previous.version + 1,
                    "updated_at": utc_now(),
                    "source": source if source is not None else previous.source,
                }
            )
        else:
            artifact = RequirementsArtifact(
                id=requirements_id,
                tenant_id=tenant_id,
                name=name,
                fields=fields,
                source=source or {},
                created_by=actor,
            )
        await self._persistence.set_config(
            tenant_id, self._requirements_key(requirements_id), artifact.model_dump(mode="json")
        )
        return self._requirements_summary(artifact)

    async def get_requirements(self, tenant_id: str, requirements_id: str) -> RequirementsArtifact:
        raw = await self._persistence.get_config(tenant_id, self._requirements_key(requirements_id))
        if raw is None:
            raise PersistenceNotFoundError("RequirementsArtifact")
        return RequirementsArtifact.model_validate(raw)

    async def ingest_document(
        self,
        tenant_id: str,
        *,
        content: str,
        document_id: str | None = None,
        filename: str | None = None,
        mime_type: str = "text/plain",
        actor: str = "config-agent",
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        """Ingest a document's text into a config session as a source artifact (US-SDA-F01).

        Binary extraction (e.g. PDF) is delegated to the caller / attachment tools; this
        stores already-extracted text with provenance.
        """
        if not isinstance(content, str):
            raise ToolValidationError("content must be a string")
        document_id = document_id or f"doc_{generate_event_id()}"
        truncated = len(content) > max_chars
        document = IngestedDocument(
            id=document_id,
            tenant_id=tenant_id,
            filename=filename,
            mime_type=mime_type,
            content=content[:max_chars] if truncated else content,
            char_count=len(content),
            truncated=truncated,
            provenance={"ingested_by": actor, "ingested_at": utc_now().isoformat()},
            created_by=actor,
        )
        await self._persistence.set_config(
            tenant_id, self._document_key(document_id), document.model_dump(mode="json")
        )
        return {
            "document_id": document_id,
            "filename": filename,
            "mime_type": mime_type,
            "char_count": document.char_count,
            "truncated": truncated,
        }

    async def get_document(self, tenant_id: str, document_id: str) -> IngestedDocument:
        raw = await self._persistence.get_config(tenant_id, self._document_key(document_id))
        if raw is None:
            raise PersistenceNotFoundError("IngestedDocument")
        return IngestedDocument.model_validate(raw)

    async def _resolve_example_conversation(
        self,
        tenant_id: str,
        conversation_id: str | None,
        subject: str | None,
    ) -> ConversationRecord:
        if conversation_id is not None:
            return await self._persistence.get_conversation(tenant_id, conversation_id)
        if subject is not None:
            matches = await self._persistence.list_conversations(tenant_id, search=subject, limit=5)
            if not matches:
                raise PersistenceNotFoundError("conversation matching subject")
            return matches[0]
        raise ToolValidationError("conversation_id or subject is required")

    def _message_brief(self, message: MessageRecord) -> dict[str, Any]:
        return {
            "message_id": message.message_id,
            "from_address": message.from_address,
            "to": list(message.to),
            "subject": message.subject,
            "date": message.date.isoformat(),
            "snippet": message.snippet,
        }

    def synthesize_skill_proposal(
        self,
        tenant_id: str,
        *,
        skill_id: str,
        name: str,
        instructions: str,
        activation_match: dict[str, Any],
        description: str | None = None,
        triggers: list[dict[str, Any] | str] | None = None,
        steps: list[dict[str, Any]] | None = None,
        source: dict[str, Any] | None = None,
        actor: str = "config-agent",
    ) -> dict[str, Any]:
        """Structure operator-drafted instructions into a {skill, activation_rule} proposal.

        Deterministic synthesis: validates the skill, derives the activation rule
        that injects the skill's engineered prompt when the match fires, and records
        source provenance. Does not persist — returns an editable draft (US-SDA-F02).
        """
        metadata: dict[str, Any] = {}
        if source is not None:
            metadata["source"] = source
        skill = SkillDefinition(
            id=skill_id,
            tenant_id=tenant_id,
            name=name,
            description=description,
            instructions=instructions,
            triggers=triggers or [],
            steps=steps or [],
            metadata=metadata,
        )
        activation_rule = RuleDefinition(
            id=f"{skill_id}_activate",
            tenant_id=tenant_id,
            name=f"Activate {name}",
            description=f"Activate skill {skill_id} when the match fires.",
            match=RuleMatchConditions.model_validate(activation_match),
            effects=RuleEffects(assign_skill=[skill_id]),
            created_by=actor,
            tags=["skill-activation", skill_id],
        )
        return SkillDraft(skill=skill, activation_rule=activation_rule).model_dump(mode="json")

    async def propose_change_set(
        self,
        tenant_id: str,
        change_set: AutomationChangeSet | dict[str, Any],
        *,
        actor: str,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and persist a draft change-set without applying it (US-QAF-03).

        Program steps are staged in order and compiled against the live programs; a
        bundle that cannot apply raises ``ChangeSetRejected`` and nothing is stored."""
        payload = (
            change_set.model_dump(mode="json")
            if isinstance(change_set, AutomationChangeSet)
            else dict(change_set)
        )
        normalized = AutomationChangeSet.model_validate(
            {
                **payload,
                "tenant_id": tenant_id,
                "status": ChangeSetStatus.DRAFT,
                "created_by": actor,
                "updated_at": utc_now(),
            }
        )
        # --- workflow bundles (setup/workflows.py) ---
        normalized, bundle_facts = await self._prepare_proposal(
            tenant_id, normalized, actor=actor, actor_user_id=actor_user_id
        )
        # --- end workflow bundles ---
        await self._persistence.set_config(
            tenant_id,
            self._change_set_key(normalized.id),
            normalized.model_dump(mode="json"),
        )
        return {**self._change_set_summary(normalized), **bundle_facts}

    async def author_entity_resolution_changeset(
        self,
        tenant_id: str,
        *,
        resolver_tool: str,
        search_tool: str | None = None,
        capture_as: str = "customer",
        change_set_id: str = "cs_entity_resolution",
        actor: str = "config-agent",
    ) -> dict[str, Any]:
        """Compose the brokerage entity-resolution bundle as a draft change-set (US-ER-F02).

        Wires: force the resolver on inbound new-conversation mail (capturing the result),
        plus a resolve-then-search skill and its activation rule. Proposes (does not commit).
        """
        force_rule = RuleDefinition(
            id=f"{change_set_id}_force_resolve",
            tenant_id=tenant_id,
            name="Resolve counterparty on new conversation",
            description="Force entity resolution before the first agent turn on new conversations.",
            match=RuleMatchConditions(thread_length=1),
            effects=RuleEffects(
                initialization_policy=AutomationStartPolicy.MESSAGE_RECEIVED,
                force_tool={"tool_name": resolver_tool, "arguments": {}, "capture_as": capture_as},
            ),
            created_by=actor,
            tags=["entity-resolution"],
        )
        fallback = (
            f" If the result is empty or ambiguous, call {search_tool} with the details you have"
            " and record the best match or candidate set."
            if search_tool
            else ""
        )
        instructions = (
            f"Identify who we are talking to. Call {resolver_tool} with the inbound email object"
            f" (available in your tool context). If it returns a single customer, treat them as the"
            f" counterparty.{fallback} Always make the resolved identity (or candidate list) explicit."
        )
        skill_draft = self.synthesize_skill_proposal(
            tenant_id,
            skill_id=f"{change_set_id}_skill",
            name="Resolve Counterparty",
            instructions=instructions,
            activation_match={"thread_length": 1},
            description="Resolve the counterparty, falling back to organization search.",
            actor=actor,
        )
        change_set = AutomationChangeSet(
            id=change_set_id,
            tenant_id=tenant_id,
            name="Entity resolution on inbound",
            description="Force counterparty resolution on new conversations with search fallback.",
            provenance={"resolver_tool": resolver_tool, "search_tool": search_tool},
            rules=[force_rule],
            skills=[SkillDraft.model_validate(skill_draft)],
        )
        return await self.propose_change_set(tenant_id, change_set, actor=actor)

    async def get_change_set(self, tenant_id: str, change_set_id: str) -> AutomationChangeSet:
        raw = await self._persistence.get_config(tenant_id, self._change_set_key(change_set_id))
        if raw is None:
            raise PersistenceNotFoundError("AutomationChangeSet")
        return AutomationChangeSet.model_validate(raw)

    async def list_change_set_summaries(self, tenant_id: str) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix="changeset."):
            if ".commit." in key:
                continue
            raw = await self._persistence.get_config(tenant_id, key)
            if raw is None:
                continue
            summaries.append(self._change_set_summary(AutomationChangeSet.model_validate(raw)))
        return sorted(summaries, key=lambda item: item["name"].lower())

    async def practice_change_set(
        self,
        tenant_id: str,
        change_set: AutomationChangeSet | dict[str, Any] | str,
        *,
        context: dict[str, Any] | None = None,
        conversation_id: str | None = None,
        include_live_rules: bool = False,
        expected: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Side-effect-free replay of a draft change-set against an example (US-QAF-04).

        Predicts which rules fire and the merged effects, without persisting anything or
        executing tools. Pass ``expected`` to compare against a target outcome; call
        repeatedly with tweaked drafts to iterate.
        """
        if isinstance(change_set, str):
            change_set_model = await self.get_change_set(tenant_id, change_set)
        elif isinstance(change_set, AutomationChangeSet):
            change_set_model = change_set
        else:
            change_set_model = AutomationChangeSet.model_validate({**change_set, "tenant_id": tenant_id})

        # --- workflow bundles: program steps practice as a program dry run ---
        if change_set_model.program_steps:
            return await self._practice_bundle(
                tenant_id, change_set_model, context=context, conversation_id=conversation_id, expected=expected
            )
        # --- end workflow bundles ---
        eval_context = await self._resolve_practice_context(tenant_id, context, conversation_id)
        rules: list[RuleDefinition] = list(change_set_model.rules)
        rules.extend(
            draft.activation_rule for draft in change_set_model.skills if draft.activation_rule is not None
        )
        if include_live_rules:
            rules.extend(await self._rules_engine.list_rules(tenant_id, enabled_only=True))

        result = self._rules_engine.evaluate_rule_set(eval_context, rules)
        effects = result.merged_effects
        predicted = {
            "fired_rule_ids": list(result.matched_rule_ids),
            "automation_mode": effects.automation_mode,
            "initialization_policy": effects.initialization_policy,
            "force_tool": effects.force_tool,
            "route": (
                effects.route.model_dump(mode="json", exclude_none=True)
                if effects.route is not None
                else None
            ),
            "assign_skill": list(effects.assign_skill),
            "require_approval": effects.require_approval,
            "set_label": list(effects.set_label),
            "prompt_overlay": list(effects.prompt_overlay),
            "inject_context": list(effects.inject_context),
            "enable_tools": list(effects.enable_tools),
        }
        response: dict[str, Any] = {
            "change_set_id": change_set_model.id,
            "side_effect_free": True,
            "predicted": predicted,
            "trace": [entry.model_dump(mode="json") for entry in result.trace],
        }
        if expected is not None:
            response["expectations"] = self._check_expectations(predicted, expected)
        return response

    async def _resolve_practice_context(
        self,
        tenant_id: str,
        context: dict[str, Any] | None,
        conversation_id: str | None,
    ) -> RuleEvaluationContext:
        if context is not None:
            return RuleEvaluationContext.model_validate({**context, "tenant_id": tenant_id})
        if conversation_id is not None:
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            messages = await self._persistence.list_messages_by_conversation(tenant_id, conversation_id)
            latest = messages[-1] if messages else None
            return RuleEvaluationContext(
                tenant_id=tenant_id,
                sender=latest.from_address if latest else None,
                recipients=[*(latest.to if latest else []), *(latest.cc if latest else [])],
                subject=latest.subject if latest else conversation.subject,
                labels=conversation.labels,
                tags=list(
                    dict.fromkeys(
                        [
                            *(latest.tags if latest else []),
                            *conversation.metadata.get("tags", []),
                        ]
                    )
                ),
                active_skills=list(conversation.active_skills),
                thread_length=max(1, conversation.message_count),
                automation_mode=conversation.automation_mode,
                conversation_created_at=conversation.created_at,
            )
        raise ToolValidationError("practice requires either context or conversation_id")

    def _check_expectations(
        self, predicted: dict[str, Any], expected: dict[str, Any]
    ) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        met = True
        for field, want in expected.items():
            actual = predicted.get(field)
            ok = actual == want
            met = met and ok
            checks.append({"field": field, "expected": want, "actual": actual, "match": ok})
        return {"met": met, "checks": checks}

    async def commit_change_set(
        self,
        tenant_id: str,
        change_set_id: str,
        *,
        actor: str,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
        approved_by: str | None = None,
        approval_request_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply a draft change-set atomically, recording prior state for rollback (US-QAF-05).

        Skills are registered before program steps; the steps are written through the
        program compiler (``actor_user_id`` is checked for write authority)."""
        change_set = await self.get_change_set(tenant_id, change_set_id)
        if change_set.status is not ChangeSetStatus.DRAFT:
            raise ToolValidationError(
                f"change-set {change_set_id} is {change_set.status}, expected draft"
            )
        committed_at = utc_now()
        record: dict[str, Any] = {
            "change_set_id": change_set_id,
            "actor": actor,
            "committed_at": committed_at.isoformat(),
            "rules": [],
            "skills": [],
            "prompt_overlays": [],
            "approval_defaults": [],
            "tool_bindings": [],
            # --- workflow bundles ---
            "programs": [],
            "approved_by": approved_by,
            "approval_request_id": approval_request_id,
            # --- end workflow bundles ---
        }
        undo: list[Any] = []
        try:
            # --- workflow bundles: every program's text first; any failure restores them all ---
            if change_set.program_steps:
                program_texts = await self._snapshot_program_texts(tenant_id)
                undo.append(lambda texts=program_texts: self._restore_program_texts(tenant_id, texts))
            # --- end workflow bundles ---
            all_rules = [
                *change_set.rules,
                *[draft.activation_rule for draft in change_set.skills if draft.activation_rule is not None],
            ]
            for rule in all_rules:
                rule_id = step_id_for(rule.name)
                prior = await self._snapshot_rule(tenant_id, rule_id)
                created = await self._rules_engine.create_rule(rule.model_copy(update={"tenant_id": tenant_id}))
                record["rules"].append({"id": created.id, "prior": prior})
                undo.append(lambda rid=created.id, p=prior: self._restore_rule(tenant_id, rid, p))
            for draft in change_set.skills:
                prior_skill = await self._snapshot_skill(tenant_id, draft.skill.id)
                prior_template = await self._snapshot_template(
                    tenant_id, f"skill.instructions.{draft.skill.id}"
                )
                await self.register_skill(tenant_id, draft.skill, actor=actor)
                record["skills"].append(
                    {"id": draft.skill.id, "prior": prior_skill, "prior_template": prior_template}
                )
                undo.append(
                    lambda sid=draft.skill.id, ps=prior_skill, pt=prior_template: self._restore_skill(
                        tenant_id, sid, ps, pt
                    )
                )
            for overlay in change_set.prompt_overlays:
                prior_template = await self._snapshot_template(tenant_id, overlay.id)
                await self._apply_prompt_overlay(tenant_id, overlay, prior_template is not None)
                record["prompt_overlays"].append({"id": overlay.id, "prior": prior_template})
                undo.append(
                    lambda oid=overlay.id, pt=prior_template: self._restore_template(tenant_id, oid, pt)
                )
            for item in change_set.approval_defaults:
                prior = self._tool_registry.get_tool(tenant_id, item.tool_id).requires_approval
                await self.apply_approval_default(
                    tenant_id,
                    item.tool_id,
                    requires_approval=item.requires_approval,
                    rationale=item.rationale,
                    actor=actor,
                )
                record["approval_defaults"].append(
                    {"tool_id": item.tool_id, "prior_requires_approval": prior}
                )
                undo.append(
                    lambda tid=item.tool_id, p=prior: self._set_tool_requires_approval(tenant_id, tid, p)
                )
            for binding in change_set.tool_bindings:
                prior = await self._tool_registry.get_scope_override(
                    tenant_id, binding.tool_id, scope_type=binding.scope_type, scope_id=binding.scope_id
                )
                await self._apply_tool_binding(tenant_id, binding)
                record["tool_bindings"].append(
                    {
                        "tool_id": binding.tool_id,
                        "scope_type": binding.scope_type,
                        "scope_id": binding.scope_id,
                        "prior": prior,
                    }
                )
                undo.append(
                    lambda b=binding, p=prior: self._restore_binding(
                        tenant_id, b.tool_id, b.scope_type, b.scope_id, p
                    )
                )
            # --- workflow bundles: program steps last (after the skills they load) ---
            if change_set.program_steps:
                record["programs"] = await self._apply_bundle_program_steps(
                    tenant_id, change_set, program_texts, actor=actor, actor_user_id=actor_user_id,
                    conversation_id=conversation_id,
                )
            # --- end workflow bundles ---
        except Exception:
            for undo_fn in reversed(undo):
                try:
                    await undo_fn()
                except Exception:
                    pass
            raise

        committed = change_set.model_copy(
            update={
                "status": ChangeSetStatus.COMMITTED,
                "updated_at": utc_now(),
                # --- workflow bundles ---
                "committed_at": committed_at,
                "approved_by": approved_by,
                "approval_request_id": approval_request_id,
                "paused_at": None,
                # --- end workflow bundles ---
            }
        )
        await self._persistence.set_config(
            tenant_id, self._change_set_key(change_set_id), committed.model_dump(mode="json")
        )
        await self._persistence.set_config(tenant_id, self._change_set_commit_key(change_set_id), record)
        return self._change_set_summary(committed)

    async def rollback_change_set(
        self,
        tenant_id: str,
        change_set_id: str,
        *,
        actor: str,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Reverse a committed change-set back to its prior known-good state (US-QAF-05)."""
        change_set = await self.get_change_set(tenant_id, change_set_id)
        if change_set.status is not ChangeSetStatus.COMMITTED:
            raise ToolValidationError(
                f"change-set {change_set_id} is {change_set.status}, expected committed"
            )
        record = await self._persistence.get_config(tenant_id, self._change_set_commit_key(change_set_id))
        if record is None:
            raise PersistenceNotFoundError("change-set commit record")
        # --- workflow bundles: programs first (checked before any is written), then the rest ---
        restored_programs = await self._rollback_bundle_program_steps(
            tenant_id, record, actor=actor, actor_user_id=actor_user_id, conversation_id=conversation_id
        )
        # --- end workflow bundles ---
        for binding in reversed(record["tool_bindings"]):
            await self._restore_binding(
                tenant_id, binding["tool_id"], binding["scope_type"], binding["scope_id"], binding["prior"]
            )
        for item in reversed(record["approval_defaults"]):
            await self._set_tool_requires_approval(
                tenant_id, item["tool_id"], item["prior_requires_approval"]
            )
        for overlay in reversed(record["prompt_overlays"]):
            await self._restore_template(tenant_id, overlay["id"], overlay["prior"])
        for skill in reversed(record["skills"]):
            await self._restore_skill(tenant_id, skill["id"], skill["prior"], skill["prior_template"])
        for rule in reversed(record["rules"]):
            await self._restore_rule(tenant_id, rule["id"], rule["prior"])

        rolled_back = change_set.model_copy(
            update={"status": ChangeSetStatus.ROLLED_BACK, "updated_at": utc_now(), "paused_at": None}
        )
        await self._persistence.set_config(
            tenant_id, self._change_set_key(change_set_id), rolled_back.model_dump(mode="json")
        )
        summary = self._change_set_summary(rolled_back)
        if restored_programs:  # --- workflow bundles ---
            summary["programs_restored"] = restored_programs
        return summary

    async def _snapshot_rule(self, tenant_id: str, rule_id: str) -> dict[str, Any] | None:
        try:
            return (await self._rules_engine.get_rule(tenant_id, rule_id)).model_dump(mode="json")
        except PersistenceNotFoundError:
            return None

    async def _snapshot_skill(self, tenant_id: str, skill_id: str) -> dict[str, Any] | None:
        try:
            return (await self.get_skill(tenant_id, skill_id)).model_dump(mode="json")
        except PersistenceNotFoundError:
            return None

    async def _snapshot_template(self, tenant_id: str, template_id: str) -> dict[str, Any] | None:
        try:
            return (await self._prompt_template_store.get_template(tenant_id, template_id)).model_dump(
                mode="json"
            )
        except PersistenceNotFoundError:
            return None

    async def _apply_prompt_overlay(
        self, tenant_id: str, overlay: PromptOverlayDraft, exists: bool
    ) -> None:
        template = PromptTemplate(
            id=overlay.id,
            tenant_id=tenant_id,
            name=overlay.name,
            content=overlay.content,
            type=overlay.type,
            scope=overlay.scope,
        )
        if exists:
            await self._prompt_template_store.update_template(
                tenant_id,
                overlay.id,
                {"name": overlay.name, "content": overlay.content, "scope": overlay.scope, "type": overlay.type},
            )
        else:
            await self._prompt_template_store.create_template(template)

    async def _apply_tool_binding(self, tenant_id: str, binding: ToolBindingDraft) -> None:
        if binding.enabled:
            await self._tool_registry.enable_tool(
                tenant_id, binding.tool_id, scope_type=binding.scope_type, scope_id=binding.scope_id
            )
        else:
            await self._tool_registry.disable_tool(
                tenant_id, binding.tool_id, scope_type=binding.scope_type, scope_id=binding.scope_id
            )

    async def _restore_rule(self, tenant_id: str, rule_id: str, prior: dict[str, Any] | None) -> None:
        if prior is None:
            await self._rules_engine.delete_rule(tenant_id, rule_id)
        else:
            await self._rules_engine.create_rule(RuleDefinition.model_validate(prior))

    async def _restore_skill(
        self,
        tenant_id: str,
        skill_id: str,
        prior: dict[str, Any] | None,
        prior_template: dict[str, Any] | None,
    ) -> None:
        if prior is None:
            await self._persistence.delete_config(tenant_id, self._skill_key(skill_id))
        else:
            await self._persistence.set_config(tenant_id, self._skill_key(skill_id), prior)
        await self._restore_template(tenant_id, f"skill.instructions.{skill_id}", prior_template)

    async def _restore_template(
        self, tenant_id: str, template_id: str, prior: dict[str, Any] | None
    ) -> None:
        if prior is None:
            await self._prompt_template_store.delete_template(tenant_id, template_id)
            return
        template = PromptTemplate.model_validate(prior)
        try:
            await self._prompt_template_store.update_template(
                tenant_id,
                template_id,
                {
                    "name": template.name,
                    "content": template.content,
                    "scope": template.scope,
                    "type": template.type,
                },
            )
        except PersistenceNotFoundError:
            await self._prompt_template_store.create_template(template)

    async def _set_tool_requires_approval(
        self, tenant_id: str, tool_id: str, value: bool | None
    ) -> None:
        definition = self._tool_registry.get_tool(tenant_id, tool_id)
        await self._tool_registry.register_tool(
            definition.model_copy(update={"requires_approval": value}), persist=True
        )
        # Keep the durable override (re-applied on MCP refresh / boot) in step with the undo.
        await self.restore_approval_override(tenant_id, definition.id, value, actor="changeset.rollback")

    async def _restore_binding(
        self, tenant_id: str, tool_id: str, scope_type: str, scope_id: str, prior: bool | None
    ) -> None:
        if prior is None:
            await self._tool_registry.clear_scope_override(
                tenant_id, tool_id, scope_type=scope_type, scope_id=scope_id
            )
        elif prior:
            await self._tool_registry.enable_tool(
                tenant_id, tool_id, scope_type=scope_type, scope_id=scope_id
            )
        else:
            await self._tool_registry.disable_tool(
                tenant_id, tool_id, scope_type=scope_type, scope_id=scope_id
            )

    # -----------------------------------------------------------------------
    # T-D.1 — Authority helpers
    # -----------------------------------------------------------------------

    async def _actor_roles(self, tenant_id: str, actor_user_id: str | None) -> list[str]:
        """Return the standing roles for an actor, or [] if the actor is unknown."""
        if not actor_user_id:
            return []
        try:
            users = await self._persistence.list_users(tenant_id)
            for user in users:
                if user.id == actor_user_id:
                    return list(user.roles)
        except Exception:
            pass
        return []

    def _check_scope_write_authority(
        self,
        scope: RuleScope,
        *,
        actor_user_id: str | None,
        actor_roles: list[str],
    ) -> None:
        """Raise ToolValidationError if the actor lacks authority to write scope.

        GLOBAL/MAILBOX writes require the matching admin role checked via the existing
        admin.enter gate (required_permission). USER writes require self-ownership.
        This is the single chokepoint: every scope-aware config write goes through here.
        """
        if not can_write_scope(actor_roles, scope, actor_user_id=actor_user_id):
            if scope.kind == RuleScopeKind.GLOBAL:
                raise ToolValidationError(
                    "Writing GLOBAL-scope configuration requires the org_admin role "
                    f"(permission '{PERMISSION_CONFIG_GLOBAL}'). "
                    "Enter admin mode with the config.global permission first."
                )
            if scope.kind == RuleScopeKind.MAILBOX:
                perm = config_mailbox_permission(scope.ref or "")
                role = mailbox_admin_role(scope.ref or "")
                raise ToolValidationError(
                    f"Writing MAILBOX-scope configuration for {scope.ref!r} requires "
                    f"the '{role}' role (permission '{perm}'). "
                    "Enter admin mode with the appropriate permission first."
                )
            raise ToolValidationError(
                f"Writing USER-scope configuration for user {scope.ref!r} requires "
                "acting as that user (USER scope is self-owned)."
            )

    async def _resolve_actor_authority(
        self,
        tenant_id: str,
        scope: RuleScope,
        *,
        actor_user_id: str | None,
    ) -> None:
        """Async wrapper: load actor roles then enforce scope authority."""
        roles = await self._actor_roles(tenant_id, actor_user_id)
        self._check_scope_write_authority(scope, actor_user_id=actor_user_id, actor_roles=roles)

    async def check_scope_write_authority_for_audit(
        self,
        tenant_id: str,
        scope: RuleScope,
        *,
        actor_user_id: str | None,
    ) -> dict[str, Any]:
        """T14.G2 — Authority check for audit mode (config-proposal-first).

        Returns ``{"allowed": True}`` when the actor may write the scope directly.
        Returns ``{"allowed": False, "required_permission": str}`` when the write must
        become an approval-gated pending change-set routed to a ``can_write_scope``
        holder.  Does NOT raise — callers in audit mode decide the response path.
        """
        roles = await self._actor_roles(tenant_id, actor_user_id)
        if can_write_scope(roles, scope, actor_user_id=actor_user_id):
            return {"allowed": True}
        required_perm = required_permission_for_scope(scope)
        return {
            "allowed": False,
            "required_permission": required_perm,
            "scope_kind": scope.kind,
            "scope_ref": scope.ref,
        }

    # -----------------------------------------------------------------------
    # T-D.1 — allow_user_tools policy
    # -----------------------------------------------------------------------

    async def get_allow_user_tools_policy(self, tenant_id: str) -> str:
        """Return the effective allow_user_tools policy for the tenant."""
        tenant_settings = await self._get_tenant_settings(tenant_id)
        return effective_allow_user_tools_policy(tenant_settings)

    async def set_allow_user_tools_policy(
        self,
        tenant_id: str,
        policy: str,
        *,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Set the allow_user_tools policy. Requires org_admin authority."""
        if policy not in {ALLOW_USER_TOOLS_DECLARATIVE_ONLY, ALLOW_USER_TOOLS_NONE}:
            raise ToolValidationError(
                f"Unknown allow_user_tools policy {policy!r}. "
                f"Supported: '{ALLOW_USER_TOOLS_DECLARATIVE_ONLY}', '{ALLOW_USER_TOOLS_NONE}'."
            )
        # Changing this policy is a GLOBAL write — requires org_admin.
        await self._resolve_actor_authority(
            tenant_id, RuleScope.global_(), actor_user_id=actor_user_id
        )
        tenant_settings = await self._get_tenant_settings(tenant_id)
        tenant_settings[ALLOW_USER_TOOLS_SETTING_KEY] = policy
        await self._persistence.set_config(tenant_id, "tenant.settings", tenant_settings)
        return {"allow_user_tools": policy}

    async def _get_tenant_settings(self, tenant_id: str) -> dict[str, Any]:
        raw = await self._persistence.get_config(tenant_id, "tenant.settings")
        if isinstance(raw, dict):
            return dict(raw)
        # Fallback: try the Tenant record itself.
        try:
            tenant = await self._persistence.get_tenant(tenant_id)
            return dict(tenant.settings)
        except Exception:
            pass
        return {}

