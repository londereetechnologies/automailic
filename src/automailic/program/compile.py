"""The compiler: refuses a program whose references cannot be reached.

Errors (the file is not accepted):
- a tag read (``when.tag`` / ``missing_tag`` / ``unless``) that no classify step above
  declares (org tags count as declared for a mailbox program);
- ``fired`` naming a step at or below the current one, or one that does not exist;
- a mailbox program declaring a tag the org program already declares;
- an org-only action (``contain``, ``start_global_orchestration``) in a mailbox program;
- a folder (``move:`` or ``folder:``) no connected mailbox has, a ``run:`` tool that is
  not registered, or a skill that does not exist (when the caller supplies the live lists).

Warnings (accepted, reported): a step that can never run because an unconditional step
above it stops; a classifier whose tags nothing reads; folder names that could not be
checked because no mailbox was reachable; a ``tools:`` entry that is not registered.

Step references (``fired:``) match by name, ignoring case and punctuation.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Any

from automailic.email import match_folder
from automailic.program.model import Program
from automailic.rules import ORG_ONLY_EFFECTS, RuleDefinition, RoutingAction, step_id_for


@dataclass
class CompileResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _loc(step: RuleDefinition) -> str:
    return f"line {step.line}: " if step.line is not None else ""


def _tags_read(step: RuleDefinition) -> list[str]:
    out = list(step.match.tags_read())
    for exc in step.exceptions:
        out.extend(exc.tags_read())
    return out


def _is_literal(value: str) -> bool:
    return not any(ch in value for ch in "*?[]") and not value.startswith("/")


def _literals(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value] if isinstance(value, str) else []
    return [v for v in values if isinstance(v, str) and _is_literal(v)]


def _unconditional(step: RuleDefinition) -> bool:
    return step.match.is_empty() and not step.exceptions and step.enabled and not step.dry_run


def _hint(value: str, options: list[str], cutoff: float = 0.5) -> str:
    close = difflib.get_close_matches(value, options, n=1, cutoff=cutoff)
    if not close:
        lowered = {option.lower(): option for option in options}
        close = [lowered[value.lower()]] if value.lower() in lowered else []
    return f" Did you mean '{close[0]}'?" if close else ""


def _folder_hint(folder: str, folders: list[str]) -> str:
    """Point a bare name at the nested folder it means ("IP" -> 'Inbox/IP') before guessing."""
    nested = match_folder(folder, folders)
    if len(nested) == 1:
        return f" Did you mean '{nested[0]}'?"
    if nested:
        return " Name it by its path: " + " or ".join(f"'{path}'" for path in nested) + "."
    return _hint(folder, folders)


def _folder_listing(folders: list[str], limit: int = 40) -> str:
    shown = ", ".join(folders[:limit])
    return f"{shown}, … (+{len(folders) - limit} more)" if len(folders) > limit else shown


def _folders_used(step: RuleDefinition) -> list[tuple[str, str]]:
    """(folder, how it is used) for every literal folder a step names."""
    used: list[tuple[str, str]] = []
    route = step.effects.route
    if route is not None and route.action is RoutingAction.MOVE_TO_FOLDER and route.folder:
        used.append((route.folder, "moves to"))
    for conditions in (step.match, *step.exceptions):
        used.extend((folder, "checks") for folder in _literals(conditions.folder))
    return used


def compile_program(
    program: Program,
    *,
    org_tags: dict[str, str] | None = None,
    org_step_refs: set[str] | None = None,
    known_folders: list[str] | None = None,
    known_tools: dict[str, Any] | None = None,
    known_skills: list[str] | None = None,
    tags_read_elsewhere: set[str] | None = None,
    folders_unavailable: bool = False,
    classify_model: tuple[str, bool] | None = None,
    strict_steps: set[str] | None = None,
) -> CompileResult:
    """Check ``program``. ``org_tags`` maps tag -> declaring org step (for a mailbox
    program); ``known_folders`` / ``known_tools`` / ``known_skills`` enable the
    live-reference checks (``None`` = not checked); ``folders_unavailable`` says a live
    folder check was attempted and no mailbox answered (reported as a warning);
    ``tags_read_elsewhere`` are tags the mailbox programs read (for the org program's
    unused-classifier check); ``classify_model`` is (what classify steps run on, whether
    it reports how sure it is), for the checks that ``min_confidence`` and a policy
    ``check`` can take effect (``None`` = not checked). ``strict_steps`` are the ids of
    steps this write adds or changes: filing mail by sender or subject alone is an error
    for them and a warning for steps already there (``None`` = every step is strict)."""
    result = CompileResult()
    declared: dict[str, str] = dict(org_tags or {}) if not program.is_org else {}
    # Tags each classify step declares: two classifiers with the same class overlap; a
    # `tag:` rule giving a class the classifier also has is THE PATTERN, not a duplicate.
    classified: dict[str, str] = {}
    org_declared = dict(org_tags or {})
    refs_above: set[str] = {step_id_for(ref) for ref in org_step_refs or []}
    all_refs = {step.id for step in program.steps} | refs_above
    read_anywhere: set[str] = set(tags_read_elsewhere or ())
    stopper: RuleDefinition | None = None
    folders_lower = {f.lower() for f in known_folders} if known_folders else None
    unchecked_folders: list[str] = []

    for step in program.steps:
        loc = _loc(step)
        read_anywhere.update(_tags_read(step))

        # Reachability after an unconditional stop.
        if stopper is not None and step.enabled:
            result.warnings.append(
                f"{loc}'{step.name}' can never run: '{stopper.name}' above it matches every message and stops."
            )

        # Tags this step reads must be declared above.
        for tag in _tags_read(step):
            if not _is_literal(tag) or tag in declared:
                continue
            producer = _declaring_step_below(program, step, tag)
            if producer is not None:
                result.errors.append(
                    f"{loc}'{step.name}' reads tag '{tag}' before any step declares it. "
                    f"'{producer.name}' (line {producer.line}) declares '{tag}'; move '{step.name}' below it "
                    f"(program.upsert_step with after: '{producer.name}'), or move the classifier up."
                )
            else:
                close = difflib.get_close_matches(tag, list(declared), n=1, cutoff=0.6)
                hint = f" Did you mean '{close[0]}'?" if close else ""
                available = f" Tags available here: {', '.join(declared)}." if declared else ""
                result.errors.append(
                    f"{loc}'{step.name}' reads tag '{tag}', which no classify step above it declares.{hint}{available}"
                )

        # fired: must name a step above.
        for ref in step.match.steps_read() + [r for exc in step.exceptions for r in exc.steps_read()]:
            if step_id_for(ref) in refs_above:
                continue
            if step_id_for(ref) in all_refs:
                result.errors.append(
                    f"{loc}'{step.name}' requires '{ref}' to have run, but '{ref}' is at or below it; "
                    "a step can only depend on steps above it."
                )
            else:
                names = [s.name for s in program.steps if s is not step]
                result.errors.append(
                    f"{loc}'{step.name}' requires step '{ref}' to have run, which does not exist.{_hint(ref, names)}"
                )

        # Plane authority.
        if not program.is_org:
            for effect in sorted(ORG_ONLY_EFFECTS):
                if getattr(step.effects, effect) is True:
                    result.errors.append(
                        f"{loc}'{step.name}' uses '{effect}', which only the organization program may use."
                    )

        # Filing by pattern instead of by tag.
        pattern = _pattern_routing(step) if step.enabled else []
        if pattern:
            fields = " and ".join(dict.fromkeys(pattern))
            message = (
                f"{loc}'{step.name}' files mail by {fields} alone: mail the pattern didn't anticipate "
                "falls through, and mail it catches never gets the workflow its kind has. Follow THE "
                "PATTERN: the classify step gets a class for this kind of mail (described so it covers "
                "senders nobody listed); the filing goes on a workflow step with `when: {tag: ...}`; and "
                "if this sender is a well-known, high-volume one, keep this rule but make it say what "
                "the mail is, `do: [tag: <class>]` with no move and no stop, which also skips the "
                "classifier for it. Sender and subject may narrow a tag step (`when: {tag: family, "
                "subject: [Olivia]}`); a block list may send mail to Spam, Trash or Archive."
            )
            if strict_steps is None or step.id in strict_steps:
                result.errors.append(message)
            else:
                result.warnings.append(message)

        # Tags a `tag:` action gives the message count as declared for the steps below.
        for tag in step.effects.add_tags:
            declared.setdefault(tag, step.name)

        # Declarations: shadowing and duplicates.
        for spec in step.effects.classify:
            for tag in spec.declared_tags:
                if tag in org_declared and not program.is_org:
                    result.errors.append(
                        f"{loc}'{step.name}' declares tag '{tag}', which the organization program already "
                        f"declares (in '{org_declared[tag]}'); use that tag as it is, or pick another name."
                    )
                elif tag in classified and classified[tag] != step.name:
                    result.warnings.append(
                        f"{loc}'{step.name}' declares tag '{tag}' again (first declared by '{classified[tag]}')."
                    )
                classified.setdefault(tag, step.name)
                declared.setdefault(tag, step.name)

        # Live references: folders.
        for folder, how in _folders_used(step):
            if folders_lower is None:
                if folders_unavailable:
                    unchecked_folders.append(folder)
            elif folder.lower() not in folders_lower:
                result.errors.append(
                    f"{loc}'{step.name}' {how} folder '{folder}', which no connected mailbox has."
                    f"{_folder_hint(folder, known_folders or [])} Folders: {_folder_listing(known_folders or [])}."
                )

        # Live references: tools and skills.
        forced = step.effects.force_tool
        if known_tools is not None and isinstance(forced, dict):
            tool = forced.get("tool_name") or forced.get("name")
            if isinstance(tool, str) and tool not in known_tools:
                result.errors.append(
                    f"{loc}'{step.name}' runs tool '{tool}', which is not registered.{_hint(tool, list(known_tools))}"
                )
        if known_tools is not None:
            for tool in _literals(step.effects.enable_tools):
                if tool not in known_tools:
                    result.warnings.append(
                        f"{loc}'{step.name}' enables tool '{tool}', which is not registered (yet)."
                        f"{_hint(tool, list(known_tools))}"
                    )
        if known_skills is not None:
            for skill in step.effects.assign_skill:
                if skill not in known_skills:
                    result.errors.append(
                        f"{loc}'{step.name}' loads skill '{skill}', which does not exist.{_hint(skill, known_skills)}"
                        f" Skills: {', '.join(known_skills[:15])}."
                    )

        if _unconditional(step) and step.effects.stop and stopper is None:
            stopper = step
        refs_above.add(step.id)

    if unchecked_folders:
        shown = ", ".join(f"'{f}'" for f in dict.fromkeys(unchecked_folders))
        result.warnings.append(
            f"Folder names were not checked (no connected mailbox could be reached): {shown}. "
            "Confirm they exist with email.list_folders."
        )

    # Unused classifiers.
    for step in program.steps:
        for spec in step.effects.classify:
            unread = [tag for tag in spec.declared_tags if tag not in read_anywhere]
            if unread and len(unread) == len(spec.declared_tags):
                result.warnings.append(
                    f"{_loc(step)}'{step.name}' classifies into {', '.join(spec.tags)}, but no step reads any of "
                    "those tags (it costs a model call per message for nothing)."
                )
    if classify_model is not None:
        _check_sureness(program, classify_model, result)
    return result


def _check_sureness(program: Program, classify_model: tuple[str, bool], result: CompileResult) -> None:
    """``min_confidence`` and a policy ``check`` need a model that says how sure it is."""
    runs_on, reports_confidence = classify_model
    for step in program.steps:
        for spec in step.effects.classify:
            if spec.min_confidence is None:
                continue
            if spec.model == "assistant":
                result.warnings.append(
                    f"{_loc(step)}'{step.name}' sets min_confidence on classify '{spec.name}', but `model: "
                    "assistant` runs it on the assistant's model, which does not report how sure it is: every "
                    "answer counts as sure. Remove `model: assistant` to run it on the decision model."
                )
            elif not reports_confidence:
                result.warnings.append(
                    f"{_loc(step)}'{step.name}' sets min_confidence on classify '{spec.name}', but classify steps "
                    f"run on {runs_on}: every answer counts as sure until a decision model that reports "
                    "confidence is connected (skill builtin.connect_decision_model)."
                )
    if not reports_confidence:
        for policy in program.policies:
            if policy.check is not None:
                result.warnings.append(
                    f"The policy for '{policy.tool}' has a check, but no decision model that reports how sure it "
                    "is is connected, so every matching call that would run without asking will wait for the "
                    "user instead (connect one with skill builtin.connect_decision_model)."
                )


# Folders a block list may send mail to: deciding to get rid of mail from the sender alone
# is fine (out of sight is not a category).
_JUNK_WORDS = ("spam", "junk", "trash", "bin", "deleted", "archive", "all mail")
_HEADER_CONDITIONS = ("sender", "sender_domain", "recipient", "subject")


def _junk_folder(folder: str | None) -> bool:
    name = (folder or "").rsplit("/", 1)[-1].lower()
    return any(word in name for word in _JUNK_WORDS)


def _pattern_routing(step: RuleDefinition) -> list[str]:
    """The header conditions a step files mail on, when it files mail on nothing else: no
    tag in its `when`, and a move/copy/later that isn't a block list (Spam, Trash). Empty
    when the step is fine. Such a step decides what a message IS from a pattern, so mail
    nobody listed falls through and the classifier never weighs in."""
    match = step.match
    if match.tag:
        return []
    used = [name for name in _HEADER_CONDITIONS if getattr(match, name)]
    if not used:
        return []
    effects = step.effects
    route = effects.route
    moves = route is not None and route.action is RoutingAction.MOVE_TO_FOLDER and not _junk_folder(route.folder)
    copies = bool(effects.copy_to)
    later = any(_files_later(action) for entry in effects.later for action in entry.get("do", []))
    return used if (moves or copies or later) else []


def _files_later(action: Any) -> bool:
    """Whether a `later` action takes the message somewhere (not junk, not just a flag)."""
    if isinstance(action, dict):
        return any(
            (verb == "move" and not _junk_folder(str(folder))) or verb == "copy" for verb, folder in action.items()
        )
    return action == "remove"


def _declaring_step_below(program: Program, step: RuleDefinition, tag: str) -> RuleDefinition | None:
    seen = False
    for other in program.steps:
        if other is step:
            seen = True
            continue
        if seen and tag in other.effects.tags_declared():
            return other
    return None


__all__ = ["CompileResult", "compile_program"]
