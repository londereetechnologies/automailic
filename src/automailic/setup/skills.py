"""SkillsMixin for SetupService."""

from __future__ import annotations

import fnmatch

import logging

from automailic.authz import ALLOW_USER_TOOLS_NONE, effective_allow_user_tools_policy
from automailic.custom_tools import SUPPORTED_KINDS, SimpleToolSpec, build_simple_tool_definition, make_simple_tool_executor
from automailic.domain import RuleScope, RuleScopeKind, utc_now
from automailic.events import EventSource, EventType, SkillActivatedPayload, create_event
from automailic.persistence.base import PersistenceNotFoundError
from automailic.prompt_assembly import PromptTemplate, PromptTemplateType
from automailic.tool_framework import ToolValidationError
from typing import Any
from automailic.setup.models import SkillDefinition
from automailic.conversation_locks import conversation_write_lock

logger = logging.getLogger(__name__)

class SkillsMixin:
    async def register_skill(
        self,
        tenant_id: str,
        skill: SkillDefinition,
        *,
        actor: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        normalized = skill.model_copy(update={"tenant_id": tenant_id, "updated_at": utc_now()})
        await self._persistence.set_config(
            tenant_id,
            self._skill_key(normalized.id),
            normalized.model_dump(mode="json"),
        )
        template = PromptTemplate(
            id=f"skill.instructions.{normalized.id}",
            tenant_id=tenant_id,
            name=normalized.name,
            content=normalized.instructions,
            type=PromptTemplateType.SKILL_INSTRUCTIONS,
            scope={"skill_id": normalized.id},
        )
        try:
            await self._prompt_template_store.get_template(tenant_id, template.id)
        except PersistenceNotFoundError:
            await self._prompt_template_store.create_template(template)
        else:
            await self._prompt_template_store.update_template(
                tenant_id,
                template.id,
                {"name": template.name, "content": template.content, "scope": template.scope},
            )
        # T03.K1 — auto-materialise trigger rules so the skill self-activates on
        # matching mail without a separate manual skills.synthesize step.
        synthesised_rule_ids: list[str] = []
        if normalized.triggers:
            from automailic.skill_import import ParsedSkill, synthesize_triggers_as_rules

            # Build a minimal ParsedSkill so synthesize_triggers_as_rules can work.
            _parsed_for_synthesis = ParsedSkill(
                name=normalized.name,
                description=normalized.description or "",
                instructions=normalized.instructions,
                triggers=normalized.triggers,
            )
            rule_dicts = synthesize_triggers_as_rules(
                _parsed_for_synthesis,
                tenant_id=tenant_id,
                skill_id=normalized.id,
                actor=actor,
            )
            for rule_dict in rule_dicts:
                try:
                    created = await self._rules_engine.create_rule(rule_dict)
                    synthesised_rule_ids.append(created.id)
                except Exception:  # rule may already exist (idempotent re-import)
                    pass

        if conversation_id is not None:
            await self._conversation_manager.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.SYSTEM_NOTE,
                    EventSource(kind="tool", identity=actor),
                    {"category": "skill", "message": f"Registered skill {normalized.name}"},
                ),
                dispatch_wake=False,
            )
        summary = self._skill_summary(normalized)
        if synthesised_rule_ids:
            summary["synthesised_rule_ids"] = synthesised_rule_ids
        return summary

    async def delete_skill(
        self,
        tenant_id: str,
        skill_id: str,
        *,
        actor: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Delete a skill and its associated prompt template.

        Returns ``{"skill_id": skill_id, "removed": True}`` on success.
        Raises ``PersistenceNotFoundError`` if the skill does not exist.
        """
        # Verify it exists before removing.
        await self.get_skill(tenant_id, skill_id)
        await self._persistence.delete_config(tenant_id, self._skill_key(skill_id))
        # Also remove the injected prompt template (best-effort).
        try:
            await self._prompt_template_store.delete_template(
                tenant_id, f"skill.instructions.{skill_id}"
            )
        except Exception:
            pass
        return {"skill_id": skill_id, "removed": True}

    async def import_skill(
        self,
        tenant_id: str,
        *,
        markdown: str | None = None,
        path: str | None = None,
        skill_id: str | None = None,
        actor: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Import an Anthropic-style SKILL.md (text or folder) into the skill registry.

        Exactly one of ``markdown`` or ``path`` must be provided. The parsed skill's
        ``activates`` globs become first-class so activating it enables its tools
        (WS-T4). Returns the registered skill summary.
        """
        # Lazy import keeps the importer (and its yaml dep) off the hot path.
        from automailic.skill_import import (
            SkillImportError,
            import_skill_dir,
            parse_skill_md,
            to_skill_definition_dict,
        )

        if (markdown is None) == (path is None):
            raise ToolValidationError("provide exactly one of 'markdown' or 'path'")
        try:
            parsed = (
                parse_skill_md(markdown) if markdown is not None else import_skill_dir(path)  # type: ignore[arg-type]
            )
        except SkillImportError as exc:
            raise ToolValidationError(str(exc)) from exc
        skill_dict = to_skill_definition_dict(parsed, tenant_id=tenant_id, skill_id=skill_id)

        # T03.K2 — load resource file contents at import time so they can be injected
        # into the prompt when the skill is active. Only possible when a directory path
        # was provided (markdown-only imports have no accompanying refs/ dir).
        if path is not None and parsed.resources:
            from pathlib import Path as _Path

            root = _Path(path)
            resource_contents: dict[str, str] = {}
            for rel_path in parsed.resources:
                abs_path = root / rel_path
                try:
                    resource_contents[rel_path] = abs_path.read_text(encoding="utf-8")
                except Exception:
                    pass  # skip unreadable files gracefully
            if resource_contents:
                skill_dict.setdefault("metadata", {})["resource_contents"] = resource_contents

        definition = SkillDefinition.model_validate(skill_dict)
        return await self.register_skill(
            tenant_id,
            definition,
            actor=actor,
            conversation_id=conversation_id,
        )

    async def list_skills(self, tenant_id: str) -> list[SkillDefinition]:
        skills: list[SkillDefinition] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix="skill.definition."):
            raw = await self._persistence.get_config(tenant_id, key)
            if raw is None:
                continue
            skills.append(SkillDefinition.model_validate(raw))
        return sorted(skills, key=lambda item: item.name.lower())

    async def list_skill_summaries(self, tenant_id: str) -> list[dict[str, Any]]:
        return [self._skill_summary(skill) for skill in await self.list_skills(tenant_id)]

    async def activate_skill(
        self,
        tenant_id: str,
        conversation_id: str,
        skill_id: str,
        *,
        actor: str,
    ) -> dict[str, Any]:
        skill = await self.get_skill(tenant_id, skill_id)
        async with conversation_write_lock(tenant_id, conversation_id):
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            active_skills = list(dict.fromkeys([*conversation.active_skills, skill.id]))
            # A skill enables its declared tools (WS-T4): merge its `activates` patterns into
            # the conversation's active_tools so they're advertised alongside the surface core.
            active_tools = list(dict.fromkeys([*conversation.active_tools, *skill.activates]))
            await self._persistence.upsert_conversation(
                conversation.model_copy(
                    update={
                        "active_skills": active_skills,
                        "active_tools": active_tools,
                        "last_activity_at": utc_now(),
                    }
                )
            )
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.SKILL_ACTIVATED,
                EventSource(kind="tool", identity=actor),
                SkillActivatedPayload(
                    skill_id=skill.id,
                    skill_name=skill.name,
                    activated_by=actor,
                    configuration={"trigger_count": len(skill.triggers), "step_count": len(skill.steps)},
                ),
            ),
            dispatch_wake=False,
        )
        # Tell the caller which tools this unlocked for THIS conversation, so the model
        # knows to call them on its next turn instead of guessing (a skill can be
        # activated on a surface where some of its tools stay hidden).
        try:
            visible = {
                t.name for t in await self._tool_registry.get_tools_for_conversation(tenant_id, conversation_id)
            }
        except Exception:  # noqa: BLE001
            visible = set()
        unlocked = sorted(
            name for name in visible if any(fnmatch.fnmatch(name, glob) for glob in skill.activates)
        )
        missing = sorted(
            glob for glob in skill.activates
            if not any(fnmatch.fnmatch(name, glob) for name in visible)
        )
        # No conversation_id: the agent is already in this conversation, and a long opaque
        # id in a result only invites it to pass one around.
        result: dict[str, Any] = {
            "active_skills": active_skills,
            "tools_now_available": unlocked,
            "next": "Call the tools above directly on your next turn; they need no further activation.",
        }
        if missing:
            result["not_available_here"] = missing
        return result

    async def get_skill(self, tenant_id: str, skill_id: str) -> SkillDefinition:
        raw = await self._persistence.get_config(tenant_id, self._skill_key(skill_id))
        if raw is None:
            raise PersistenceNotFoundError("SkillDefinition")
        return SkillDefinition.model_validate(raw)

    async def generate_simple_tool(
        self,
        tenant_id: str,
        spec: SimpleToolSpec | dict[str, Any],
        *,
        actor: str = "config-agent",
        actor_user_id: str | None = None,
        scope: RuleScope | None = None,
        register: bool = False,
    ) -> dict[str, Any]:
        """Generate a simple declarative custom tool (US-QAF-13 / T-D.1).

        With ``register=False`` returns a manifest for review; with ``register=True``
        registers a declarative (template/constant) tool. Anything more complex is
        rejected with a recommendation to integrate an MCP server or custom tool.

        T-D.1: when ``actor_user_id`` is set, the tool is registered at USER scope
        (never on the shared run) and the ``allow_user_tools`` tenant policy is
        checked. Only ``declarative_only`` tools (template/constant) are permitted at
        USER scope; MCP/OS-exec are never allowed at USER scope regardless of policy.
        When ``scope`` is not provided for a user actor, it defaults to
        ``USER:<actor_user_id>``.
        """
        if isinstance(spec, dict):
            kind = spec.get("kind", "template")
            if kind not in SUPPORTED_KINDS:
                raise ToolValidationError(
                    f"kind {kind!r} is too complex for a generated tool; integrate an MCP server "
                    "or custom tool instead"
                )
        spec_model = spec if isinstance(spec, SimpleToolSpec) else SimpleToolSpec.model_validate(spec)

        # T-D.1 — resolve the effective scope and enforce the allow_user_tools policy.
        effective_scope: RuleScope
        if actor_user_id is not None:
            # User actors: scope must be USER:<self> (never shared run).
            if scope is None:
                effective_scope = RuleScope.user(actor_user_id)
            elif scope.kind != RuleScopeKind.USER or scope.ref != actor_user_id:
                raise ToolValidationError(
                    "User-generated tools must be registered at USER scope owned by the requesting user. "
                    f"Use scope USER:{actor_user_id} or omit scope to use the default."
                )
            else:
                effective_scope = scope

            # Check the tenant policy — only declarative_only is supported today.
            if register:
                tenant_settings = await self._get_tenant_settings(tenant_id)
                policy = effective_allow_user_tools_policy(tenant_settings)
                if policy == ALLOW_USER_TOOLS_NONE:
                    raise ToolValidationError(
                        "User-added tools are disabled for this tenant "
                        f"(allow_user_tools={policy!r}). "
                        "Contact your org admin to enable declarative_only user tools."
                    )
                # declarative_only is already enforced by the SUPPORTED_KINDS check above.
        else:
            effective_scope = scope or RuleScope.global_()

        # Side-effecting user tools default to requires_approval=True (safe-by-default).
        if spec_model.side_effects and spec_model.requires_approval is None and actor_user_id is not None:
            spec_model = spec_model.model_copy(update={"requires_approval": True})

        definition = build_simple_tool_definition(spec_model, tenant_id)
        manifest = {
            "tool_id": definition.id,
            "name": definition.name,
            "description": definition.description,
            "kind": spec_model.kind,
            "parameters": definition.parameters,
            "side_effects": definition.side_effects,
            "requires_approval": definition.default_requires_approval,
            "source_description": spec_model.source_description,
            "registered": False,
            "scope": effective_scope.model_dump(mode="json"),
        }
        if not register:
            return manifest
        await self._tool_registry.register_tool(
            definition, executor=make_simple_tool_executor(spec_model), persist=True
        )
        await self._persistence.set_config(
            tenant_id,
            self._generated_tool_key(definition.id),
            {
                **spec_model.model_dump(mode="json"),
                "generated_by": actor,
                "generated_at": utc_now().isoformat(),
                "scope": effective_scope.model_dump(mode="json"),
            },
        )
        manifest["registered"] = True
        return manifest

    async def reattach_generated_tool_executors(self, tenant_id: str) -> int:
        """Re-bind executors for persisted generated (template/constant) tools on boot.

        Same failure mode as MCP/classifier tools: the definition persists, the executor
        closure does not, so without this every generated tool died on restart with
        "no executor registered".
        """
        reattached = 0
        prefix = self._generated_tool_key("")
        for key in await self._persistence.list_config_keys(tenant_id, prefix=prefix):
            raw = await self._persistence.get_config(tenant_id, key)
            if not isinstance(raw, dict):
                continue
            try:
                spec = SimpleToolSpec.model_validate({k: v for k, v in raw.items() if k in SimpleToolSpec.model_fields})
            except Exception:  # noqa: BLE001 - a corrupt spec must not block boot
                logger.warning("skipping generated tool %s: invalid spec", key, exc_info=True)
                continue
            try:
                definition = self._tool_registry.get_tool(tenant_id, spec.name)
            except Exception:  # noqa: BLE001
                definition = build_simple_tool_definition(spec, tenant_id)
            await self._tool_registry.register_tool(
                definition, executor=make_simple_tool_executor(spec), persist=False
            )
            reattached += 1
        return reattached
