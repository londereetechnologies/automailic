"""Parse a program document (Markdown headings + YAML blocks) into a ``Program``.

Layout::

    # <title>                       optional
    ## policies                     optional, one yaml list of {tool, approval, permission, check}
    ## <step name>                  one step per heading, in execution order; the name
    ```yaml                         is the step's identity (its id is derived from it)
    description: ...
    enabled: true
    when: {...}                     omit = always
    unless: [{...}, ...]
    do: [...]
    expires_at / one_shot / dry_run / meta
    ```

Errors carry the line of the heading they belong to. Parsing never raises: every
problem is collected so the caller can show all of them at once.

``strict`` (the default) is for new writes: only the documented language is accepted,
and a legacy spelling is refused with its replacement. Stored programs are read with
``strict=False`` so text written by an older version still loads (and is rewritten in
the current words the next time it is saved).
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import yaml

from automailic.domain import RuleScope
from automailic.program.model import Program, ProgramError, actions_to_effects, friendly_validation_error, slugify
from automailic.rules import RuleDefinition, RuleMatchConditions, ToolPolicy

STEP_KEYS: tuple[str, ...] = (
    "when", "unless", "do", "description", "enabled", "dry_run", "one_shot", "expires_at", "meta",
)
# Keys older program text may carry. Read leniently; refused (with the fix) in new writes.
LEGACY_STEP_KEYS: dict[str, str] = {
    "id": "remove 'id:': a step's name (its ## heading) is its identity",
    "tags": (
        "a step has no 'tags:'. To tag messages add a classify step; to label mail use "
        "'- label: [...]'; notes for tools go in 'meta: [...]'"
    ),
}
CONDITION_KEYS: tuple[str, ...] = (
    "sender", "sender_domain", "recipient", "subject", "folder", "label", "tag", "missing_tag",
    "fired", "has_attachment", "attachment_type", "thread_length", "day_of_week", "time_of_day",
    "skill_active", "conversation_age", "custom",
)
LEGACY_CONDITION_KEYS: dict[str, str] = {
    "intent": "nothing sets 'intent'; classify the message and read the tag with 'tag:'",
}
POLICIES_HEADING = "policies"
_MIGRATION_NOTE_RE = re.compile(r"<!--\s*(step '.+' was not migrated: .+?)\s*-->", re.S)

_TITLE_RE = re.compile(r"^#\s+(?!#)(.+?)\s*$")
_STEP_HEADING_RE = re.compile(r"^##\s+(?!#)(.+?)\s*$")
_FENCE_OPEN_RE = re.compile(r"^```\s*(\w*)\s*$")
_FENCE_CLOSE_RE = re.compile(r"^```\s*$")
_HTML_COMMENT_OPEN = "<!--"
_HTML_COMMENT_CLOSE = "-->"


@dataclass
class _RawSection:
    heading: str
    line: int
    yaml_text: str = ""
    yaml_line: int | None = None


def _yaml_hint(message: str) -> str:
    """The fix for the YAML mistakes agents actually make."""
    if "alias" in message or "alphabetic or numeric character" in message:
        return " Quote values that start with *, e.g. sender: '*@example.com'."
    if "mapping values are not allowed here" in message:
        return " Quote text that contains ': ', e.g. subject: 'Re: invoice'."
    if "'\\t'" in message or "\t" in message:
        return " Indent with spaces, not tabs."
    if "cannot start any token" in message:
        return " Quote values that start with @, ` or %."
    return ""


@dataclass
class ParseResult:
    program: Program
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _split_sections(text: str) -> tuple[str | None, list[_RawSection], list[str]]:
    title: str | None = None
    sections: list[_RawSection] = []
    errors: list[str] = []
    comment: list[str] = []
    current: _RawSection | None = None
    in_fence = False
    in_comment = False
    fence_lang = ""
    buffer: list[str] = []

    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if in_comment:
            comment.append(line)
            if _HTML_COMMENT_CLOSE in stripped:
                in_comment = False
            continue
        if in_fence:
            if _FENCE_CLOSE_RE.match(stripped):
                in_fence = False
                if current is not None and fence_lang in ("yaml", "yml", ""):
                    if current.yaml_text:
                        errors.append(f"line {number}: '{current.heading}' has more than one yaml block")
                    current.yaml_text = "\n".join(buffer)
                buffer = []
            else:
                buffer.append(line)
            continue
        if stripped.startswith(_HTML_COMMENT_OPEN):
            comment.append(line)
            if _HTML_COMMENT_CLOSE not in stripped:
                in_comment = True
            continue
        fence = _FENCE_OPEN_RE.match(stripped)
        if fence:
            in_fence = True
            fence_lang = (fence.group(1) or "").lower()
            if current is not None and current.yaml_line is None:
                current.yaml_line = number + 1
            elif current is None:
                errors.append(f"line {number}: a yaml block before any '## step' heading is ignored")
            continue
        heading = _STEP_HEADING_RE.match(line)
        if heading:
            current = _RawSection(heading=heading.group(1).strip(), line=number)
            sections.append(current)
            continue
        top = _TITLE_RE.match(line)
        if top and title is None and current is None:
            title = top.group(1).strip()
            continue
    if in_fence:
        errors.append("unterminated ``` block at end of file")
    # Steps a migration could not translate are kept as comments; surface them.
    notes = [f"not migrated: {match.group(1)}" for match in _MIGRATION_NOTE_RE.finditer("\n".join(comment))]
    return title, sections, [*errors, *(f"~{note}" for note in notes)]


def _load_yaml(section: _RawSection) -> tuple[Any, str | None]:
    if not section.yaml_text.strip():
        return None, None
    try:
        return yaml.safe_load(section.yaml_text), None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = section.yaml_line + mark.line if (mark is not None and section.yaml_line is not None) else section.line
        problem = getattr(exc, "problem", None) or str(exc)
        return None, f"line {line}: '{section.heading}': yaml is not valid: {problem}.{_yaml_hint(str(exc))}"


def _parse_datetime(value: Any, *, heading: str, line: int) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ProgramError(f"'{heading}': expires_at must be ISO-8601", line=line) from exc


def _conditions(raw: Any, *, where: str, heading: str, line: int | None, strict: bool) -> RuleMatchConditions:
    if not isinstance(raw, dict):
        raise ProgramError(f"'{heading}': {where} must be a mapping of conditions, e.g. {{sender: 'a@b.com'}}", line=line)
    for key in raw:
        key = str(key)
        if key in CONDITION_KEYS:
            continue
        if key in LEGACY_CONDITION_KEYS:
            if strict:
                raise ProgramError(f"'{heading}': {where}.{key}: {LEGACY_CONDITION_KEYS[key]}", line=line)
            continue
        close = difflib.get_close_matches(key, list(CONDITION_KEYS), n=1, cutoff=0.6)
        hint = f" Did you mean '{close[0]}'?" if close else ""
        raise ProgramError(
            f"'{heading}': unknown condition '{key}' in {where}.{hint} Conditions: {', '.join(CONDITION_KEYS)}",
            line=line,
        )
    try:
        return RuleMatchConditions.model_validate(raw)
    except ValueError as exc:
        raise ProgramError(f"'{heading}': {friendly_validation_error(exc, prefix=where + '.')}", line=line) from exc


def parse_step_yaml(
    heading: str,
    data: Any,
    *,
    tenant_id: str,
    scope: RuleScope,
    line: int | None = None,
    created_by: str = "program.put",
    strict: bool = True,
) -> RuleDefinition:
    """Build one step from its heading and decoded yaml mapping. Raises ``ProgramError``."""
    if data is None:
        raise ProgramError(f"'{heading}' has no yaml block (needs at least 'do')", line=line)
    if not isinstance(data, dict):
        raise ProgramError(f"'{heading}': the yaml block must be a mapping (when / unless / do ...)", line=line)
    if "match" in data or "effects" in data:
        raise ProgramError(f"'{heading}': write 'when' and 'do' (not match/effects)", line=line)
    for key in (str(k) for k in data):
        if key in STEP_KEYS:
            continue
        if key in LEGACY_STEP_KEYS:
            if strict:
                raise ProgramError(f"'{heading}': {LEGACY_STEP_KEYS[key]}", line=line)
            continue
        close = difflib.get_close_matches(key, list(STEP_KEYS), n=1, cutoff=0.6)
        hint = f" Did you mean '{close[0]}'?" if close else ""
        raise ProgramError(
            f"'{heading}': unknown key '{key}'.{hint} A step has: {', '.join(STEP_KEYS)}", line=line
        )
    for flag in ("enabled", "dry_run", "one_shot"):
        if flag in data and not isinstance(data[flag], bool):
            raise ProgramError(f"'{heading}': {flag} must be true or false (got {data[flag]!r})", line=line)

    when_raw = data.get("when")
    when = RuleMatchConditions() if when_raw in (None, {}) else _conditions(
        when_raw, where="when", heading=heading, line=line, strict=strict
    )

    unless_raw = data.get("unless") or []
    if isinstance(unless_raw, dict):
        unless_raw = [unless_raw]
    if not isinstance(unless_raw, list):
        raise ProgramError(f"'{heading}': unless must be a list of condition sets", line=line)
    unless: list[RuleMatchConditions] = []
    for entry in unless_raw:
        conditions = _conditions(entry, where="unless", heading=heading, line=line, strict=strict)
        if conditions.is_empty():
            raise ProgramError(f"'{heading}': an empty unless would suppress the step always", line=line)
        unless.append(conditions)

    try:
        effects = actions_to_effects(data.get("do"), line=line, strict=strict)
    except ProgramError as exc:
        raise ProgramError(f"'{heading}': {exc.args[0]}", line=exc.line) from exc
    meta = data.get("meta", data.get("tags")) or []
    if isinstance(meta, str):
        meta = [meta]
    description = data.get("description")
    try:
        return RuleDefinition(
            id=slugify(heading),
            tenant_id=tenant_id,
            name=heading,
            description=str(description) if description is not None else None,
            enabled=bool(data.get("enabled", True)),
            match=when,
            exceptions=unless,
            effects=effects,
            scope=scope,
            created_by=created_by,
            dry_run=bool(data.get("dry_run", False)),
            tags=[str(tag) for tag in meta],
            expires_at=_parse_datetime(data.get("expires_at"), heading=heading, line=line or 0),
            one_shot=bool(data.get("one_shot", False)),
            line=line,
        )
    except ValueError as exc:
        raise ProgramError(f"'{heading}': {friendly_validation_error(exc)}", line=line) from exc


def _parse_policies(data: Any, *, line: int) -> tuple[list[ToolPolicy], list[str]]:
    errors: list[str] = []
    if data is None:
        return [], []
    if isinstance(data, dict):
        data = data.get("policies", data)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return [], [f"line {line}: policies must be a list of {{tool, approval, permission, check, min_confidence}}"]
    policies: list[ToolPolicy] = []
    for entry in data:
        try:
            policies.append(ToolPolicy.model_validate(entry))
        except ValueError as exc:
            errors.append(f"line {line}: policies: {friendly_validation_error(exc)}")
    return policies, errors


def parse_program(
    text: str,
    *,
    tenant_id: str,
    scope: RuleScope,
    created_by: str = "program.put",
    strict: bool = True,
) -> ParseResult:
    """Parse ``text`` into a ``Program`` for ``scope``; problems go to ``errors``."""
    title, sections, raw_errors = _split_sections(text or "")
    errors = [e for e in raw_errors if not e.startswith("~")]
    warnings = [e[1:] for e in raw_errors if e.startswith("~")]
    steps: list[RuleDefinition] = []
    policies: list[ToolPolicy] = []
    seen_ids: dict[str, str] = {}

    for section in sections:
        data, yaml_error = _load_yaml(section)
        if yaml_error:
            errors.append(yaml_error)
            continue
        if section.heading.strip().lower() == POLICIES_HEADING:
            parsed, policy_errors = _parse_policies(data, line=section.line)
            policies.extend(parsed)
            errors.extend(policy_errors)
            continue
        try:
            step = parse_step_yaml(
                section.heading, data, tenant_id=tenant_id, scope=scope, line=section.line,
                created_by=created_by, strict=strict,
            )
        except ProgramError as exc:
            errors.append(str(exc))
            continue
        if step.id in seen_ids:
            other = seen_ids[step.id]
            same = "named" if other == step.name else f"named '{other}' and"
            errors.append(
                f"line {section.line}: two steps are {same} '{step.name}'; step names must be unique "
                "(ignoring case and punctuation), so rename one"
            )
            continue
        seen_ids[step.id] = step.name
        steps.append(step)

    program = Program(tenant_id=tenant_id, scope=scope, title=title, steps=steps, policies=policies)
    return ParseResult(program=program, errors=errors, warnings=warnings)


__all__ = ["CONDITION_KEYS", "POLICIES_HEADING", "ParseResult", "STEP_KEYS", "parse_program", "parse_step_yaml"]
