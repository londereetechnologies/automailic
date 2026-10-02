"""RulesMixin for SetupService — the single-step view over programs.

The program document (``ProgramsMixin``) is the primary authoring surface. These
methods exist for callers that deal in one step at a time: the REST rule routes, the
watches surface, skill activation, change-sets and the CLI. Every write lands in a
program and goes through the same compiler.
"""

from __future__ import annotations

import logging
from typing import Any

from automailic.domain import RuleScope, RuleScopeKind, utc_now
from automailic.program import scope_to_ref
from automailic.rules import RuleDefinition, RuleEvaluationContext, RuleEvaluationResult, step_id_for
from automailic.tool_framework import ToolValidationError

logger = logging.getLogger(__name__)


class RulesMixin:
    @staticmethod
    def _scope_layer_label(scope: RuleScope) -> str:
        if scope.kind == RuleScopeKind.MAILBOX:
            return f"mailbox program ({scope.ref})"
        if scope.kind == RuleScopeKind.USER:
            return "mailbox program (your own inbox)"
        return "organization program (every mailbox)"

    async def _compile_after_change(self, tenant_id: str, scope: RuleScope) -> list[str]:
        program = await self._rules_engine.get_program(tenant_id, scope)
        compiled = await self.compile_for_scope(tenant_id, program)
        return [*compiled.errors, *compiled.warnings]

    async def create_rule(
        self,
        tenant_id: str,
        rule: RuleDefinition | dict[str, Any],
        *,
        actor: str,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        payload = rule.model_dump(mode="json") if isinstance(rule, RuleDefinition) else dict(rule)
        # A step with no scope goes to the actor's own mailbox program when the actor is
        # known; the org program must be chosen deliberately (and is authority-gated).
        if payload.get("scope") in (None, {}) and actor_user_id is not None:
            payload["scope"] = RuleScope.user(actor_user_id).model_dump(mode="json")
        payload.pop("priority", None)
        payload.setdefault("id", step_id_for(str(payload.get("name") or "step")))
        definition = RuleDefinition.model_validate(
            {**payload, "tenant_id": tenant_id, "created_by": actor, "updated_at": utc_now()}
        )
        definition = definition.model_copy(update={"id": step_id_for(definition.name)})
        scope = await self._rules_engine.resolve_scope(tenant_id, definition.scope)
        await self._program_write_authority(tenant_id, scope, actor_user_id)
        # Compile before writing: a step that reads an undeclared tag is refused here, not
        # discovered when the first message arrives.
        program = await self._rules_engine.get_program(tenant_id, scope)
        candidate = program.model_copy(update={"steps": [*program.steps, definition.model_copy(update={"scope": scope})]})
        compiled = await self.compile_for_scope(tenant_id, candidate)
        if compiled.errors:
            raise ToolValidationError("; ".join(compiled.errors))
        try:
            created = await self._rules_engine.create_rule(definition)
        except ValueError as exc:
            raise ToolValidationError(str(exc)) from exc
        await self._emit_rule_created(tenant_id, conversation_id, created, actor)
        summary = self._rule_summary(created)
        summary["scope_layer"] = self._scope_layer_label(created.scope)
        summary["program"] = scope_to_ref(created.scope)
        if compiled.warnings:
            summary["warnings"] = compiled.warnings
        return summary

    async def get_rule(self, tenant_id: str, rule_id: str) -> dict[str, Any]:
        return self._rule_summary(await self._rules_engine.get_rule(tenant_id, rule_id))

    async def list_rule_summaries(self, tenant_id: str, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        rules = await self._rules_engine.list_rules(tenant_id, enabled_only=enabled_only)
        summaries: list[dict[str, Any]] = []
        position: dict[str, int] = {}
        for rule in rules:
            key = scope_to_ref(rule.scope)
            position[key] = position.get(key, 0) + 1
            summary = self._rule_summary(rule)
            summary["program"] = key
            summary["position"] = position[key]
            summaries.append(summary)
        return summaries

    async def update_rule(
        self,
        tenant_id: str,
        rule_id: str,
        changes: dict[str, Any],
        *,
        actor: str,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        existing_rule = await self._rules_engine.get_rule(tenant_id, rule_id)
        await self._program_write_authority(tenant_id, existing_rule.scope, actor_user_id)
        normalized_changes = {k: v for k, v in changes.items() if k != "priority"}
        normalized_changes["updated_at"] = utc_now()
        updated = await self._rules_engine.update_rule(tenant_id, rule_id, normalized_changes)
        problems = await self._compile_after_change(tenant_id, updated.scope)
        await self._emit_rule_updated(
            tenant_id, conversation_id, updated, actor, sorted(k for k in normalized_changes if k != "updated_at")
        )
        summary = self._rule_summary(updated)
        summary["scope_layer"] = self._scope_layer_label(updated.scope)
        summary["program"] = scope_to_ref(updated.scope)
        if problems:
            summary["warnings"] = problems
        return summary

    async def delete_rule(
        self,
        tenant_id: str,
        rule_id: str,
        *,
        actor: str,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        rule = await self._rules_engine.get_rule(tenant_id, rule_id)
        await self._program_write_authority(tenant_id, rule.scope, actor_user_id)
        removed = await self._rules_engine.delete_rule(tenant_id, rule_id)
        await self._emit_rule_deleted(tenant_id, conversation_id, rule, actor)
        result: dict[str, Any] = {"rule_id": rule_id, "removed": removed}
        problems = await self._compile_after_change(tenant_id, rule.scope)
        if problems:
            result["warnings"] = problems
        return result

    async def test_rule(
        self,
        tenant_id: str,
        context: RuleEvaluationContext | dict[str, Any],
        *,
        rule: RuleDefinition | dict[str, Any] | None = None,
        rule_id: str | None = None,
    ) -> dict[str, Any]:
        payload = context.model_dump(mode="json") if isinstance(context, RuleEvaluationContext) else dict(context)
        evaluation_context = RuleEvaluationContext.model_validate({**payload, "tenant_id": tenant_id})
        if rule_id is not None:
            rule = await self._rules_engine.get_rule(tenant_id, rule_id)
        evaluation: RuleEvaluationResult
        if rule is None:
            evaluation = await self._rules_engine.evaluate_rules(evaluation_context)
        else:
            rule_payload = rule.model_dump(mode="json") if isinstance(rule, RuleDefinition) else dict(rule)
            rule_payload.pop("priority", None)
            evaluation = await self._rules_engine.evaluate_rule(
                evaluation_context, {**rule_payload, "tenant_id": tenant_id}
            )
        return evaluation.model_dump(mode="json")


__all__ = ["RulesMixin"]
