"""RuntimeRulesMixin for AgentRuntime — how a run consumes the automation programs.

The programs ran (with live classifiers) when the message arrived; the tags they
produced are on the message and the conversation. A run re-evaluates the programs
deterministically against those facts to pick up config (model, prompt overlays,
tools, skills, approval) and to enact the forced tool / routing the fired steps asked
for. Nothing here calls a classifier.
"""

from __future__ import annotations

import fnmatch
import logging
from typing import Any

from automailic.domain import AgentRunRecord, ConversationRecord, OrchestrationMode
from automailic.events import Event, EventSource, EventType, RuleFiredPayload, create_event
from automailic.rules import RuleEvaluationContext, RuleEvaluationResult
from automailic.tool_framework import ToolInvocationOutcome, ToolInvocationStatus, ToolUnavailableError
from automailic.agent_runtime.models import AgentExecutionResult

logger = logging.getLogger(__name__)


class RuntimeRulesMixin:
    async def _evaluate_runtime_rules(
        self,
        conversation: ConversationRecord,
    ) -> tuple[RuleEvaluationResult | None, str | None]:
        """Deterministic evaluation of the org + mailbox programs for this conversation."""
        if self._rules_engine is None:
            return None, None
        messages = await self._persistence.list_messages_by_conversation(conversation.tenant_id, conversation.id)
        latest = messages[-1] if messages else None
        ctx = RuleEvaluationContext(
            tenant_id=conversation.tenant_id,
            mailbox_id=conversation.mailbox_id,
            sender=latest.from_address if latest else None,
            recipients=[*(latest.to if latest else []), *(latest.cc if latest else [])],
            subject=latest.subject if latest else conversation.subject,
            labels=conversation.labels,
            tags=list(dict.fromkeys([*(latest.tags if latest else []), *conversation.metadata.get("tags", [])])),
            active_skills=list(conversation.active_skills),
            folder=latest.metadata.get("folder") if latest else None,
            thread_length=max(1, conversation.message_count),
            automation_mode=conversation.automation_mode,
            conversation_created_at=conversation.created_at,
        )
        result = await self._rules_engine.evaluate_rules(ctx)
        return result, latest.message_id if latest is not None else None

    async def _apply_forced_rule_tool(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        run: AgentRunRecord,
        trigger_event: Event,
        turns: int,
        rule_evaluation: RuleEvaluationResult | None,
        *,
        latest_message_id: str | None,
    ) -> tuple[ConversationRecord, AgentRunRecord, AgentExecutionResult | None]:
        requested = bridge_tool_request(trigger_event)
        if requested is not None:
            return await self._apply_bridge_tool_request(tenant_id, conversation, run, trigger_event, turns, requested)
        if rule_evaluation is None or rule_evaluation.merged_effects.force_tool is None:
            return conversation, run, None

        force_tool = dict(rule_evaluation.merged_effects.force_tool)
        tool_name = force_tool.get("tool_name") or force_tool.get("name")
        arguments = force_tool.get("arguments", {})
        if not isinstance(tool_name, str) or not tool_name:
            return conversation, run, None
        if not isinstance(arguments, dict):
            return conversation, run, None

        forced_rule = next((rule for rule in rule_evaluation.matched_rules if rule.effects.force_tool is not None), None)
        signature_basis = latest_message_id or trigger_event.id
        signature = f"{forced_rule.id if forced_rule is not None else tool_name}:{signature_basis}"
        applied = list(conversation.metadata.get("applied_force_tool_rules", []))
        if signature in applied:
            return conversation, run, None

        updated_metadata = dict(conversation.metadata)
        updated_metadata["applied_force_tool_rules"] = [*applied, signature]
        conversation = await self._persistence.upsert_conversation(
            conversation.model_copy(update={"metadata": updated_metadata})
        )

        if forced_rule is not None:
            await self._conversation_manager.append_event(
                tenant_id,
                conversation.id,
                create_event(
                    conversation.id,
                    EventType.RULE_FIRED,
                    EventSource(kind="system", identity="agent-runtime"),
                    RuleFiredPayload(
                        rule_id=forced_rule.id,
                        rule_name=forced_rule.name,
                        match_reason="program step ran its tool at run start",
                        effects_applied=["force_tool"],
                        trigger_event_id=trigger_event.id,
                    ),
                ),
                dispatch_wake=False,
            )

        conversation = await self._ensure_forced_tool_reachable(tenant_id, conversation, tool_name)

        outcome = await self._tool_registry.invoke_tool(
            conversation.id,
            run.id,
            tool_name,
            arguments,
            reason=f"run by program step {forced_rule.name}" if forced_rule is not None else "run by program step",
        )
        updated_run = await self._update_run_after_tool(run, outcome)
        if outcome.status == ToolInvocationStatus.PENDING_APPROVAL:
            return conversation, updated_run, await self._pause_for_approval(conversation, updated_run, outcome, turns)

        capture_as = force_tool.get("capture_as")
        if isinstance(capture_as, str) and capture_as and outcome.status == ToolInvocationStatus.COMPLETED:
            conversation = await self._capture_entity(conversation, capture_as, outcome)
        return conversation, updated_run, None

    async def _apply_bridge_tool_request(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        run: AgentRunRecord,
        trigger_event: Event,
        turns: int,
        requested: dict[str, Any],
    ) -> tuple[ConversationRecord, AgentRunRecord, AgentExecutionResult | None]:
        """Make the one call a connected app asked for (see :func:`bridge_tool_request`), once,
        before any model turn. It is approval-gated, so the run parks on the owner's card;
        approving resumes it the usual way."""
        signature = f"bridge:{trigger_event.id}"
        applied = list(conversation.metadata.get("applied_force_tool_rules", []))
        if signature in applied:
            return conversation, run, None
        conversation = await self._persistence.upsert_conversation(
            conversation.model_copy(update={"metadata": {**conversation.metadata, "applied_force_tool_rules": [*applied, signature]}})
        )
        conversation = await self._ensure_forced_tool_reachable(tenant_id, conversation, requested["tool_name"])
        outcome = await self._tool_registry.invoke_tool(
            conversation.id,
            run.id,
            requested["tool_name"],
            requested["arguments"],
            reason=f"requested by {requested.get('app_name') or 'a connected app'}",
        )
        updated_run = await self._update_run_after_tool(run, outcome)
        if outcome.status == ToolInvocationStatus.PENDING_APPROVAL:
            return conversation, updated_run, await self._pause_for_approval(conversation, updated_run, outcome, turns)
        return conversation, updated_run, None

    async def _ensure_forced_tool_reachable(
        self, tenant_id: str, conversation: ConversationRecord, tool_name: str
    ) -> ConversationRecord:
        """Unlock a step-run tool for the conversation if progressive disclosure hides it.

        Prefers activating a skill whose ``activates`` covers the tool (so its instructions
        come along); falls back to enabling the bare tool name. No-op when already visible.
        """
        try:
            visible = {
                t.name
                for t in await self._tool_registry.get_tools_for_conversation(tenant_id, conversation.id)
            }
        except Exception:  # noqa: BLE001
            return conversation
        if tool_name in visible:
            return conversation
        skill_ids: list[str] = []
        if self._setup_service is not None:
            try:
                for skill in await self._setup_service.list_skills(tenant_id):
                    if not getattr(skill, "enabled", True):
                        continue
                    if any(fnmatch.fnmatch(tool_name, glob) for glob in (skill.activates or [])):
                        skill_ids.append(skill.id)
            except Exception:  # noqa: BLE001
                skill_ids = []
        fresh = await self._persistence.get_conversation(tenant_id, conversation.id)
        globs = await self._activates_for_skills(tenant_id, skill_ids) if skill_ids else []
        active_skills = list(dict.fromkeys([*fresh.active_skills, *skill_ids]))
        active_tools = list(dict.fromkeys([*fresh.active_tools, *globs, *([] if globs else [tool_name])]))
        if active_skills == fresh.active_skills and active_tools == fresh.active_tools:
            return fresh
        return await self._persistence.upsert_conversation(
            fresh.model_copy(update={"active_skills": active_skills, "active_tools": active_tools})
        )

    async def _apply_routing_effect(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        run_id: str,
        rule_evaluation: RuleEvaluationResult | None,
        *,
        latest_message_id: str | None,
    ) -> ConversationRecord:
        """Enact a move / label / forward through the gated email-action tools."""
        if rule_evaluation is None or rule_evaluation.merged_effects.route is None:
            return conversation
        if latest_message_id is None:
            return conversation
        call = rule_evaluation.merged_effects.route.tool_call(latest_message_id)
        if call is None:
            return conversation
        tool_name, arguments = call
        signature = f"route:{latest_message_id}:{rule_evaluation.merged_effects.route.action}"
        applied = list(conversation.metadata.get("applied_routing", []))
        if signature in applied:
            return conversation
        try:
            await self._tool_registry.invoke_tool(
                conversation.id, run_id, tool_name, arguments, reason="program routing step"
            )
        except ToolUnavailableError:
            return conversation
        fresh = await self._persistence.get_conversation(tenant_id, conversation.id)
        metadata = {**fresh.metadata, "applied_routing": [*applied, signature]}
        return await self._persistence.upsert_conversation(
            fresh.model_copy(update={"metadata": metadata})
        )

    async def _apply_program_activations(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        rule_evaluation: RuleEvaluationResult | None,
    ) -> ConversationRecord:
        """Union the fired steps' skills and tools onto the conversation (a step that
        assigns a skill also enables the tools that skill declares it activates)."""
        fresh = await self._persistence.get_conversation(tenant_id, conversation.id)
        if rule_evaluation is None:
            return fresh
        effects = rule_evaluation.merged_effects
        active_skills = list(dict.fromkeys([*fresh.active_skills, *effects.assign_skill]))
        skill_tool_globs = await self._activates_for_skills(tenant_id, effects.assign_skill)
        active_tools = list(
            dict.fromkeys([*fresh.active_tools, *effects.enable_tools, *skill_tool_globs])
        )
        if active_skills == fresh.active_skills and active_tools == fresh.active_tools:
            return fresh
        return await self._persistence.upsert_conversation(
            fresh.model_copy(update={"active_skills": active_skills, "active_tools": active_tools})
        )

    async def _activates_for_skills(
        self, tenant_id: str, skill_ids: list[str]
    ) -> list[str]:
        """Collect the tool-name globs declared by the given skills' `activates`."""
        if not skill_ids or self._setup_service is None:
            return []
        globs: list[str] = []
        for skill_id in skill_ids:
            try:
                skill = await self._setup_service.get_skill(tenant_id, skill_id)
            except Exception:  # missing/invalid skill — skip, don't break the run
                continue
            globs.extend(getattr(skill, "activates", []) or [])
        return globs

    async def _build_skill_catalog(self, tenant_id: str) -> list[dict[str, Any]] | None:
        """Lightweight skill listing (id/name/description) for prompt awareness.

        Only enabled skills are advertised. Returns ``None`` when there are none so the
        catalog layer is omitted entirely (progressive disclosure: no tool schemas here).
        """
        if self._setup_service is None:
            return None
        try:
            skills = await self._setup_service.list_skills(tenant_id)
        except Exception:
            return None
        catalog = [
            {
                "skill_id": skill.id,
                "name": skill.name,
                "description": skill.description or "",
                "resource_contents": skill.metadata.get("resource_contents") or {},
            }
            for skill in skills
            if getattr(skill, "enabled", True)
        ]
        return catalog or None

    async def _apply_start_global_orchestration(
        self,
        tenant_id: str,
        conversation: ConversationRecord,
        rule_evaluation: RuleEvaluationResult | None,
        *,
        latest_message_id: str | None,
    ) -> tuple[ConversationRecord, RuleEvaluationResult | None]:
        """If a fired org step set ``start_global_orchestration``, promote the conversation
        to ``ORG_SHARED`` and re-evaluate under the new mode."""
        if rule_evaluation is None:
            return conversation, rule_evaluation
        if not rule_evaluation.merged_effects.start_global_orchestration:
            return conversation, rule_evaluation
        if conversation.orchestration_mode == OrchestrationMode.ORG_SHARED:
            return conversation, rule_evaluation

        conversation, launched = await self._conversation_manager.start_global_orchestration(
            tenant_id, conversation.id
        )
        if not launched:
            return conversation, rule_evaluation
        rule_evaluation, _ = await self._evaluate_runtime_rules(conversation)
        return conversation, rule_evaluation

    async def _capture_entity(
        self,
        conversation: ConversationRecord,
        capture_as: str,
        outcome: ToolInvocationOutcome,
    ) -> ConversationRecord:
        """Store a step-run tool's result under conversation entities."""
        fresh = await self._persistence.get_conversation(conversation.tenant_id, conversation.id)
        entities = dict(fresh.metadata.get("entities", {}))
        entities[capture_as] = outcome.result.data if outcome.result is not None else None
        metadata = dict(fresh.metadata)
        metadata["entities"] = entities
        return await self._persistence.upsert_conversation(fresh.model_copy(update={"metadata": metadata}))


#: Tools a connected app (the Claude Code bridge) may ask automailic to call. Each is
#: approval-gated: the request becomes an approval card, never an action by itself.
BRIDGE_REQUESTABLE_TOOLS = frozenset({"mail.batch", "mail.undo_batch", "mail.apply_plan"})


def bridge_tool_request(event: Event) -> dict[str, Any] | None:
    """The tool call a bridge route attached to a chat message, if any.

    Only server code sets this: the bridge's triage routes build the event themselves, and
    no route copies client-supplied metadata into a chat event. The tool must be on the
    allowlist above, so the most a request can do is put an approval card in front of the owner.
    """
    if event.type != EventType.USER_CHAT:
        return None
    metadata = event.metadata or {}
    if metadata.get("via") != "claude_code_bridge":
        return None
    request = metadata.get("requested_tool")
    if not isinstance(request, dict):
        return None
    tool_name = request.get("tool_name")
    arguments = request.get("arguments")
    if tool_name not in BRIDGE_REQUESTABLE_TOOLS or not isinstance(arguments, dict):
        return None
    return {"tool_name": tool_name, "arguments": dict(arguments), "app_name": metadata.get("app_name")}
