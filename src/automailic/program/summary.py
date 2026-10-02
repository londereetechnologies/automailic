"""One-line summaries of steps, in program vocabulary.

Used where an agent needs the shape of a program without its full text: the note at the
top of a mailbox program saying what the organization program does first, and the
``runs_after`` list the Automation tab shows.
"""

from __future__ import annotations

from typing import Any

from automailic.program.model import effects_to_actions
from automailic.rules import RuleDefinition, RuleMatchConditions


def _values(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def _conditions(conditions: RuleMatchConditions) -> str:
    parts: list[str] = []
    for key, value in conditions.model_dump(mode="json", exclude_none=True).items():
        values = _values(value) if not isinstance(value, dict) else []
        if key in {"tag", "missing_tag"}:
            parts.append(f"{'not ' if key == 'missing_tag' else ''}tag {'|'.join(values)}")
        elif key == "subject":
            parts.append("subject contains " + " or ".join(repr(v) for v in values))
        elif key == "fired":
            parts.append("after " + " or ".join(repr(v) for v in values))
        elif values:
            shown = " or ".join(values) if len(values) <= 2 else f"one of {len(values)}"
            parts.append(f"{key.replace('_', ' ')} {shown}")
        else:
            parts.append(f"{key.replace('_', ' ')} {value}")
    return " and ".join(parts)


def _action(action: Any) -> str:
    if isinstance(action, str):
        return action
    verb, value = next(iter(action.items()))
    if verb == "classify":
        unsure = f", else {value['uncertain']} when unsure" if value.get("uncertain") else ""
        return f"classify -> {'|'.join(value.get('classes', {}))}{unsure} (model call)"
    if verb == "set":
        return ", ".join(
            f"{key} {', '.join(_values(item)) if not isinstance(item, dict) else '{...}'}" for key, item in value.items()
        )
    if verb == "run":
        return f"run {value.get('tool')}"
    if verb in {"notify", "escalate"}:
        return verb
    return f"{verb} {', '.join(_values(value))}"


def summarize_step(step: RuleDefinition) -> str:
    """``Name: when ... -> actions`` in one line."""
    conditions = _conditions(step.match)
    when = f"when {conditions}" if conditions else "every message"
    if step.exceptions:
        when += " unless " + " or ".join(_conditions(exc) for exc in step.exceptions)
    actions = "; ".join(_action(action) for action in effects_to_actions(step.effects))
    flags = [label for label, on in (("disabled", not step.enabled), ("dry run", step.dry_run)) if on]
    suffix = f" [{', '.join(flags)}]" if flags else ""
    return f"{step.name}: {when} -> {actions}{suffix}"


__all__ = ["summarize_step"]
