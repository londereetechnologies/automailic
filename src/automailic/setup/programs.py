"""ProgramsMixin for SetupService — the automation program surface.

What an agent (or the Automation tab) sees and does:

- ``get_program_document``: the program as ONE canonical document, headed by the
  language reference and, for a mailbox program, what the organization program does
  before it. The same words every time, whoever last wrote it.
- ``put_program_document``: replace the whole document. Compiled first; refused with
  line-numbered errors. A write that would delete steps must name them.
- ``upsert_program_step`` / ``remove_program_step``: change one step by name.
- ``explain_program``: what the programs do to a message, step by step, in program words.

Every write reports what changed per step, so an accidental drop is visible.
"""

from __future__ import annotations

import asyncio

import inspect
import logging
from typing import Any

import yaml

from automailic.domain import RuleScope, RuleScopeKind
from automailic.program import (
    CompileResult,
    Program,
    compile_program,
    effects_to_actions,
    parse_program,
    parse_step_yaml,
    render_program,
    scope_to_ref,
    summarize_step,
)
from automailic.program.model import ProgramError, program_title
from automailic.program.render import render_step, step_payload
from automailic.message_ids import min_collision_free_length, resolve_agent_message_id
from automailic.persistence.base import PersistenceNotFoundError
from automailic.rules import (
    RuleDefinition,
    RuleEvaluationContext,
    RuleEvaluationResult,
    RuleTrace,
    step_id_for,
)
from automailic.tool_framework import ToolValidationError

logger = logging.getLogger(__name__)

PROGRAM_PREVIOUS_KEY_PREFIX = "program.previous."


def _prune(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _prune(v) for k, v in value.items() if _prune(v) not in (None, [], {})}
    return value


def step_summary(step: RuleDefinition) -> dict[str, Any]:
    """The step as the Automation tab shows it: what it reads, declares, and does."""
    return {
        "id": step.id,
        "name": step.name,
        "description": step.description,
        "enabled": step.enabled,
        "dry_run": step.dry_run,
        "line": step.line,
        "when": _prune(step.match.model_dump(mode="json")),
        "unless": [_prune(item.model_dump(mode="json")) for item in step.exceptions],
        "do": effects_to_actions(step.effects),
        "reads_tags": step.match.tags_read(),
        "declares_tags": step.effects.tags_declared(),
        "fire_count": step.fire_count,
        "tags": list(step.tags),
        "expires_at": step.expires_at.isoformat() if step.expires_at else None,
        "one_shot": step.one_shot,
        "scope": step.scope.model_dump(mode="json"),
    }


def _find(steps: list[RuleDefinition], name: str) -> int | None:
    wanted = step_id_for(name)
    return next((i for i, step in enumerate(steps) if step.id == wanted), None)


def _short(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_short(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}: {_short(v)}" for k, v in value.items()) + "}"
    text = str(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _actions_by_verb(actions: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for action in actions or []:
        verb, value = (action, True) if isinstance(action, str) else next(iter(action.items()))
        key = verb if verb not in out else f"{verb}#{sum(1 for k in out if k.split('#')[0] == verb) + 1}"
        out[key] = value
    return out


def _diff_value(key: str, old: Any, new: Any) -> list[str]:
    if key == "do":
        before, after = _actions_by_verb(old), _actions_by_verb(new)
        lines: list[str] = []
        for verb in dict.fromkeys([*after, *before]):
            if before.get(verb) != after.get(verb):
                lines.extend(_diff_value(f"do.{verb}", before.get(verb), after.get(verb)))
        return lines
    if old is None and new is True:
        return [f"{key} added"]
    if new is None and old is True:
        return [f"{key} removed"]
    if isinstance(old, dict) and isinstance(new, dict):
        lines: list[str] = []
        for sub in dict.fromkeys([*new, *old]):
            if old.get(sub) != new.get(sub):
                lines.extend(_diff_value(f"{key}.{sub}", old.get(sub), new.get(sub)))
        return lines
    if old is None:
        return [f"{key} added: {_short(new)}"]
    if new is None:
        return [f"{key} removed (was {_short(old)})"]
    if isinstance(old, list) and isinstance(new, list) and all(
        isinstance(item, (str, int, float)) for item in [*old, *new]
    ):
        added = [str(item) for item in new if item not in old]
        removed = [str(item) for item in old if item not in new]
        if added or removed:
            return [f"{key}: " + ", ".join([*(f"+{a}" for a in added), *(f"-{r}" for r in removed)])]
        return [f"{key}: reordered"]
    return [f"{key}: {_short(old)} -> {_short(new)}"]


def step_changes(old: RuleDefinition, new: RuleDefinition) -> list[str]:
    """What changed in a step, one line per field, in document words."""
    before, after = step_payload(old), step_payload(new)
    lines: list[str] = []
    for key in dict.fromkeys([*after, *before]):
        if before.get(key) != after.get(key):
            lines.extend(_diff_value(key, before.get(key), after.get(key)))
    return lines


class ProgramsMixin:
    # -- scope resolution ---------------------------------------------------

    async def resolve_program_scope(
        self, tenant_id: str, scope: RuleScope | str | None, *, actor_user_id: str | None = None
    ) -> RuleScope:
        """``None`` / ``"mailbox"`` mean the actor's own mailbox program (falling back to
        the org program when the actor has none); everything else resolves through the engine."""
        if isinstance(scope, str):
            lowered = scope.strip().lower()
            if lowered in {"", "mailbox", "me", "mine", "personal"}:
                scope = None
            else:
                from automailic.program import parse_scope_ref

                scope = parse_scope_ref(scope)
        if scope is None:
            if actor_user_id is not None:
                mailbox_id = await self._rules_engine.mailbox_for_user(tenant_id, actor_user_id)
                if mailbox_id is not None:
                    return RuleScope.mailbox(mailbox_id)
            mailboxes = [
                m for m in await self._persistence.list_mailboxes(tenant_id)
                if m.provider != "system" and not (m.settings or {}).get("system_mailbox")
            ]
            if len(mailboxes) == 1:
                return RuleScope.mailbox(mailboxes[0].id)
            return RuleScope.global_()
        return await self._rules_engine.resolve_scope(tenant_id, scope)

    async def _mailbox_label(self, tenant_id: str, scope: RuleScope) -> str | None:
        if scope.kind != RuleScopeKind.MAILBOX:
            return None
        try:
            mailbox = await self._persistence.get_mailbox(tenant_id, scope.ref or "")
            return mailbox.address or mailbox.id
        except Exception:  # noqa: BLE001
            return scope.ref

    async def _program_write_authority(self, tenant_id: str, scope: RuleScope, actor_user_id: str | None) -> None:
        """A mailbox program is writable by the mailbox owner; the org program and other
        mailboxes go through the admin gate."""
        if actor_user_id is None:
            return
        if scope.kind == RuleScopeKind.MAILBOX:
            try:
                mailbox = await self._persistence.get_mailbox(tenant_id, scope.ref or "")
            except Exception:  # noqa: BLE001
                mailbox = None
            if mailbox is not None and mailbox.user_id == actor_user_id:
                return
        await self._resolve_actor_authority(tenant_id, scope, actor_user_id=actor_user_id)

    async def _can_write(self, tenant_id: str, scope: RuleScope, actor_user_id: str | None) -> bool:
        try:
            await self._program_write_authority(tenant_id, scope, actor_user_id)
        except ToolValidationError:
            return False
        return True

    async def can_write_program_scope(self, tenant_id: str, scope: RuleScope, actor_user_id: str | None) -> bool:
        """Whether ``actor_user_id`` may change the program (or rule) at ``scope`` directly: their
        own mailbox or personal scope, or any scope their roles cover. For HTTP routes, which
        check this before doing any work so a refusal is a clean 403."""
        return await self._can_write(tenant_id, scope, actor_user_id)

    # -- compile inputs -----------------------------------------------------

    async def _known_folders(self, tenant_id: str) -> list[str] | None:
        """Folder names across connected mailboxes (None when nothing can be checked)."""
        if self._driver_manager is None:
            return None
        names: list[str] = []
        try:
            for mailbox in await self._persistence.list_mailboxes(tenant_id):
                if mailbox.provider == "system" or mailbox.settings.get("system_mailbox"):
                    continue
                try:
                    driver = await self._driver_manager.get_driver(tenant_id, mailbox.id)
                    folders = driver.list_folders(mailbox.id)
                    if inspect.isawaitable(folders):
                        folders = await folders
                except Exception:  # noqa: BLE001 - an unreachable mailbox yields no check
                    continue
                for entry in folders or []:
                    name = entry if isinstance(entry, str) else getattr(entry, "name", None) or str(entry)
                    ident = None if isinstance(entry, str) else getattr(entry, "id", None)
                    for value in (name, ident):
                        if isinstance(value, str) and value and value not in names:
                            names.append(value)
        except Exception:  # noqa: BLE001
            return None
        return names or None

    def _known_tools(self, tenant_id: str) -> dict[str, Any] | None:
        registry = getattr(self, "_tool_registry", None)
        if registry is None:
            return None
        try:
            return {d.name: d for d in registry.list_tools(tenant_id)}
        except Exception:  # noqa: BLE001
            return None

    async def _known_skills(self, tenant_id: str) -> list[str] | None:
        try:
            return [skill.id for skill in await self.list_skills(tenant_id)]
        except Exception:  # noqa: BLE001
            return None

    async def compile_for_scope(
        self,
        tenant_id: str,
        program: Program,
        *,
        live: bool = True,
        extra_skills: list[str] | None = None,
    ) -> CompileResult:
        """Compile ``program`` against the live folders, tools and skills. ``extra_skills``
        are skill ids that will exist when the program is applied (a bundle that registers
        a skill and the steps that load it together)."""
        org_tags: dict[str, str] = {}
        org_refs: set[str] = set()
        read_elsewhere: set[str] = set()
        if program.is_org:
            for scope in await self._rules_engine.program_scopes(tenant_id):
                if scope.kind != RuleScopeKind.MAILBOX:
                    continue
                for step in (await self._rules_engine.get_program(tenant_id, scope)).steps:
                    read_elsewhere.update(step.match.tags_read())
                    for exc in step.exceptions:
                        read_elsewhere.update(exc.tags_read())
        else:
            org = await self._rules_engine.get_program(tenant_id, RuleScope.global_())
            for step in org.steps:
                for tag in step.effects.tags_declared():
                    org_tags.setdefault(tag, step.name)
                org_refs.add(step.name)
        folders = await self._known_folders(tenant_id) if live else None
        # Steps this write adds or changes are held to the authoring rules strictly; steps
        # already saved only get warnings, so an old program can still be edited step by step.
        strict: set[str] | None = None
        try:
            stored = await self._rules_engine.get_program(tenant_id, program.scope)
            saved = {step.id: step.model_dump(exclude={"line"}) for step in stored.steps}
            strict = {step.id for step in program.steps if saved.get(step.id) != step.model_dump(exclude={"line"})}
        except Exception:  # noqa: BLE001 - nothing saved yet: every step is new
            strict = None
        return compile_program(
            program,
            org_tags=org_tags,
            org_step_refs=org_refs,
            known_folders=folders,
            folders_unavailable=live and folders is None,
            known_tools=self._known_tools(tenant_id) if live else None,
            known_skills=(
                [*(await self._known_skills(tenant_id) or []), *(extra_skills or [])] if live else None
            ),
            tags_read_elsewhere=read_elsewhere,
            classify_model=await self._classify_model(tenant_id) if live else None,
            strict_steps=strict,
        )

    async def _classify_model(self, tenant_id: str) -> tuple[str, bool] | None:
        """(what classify steps run on, whether it reports how sure it is); None if unknown."""
        describe = getattr(self, "classify_model_description", None)
        if describe is None:
            return None
        try:
            return await describe(tenant_id)
        except Exception:  # noqa: BLE001 - a config read problem must not block a program write
            return None

    # -- read ---------------------------------------------------------------

    async def _context_lines(self, tenant_id: str, scope: RuleScope) -> tuple[list[str], list[str]]:
        """(comment lines for the document, one-line org steps for the UI)."""
        lines, summaries = await self._program_context_lines(tenant_id, scope)
        classify_model = await self._classify_model(tenant_id)
        if classify_model is not None:
            runs_on, reports_confidence = classify_model
            lines.append(
                f"CLASSIFY STEPS run on {runs_on}."
                + ("" if reports_confidence else " min_confidence has no effect there: every answer counts as sure.")
            )
        return lines, summaries

    async def _program_context_lines(self, tenant_id: str, scope: RuleScope) -> tuple[list[str], list[str]]:
        if scope.kind == RuleScopeKind.MAILBOX:
            org = await self._rules_engine.get_program(tenant_id, RuleScope.global_())
            if not org.steps:
                return ["BEFORE this program: the organization program has no steps."], []
            summaries = [f"{i}. {summarize_step(step)}" for i, step in enumerate(org.steps, start=1)]
            lines = [
                "BEFORE this program, the organization program runs for every message (read or edit it",
                "with scope 'org'). It always runs first; nothing in this program can skip it:",
                *(f"  {line}" for line in summaries),
            ]
            tags = org.tags_declared()
            if tags:
                lines.append(f"Tags it declares, usable here: {', '.join(dict.fromkeys(tags))}.")
            return lines, summaries
        lines = ["AFTER this program, each mailbox runs its own program:"]
        for other in await self._rules_engine.program_scopes(tenant_id):
            if other.kind != RuleScopeKind.MAILBOX:
                continue
            program = await self._rules_engine.get_program(tenant_id, other)
            label = await self._mailbox_label(tenant_id, other)
            lines.append(f"  {scope_to_ref(other)} ({label}): {len(program.steps)} steps")
        if len(lines) == 1:
            lines.append("  (no mailboxes yet)")
        return lines, []

    async def _render_document(self, tenant_id: str, scope: RuleScope, program: Program) -> str:
        label = await self._mailbox_label(tenant_id, scope)
        context, _ = await self._context_lines(tenant_id, scope)
        return render_program(program, mailbox_label=label, context=context)

    async def get_program_document(
        self,
        tenant_id: str,
        *,
        scope: RuleScope | str | None = None,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        resolved = await self.resolve_program_scope(tenant_id, scope, actor_user_id=actor_user_id)
        program = await self._rules_engine.get_program(tenant_id, resolved)
        label = await self._mailbox_label(tenant_id, resolved)
        stored = await self._rules_engine.get_program_text(tenant_id, resolved) or ""
        parsed = parse_program(stored, tenant_id=tenant_id, scope=resolved, strict=False)
        compiled = await self.compile_for_scope(tenant_id, program, live=False)
        _, runs_after = await self._context_lines(tenant_id, resolved)
        return {
            "scope": scope_to_ref(resolved),
            "title": program.title or program_title(resolved, mailbox_label=label),
            "can_edit": await self._can_write(tenant_id, resolved, actor_user_id),
            "text": await self._render_document(tenant_id, resolved, program),
            "errors": [*parsed.errors, *compiled.errors],
            "warnings": [*parsed.warnings, *compiled.warnings],
            "steps": [step_summary(step) for step in program.steps],
            "policies": [policy.model_dump(mode="json", exclude_none=True) for policy in program.policies],
            "step_count": len(program.steps),
            "runs_after": runs_after,
            "programs": await self.list_program_scopes(tenant_id),
        }

    async def list_program_scopes(self, tenant_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for scope in await self._rules_engine.program_scopes(tenant_id):
            program = await self._rules_engine.get_program(tenant_id, scope)
            out.append(
                {
                    "scope": scope_to_ref(scope),
                    "title": program.title or program_title(scope, mailbox_label=await self._mailbox_label(tenant_id, scope)),
                    "step_count": len(program.steps),
                }
            )
        return out

    # -- write --------------------------------------------------------------

    async def _put_program_document_unlocked(
        self,
        tenant_id: str,
        text: str,
        *,
        actor: str,
        scope: RuleScope | str | None = None,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
        dry_run: bool = False,
        remove_steps: list[str] | None = None,
        extra_skills: list[str] | None = None,
    ) -> dict[str, Any]:
        resolved = await self.resolve_program_scope(tenant_id, scope, actor_user_id=actor_user_id)
        parsed = parse_program(text, tenant_id=tenant_id, scope=resolved, created_by=actor)
        return await self._write_program(
            tenant_id, resolved, parsed.program, parse_errors=parsed.errors, actor=actor,
            actor_user_id=actor_user_id, conversation_id=conversation_id, dry_run=dry_run,
            remove_steps=remove_steps or [], extra_skills=extra_skills,
        )

    async def _write_program(
        self,
        tenant_id: str,
        resolved: RuleScope,
        program: Program,
        *,
        parse_errors: list[str],
        actor: str,
        actor_user_id: str | None,
        conversation_id: str | None,
        dry_run: bool,
        remove_steps: list[str],
        extra_changes: dict[str, list[str]] | None = None,
        extra_skills: list[str] | None = None,
    ) -> dict[str, Any]:
        ref = scope_to_ref(resolved)
        if parse_errors:
            return {"applied": False, "dry_run": dry_run, "scope": ref, "errors": parse_errors, "warnings": []}
        compiled = await self.compile_for_scope(tenant_id, program, extra_skills=extra_skills)
        if compiled.errors:
            return {
                "applied": False, "dry_run": dry_run, "scope": ref,
                "errors": compiled.errors, "warnings": compiled.warnings,
            }
        await self._program_write_authority(tenant_id, resolved, actor_user_id)

        current = await self._rules_engine.get_program(tenant_id, resolved)
        current_by_id = {step.id: step for step in current.steps}
        new_by_id = {step.id: step for step in program.steps}
        created = [step for step in program.steps if step.id not in current_by_id]
        deleted = [step for step in current.steps if step.id not in new_by_id]
        changes: dict[str, list[str]] = {step.name: ["added"] for step in created}
        updated: list[RuleDefinition] = []
        for step in program.steps:
            old = current_by_id.get(step.id)
            if old is None:
                continue
            lines = step_changes(old, step)
            if lines:
                updated.append(step)
                changes[step.name] = lines
        for step in deleted:
            changes[step.name] = ["removed"]
        for name, lines in (extra_changes or {}).items():
            changes.setdefault(name, []).extend(lines)
        moved = [step.id for step in program.steps if step.id in current_by_id] != [
            step.id for step in current.steps if step.id in new_by_id
        ]

        # A write that deletes steps must say so: a truncated or partial document must
        # never silently wipe the steps it left out.
        confirmed = {step_id_for(name) for name in remove_steps}
        unconfirmed = [step.name for step in deleted if step.id not in confirmed]
        if unconfirmed:
            names = ", ".join(f"'{name}'" for name in unconfirmed)
            return {
                "applied": False, "dry_run": dry_run, "scope": ref,
                "errors": [
                    f"This would delete {len(unconfirmed)} step{'s' if len(unconfirmed) != 1 else ''}: {names}. "
                    "program.put replaces the WHOLE program, so include every step you want to keep. To delete "
                    f"on purpose, pass remove_steps: [{names}] (or use program.remove_step)."
                ],
                "warnings": compiled.warnings,
                "would_remove": unconfirmed,
            }

        result: dict[str, Any] = {
            "applied": False,
            "dry_run": dry_run,
            "scope": ref,
            "created": [step.name for step in created],
            "updated": [step.name for step in updated],
            "deleted": [step.name for step in deleted],
            "reordered": moved,
            "changes": changes,
            "order": [step.name for step in program.steps],
            "errors": [],
            "warnings": compiled.warnings,
        }
        if dry_run:
            return result

        previous = await self._rules_engine.get_program_text(tenant_id, resolved)
        if previous is not None:
            await self._persistence.set_config(tenant_id, f"{PROGRAM_PREVIOUS_KEY_PREFIX}{ref}", previous)
        # Store the canonical form: the next reader sees the same words whoever wrote it.
        await self._rules_engine.put_program(tenant_id, program)
        for step in deleted:
            await self._emit_rule_deleted(tenant_id, conversation_id, step, actor)
        for step in updated:
            await self._emit_rule_updated(tenant_id, conversation_id, step, actor, changes.get(step.name, []))
        for step in created:
            await self._emit_rule_created(tenant_id, conversation_id, step, actor)
        result["applied"] = True
        await self._note_program_write(tenant_id, conversation_id)  # the first-rule tutorial (onboarding)
        return result

    async def _upsert_program_step_unlocked(
        self,
        tenant_id: str,
        *,
        name: str,
        step: str | dict[str, Any],
        actor: str,
        scope: RuleScope | str | None = None,
        after: str | None = None,
        before: str | None = None,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
        dry_run: bool = False,
        extra_skills: list[str] | None = None,
    ) -> dict[str, Any]:
        """Replace the step called ``name`` (or add it) and compile the whole program.

        ``step`` is the step body (a mapping, or its yaml text). A new step goes at the
        end unless ``after``/``before`` names a neighbour; an existing step stays where it
        is unless ``after``/``before`` is given, which moves it. Same compiler as put.
        """
        resolved = await self.resolve_program_scope(tenant_id, scope, actor_user_id=actor_user_id)
        program = await self._rules_engine.get_program(tenant_id, resolved)
        data: Any = step
        if isinstance(step, str):
            try:
                data = yaml.safe_load(step)
            except yaml.YAMLError as exc:
                from automailic.program.parse import _yaml_hint

                problem = getattr(exc, "problem", None) or str(exc)
                return {"applied": False, "errors": [f"step yaml is not valid: {problem}.{_yaml_hint(str(exc))}"]}
        steps = list(program.steps)
        index = _find(steps, name)
        # Matching ignores case and punctuation; a replaced step keeps its exact name.
        heading = steps[index].name if index is not None else name.strip()
        try:
            new_step = parse_step_yaml(heading, data, tenant_id=tenant_id, scope=resolved, created_by=actor)
        except ProgramError as exc:
            return {"applied": False, "errors": [str(exc)]}

        moved_note: list[str] = []
        if index is not None:
            keep = steps[index]
            new_step = new_step.model_copy(update={"created_at": keep.created_at, "fire_count": keep.fire_count})
            steps[index] = new_step
        anchor = after or before
        if anchor:
            anchor_index = _find(steps, anchor)
            if anchor_index is None:
                names = ", ".join(f"'{s.name}'" for s in steps)
                return {"applied": False, "errors": [f"no step called '{anchor}' to place '{name}' next to. Steps: {names}"]}
            anchor_name = steps[anchor_index].name
            if index is not None:
                if anchor_index == index:
                    return {"applied": False, "errors": [f"'{name}' cannot be placed next to itself"]}
                steps.pop(index)
                anchor_index = _find(steps, anchor)
                assert anchor_index is not None
                moved_note = [f"moved {'after' if after else 'before'} '{anchor_name}'"]
            steps.insert(anchor_index + (1 if after else 0), new_step)
        elif index is None:
            steps.append(new_step)

        result = await self._write_program(
            tenant_id, resolved, program.model_copy(update={"steps": steps}), parse_errors=[], actor=actor,
            actor_user_id=actor_user_id, conversation_id=conversation_id, dry_run=dry_run, remove_steps=[],
            extra_changes={new_step.name: moved_note} if moved_note else None, extra_skills=extra_skills,
        )
        result["step"] = render_step(new_step)
        return result

    async def _remove_program_step_unlocked(
        self,
        tenant_id: str,
        *,
        name: str,
        actor: str,
        scope: RuleScope | str | None = None,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete one step by name. Refused if a step below depends on it."""
        resolved = await self.resolve_program_scope(tenant_id, scope, actor_user_id=actor_user_id)
        program = await self._rules_engine.get_program(tenant_id, resolved)
        index = _find(program.steps, name)
        if index is None:
            names = ", ".join(f"'{s.name}'" for s in program.steps) or "none"
            return {"applied": False, "errors": [f"no step called '{name}' in {scope_to_ref(resolved)}. Steps: {names}"]}
        steps = [step for i, step in enumerate(program.steps) if i != index]
        return await self._write_program(
            tenant_id, resolved, program.model_copy(update={"steps": steps}), parse_errors=[], actor=actor,
            actor_user_id=actor_user_id, conversation_id=conversation_id, dry_run=dry_run,
            remove_steps=[program.steps[index].name],
        )

    async def get_previous_program_document(self, tenant_id: str, scope: RuleScope) -> str | None:
        value = await self._persistence.get_config(tenant_id, f"{PROGRAM_PREVIOUS_KEY_PREFIX}{scope_to_ref(scope)}")
        return value if isinstance(value, str) else None

    # -- explain ------------------------------------------------------------

    async def explain_program(
        self,
        tenant_id: str,
        *,
        message_id: str | None = None,
        conversation_id: str | None = None,
        context: dict[str, Any] | None = None,
        scope: RuleScope | str | None = None,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Replay the org + mailbox programs against a message (or a described one) and
        say, step by step, what ran, what was skipped and why. Nothing is changed and
        classifiers are not re-run: a real message keeps the tags it got on arrival."""
        ctx = await self._explain_context(
            tenant_id, message_id=message_id, conversation_id=conversation_id, context=context,
            scope=scope, actor_user_id=actor_user_id,
        )
        result: RuleEvaluationResult = await self._rules_engine.evaluate_rules(ctx)
        steps_by_id = {
            (scope_to_ref(p.scope), s.id): s
            for p in await self._rules_engine.programs_for(tenant_id, ctx.mailbox_id)
            for s in p.steps
        }
        trace = []
        model_calls: list[str] = []
        stopped: list[str] = []
        for entry in result.trace:
            ref = scope_to_ref(entry.scope) if entry.scope is not None else "org"
            program_word = "organization" if ref == "org" else "mailbox"
            step = steps_by_id.get((ref, entry.rule_id))
            trace.append(
                {
                    "program": program_word,
                    "step": entry.rule_name or entry.rule_id,
                    "status": _trace_status(entry, step),
                    "why": entry.not_reached or "; ".join(entry.reasons),
                }
            )
            if entry.matched and step is not None and step.effects.classify and not step.dry_run:
                model_calls.append(f"{step.name} ({program_word} program)")
            if entry.stopped:
                stopped.append(f"{entry.rule_name} ({program_word} program)")
        return {
            "message": _prune(
                ctx.model_dump(
                    mode="json",
                    include={"sender", "subject", "folder", "labels", "tags", "has_attachment", "thread_length"},
                )
            ),
            "trace": trace,
            "outcome": effects_to_actions(result.merged_effects),
            "final_folder": result.final_folder,
            "model_calls": model_calls,
            "stopped_at": stopped,
            "note": (
                "A replay of the current programs: nothing was changed. Classifiers are not re-run, so a "
                "real message keeps the tags it got when it arrived; pass `context` with `tags` to test tag steps."
            ),
        }

    async def _explain_context(
        self,
        tenant_id: str,
        *,
        message_id: str | None,
        conversation_id: str | None,
        context: dict[str, Any] | None,
        scope: RuleScope | str | None,
        actor_user_id: str | None,
    ) -> RuleEvaluationContext:
        if context is not None:
            payload = {**context, "tenant_id": tenant_id}
            if not payload.get("mailbox_id"):
                resolved = await self.resolve_program_scope(tenant_id, scope, actor_user_id=actor_user_id)
                payload["mailbox_id"] = resolved.ref if resolved.kind == RuleScopeKind.MAILBOX else None
            try:
                return RuleEvaluationContext.model_validate(payload)
            except ValueError as exc:
                from automailic.program.model import friendly_validation_error

                raise ToolValidationError(
                    f"context: {friendly_validation_error(exc)}. Fields: sender, subject, folder, labels, tags, "
                    "recipients, has_attachment, attachment_types, thread_length, event_timestamp"
                ) from exc
        message = None
        conversation = None
        if message_id is not None:
            try:
                message = await self._persistence.get_message(tenant_id, message_id)
            except PersistenceNotFoundError:
                message = None
            if message is None and conversation_id is not None:
                candidates = await self._persistence.list_messages_by_conversation(tenant_id, conversation_id)
                canonical = resolve_agent_message_id(
                    [m.message_id for m in candidates], message_id,
                    length=min_collision_free_length([m.message_id for m in candidates]),
                )
                message = next((m for m in candidates if m.message_id == canonical), None)
            if message is None:
                raise ToolValidationError(f"no message '{message_id}' in this conversation")
            conversation = await self._persistence.get_conversation(tenant_id, message.conversation_id)
        elif conversation_id is not None:
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            messages = await self._persistence.list_messages_by_conversation(tenant_id, conversation_id)
            message = messages[-1] if messages else None
        if conversation is None:
            raise ToolValidationError("explain needs a message_id, a conversation_id, or a context")
        folder = None
        if message is not None:
            folder = message.metadata.get("folder_name") or message.metadata.get("folder")
        return RuleEvaluationContext(
            tenant_id=tenant_id,
            mailbox_id=conversation.mailbox_id,
            sender=message.from_address if message else None,
            recipients=[*(message.to if message else []), *(message.cc if message else [])],
            subject=message.subject if message else conversation.subject,
            labels=[label for label in conversation.labels if label != folder],
            tags=list(dict.fromkeys([*(message.tags if message else []), *conversation.metadata.get("tags", [])])),
            active_skills=list(conversation.active_skills),
            folder=folder,
            has_attachment=bool(message.metadata.get("has_attachment")) if message else False,
            thread_length=max(1, conversation.message_count),
            automation_mode=conversation.automation_mode,
            conversation_created_at=conversation.created_at,
            event_timestamp=message.date if message is not None and message.date is not None else conversation.created_at,
            metadata=dict(message.metadata) if message else {},
        )


    # Program edits read the current program, change it, and write it back. Two edits in
    # one turn (an agent calling remove_step and upsert_step in parallel) both read the
    # same text, and the later write restored what the earlier one removed. Edits to a
    # tenant's programs now run one at a time, each on the program as the last one left it.
    def _program_edit_lock(self, tenant_id: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        locks = self.__dict__.setdefault("_program_edit_locks", {})
        key = (id(loop), tenant_id)
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = asyncio.Lock()
        return lock

    async def put_program_document(self, tenant_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        async with self._program_edit_lock(tenant_id):
            return await self._put_program_document_unlocked(tenant_id, *args, **kwargs)

    async def upsert_program_step(self, tenant_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        async with self._program_edit_lock(tenant_id):
            return await self._upsert_program_step_unlocked(tenant_id, *args, **kwargs)

    async def remove_program_step(self, tenant_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        async with self._program_edit_lock(tenant_id):
            return await self._remove_program_step_unlocked(tenant_id, *args, **kwargs)


def _trace_status(entry: RuleTrace, step: RuleDefinition | None) -> str:
    if entry.not_reached:
        reason = entry.not_reached
        if reason.startswith("program stopped at"):
            return "not reached (an earlier step stopped this program)"
        return reason
    if entry.matched and step is not None and step.dry_run:
        return "dry run: would have run (nothing applied)"
    if entry.stopped:
        return "ran, then stopped this program"
    if entry.matched:
        return "ran"
    if entry.skipped_by_exception:
        return "skipped (an unless condition held)"
    return "skipped"


__all__ = ["PROGRAM_PREVIOUS_KEY_PREFIX", "ProgramsMixin", "step_changes", "step_summary"]
