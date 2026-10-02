"""One-time migration from priority-cascade rule rows to programs.

Old rows are sorted by their effective priority (highest first, newer first on ties)
into the program for their plane: GLOBAL -> org program; MAILBOX and USER (resolved to
the user's mailbox) -> that mailbox program, MAILBOX rows first. Old effects are
translated: ``run_classifiers`` becomes an inline ``classify`` on the same step (built
from the persisted classifier spec), ``previous_rule_fired`` becomes ``fired``,
tool-call conditions become ``## policies`` entries. Anything that cannot be
translated is kept in the file as a commented-out step with the reason, so nothing
disappears silently.
"""

from __future__ import annotations

import fnmatch
import logging
from typing import Any

from automailic.domain import RuleScope, RuleScopeKind
from automailic.program.model import Program, ProgramError, program_title
from automailic.program.parse import parse_program
from automailic.program.render import render_program
from automailic.rules import (
    PROGRAM_ORG_KEY,
    ClassifySpec,
    RuleDefinition,
    RuleEffects,
    RuleMatchConditions,
    ToolPolicy,
    program_config_key,
    step_id_for,
)

logger = logging.getLogger(__name__)

MIGRATION_FLAG_KEY = "program.migrated_from_rules"
_DROPPED_EFFECTS = ("skip_classifiers", "start_user_orchestration")
_DROPPED_CONDITIONS = ("automation_mode", "tool_has_side_effects")


def _classify_from_spec(raw: dict[str, Any]) -> ClassifySpec:
    classes = raw.get("classes") or []
    return ClassifySpec(
        name=str(raw.get("name") or raw.get("tool_id") or "classifier"),
        classes={str(c.get("tag")): str(c.get("description") or "") for c in classes if isinstance(c, dict)},
        multi_label=bool(raw.get("multi_label", True)),
        description=raw.get("description"),
    )


def _select_specs(patterns: list[str], specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for spec in specs:
        names = [str(spec.get("name") or ""), str(spec.get("tool_id") or "")]
        if any(fnmatch.fnmatch(name, pattern) for pattern in patterns for name in names if name):
            selected.append(spec)
    return selected


def translate_rule_row(
    row: dict[str, Any],
    *,
    scope: RuleScope,
    classifier_specs: list[dict[str, Any]],
) -> tuple[RuleDefinition | None, ToolPolicy | None, list[str]]:
    """Translate one old row. Returns (step, policy, notes)."""
    notes: list[str] = []
    conditions = dict(row.get("conditions") or row.get("match") or {})
    effects = dict(row.get("effects") or {})

    # Tool-call rules become call-time policies.
    tool_name = conditions.pop("tool_name", None)
    for key in _DROPPED_CONDITIONS:
        if conditions.pop(key, None) is not None:
            notes.append(f"dropped condition '{key}' (no longer supported)")
    if tool_name is not None:
        approval = None
        if effects.get("require_approval") is True:
            approval = "required"
        elif effects.get("auto_approve_tools"):
            approval = "auto"
        policy = ToolPolicy(
            tool=str(tool_name if isinstance(tool_name, str) else (tool_name[0] if tool_name else "*")),
            approval=approval,
            permission=effects.get("required_permission"),
        )
        notes.append(f"tool-call rule '{row.get('name')}' became a policy for '{policy.tool}'")
        return None, policy, notes

    previous = conditions.pop("previous_rule_fired", None)
    if previous is not None:
        conditions["fired"] = previous

    patterns = effects.pop("run_classifiers", None) or []
    if isinstance(patterns, str):
        patterns = [patterns]
    for key in _DROPPED_EFFECTS:
        if effects.pop(key, None):
            notes.append(f"dropped effect '{key}' (no longer supported)")
    if patterns:
        selected = _select_specs([str(p) for p in patterns], classifier_specs)
        if selected:
            effects["classify"] = [_classify_from_spec(spec).model_dump() for spec in selected]
        else:
            notes.append(f"run_classifiers {patterns} matched no persisted classifier; nothing to inline")

    try:
        match = RuleMatchConditions.model_validate(conditions)
        rule_effects = RuleEffects.model_validate(effects)
        step = RuleDefinition(
            id=str(row.get("id")),
            tenant_id=str(row.get("tenant_id")),
            name=str(row.get("name") or row.get("id")),
            description=row.get("description"),
            enabled=bool(row.get("enabled", True)),
            match=match,
            exceptions=[RuleMatchConditions.model_validate(e) for e in row.get("exceptions") or []],
            effects=rule_effects,
            scope=scope,
            created_by=str(row.get("created_by") or "migration"),
            created_at=row["created_at"] if row.get("created_at") else RuleDefinition.model_fields["created_at"].get_default(call_default_factory=True),
            dry_run=bool(row.get("dry_run", False)),
            tags=[str(t) for t in row.get("tags") or []],
            expires_at=row.get("expires_at"),
            one_shot=bool(row.get("one_shot", False)),
        )
    except (ValueError, ProgramError) as exc:
        notes.append(f"could not translate '{row.get('name')}': {exc}")
        return None, None, notes
    return step, None, notes


def _comment_block(name: str, reason: str) -> str:
    return f"\n<!-- step '{name}' was not migrated: {reason} -->\n"


def build_programs(
    tenant_id: str,
    rows: list[dict[str, Any]],
    *,
    classifier_specs: list[dict[str, Any]],
    mailbox_of_user: dict[str, str],
    mailbox_labels: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return ``{config_key: program_text}`` for every plane that gets at least one step."""
    grouped: dict[str, list[tuple[int, Any, dict[str, Any], RuleScope]]] = {}
    orphans: list[str] = []
    for row in rows:
        raw_scope = row.get("scope") or {}
        kind = RuleScopeKind(str(raw_scope.get("kind", "global"))) if isinstance(raw_scope, dict) else RuleScopeKind.GLOBAL
        ref = raw_scope.get("ref") if isinstance(raw_scope, dict) else None
        if kind == RuleScopeKind.GLOBAL:
            scope = RuleScope.global_()
            tier = 0
        elif kind == RuleScopeKind.MAILBOX:
            scope = RuleScope.mailbox(str(ref))
            tier = 0
        else:
            mailbox_id = mailbox_of_user.get(str(ref))
            if mailbox_id is None:
                orphans.append(f"'{row.get('name')}' (user {ref} has no mailbox)")
                continue
            scope = RuleScope.mailbox(mailbox_id)
            tier = 1
        key = program_config_key(scope)
        grouped.setdefault(key, []).append((tier, row, {"priority": int(row.get("priority", 100))}, scope))
    if orphans:
        logger.warning("rules not migrated (no mailbox for user): %s", ", ".join(orphans))

    # A step's name is its identity in a program, so `fired:` references to old rule ids
    # become the names those rules migrate under (unique within their program).
    id_to_name: dict[str, str] = {}
    output: dict[str, str] = {}
    for key, entries in grouped.items():
        taken: set[str] = set()
        for _tier, row, _meta, _scope in entries:
            name = str(row.get("name") or row.get("id"))
            unique, suffix = name, 2
            while step_id_for(unique) in taken:
                unique, suffix = f"{name} ({suffix})", suffix + 1
            taken.add(step_id_for(unique))
            id_to_name[str(row.get("id"))] = unique
    for key, entries in grouped.items():
        entries.sort(key=lambda e: (e[0], -e[2]["priority"], str(e[1].get("created_at") or "")))
        scope = entries[0][3]
        steps: list[RuleDefinition] = []
        policies: list[ToolPolicy] = []
        comments: list[str] = []
        for _tier, row, _meta, _scope in entries:
            step, policy, notes = translate_rule_row(row, scope=scope, classifier_specs=classifier_specs)
            for note in notes:
                logger.info("migration: %s", note)
            if policy is not None:
                policies.append(policy)
            if step is not None:
                name = id_to_name.get(str(row.get("id")), step.name)
                refs = [id_to_name.get(ref, ref) for ref in step.match.steps_read()]
                match = step.match.model_copy(update={"fired": (refs[0] if len(refs) == 1 else refs) or None})
                steps.append(step.model_copy(update={"name": name, "id": step_id_for(name), "match": match}))
            elif policy is None:
                comments.append(_comment_block(str(row.get("name")), "; ".join(notes) or "unknown"))
        # Compile-check by re-parsing; any step that fails is kept as a comment.
        program = Program(tenant_id=tenant_id, scope=scope, steps=steps, policies=policies,
                          title=program_title(scope, mailbox_label=(mailbox_labels or {}).get(scope.ref or "")))
        text = render_program(program, include_header=False)
        parsed = parse_program(text, tenant_id=tenant_id, scope=scope, strict=False)
        if parsed.errors:
            bad_names = {s.name for s in steps} - {s.name for s in parsed.program.steps}
            kept = [s for s in steps if s.name not in bad_names]
            text = render_program(program.model_copy(update={"steps": kept}), include_header=False)
            for name in sorted(bad_names):
                comments.append(_comment_block(name, "; ".join(parsed.errors)))
        for step in steps:
            if step.name in {s.name for s in parsed.program.steps}:
                continue
        if comments:
            text = text.rstrip("\n") + "\n" + "".join(comments)
        output[key] = text
    return output


async def migrate_rule_rows(persistence: Any, tenant_id: str) -> dict[str, str]:
    """Run the migration for one tenant if it has old rule rows and no programs yet.
    Idempotent: sets ``MIGRATION_FLAG_KEY`` and never overwrites an existing program."""
    if await persistence.get_config(tenant_id, MIGRATION_FLAG_KEY):
        return {}
    try:
        records = await persistence.list_rules(tenant_id)
    except Exception:  # noqa: BLE001 - no rules table => nothing to migrate
        records = []
    rows = [record.model_dump() for record in records]
    specs: list[dict[str, Any]] = []
    try:
        for key in await persistence.list_config_keys(tenant_id, prefix="classifier.spec."):
            raw = await persistence.get_config(tenant_id, key)
            if isinstance(raw, dict):
                specs.append(raw)
    except Exception:  # noqa: BLE001
        specs = []
    mailbox_of_user: dict[str, str] = {}
    labels: dict[str, str] = {}
    for mailbox in await persistence.list_mailboxes(tenant_id):
        if mailbox.provider == "system" or (mailbox.settings or {}).get("system_mailbox"):
            continue
        mailbox_of_user.setdefault(mailbox.user_id, mailbox.id)
        labels[mailbox.id] = mailbox.address or mailbox.id
    written: dict[str, str] = {}
    if rows:
        for key, text in build_programs(
            tenant_id, rows, classifier_specs=specs, mailbox_of_user=mailbox_of_user, mailbox_labels=labels
        ).items():
            if await persistence.get_config(tenant_id, key):
                logger.info("program %s already exists; not overwriting with migrated rules", key)
                continue
            await persistence.set_config(tenant_id, key, text)
            written[key] = text
    await persistence.set_config(tenant_id, MIGRATION_FLAG_KEY, {"rules": len(rows), "programs": sorted(written)})
    if written:
        logger.info("migrated %d rule rows into %d program(s): %s", len(rows), len(written), ", ".join(sorted(written)))
    return written


__all__ = ["MIGRATION_FLAG_KEY", "PROGRAM_ORG_KEY", "build_programs", "migrate_rule_rows", "translate_rule_row"]
