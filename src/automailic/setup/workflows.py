"""WorkflowsMixin for SetupService: program-native change-sets and workflow bundles.

A WORKFLOW is one atomic bundle an operator switches on with ONE approval, and can take
back with one action:

- a SKILL: the procedure, and the tools it unlocks (``activates``);
- PROGRAM STEPS: when it runs, in the automation-program language, applied through the
  same compiler as ``program.upsert_step``. Typically a classify step, then the step that
  loads the skill: ``set: {skills: [id], assistant: on-arrival, replies: draft | send,
  auto_approve_tools: [...]}``.

The change-set machinery (changesets.py) carries it and calls the hooks here:

- propose: the steps are staged IN ORDER on in-memory copies of the live programs (so a
  step may read a tag a classify step earlier in the bundle declares) and dry-run through
  the program writer; any compiler error rejects the bundle (``ChangeSetRejected``) and
  nothing is stored. The stored draft holds each step as it will be written.
- commit: skills are registered first, then each touched program is written once (org
  first), after remembering every program's text; any failure puts everything back.
- rollback: each program gets its exact prior text back when nothing has touched it since;
  otherwise only the workflow's own steps are removed (and the steps it replaced restored),
  through the compiler, so later edits survive.
- pause / resume: toggle ``enabled`` on the steps the workflow added (and any step that
  loads its skill).

The ``workflow.*`` tools (tool_registration.py) are the operator-facing surface.
"""

from __future__ import annotations

import fnmatch
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from automailic.domain import AutomationMode, RuleScope, utc_now
from automailic.events import EventType
from automailic.persistence.base import PersistenceNotFoundError
from automailic.program import Program, actions_to_effects, effects_to_actions, parse_step_yaml, render_step, scope_to_ref
from automailic.program.model import LEGACY_SET_KEYS, ProgramError, friendly_validation_error
from automailic.program.render import step_payload
from automailic.rules import (
    AutomationStartPolicy,
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleMatchConditions,
    RuleTrace,
    apply_effects,
    evaluate_rule_set,
    program_config_key,
    step_id_for,
)
from automailic.setup.models import (
    AutomationChangeSet,
    ChangeSetStatus,
    ProgramStepDraft,
    SkillDefinition,
    SkillDraft,
)
from automailic.tool_framework import ToolValidationError

logger = logging.getLogger(__name__)

# Tools whose call sends mail out of the building. A workflow whose replies wait for the
# operator's approval must not auto-approve them: that would contradict the operator's choice.
OUTBOUND_MAIL_TOOLS: tuple[str, ...] = ("email.compose", "email.reply", "email.forward", "email.send_draft")

# reply_mode -> the mode its trigger step sets (`replies: draft` / `replies: send`).
REPLY_MODE_AUTOMATION: dict[str, AutomationMode] = {
    "approve_each": AutomationMode.ASSISTED,
    "automatic": AutomationMode.AUTOMATED,
}
REPLIES_PLAIN: dict[str, str] = {
    "approve_each": "Each reply waits for your approval",
    "automatic": "Sent automatically, without asking you first",
}

WORKFLOW_ID_PREFIX = "wf-"


class ChangeSetRejected(ToolValidationError):
    """A bundle whose program steps do not compile: nothing was stored. ``errors`` are the
    compiler's messages (each names the step and says how to fix it)."""

    def __init__(self, errors: list[str], warnings: list[str] | None = None) -> None:
        self.errors = list(errors)
        self.warnings = list(warnings or [])
        super().__init__("not proposed; fix these and propose again: " + " | ".join(self.errors))


@dataclass
class _StagedStep:
    scope: str
    name: str
    step: RuleDefinition
    prior: RuleDefinition | None
    draft: ProgramStepDraft


@dataclass
class _Staging:
    """The programs a bundle touches, with its steps applied in memory, in bundle order."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    programs: dict[str, Program] = field(default_factory=dict)
    scopes: dict[str, RuleScope] = field(default_factory=dict)
    steps: list[_StagedStep] = field(default_factory=list)
    changes: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def org_first(self) -> list[str]:
        """The org program is written (and checked) before the mailbox programs reading its tags."""
        return sorted(self.programs, key=lambda ref: ref != "org")


# ---------------------------------------------------------------------------
# step bodies
# ---------------------------------------------------------------------------


def _find_step(steps: list[RuleDefinition], name: str) -> int | None:
    wanted = step_id_for(name)
    return next((i for i, step in enumerate(steps) if step.id == wanted), None)


def _set_words(effects: RuleEffects) -> dict[str, Any]:
    """``effects`` as the ``set:`` mapping the program language writes (current words)."""
    for action in effects_to_actions(effects):
        if isinstance(action, dict) and isinstance(action.get("set"), dict):
            return dict(action["set"])
    return {}


def _merge_words(target: dict[str, Any], words: dict[str, Any]) -> None:
    """Later wins for a single value; lists add up (the language's own ``set:`` semantics)."""
    for key, value in words.items():
        current = target.get(key)
        if isinstance(current, list) and isinstance(value, list):
            target[key] = [*current, *(item for item in value if item not in current)]
        else:
            target[key] = value


def _actions(do: Any) -> list[Any]:
    if isinstance(do, (str, dict)):
        return [do]
    return list(do) if isinstance(do, list) else []


def canonical_step_body(body: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Rewrite old ``set:`` spellings (``automation_mode``, ``initialization_policy``,
    ``assign_skill``, ...) in the current words, so a bundle written in older vocabulary
    still compiles. Returns the body and one note per rewrite. Anything else, including
    spellings with no current equivalent, is left for the parser to refuse with its fix."""
    if not isinstance(body.get("do"), (list, dict)):
        return body, []
    notes: list[str] = []
    actions: list[Any] = []
    for action in _actions(body.get("do")):
        settings = action.get("set") if isinstance(action, dict) and len(action) == 1 else None
        if not isinstance(settings, dict):
            actions.append(action)
            continue
        rewritten: dict[str, Any] = {}
        for key, value in settings.items():
            words: dict[str, Any] = {}
            if str(key).strip() in LEGACY_SET_KEYS:
                try:
                    words = _set_words(actions_to_effects([{"set": {key: value}}], strict=False))
                except ProgramError:
                    words = {}
            if words:
                _merge_words(rewritten, words)
                shown = ", ".join(f"{k}: {v}" for k, v in words.items())
                notes.append(f"set.{key} is an old spelling; written as `{shown}`")
            else:
                _merge_words(rewritten, {key: value})
        actions.append({"set": rewritten})
    return {**body, "do": actions}, notes


def with_reply_mode(
    body: dict[str, Any], effects: RuleEffects, reply_mode: str
) -> tuple[dict[str, Any], list[str]]:
    """Fill in what a workflow's trigger step leaves unsaid: start the assistant when the
    email arrives (``assistant: on-arrival``) and the reply mode (``replies: draft`` for
    approve_each, ``replies: send`` for automatic). A step that already says either keeps
    its own word; the words come from the renderer, so they are always the current ones."""
    wanted = REPLY_MODE_AUTOMATION[reply_mode]
    missing: dict[str, Any] = {}
    notes: list[str] = []
    if effects.initialization_policy is None and not effects.stop_automation:
        missing["initialization_policy"] = AutomationStartPolicy.MESSAGE_RECEIVED
    if effects.automation_mode is None:
        missing["automation_mode"] = wanted
    elif effects.automation_mode is not wanted:
        notes.append(f"it sets its own `replies:`, so reply_mode '{reply_mode}' does not change it")
    words = _set_words(RuleEffects(**missing)) if missing else {}
    if not words:
        return body, notes
    actions = _actions(body.get("do"))
    for index, action in enumerate(actions):
        if isinstance(action, dict) and len(action) == 1 and isinstance(action.get("set"), dict):
            merged = dict(action["set"])
            for key, value in words.items():
                merged.setdefault(key, value)
            actions[index] = {"set": merged}
            break
    else:
        actions.append({"set": words})
    return {**body, "do": actions}, notes


def storable_step(step: RuleDefinition) -> dict[str, Any]:
    """The step's body (current words) in a form that survives config storage.

    Persistence stores mappings with sorted keys, which would reorder a classifier's
    classes (the author's order, and the order the classifier prompt lists them). They are
    kept as a list of ``{tag, description}``, which the classify parser reads back in order."""
    payload = step_payload(step)
    actions: list[Any] = []
    for action in payload.get("do") or []:
        spec = action.get("classify") if isinstance(action, dict) else None
        if isinstance(spec, dict) and isinstance(spec.get("classes"), dict):
            classes = [{"tag": tag, "description": text} for tag, text in spec["classes"].items()]
            action = {"classify": {**spec, "classes": classes}}
        actions.append(action)
    return {**payload, "do": actions}


def _normalize_rule_ids(change_set: AutomationChangeSet) -> AutomationChangeSet:
    """A step's identity is its name: give draft rules (and skill activation rules) the id
    the engine derives from the name, so summaries, practice and rollback name the step
    that is actually written."""
    rules = [rule.model_copy(update={"id": step_id_for(rule.name)}) for rule in change_set.rules]
    skills = [
        draft.model_copy(
            update={
                "activation_rule": draft.activation_rule.model_copy(
                    update={"id": step_id_for(draft.activation_rule.name)}
                )
            }
        )
        if draft.activation_rule is not None
        else draft
        for draft in change_set.skills
    ]
    return change_set.model_copy(update={"rules": rules, "skills": skills})


def _workflow_skill(tenant_id: str, skill: Any, workflow_id: str) -> SkillDefinition:
    if not isinstance(skill, dict):
        raise ToolValidationError("skill must be an object: {id, name, description, instructions, activates}")
    fields = {
        key: skill[key]
        for key in ("id", "name", "description", "instructions", "activates")
        if skill.get(key) is not None
    }
    if isinstance(fields.get("activates"), str):
        fields["activates"] = [fields["activates"]]
    try:
        return SkillDefinition.model_validate({**fields, "tenant_id": tenant_id, "metadata": {"workflow": workflow_id}})
    except ValueError as exc:
        raise ToolValidationError(f"skill: {friendly_validation_error(exc)}") from exc


def _workflow_step_policy(
    tenant_id: str, name: str, body: dict[str, Any], skill_id: str, reply_mode: str
) -> tuple[dict[str, Any], bool, list[str], list[str]]:
    """For a step that loads the workflow's skill: fill in the reply-mode words and check
    the step does not contradict the operator's reply choice. Returns (body, loads the
    skill, errors, warnings). A step that does not parse is left to the staging, which
    reports the parser's message and fix."""
    try:
        effects = parse_step_yaml(name, body, tenant_id=tenant_id, scope=RuleScope.global_()).effects
    except ProgramError:
        return body, False, [], []
    if skill_id not in effects.assign_skill:
        return body, False, [], []
    body, notes = with_reply_mode(body, effects, reply_mode)
    try:
        step = parse_step_yaml(name, body, tenant_id=tenant_id, scope=RuleScope.global_())
    except ProgramError:
        return body, True, [], []
    effects = step.effects
    errors: list[str] = []
    warnings = [f"'{name}': {note}" for note in notes]
    if step.match.is_empty():
        # `assistant:` is one later-wins setting: an unguarded step would start the workflow
        # on EVERY email, overriding an earlier step's `assistant: off` (junk, newsletters).
        errors.append(
            f"'{name}' loads the workflow's skill but has no `when:`, so it would run on every email. Guard it, "
            "usually with the classifier's tag: `when: {tag: <class>}`."
        )
    if reply_mode == "approve_each":
        if effects.require_approval is False:
            errors.append(
                f"'{name}' sets `approval: auto`, which would let replies go out without the user's approval. "
                "List the tools that may run without asking in `auto_approve_tools` instead."
            )
        outbound = sorted(
            {tool for glob in effects.auto_approve_tools for tool in OUTBOUND_MAIL_TOOLS if fnmatch.fnmatch(tool, glob)}
        )
        if outbound:
            errors.append(
                f"'{name}' auto-approves {', '.join(outbound)}, but replies are to wait for the user's approval "
                "(reply_mode approve_each). Take them out of `auto_approve_tools`, or use reply_mode automatic "
                "if the user asked for replies to go out on their own."
            )
    if effects.require_approval is True:
        warnings.append(
            f"'{name}' sets `approval: required`, which holds EVERY action that changes something (document "
            "renders, CRM notes, drafts) for approval, not only replies. Drop it and list what may run on its "
            "own in `auto_approve_tools`."
        )
    return body, True, errors, warnings


# ---------------------------------------------------------------------------
# plain-language descriptions (approval cards)
# ---------------------------------------------------------------------------


def _values(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def _quoted(values: list[str]) -> str:
    return " or ".join(f'"{value}"' for value in values)


def describe_conditions(conditions: RuleMatchConditions, meanings: dict[str, str]) -> list[str]:
    """What an email must be for ``conditions`` to hold, one clause per condition."""

    def tags(values: list[str]) -> str:
        return " or ".join(f'"{meanings[tag]}"' if meanings.get(tag) else f'"{tag}"' for tag in values)

    parts: list[str] = []
    if conditions.tag is not None:
        parts.append(f"is recognised as {tags(_values(conditions.tag))}")
    if conditions.missing_tag is not None:
        parts.append(f"is not recognised as {tags(_values(conditions.missing_tag))}")
    if conditions.sender is not None:
        parts.append(f"is from {' or '.join(_values(conditions.sender))}")
    if conditions.sender_domain is not None:
        parts.append(f"is from {' or '.join('@' + d.lstrip('@') for d in _values(conditions.sender_domain))}")
    if conditions.recipient is not None:
        parts.append(f"was sent to {' or '.join(_values(conditions.recipient))}")
    if conditions.subject is not None:
        parts.append(f"has a subject mentioning {_quoted(_values(conditions.subject))}")
    if conditions.label is not None:
        parts.append(f"is labelled {_quoted(_values(conditions.label))}")
    if conditions.folder is not None:
        parts.append(f"is in the {_quoted(_values(conditions.folder))} folder")
    if conditions.has_attachment is not None:
        parts.append("has an attachment" if conditions.has_attachment else "has no attachment")
    if conditions.attachment_type is not None:
        parts.append(f"has a {' or '.join(_values(conditions.attachment_type))} attachment")
    if conditions.thread_length is not None:
        if conditions.thread_length == 1:
            parts.append("starts a new conversation")
        else:
            shown = conditions.thread_length if isinstance(conditions.thread_length, int) else (
                conditions.thread_length.model_dump(exclude_none=True)
            )
            parts.append(f"is in a conversation of {shown} messages")
    if conditions.day_of_week:
        parts.append(f"arrives on {', '.join(_values(conditions.day_of_week))}")
    if conditions.time_of_day is not None:
        start, end = conditions.time_of_day.between
        parts.append(f"arrives between {start} and {end}")
    if conditions.fired is not None:
        parts.append(f"was already handled by {_quoted(_values(conditions.fired))}")
    if conditions.skill_active is not None:
        parts.append(f"already has {_quoted(_values(conditions.skill_active))} active")
    if conditions.conversation_age is not None:
        parts.append(f"is in a conversation aged {conditions.conversation_age.model_dump(exclude_none=True)}")
    if conditions.custom is not None:
        parts.append("matches a custom condition")
    return parts


def describe_trigger(step: RuleDefinition, meanings: dict[str, str]) -> str:
    parts = describe_conditions(step.match, meanings)
    text = ("An email arrives that " + " and ".join(parts)) if parts else "Any email arrives"
    exceptions = [" and ".join(describe_conditions(exc, meanings)) for exc in step.exceptions]
    if exceptions:
        text += ", unless it " + " or ".join(item for item in exceptions if item)
    policy = step.effects.initialization_policy
    if step.effects.stop_automation:
        text += " (the assistant stays off for it)"
    elif policy is AutomationStartPolicy.USER_VIEW:
        text += " (it starts when you open the email)"
    elif policy is not AutomationStartPolicy.MESSAGE_RECEIVED:
        text += " (it starts only when you ask it to)"
    return text


def _program_word(ref: str) -> str:
    return "organization" if ref == "org" else f"mailbox ({ref.split(':', 1)[-1]})"


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def workflow_status(change_set: AutomationChangeSet) -> str:
    """draft | live | paused | rolled_back"""
    if change_set.status is ChangeSetStatus.DRAFT:
        return "draft"
    if change_set.status is ChangeSetStatus.ROLLED_BACK:
        return "rolled_back"
    return "paused" if change_set.paused_at is not None else "live"


def _trace_status(entry: RuleTrace, step: RuleDefinition | None) -> str:
    """The same words ``program.explain`` uses."""
    if entry.not_reached:
        if entry.not_reached.startswith("program stopped at"):
            return "not reached (an earlier step stopped this program)"
        return entry.not_reached
    if entry.matched and step is not None and step.dry_run:
        return "dry run: would have run (nothing applied)"
    if entry.stopped:
        return "ran, then stopped this program"
    if entry.matched:
        return "ran"
    if entry.skipped_by_exception:
        return "skipped (an unless condition held)"
    return "skipped"


class WorkflowsMixin:
    # -- staging (propose / commit / test) ------------------------------------

    async def _stage_bundle_steps(
        self,
        tenant_id: str,
        drafts: list[ProgramStepDraft],
        *,
        actor: str,
        actor_user_id: str | None,
        bundle_skills: list[str] | None = None,
        check: bool = True,
    ) -> _Staging:
        """Apply ``drafts`` in order to in-memory copies of the programs they name (a
        replaced step keeps its place; a new one goes at the end, or next to ``after`` /
        ``before``). With ``check``, dry-run each touched program through the program
        writer: the compiler and authority check ``program.upsert_step`` uses, counting the
        bundle's own skills as existing. Nothing is written.

        Limitation: a mailbox program is checked against the STORED organization program,
        so a bundle whose mailbox steps read a tag that a new org step in the same bundle
        declares is refused at propose time (propose the org part first)."""
        staging = _Staging()
        known = {scope_to_ref(scope) for scope in await self._rules_engine.program_scopes(tenant_id)}
        for draft in drafts:
            name = draft.name.strip()
            if not name:
                staging.errors.append("every step needs a name (its ## heading)")
                continue
            try:
                resolved = await self.resolve_program_scope(tenant_id, draft.scope, actor_user_id=actor_user_id)
            except (ValueError, ToolValidationError) as exc:
                staging.errors.append(f"'{name}': scope {draft.scope!r}: {exc}")
                continue
            ref = scope_to_ref(resolved)
            if ref not in known:
                staging.errors.append(f"'{name}': there is no program '{ref}'. Programs: {', '.join(sorted(known))}")
                continue
            staging.scopes.setdefault(ref, resolved)
            program = staging.programs.get(ref) or await self._rules_engine.get_program(tenant_id, resolved)
            body, notes = canonical_step_body(dict(draft.step))
            staging.warnings.extend(f"'{name}': {note}" for note in notes)
            steps = list(program.steps)
            index = _find_step(steps, name)
            # Matching ignores case and punctuation; a replaced step keeps its exact name.
            heading = steps[index].name if index is not None else name
            if any(item.scope == ref and item.step.id == step_id_for(heading) for item in staging.steps):
                staging.errors.append(f"'{heading}' appears twice in this bundle; give each step its own name")
                continue
            try:
                step = parse_step_yaml(heading, body, tenant_id=tenant_id, scope=resolved, created_by=actor)
            except ProgramError as exc:
                staging.errors.append(str(exc))
                continue
            prior = steps[index] if index is not None else None
            if prior is not None:
                step = step.model_copy(update={"created_at": prior.created_at, "fire_count": prior.fire_count})
                steps[index] = step
            anchor = draft.after or draft.before
            if anchor:
                anchor_index = _find_step(steps, anchor)
                if anchor_index is None:
                    names = ", ".join(f"'{s.name}'" for s in steps if s is not step) or "none"
                    staging.errors.append(f"no step called '{anchor}' to place '{heading}' next to. Steps: {names}")
                    continue
                if steps[anchor_index] is step:
                    staging.errors.append(f"'{heading}' cannot be placed next to itself")
                    continue
                if index is not None:
                    steps.pop(index)
                    anchor_index = _find_step(steps, anchor)
                    assert anchor_index is not None
                steps.insert(anchor_index + (1 if draft.after else 0), step)
            elif prior is None:
                steps.append(step)
            staging.programs[ref] = program.model_copy(update={"steps": steps})
            staging.steps.append(_StagedStep(scope=ref, name=heading, step=step, prior=prior, draft=draft))
        if staging.errors or not check:
            return staging
        several = len(staging.programs) > 1
        for ref in staging.org_first():
            where = f"{_program_word(ref)} program: " if several else ""
            try:
                result = await self._write_program(
                    tenant_id, staging.scopes[ref], staging.programs[ref], parse_errors=[], actor=actor,
                    actor_user_id=actor_user_id, conversation_id=None, dry_run=True, remove_steps=[],
                    extra_skills=list(bundle_skills or []),
                )
            except ToolValidationError as exc:  # the proposer may not write this program
                staging.errors.append(f"{where}{exc}")
                continue
            staging.errors.extend(f"{where}{error}" for error in result.get("errors") or [])
            staging.warnings.extend(f"{where}{warning}" for warning in result.get("warnings") or [])
            staging.changes[ref] = dict(result.get("changes") or {})
        return staging

    def _activates_warnings(self, tenant_id: str, change_set: AutomationChangeSet) -> list[str]:
        """A skill glob that matches no registered tool is accepted (the integration may be
        connected later) but reported: until then the assistant will not have that tool."""
        try:
            names = [definition.name for definition in self._tool_registry.list_tools(tenant_id)]
        except Exception:  # noqa: BLE001
            return []
        warnings: list[str] = []
        for draft in change_set.skills:
            for glob in draft.skill.activates:
                if not any(fnmatch.fnmatch(name, glob) for name in names):
                    warnings.append(
                        f"skill '{draft.skill.id}' activates '{glob}', which matches no connected tool yet: connect "
                        "it before the first email arrives, or the assistant will not have it."
                    )
        return warnings

    async def _prepare_proposal(
        self,
        tenant_id: str,
        change_set: AutomationChangeSet,
        *,
        actor: str,
        actor_user_id: str | None,
        errors: list[str] | None = None,
        warnings: list[str] | None = None,
    ) -> tuple[AutomationChangeSet, dict[str, Any]]:
        """Check a change-set before it is stored as a draft (called by propose_change_set).

        Returns the draft to store (rule ids normalized; each program step as it will be
        written, with its resolved scope) and extra summary facts. Raises
        ``ChangeSetRejected`` with every error when the bundle cannot apply."""
        errors = list(errors or [])
        warnings = list(warnings or [])
        change_set = _normalize_rule_ids(change_set)
        existing = await self._persistence.get_config(tenant_id, self._change_set_key(change_set.id))
        if (
            isinstance(existing, dict)
            and existing.get("status") == ChangeSetStatus.COMMITTED.value
            and (existing.get("program_steps") or change_set.program_steps)
        ):
            raise ToolValidationError(
                f"change-set '{change_set.id}' is live; roll it back first, or propose under a new id"
            )
        staging: _Staging | None = None
        if change_set.program_steps:
            staging = await self._stage_bundle_steps(
                tenant_id, change_set.program_steps, actor=actor, actor_user_id=actor_user_id,
                bundle_skills=[draft.skill.id for draft in change_set.skills],
            )
            errors.extend(staging.errors)
            warnings.extend(staging.warnings)
        warnings.extend(self._activates_warnings(tenant_id, change_set))
        warnings = list(dict.fromkeys(warnings))
        if errors:
            raise ChangeSetRejected(errors, warnings)
        update: dict[str, Any] = {"warnings": warnings}
        if staging is not None:
            update["program_steps"] = [
                ProgramStepDraft(
                    name=item.name, step=storable_step(item.step), scope=item.scope,
                    after=item.draft.after, before=item.draft.before,
                )
                for item in staging.steps
            ]
        change_set = change_set.model_copy(update=update)
        facts: dict[str, Any] = {"kind": change_set.kind, "warnings": warnings}
        if change_set.summary:
            facts["summary"] = list(change_set.summary)
        if change_set.reply_mode:
            facts["reply_mode"] = change_set.reply_mode
        if staging is not None:
            facts["compiled_steps"] = [
                {
                    "scope": item.scope,
                    "name": item.name,
                    "change": "replaces the existing step" if item.prior is not None else "adds a new step",
                    "changes": staging.changes.get(item.scope, {}).get(item.name, []),
                    "text": render_step(item.step),
                }
                for item in staging.steps
            ]
        return change_set, facts

    # -- commit / rollback hooks ----------------------------------------------

    async def _snapshot_program_texts(self, tenant_id: str) -> dict[str, str | None]:
        """Every program's stored text (None = never written), keyed by scope ref."""
        return {
            scope_to_ref(scope): await self._rules_engine.get_program_text(tenant_id, scope)
            for scope in await self._rules_engine.program_scopes(tenant_id)
        }

    async def _restore_program_text(self, tenant_id: str, ref: str, text: str | None) -> None:
        scope = await self.resolve_program_scope(tenant_id, ref)
        if await self._rules_engine.get_program_text(tenant_id, scope) == text:
            return
        if text is not None:
            await self._rules_engine.put_program_text(tenant_id, scope, text)
            return
        # The program had never been written: remove it, exactly as it was.
        await self._persistence.delete_config(tenant_id, program_config_key(scope))
        notify = getattr(self._rules_engine, "_notify_change", None)
        if callable(notify):
            notify(tenant_id)

    async def _restore_program_texts(self, tenant_id: str, snapshot: dict[str, str | None]) -> None:
        for ref, text in snapshot.items():
            await self._restore_program_text(tenant_id, ref, text)

    async def _apply_bundle_program_steps(
        self,
        tenant_id: str,
        change_set: AutomationChangeSet,
        prior_texts: dict[str, str | None],
        *,
        actor: str,
        actor_user_id: str | None,
        conversation_id: str | None,
    ) -> list[dict[str, Any]]:
        """Write the bundle's steps (commit, after its skills are registered): staged on
        the programs as they are NOW, each touched program written once, org first.
        Raises ToolValidationError when a program refuses them; the caller undoes all."""
        bundle_skills = {draft.skill.id for draft in change_set.skills}
        staging = await self._stage_bundle_steps(
            tenant_id, change_set.program_steps, actor=actor, actor_user_id=actor_user_id, check=False
        )
        if staging.errors:
            raise ToolValidationError("the workflow's steps no longer apply: " + "; ".join(staging.errors))
        records: list[dict[str, Any]] = []
        for ref in staging.org_first():
            result = await self._write_program(
                tenant_id, staging.scopes[ref], staging.programs[ref], parse_errors=[], actor=actor,
                actor_user_id=actor_user_id, conversation_id=conversation_id, dry_run=False, remove_steps=[],
                extra_skills=sorted(bundle_skills),
            )
            if not result.get("applied"):
                raise ToolValidationError(
                    f"the {_program_word(ref)} program refused the workflow's steps: "
                    + "; ".join(result.get("errors") or ["not applied"])
                )
            records.append(
                {
                    "scope": ref,
                    "prior_text": prior_texts.get(ref),
                    "committed_text": await self._rules_engine.get_program_text(tenant_id, staging.scopes[ref]),
                    "steps": [
                        {
                            "name": item.name,
                            "prior_step": storable_step(item.prior) if item.prior is not None else None,
                            "created": item.prior is None,
                            "loads_skill": bool(bundle_skills & set(item.step.effects.assign_skill)),
                        }
                        for item in staging.steps
                        if item.scope == ref
                    ],
                }
            )
        return records

    async def _without_bundle_steps(
        self, tenant_id: str, scope: RuleScope, entry: dict[str, Any], *, actor: str
    ) -> tuple[Program, list[str]]:
        """The program as it is now, minus the steps the bundle added, with the steps it
        replaced put back as they were."""
        program = await self._rules_engine.get_program(tenant_id, scope)
        steps = list(program.steps)
        removed: list[str] = []
        for item in reversed(entry.get("steps") or []):
            index = _find_step(steps, item["name"])
            prior = item.get("prior_step")
            if prior is None:
                if index is not None:
                    removed.append(steps.pop(index).name)
                continue
            restored = parse_step_yaml(item["name"], prior, tenant_id=tenant_id, scope=scope, created_by=actor, strict=False)
            if index is None:
                steps.append(restored)
            else:
                steps[index] = restored.model_copy(
                    update={"created_at": steps[index].created_at, "fire_count": steps[index].fire_count}
                )
        return program.model_copy(update={"steps": steps}), removed

    async def _rollback_bundle_program_steps(
        self,
        tenant_id: str,
        record: dict[str, Any],
        *,
        actor: str,
        actor_user_id: str | None,
        conversation_id: str | None,
    ) -> list[dict[str, Any]]:
        """Put back each program the bundle wrote: its exact prior text when nothing has
        changed it since; otherwise remove just the bundle's steps (restoring the ones it
        replaced) through the compiler, so later edits survive. Every program is checked
        before any is written."""
        plan: list[tuple[dict[str, Any], RuleScope, Program | None, list[str]]] = []
        for entry in reversed(record.get("programs") or []):
            scope = await self.resolve_program_scope(tenant_id, entry["scope"])
            current = await self._rules_engine.get_program_text(tenant_id, scope)
            if current == entry.get("committed_text"):
                plan.append((entry, scope, None, []))
                continue
            program, removed = await self._without_bundle_steps(tenant_id, scope, entry, actor=actor)
            check = await self._write_program(
                tenant_id, scope, program, parse_errors=[], actor=actor, actor_user_id=actor_user_id,
                conversation_id=None, dry_run=True, remove_steps=removed,
            )
            if check.get("errors"):
                raise ToolValidationError(
                    f"the {_program_word(entry['scope'])} program was edited after this workflow went live, and "
                    "taking the workflow's steps out would break it: " + "; ".join(check["errors"])
                    + ". Change or remove the steps that depend on it, then roll back again."
                )
            plan.append((entry, scope, program, removed))
        outcome: list[dict[str, Any]] = []
        for entry, scope, program, removed in plan:
            if program is None:
                await self._restore_program_text(tenant_id, entry["scope"], entry.get("prior_text"))
                outcome.append({"scope": entry["scope"], "restored": "the program exactly as it was before"})
                continue
            await self._write_program(
                tenant_id, scope, program, parse_errors=[], actor=actor, actor_user_id=actor_user_id,
                conversation_id=conversation_id, dry_run=False, remove_steps=removed,
            )
            outcome.append(
                {"scope": entry["scope"], "restored": "the workflow's steps removed; later edits kept", "removed": removed}
            )
        return outcome

    # -- workflows --------------------------------------------------------------

    async def _workflow_id(self, tenant_id: str, name: str, change_set_id: str | None) -> tuple[str, list[str]]:
        """A new draft's id (derived from the name), or the draft being revised."""
        if change_set_id:
            raw = await self._persistence.get_config(tenant_id, self._change_set_key(change_set_id))
            if isinstance(raw, dict) and raw.get("status") != ChangeSetStatus.DRAFT.value:
                raise ToolValidationError(
                    f"'{change_set_id}' is {raw.get('status')}, not a draft. Propose the new version without "
                    "change_set_id: the live one keeps running until the new one is activated."
                )
            return change_set_id, []
        base = WORKFLOW_ID_PREFIX + step_id_for(name)
        candidate, suffix, notes = base, 2, []
        while True:
            raw = await self._persistence.get_config(tenant_id, self._change_set_key(candidate))
            if raw is None or (isinstance(raw, dict) and raw.get("status") == ChangeSetStatus.DRAFT.value):
                return candidate, notes
            if isinstance(raw, dict) and raw.get("status") == ChangeSetStatus.COMMITTED.value:
                notes.append(
                    f"a live workflow '{raw.get('name')}' ({candidate}) already exists: activating this one updates "
                    "its skill and steps in place (rolling this one back returns to that version)."
                )
            candidate, suffix = f"{base}-{suffix}", suffix + 1

    async def propose_workflow(
        self,
        tenant_id: str,
        *,
        name: Any,
        summary: Any,
        skill: Any,
        steps: Any,
        actor: str,
        scope: str | None = None,
        reply_mode: str | None = None,
        change_set_id: str | None = None,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage a workflow (skill + program steps) as a draft change-set of kind 'workflow'.

        ``reply_mode`` (default approve_each) fills in, on each step that loads the
        workflow's skill and does not already say, ``assistant: on-arrival`` and ``replies:
        draft`` (approve_each) or ``replies: send`` (automatic). Returns ``{proposed:
        false, errors}`` when the bundle cannot apply; nothing is stored then."""
        name = str(name or "").strip()
        if not name:
            raise ToolValidationError("name is required (what the user will call this workflow)")
        mode = reply_mode or "approve_each"
        if mode not in REPLY_MODE_AUTOMATION:
            raise ToolValidationError("reply_mode is approve_each | automatic")
        bullets = [summary] if isinstance(summary, str) else [str(item) for item in summary or [] if str(item).strip()]
        workflow_id, warnings = await self._workflow_id(tenant_id, name, change_set_id)
        skill_def = _workflow_skill(tenant_id, skill, workflow_id)
        bullets = bullets or ([skill_def.description] if skill_def.description else [])
        errors: list[str] = []
        if not bullets:
            errors.append("summary is required: 3-6 plain-language bullets the user will see on the approval card")
        if skill_def.id.startswith("builtin."):
            errors.append(f"skill id '{skill_def.id}' is reserved (builtin.*); give the workflow's skill its own id")
        try:
            existing_skill = await self.get_skill(tenant_id, skill_def.id)
        except PersistenceNotFoundError:
            existing_skill = None
        if existing_skill is not None and (existing_skill.metadata or {}).get("workflow") != workflow_id:
            warnings.append(
                f"a skill '{skill_def.id}' already exists; turning this workflow on replaces it (rolling the "
                "workflow back restores it)."
            )
        drafts: list[ProgramStepDraft] = []
        loads_skill = False
        if not isinstance(steps, list) or not steps:
            errors.append("steps is required: the program steps that decide when the workflow runs")
            steps = []
        for position, item in enumerate(steps):
            body = item.get("step") if isinstance(item, dict) else None
            step_name = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
            if not step_name or not isinstance(body, dict):
                errors.append(f"steps[{position}] needs a name and a step body ({{when, do, ...}})")
                continue
            body, notes = canonical_step_body(body)
            warnings.extend(f"'{step_name}': {note}" for note in notes)
            body, loads, step_errors, step_warnings = _workflow_step_policy(
                tenant_id, step_name, body, skill_def.id, mode
            )
            loads_skill = loads_skill or loads
            errors.extend(step_errors)
            warnings.extend(step_warnings)
            drafts.append(
                ProgramStepDraft(
                    name=step_name, step=body, scope=item.get("scope") or scope,
                    after=item.get("after") or None, before=item.get("before") or None,
                )
            )
        if drafts and not loads_skill:
            errors.append(
                f"no step loads the workflow's skill: add `set: {{skills: [{skill_def.id}]}}` to the step that "
                "should start it (usually the one that reads the classifier's tag)"
            )
        now = utc_now()
        change_set = AutomationChangeSet(
            id=workflow_id,
            tenant_id=tenant_id,
            name=name,
            description=skill_def.description,
            status=ChangeSetStatus.DRAFT,
            provenance={"proposed_by": actor, **({"actor_user_id": actor_user_id} if actor_user_id else {})},
            skills=[SkillDraft(skill=skill_def)],
            kind="workflow",
            summary=bullets,
            reply_mode=mode,  # type: ignore[arg-type]
            program_steps=drafts,
            created_by=actor,
            created_at=now,
            updated_at=now,
        )
        try:
            change_set, facts = await self._prepare_proposal(
                tenant_id, change_set, actor=actor, actor_user_id=actor_user_id, errors=errors, warnings=warnings
            )
        except ChangeSetRejected as exc:
            return {
                "proposed": False,
                "name": name,
                "errors": exc.errors,
                "warnings": exc.warnings,
                "next": "Nothing was saved. Fix these and call workflow.propose again with the same name.",
            }
        await self._persistence.set_config(
            tenant_id, self._change_set_key(change_set.id), change_set.model_dump(mode="json")
        )
        return {
            "proposed": True,
            "change_set_id": change_set.id,
            "name": name,
            "status": "draft",
            "summary": list(change_set.summary),
            "replies": REPLIES_PLAIN[mode],
            "compiled_steps": facts.get("compiled_steps", []),
            "warnings": list(change_set.warnings),
            "next": (
                "Not live yet. Optionally check it with workflow.test (a described email, with the tags a "
                "classifier would give it). Explain it to the user in plain words, then call workflow.activate: "
                "the user's approval card is the go-live decision."
            ),
        }

    async def activate_workflow(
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
        """Commit a drafted workflow (the operator's approval already happened at the tool gate)."""
        await self.commit_change_set(
            tenant_id, change_set_id, actor=actor, actor_user_id=actor_user_id, conversation_id=conversation_id,
            approved_by=approved_by, approval_request_id=approval_request_id,
        )
        change_set = await self.get_change_set(tenant_id, change_set_id)
        return {
            **self.workflow_brief(change_set),
            "next": (
                "It is live: the next matching email starts it. Tell the user how to try it (send a sample request "
                "to the mailbox). workflow.pause stops it for a while; workflow.rollback takes it out completely."
            ),
        }

    def workflow_brief(self, change_set: AutomationChangeSet) -> dict[str, Any]:
        return {
            "change_set_id": change_set.id,
            "name": change_set.name,
            "status": workflow_status(change_set),
            "summary": list(change_set.summary),
            "replies": REPLIES_PLAIN.get(change_set.reply_mode or ""),
            "skills": [draft.skill.id for draft in change_set.skills],
            "steps": [{"scope": draft.scope, "name": draft.name} for draft in change_set.program_steps],
            "approved_by": change_set.approved_by,
            "live_since": _iso(change_set.committed_at),
            "paused_at": _iso(change_set.paused_at),
            "updated_at": _iso(change_set.updated_at),
        }

    async def list_workflows(self, tenant_id: str) -> list[dict[str, Any]]:
        briefs: list[dict[str, Any]] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix="changeset."):
            if key.startswith(self._change_set_commit_key("")):
                continue
            raw = await self._persistence.get_config(tenant_id, key)
            if not isinstance(raw, dict) or raw.get("kind") != "workflow":
                continue
            try:
                briefs.append(self.workflow_brief(AutomationChangeSet.model_validate(raw)))
            except ValueError:
                logger.warning("skipping unreadable workflow %s", key, exc_info=True)
        order = {"live": 0, "paused": 1, "draft": 2, "rolled_back": 3}
        return sorted(briefs, key=lambda item: (order.get(item["status"], 9), item["name"].lower()))

    async def get_workflow(self, tenant_id: str, change_set_id: str) -> dict[str, Any]:
        change_set = await self._get_workflow_change_set(tenant_id, change_set_id)
        detail = self.workflow_brief(change_set)
        detail["skills"] = [
            {
                "id": draft.skill.id,
                "name": draft.skill.name,
                "description": draft.skill.description,
                "instructions": draft.skill.instructions,
                "activates": list(draft.skill.activates),
            }
            for draft in change_set.skills
        ]
        steps: list[dict[str, Any]] = []
        for draft in change_set.program_steps:
            try:
                text = render_step(
                    parse_step_yaml(draft.name, draft.step, tenant_id=tenant_id, scope=RuleScope.global_(), strict=False)
                )
            except ProgramError as exc:
                text = f"(unreadable: {exc})"
            steps.append({"scope": draft.scope, "name": draft.name, "text": text})
        detail["steps"] = steps
        detail["warnings"] = list(change_set.warnings)
        if change_set.status is ChangeSetStatus.COMMITTED:
            detail["approval_request_id"] = change_set.approval_request_id
            record = await self._persistence.get_config(tenant_id, self._change_set_commit_key(change_set.id)) or {}
            live: list[dict[str, Any]] = []
            for entry in record.get("programs") or []:
                scope = await self.resolve_program_scope(tenant_id, entry["scope"])
                program = await self._rules_engine.get_program(tenant_id, scope)
                for item in entry.get("steps") or []:
                    index = _find_step(program.steps, item["name"])
                    live.append(
                        {
                            "scope": entry["scope"],
                            "name": item["name"],
                            "in_program": index is not None,
                            "enabled": program.steps[index].enabled if index is not None else None,
                            "added_by_workflow": bool(item.get("created")),
                        }
                    )
            detail["live_steps"] = live
        return detail

    async def _get_workflow_change_set(self, tenant_id: str, change_set_id: str) -> AutomationChangeSet:
        try:
            return await self.get_change_set(tenant_id, change_set_id)
        except PersistenceNotFoundError as exc:
            raise ToolValidationError(f"no workflow '{change_set_id}'; workflow.list shows them") from exc

    async def set_change_set_paused(
        self,
        tenant_id: str,
        change_set_id: str,
        *,
        paused: bool,
        actor: str,
        actor_user_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Pause (or resume) a live workflow: toggle ``enabled`` on the steps it added and
        on any step that loads its skill. A step it only changed (an existing classifier it
        added a class to) keeps running: other automation may read it. Resume re-enables
        exactly the steps pause disabled."""
        verb = "paused" if paused else "resumed"
        change_set = await self._get_workflow_change_set(tenant_id, change_set_id)
        if change_set.status is not ChangeSetStatus.COMMITTED:
            raise ToolValidationError(
                f"'{change_set.name}' is {workflow_status(change_set)}; only a live workflow can be {verb}"
            )
        record = await self._persistence.get_config(tenant_id, self._change_set_commit_key(change_set_id))
        if not isinstance(record, dict) or not record.get("programs"):
            raise ToolValidationError(f"'{change_set.name}' has no program steps to pause or resume")
        if paused == (change_set.paused_at is not None):
            return {**self.workflow_brief(change_set), "changed": [], "note": f"it was already {verb}"}
        changed_all: list[str] = []
        for entry in record["programs"]:
            scope = await self.resolve_program_scope(tenant_id, entry["scope"])
            program = await self._rules_engine.get_program(tenant_id, scope)
            names = (
                [item["name"] for item in entry.get("steps") or [] if item.get("created") or item.get("loads_skill")]
                if paused
                else list(entry.get("paused_steps") or [])
            )
            steps = list(program.steps)
            changed: list[str] = []
            for name in names:
                index = _find_step(steps, name)
                if index is None or steps[index].enabled is not paused:
                    continue  # gone, or already in the wanted state (a user's own toggle is kept)
                steps[index] = steps[index].model_copy(update={"enabled": not paused})
                changed.append(steps[index].name)
            if changed:
                updated = program.model_copy(update={"steps": steps})
                result = await self._write_program(
                    tenant_id, scope, updated, parse_errors=[], actor=actor, actor_user_id=actor_user_id,
                    conversation_id=conversation_id, dry_run=False, remove_steps=[],
                )
                if not result.get("applied"):
                    if not paused:
                        raise ToolValidationError(
                            f"the {_program_word(entry['scope'])} program does not compile, so the workflow cannot "
                            "be switched back on until it is fixed: " + "; ".join(result.get("errors") or [])
                        )
                    # Stopping a workflow never waits on an unrelated compile problem: disabling
                    # a step cannot break a reference (disabled steps still declare their tags).
                    await self._program_write_authority(tenant_id, scope, actor_user_id)
                    await self._rules_engine.put_program(tenant_id, updated)
                entry["committed_text"] = await self._rules_engine.get_program_text(tenant_id, scope)
            if paused:
                entry["paused_steps"] = changed
            else:
                entry.pop("paused_steps", None)
            changed_all.extend(changed)
        await self._persistence.set_config(tenant_id, self._change_set_commit_key(change_set_id), record)
        now = utc_now()
        change_set = change_set.model_copy(update={"paused_at": now if paused else None, "updated_at": now})
        await self._persistence.set_config(
            tenant_id, self._change_set_key(change_set_id), change_set.model_dump(mode="json")
        )
        return {**self.workflow_brief(change_set), "changed": changed_all}

    # -- test (practice) ------------------------------------------------------

    async def test_change_set(
        self,
        tenant_id: str,
        change_set: AutomationChangeSet | str,
        *,
        context: dict[str, Any] | RuleEvaluationContext | None = None,
        conversation_id: str | None = None,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Run the programs, as they would be with the bundle applied (a draft) or as they
        are (a live one), against a described email. Nothing is changed and classifiers are
        not run: pass the tags a classifier would give the email in ``context.tags``."""
        model = await self._get_workflow_change_set(tenant_id, change_set) if isinstance(change_set, str) else change_set
        tested, _, _ = await self._dry_run_bundle(
            tenant_id, model, context=context, conversation_id=conversation_id, actor_user_id=actor_user_id
        )
        return tested

    async def _dry_run_bundle(
        self,
        tenant_id: str,
        model: AutomationChangeSet,
        *,
        context: dict[str, Any] | RuleEvaluationContext | None,
        conversation_id: str | None,
        actor_user_id: str | None,
    ) -> tuple[dict[str, Any], RuleEffects | None, list[str]]:
        """(the test result, the merged effects, ids of the steps that ran)."""
        if not model.program_steps:
            raise ToolValidationError(f"'{model.name}' has no program steps to test")
        staged: dict[str, Program] = {}
        if model.status is ChangeSetStatus.DRAFT:
            staging = await self._stage_bundle_steps(
                tenant_id, model.program_steps, actor="workflow.test", actor_user_id=actor_user_id, check=False
            )
            if staging.errors:
                return {"tested": False, "errors": staging.errors}, None, []
            staged = staging.programs
        ctx = await self._bundle_test_context(tenant_id, model, context, conversation_id)
        programs = [staged.get("org") or await self._rules_engine.get_program(tenant_id, RuleScope.global_())]
        if ctx.mailbox_id:
            mailbox_scope = RuleScope.mailbox(ctx.mailbox_id)
            programs.append(
                staged.get(scope_to_ref(mailbox_scope)) or await self._rules_engine.get_program(tenant_id, mailbox_scope)
            )
        bundle_ids = {(draft.scope, step_id_for(draft.name)) for draft in model.program_steps}
        fired: list[str] = []
        fired_ids: list[str] = []
        merged: dict[str, Any] = {}
        trace: list[dict[str, Any]] = []
        ran: list[str] = []
        # Org program, then the mailbox program, each seeing what the one before did.
        for program in programs:
            result = evaluate_rule_set(ctx, program.steps, fired=fired)
            ctx = ctx.model_copy(update={"folder": result.final_folder, "labels": list(result.final_labels)})
            fired.extend(rule.name for rule in result.matched_rules)
            fired_ids.extend(result.matched_rule_ids)
            apply_effects(merged, result.merged_effects)
            ref = scope_to_ref(program.scope)
            by_id = {step.id: step for step in program.steps}
            for entry in result.trace:
                step = by_id.get(entry.rule_id)
                in_bundle = (ref, entry.rule_id) in bundle_ids
                trace.append(
                    {
                        "program": "organization" if program.is_org else "mailbox",
                        "step": entry.rule_name or entry.rule_id,
                        "status": _trace_status(entry, step),
                        "why": entry.not_reached or "; ".join(entry.reasons),
                        **({"workflow_step": True} if in_bundle else {}),
                    }
                )
                if in_bundle and entry.matched and not (step is not None and step.dry_run):
                    ran.append(entry.rule_name or entry.rule_id)
        effects = RuleEffects.model_validate(merged) if merged else RuleEffects.empty()
        skills = {draft.skill.id for draft in model.skills}
        tested = {
            "change_set_id": model.id,
            "status": workflow_status(model),
            "workflow_runs": bool(skills & set(effects.assign_skill)) if skills else bool(ran),
            "workflow_steps_ran": ran,
            "outcome": effects_to_actions(effects),
            "final_folder": ctx.folder,
            "trace": trace,
            "note": (
                "A dry run: nothing was changed. Classifiers are not run, so the email keeps the tags given in "
                "`context.tags`; test a look-alike that must NOT match too."
            ),
        }
        return tested, effects, fired_ids

    async def _bundle_test_context(
        self,
        tenant_id: str,
        model: AutomationChangeSet,
        context: dict[str, Any] | RuleEvaluationContext | None,
        conversation_id: str | None,
    ) -> RuleEvaluationContext:
        """The described email, placed in the mailbox the bundle's steps are written to
        (unless the context names one)."""
        mailbox_refs = [draft.scope for draft in model.program_steps if (draft.scope or "").startswith("mailbox:")]
        default_mailbox = mailbox_refs[0].split(":", 1)[1] if mailbox_refs else None
        if isinstance(context, RuleEvaluationContext):
            ctx = context
        elif context is not None:
            try:
                ctx = RuleEvaluationContext.model_validate({**context, "tenant_id": tenant_id})
            except ValueError as exc:
                raise ToolValidationError(
                    f"context: {friendly_validation_error(exc)}. Fields: sender, subject, folder, labels, tags, "
                    "recipients, has_attachment, attachment_types, thread_length, event_timestamp"
                ) from exc
        elif conversation_id is not None:
            ctx = await self._resolve_practice_context(tenant_id, None, conversation_id)
        else:
            raise ToolValidationError("describe the email to test with `context` (sender, subject, tags, ...)")
        if ctx.mailbox_id is None and default_mailbox is not None:
            ctx = ctx.model_copy(update={"mailbox_id": default_mailbox})
        return ctx

    async def _practice_bundle(
        self,
        tenant_id: str,
        model: AutomationChangeSet,
        *,
        context: dict[str, Any] | None,
        conversation_id: str | None,
        expected: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """``changeset.practice`` for a bundle with program steps: the program dry run,
        plus the legacy ``predicted`` shape (so ``expected`` comparisons keep working)."""
        tested, effects, fired_ids = await self._dry_run_bundle(
            tenant_id, model, context=context, conversation_id=conversation_id, actor_user_id=None
        )
        if effects is None:
            return {"change_set_id": model.id, "side_effect_free": True, **tested}
        predicted = {
            "fired_rule_ids": fired_ids,
            "automation_mode": effects.automation_mode,
            "initialization_policy": effects.initialization_policy,
            "force_tool": effects.force_tool,
            "route": effects.route.model_dump(mode="json", exclude_none=True) if effects.route is not None else None,
            "assign_skill": list(effects.assign_skill),
            "require_approval": effects.require_approval,
            "set_label": list(effects.set_label),
            "prompt_overlay": list(effects.prompt_overlay),
            "inject_context": list(effects.inject_context),
            "enable_tools": list(effects.enable_tools),
        }
        response: dict[str, Any] = {"change_set_id": model.id, "side_effect_free": True, "predicted": predicted, **tested}
        if expected is not None:
            response["expectations"] = self._check_expectations(predicted, expected)
        return response

    # -- approval cards ---------------------------------------------------------

    async def find_tool_approval(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        tool_name: str,
        change_set_id: str,
        approval_request_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        """(approved_by, approval_request_id) for the call now running: the grant of the
        latest blocked ``tool_name`` call on ``change_set_id`` in this conversation. The
        executor is not handed the approval id, so it is read from the conversation's
        events. (None, None) when the call ran without an approval."""
        try:
            events = await self._persistence.list_events(tenant_id, conversation_id)
        except Exception:  # noqa: BLE001 - provenance is best-effort, never blocks the commit
            return None, approval_request_id
        approvers: dict[str, str] = {}
        for event in events:
            payload = event.payload
            if event.type == EventType.APPROVAL_GRANTED:
                approvers[str(getattr(payload, "request_id", ""))] = str(getattr(payload, "granted_by", "") or "")
            elif event.type == EventType.APPROVAL_MODIFIED:
                approvers[str(getattr(payload, "request_id", ""))] = str(getattr(payload, "modified_by", "") or "")
        if approval_request_id:
            return approvers.get(approval_request_id) or None, approval_request_id
        for event in reversed(events):
            if event.type != EventType.TOOL_CALL_BLOCKED:
                continue
            payload = event.payload
            arguments = getattr(payload, "arguments", None) or {}
            request_id = getattr(payload, "approval_request_id", None)
            if (
                getattr(payload, "tool_name", None) == tool_name
                and arguments.get("change_set_id") == change_set_id
                and request_id in approvers
            ):
                return approvers[request_id] or None, request_id
        return None, None

    async def workflow_approval_summary(
        self, tenant_id: str, change_set_id: str, *, action: str = "activate"
    ) -> dict[str, Any]:
        """The approval card (``{"kind": "summary", ...}``) for turning a bundle on
        (``activate``) or taking it back (``rollback``). Raises ToolValidationError when
        the action cannot run, so the call fails before a human is asked to approve it."""
        change_set = await self._get_workflow_change_set(tenant_id, change_set_id)
        if action == "rollback":
            return await self._rollback_card(tenant_id, change_set)
        if change_set.status is not ChangeSetStatus.DRAFT:
            raise ToolValidationError(
                f"'{change_set.name}' is {workflow_status(change_set)}, not a draft: there is nothing to turn on"
            )
        return await self._activation_card(tenant_id, change_set)

    async def _tag_meanings(self, tenant_id: str, steps: list[RuleDefinition], refs: list[str]) -> dict[str, str]:
        """tag -> what its classifier says it means (the bundle's own classifiers first)."""
        meanings: dict[str, str] = {}
        programs = [await self._rules_engine.get_program(tenant_id, RuleScope.global_())]
        for ref in dict.fromkeys(ref for ref in refs if ref != "org"):
            programs.append(await self._rules_engine.get_program(tenant_id, await self.resolve_program_scope(tenant_id, ref)))
        for step in [*steps, *(s for program in programs for s in program.steps)]:
            for spec in step.effects.classify:
                for tag, meaning in spec.classes.items():
                    if meaning and tag not in meanings:
                        meanings[tag] = meaning
        return meanings

    def _tool_list(self, tenant_id: str, globs: list[str], *, limit: int = 10) -> str:
        """Globs as the registered tool names they cover (a glob that covers nothing yet is shown as written)."""
        try:
            names = sorted(definition.name for definition in self._tool_registry.list_tools(tenant_id))
        except Exception:  # noqa: BLE001
            names = []
        shown: list[str] = []
        for glob in dict.fromkeys(globs):
            matches = [name for name in names if fnmatch.fnmatch(name, glob)]
            for item in matches or [f"{glob} (not connected yet)"]:
                if item not in shown:
                    shown.append(item)
        if len(shown) > limit:
            return ", ".join(shown[:limit]) + f" and {len(shown) - limit} more"
        return ", ".join(shown)

    async def _where(self, tenant_id: str, refs: list[str]) -> str:
        parts: list[str] = []
        for ref in dict.fromkeys(refs):
            if ref == "org":
                parts.append("Every mailbox (organization program)")
                continue
            mailbox_id = ref.split(":", 1)[-1]
            try:
                mailbox = await self._persistence.get_mailbox(tenant_id, mailbox_id)
                parts.append(f"Mailbox {mailbox.address or mailbox_id}")
            except Exception:  # noqa: BLE001
                parts.append(f"Mailbox {mailbox_id}")
        return "; ".join(parts)

    async def _activation_card(self, tenant_id: str, change_set: AutomationChangeSet) -> dict[str, Any]:
        workflow = change_set.kind == "workflow"
        title = f"Turn on workflow: {change_set.name}" if workflow else f"Apply automation change: {change_set.name}"
        summary = list(change_set.summary) or ([change_set.description] if change_set.description else [])
        if not change_set.program_steps:
            counts = [
                f"{len(items)} {label}"
                for items, label in (
                    (change_set.rules, "rule(s)"),
                    (change_set.skills, "skill(s)"),
                    (change_set.prompt_overlays, "instruction overlay(s)"),
                    (change_set.approval_defaults, "approval setting(s)"),
                    (change_set.tool_bindings, "tool setting(s)"),
                )
                if items
            ]
            return {
                "kind": "summary",
                "title": title,
                "summary": summary or [f"Applies {', '.join(counts) or 'no changes'}."],
                "details": [{"label": "Changes", "value": ", ".join(counts) or "none"}],
            }
        parsed: list[RuleDefinition] = []
        for draft in change_set.program_steps:
            try:
                parsed.append(
                    parse_step_yaml(draft.name, draft.step, tenant_id=tenant_id, scope=RuleScope.global_(), strict=False)
                )
            except ProgramError:
                continue
        refs = [draft.scope or "org" for draft in change_set.program_steps]
        bundle_skills = {draft.skill.id for draft in change_set.skills}
        triggers = [step for step in parsed if bundle_skills & set(step.effects.assign_skill)] or parsed
        meanings = await self._tag_meanings(tenant_id, parsed, refs)
        runs_when = "; or ".join(describe_trigger(step, meanings) for step in triggers)
        automatic = any(step.effects.automation_mode is AutomationMode.AUTOMATED for step in triggers) and not any(
            step.effects.require_approval for step in triggers
        )
        if any(step.effects.require_approval is False for step in triggers):
            without_asking = "Everything it does (approval is switched off for these emails)"
        else:
            auto = [glob for step in triggers for glob in step.effects.auto_approve_tools]
            listed = self._tool_list(tenant_id, auto)
            without_asking = (
                f"{listed} (anything else that changes something asks you first)"
                if listed
                else "Nothing: anything that changes something asks you first"
            )
        used = [glob for draft in change_set.skills for glob in draft.skill.activates]
        used += [glob for step in triggers for glob in step.effects.enable_tools]
        details = [
            {"label": "Runs when", "value": runs_when or "Every email"},
            {"label": "Replies", "value": REPLIES_PLAIN["automatic" if automatic else "approve_each"]},
            {"label": "Runs without asking", "value": without_asking},
            {"label": "Tools used", "value": self._tool_list(tenant_id, used) or "Only the built-in email tools"},
            {"label": "Applies to", "value": await self._where(tenant_id, refs)},
        ]
        return {"kind": "summary", "title": title, "summary": summary, "details": details}

    async def _rollback_card(self, tenant_id: str, change_set: AutomationChangeSet) -> dict[str, Any]:
        if change_set.status is not ChangeSetStatus.COMMITTED:
            raise ToolValidationError(
                f"'{change_set.name}' is {workflow_status(change_set)}; only a live or paused workflow can be rolled back"
            )
        record = await self._persistence.get_config(tenant_id, self._change_set_commit_key(change_set.id)) or {}
        added = [item["name"] for entry in record.get("programs") or [] for item in entry.get("steps") or [] if item.get("created")]
        replaced = [
            item["name"] for entry in record.get("programs") or [] for item in entry.get("steps") or [] if not item.get("created")
        ]
        summary = ["Turns the workflow off and puts your automation back the way it was before it was switched on."]
        if added:
            summary.append(f"Removes the steps it added: {', '.join(added)}.")
        if replaced:
            summary.append(f"Puts back the earlier version of: {', '.join(replaced)}.")
        for skill in record.get("skills") or []:
            summary.append(
                f"Deletes its procedure ({skill['id']})." if skill.get("prior") is None
                else f"Restores the earlier version of its procedure ({skill['id']})."
            )
        details = [
            {"label": "Live since", "value": _iso(change_set.committed_at) or "unknown"},
            {"label": "Approved by", "value": change_set.approved_by or "unknown"},
        ]
        return {"kind": "summary", "title": f"Remove workflow: {change_set.name}", "summary": summary, "details": details}


__all__ = [
    "ChangeSetRejected",
    "OUTBOUND_MAIL_TOOLS",
    "REPLY_MODE_AUTOMATION",
    "WorkflowsMixin",
    "canonical_step_body",
    "storable_step",
    "describe_conditions",
    "describe_trigger",
    "with_reply_mode",
    "workflow_status",
]
