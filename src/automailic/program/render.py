"""Render a ``Program`` back to its document form. ``parse_program(render_program(p))``
reproduces ``p`` step for step."""

from __future__ import annotations

from typing import Any

import yaml

from automailic.program.model import Program, effects_to_actions, program_title
from automailic.program.reference import LANGUAGE_REFERENCE
from automailic.rules import RuleDefinition, ToolPolicy

HEADER_COMMENT = f"<!--\n{LANGUAGE_REFERENCE}-->\n"


def context_comment(lines: list[str]) -> str:
    """A comment block of facts about neighbouring programs (never parsed as steps)."""
    body = "\n".join(lines)
    return f"<!--\n{body}\n-->\n"


def _prune(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            pruned = _prune(item)
            if pruned in (None, [], {}):
                continue
            out[key] = pruned
        return out
    if isinstance(value, list):
        return [_prune(item) for item in value]
    return value


def step_payload(step: RuleDefinition) -> dict[str, Any]:
    """The yaml mapping for one step (keys in reading order, empties omitted)."""
    payload: dict[str, Any] = {}
    if step.description:
        payload["description"] = step.description
    if not step.enabled:
        payload["enabled"] = False
    if step.dry_run:
        payload["dry_run"] = True
    when = _prune(step.match.model_dump(mode="json"))
    if when:
        payload["when"] = when
    unless = [_prune(item.model_dump(mode="json")) for item in step.exceptions]
    if unless:
        payload["unless"] = unless
    payload["do"] = effects_to_actions(step.effects)
    if step.expires_at is not None:
        payload["expires_at"] = step.expires_at.isoformat()
    if step.one_shot:
        payload["one_shot"] = True
    if step.tags:
        payload["meta"] = list(step.tags)
    return payload


class _Dumper(yaml.SafeDumper):
    """Short lists of scalars render inline (``sender: [a, b]``) so a step reads as prose."""

    def represent_list(self, data: list[Any]) -> Any:  # type: ignore[override]
        inline = (
            data
            and all(isinstance(item, (str, int, float, bool)) for item in data)
            and sum(len(str(item)) for item in data) <= 80
            and not any(isinstance(item, str) and "\n" in item for item in data)
        )
        return self.represent_sequence("tag:yaml.org,2002:seq", data, flow_style=bool(inline))

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> Any:  # type: ignore[override]
        return super().increase_indent(flow, False)


_Dumper.add_representer(list, _Dumper.represent_list)


def _yaml_block(payload: Any) -> str:
    body = yaml.dump(payload, Dumper=_Dumper, sort_keys=False, allow_unicode=True, default_flow_style=False, width=100)
    return f"```yaml\n{body}```\n"


def render_step(step: RuleDefinition) -> str:
    return f"## {step.name}\n\n{_yaml_block(step_payload(step))}"


def _policy_payload(policy: ToolPolicy) -> dict[str, Any]:
    return _prune(policy.model_dump(mode="json"))


def render_program(
    program: Program,
    *,
    include_header: bool = True,
    mailbox_label: str | None = None,
    context: list[str] | None = None,
) -> str:
    """The canonical document. ``context`` lines (what runs before/after this program)
    go in a comment under the title: facts for the reader, ignored by the parser."""
    parts: list[str] = []
    if include_header:
        parts.append(HEADER_COMMENT)
    parts.append(f"# {program.title or program_title(program.scope, mailbox_label=mailbox_label)}\n")
    if context:
        parts.append("\n" + context_comment(context))
    if program.policies:
        parts.append("\n## policies\n\n")
        parts.append(_yaml_block([_policy_payload(policy) for policy in program.policies]))
    if not program.steps:
        parts.append("\n_(no steps yet)_\n")
    for step in program.steps:
        parts.append("\n" + render_step(step))
    return "".join(parts).rstrip("\n") + "\n"


__all__ = ["HEADER_COMMENT", "context_comment", "render_program", "render_step", "step_payload"]
