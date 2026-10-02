"""SKILL.md importer — parse Anthropic-style skill folders into Automailic' skill model.

A skill folder contains:
  <dir>/SKILL.md          — YAML frontmatter + markdown body (required)
  <dir>/refs/             — optional bundled context files (not executed)

Design decisions:
- ``ParsedSkill`` is the normalised intermediate; it is **not** a ``SkillDefinition``
  so that the importer stays decoupled from the service/registry layer.
- ``to_skill_definition_dict`` bridges the gap; ``activates`` and source provenance
  are stored in ``metadata`` because ``SkillDefinition`` has no first-class field for
  them yet.  See the "recommended first-class field" note at the bottom of this module.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ParsedSkill",
    "SkillImportError",
    "parse_skill_md",
    "import_skill_dir",
    "to_skill_definition_dict",
    "synthesize_triggers_as_rules",
]


# ---------------------------------------------------------------------------
# Error type
# ---------------------------------------------------------------------------


class SkillImportError(ValueError):
    """Raised when a SKILL.md file cannot be parsed or validated."""


# ---------------------------------------------------------------------------
# Parsed model
# ---------------------------------------------------------------------------


class ParsedSkill(BaseModel):
    """Normalised representation of a parsed SKILL.md file."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    instructions: str
    activates: list[str] = Field(default_factory=list)
    triggers: list[dict[str, Any] | str] = Field(default_factory=list)
    resources: list[str] = Field(default_factory=list)
    source_path: str | None = None


# ---------------------------------------------------------------------------
# Frontmatter splitting
# ---------------------------------------------------------------------------

_FM_RE = re.compile(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.DOTALL)


def _split_frontmatter(text: str) -> tuple[str, str]:
    """Return (frontmatter_yaml, body_markdown).

    Raises ``SkillImportError`` when the opening ``---`` delimiter is absent.
    A missing *closing* ``---`` is also flagged.
    """
    stripped = text.lstrip("﻿")  # strip BOM if present

    if not stripped.startswith("---"):
        raise SkillImportError(
            "SKILL.md must begin with a YAML frontmatter block delimited by '---'. "
            "No opening '---' found."
        )

    m = _FM_RE.match(stripped)
    if m is None:
        # Opening delimiter found but no closing one.
        raise SkillImportError(
            "SKILL.md frontmatter is not closed: found opening '---' but no matching "
            "closing '---' on its own line."
        )

    frontmatter_yaml = m.group(1)
    body = stripped[m.end():]
    return frontmatter_yaml, body


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------


def _normalise_list_or_str(value: Any, field: str) -> list[Any]:
    """Coerce a bare string or None into a list; pass lists through unchanged."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return value
    raise SkillImportError(
        f"Field '{field}' must be a string or list of strings/dicts, got {type(value).__name__}."
    )


def _slugify(name: str) -> str:
    """Convert a human name into a slug suitable for use as a skill id."""
    slug = name.lower()
    slug = re.sub(r"[^\w\s-]", "", slug)
    slug = re.sub(r"[\s_-]+", "_", slug)
    slug = slug.strip("_")
    return slug or "skill"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def parse_skill_md(text: str, *, source_path: str | None = None) -> ParsedSkill:
    """Parse a SKILL.md string into a ``ParsedSkill``.

    Parameters
    ----------
    text:
        Full text content of a SKILL.md file.
    source_path:
        Optional filesystem path stored for provenance; not validated.

    Raises
    ------
    SkillImportError
        On missing delimiters, malformed YAML, missing required keys, or empty body.
    """
    frontmatter_yaml, body = _split_frontmatter(text)

    # Parse YAML frontmatter.
    try:
        meta = yaml.safe_load(frontmatter_yaml)
    except yaml.YAMLError as exc:
        raise SkillImportError(f"SKILL.md frontmatter contains invalid YAML: {exc}") from exc

    if not isinstance(meta, dict):
        raise SkillImportError(
            "SKILL.md frontmatter must be a YAML mapping (key: value pairs), "
            f"got {type(meta).__name__ if meta is not None else 'null'}."
        )

    # Required fields.
    missing = [k for k in ("name", "description") if not meta.get(k)]
    if missing:
        raise SkillImportError(
            f"SKILL.md frontmatter is missing required field(s): {', '.join(missing)}."
        )

    name = str(meta["name"]).strip()
    description = str(meta["description"]).strip()

    if not name:
        raise SkillImportError("SKILL.md frontmatter 'name' must not be empty.")
    if not description:
        raise SkillImportError("SKILL.md frontmatter 'description' must not be empty.")

    # Body / instructions.
    instructions = body.strip()
    if not instructions:
        raise SkillImportError(
            "SKILL.md body (the instructions) must not be empty. "
            "Add the skill's instructions below the closing '---' delimiter."
        )

    # Optional fields.
    activates_raw = _normalise_list_or_str(meta.get("activates"), "activates")
    # All elements must be strings (tool globs / mcp-server ids).
    activates: list[str] = []
    for item in activates_raw:
        if not isinstance(item, str):
            raise SkillImportError(
                f"Each entry in 'activates' must be a string (tool name glob or MCP server id), "
                f"got {type(item).__name__}: {item!r}."
            )
        activates.append(item)

    triggers_raw = _normalise_list_or_str(meta.get("triggers"), "triggers")
    # Triggers may be strings or dicts (rule-style match objects).
    triggers: list[dict[str, Any] | str] = []
    for item in triggers_raw:
        if isinstance(item, (str, dict)):
            triggers.append(item)
        else:
            raise SkillImportError(
                f"Each entry in 'triggers' must be a string or dict, got {type(item).__name__}: {item!r}."
            )

    return ParsedSkill(
        name=name,
        description=description,
        instructions=instructions,
        activates=activates,
        triggers=triggers,
        source_path=source_path,
    )


def import_skill_dir(path: str | Path) -> ParsedSkill:
    """Read a skill folder and return a ``ParsedSkill``.

    The folder must contain a ``SKILL.md`` file.  Any files under a ``refs/``
    subdirectory are collected as relative resource paths (e.g. ``refs/example.md``);
    they are bundled context, not executed.

    Raises
    ------
    SkillImportError
        If ``SKILL.md`` is missing.
    SkillImportError
        (propagated) If the file cannot be parsed.
    """
    root = Path(path)
    skill_md = root / "SKILL.md"

    if not skill_md.exists():
        raise SkillImportError(
            f"SKILL.md not found in {root}. "
            "A valid skill folder must contain a SKILL.md file."
        )

    text = skill_md.read_text(encoding="utf-8")
    parsed = parse_skill_md(text, source_path=str(skill_md))

    # Collect refs.
    refs_dir = root / "refs"
    resources: list[str] = []
    if refs_dir.is_dir():
        for ref_file in sorted(refs_dir.rglob("*")):
            if ref_file.is_file():
                resources.append(str(ref_file.relative_to(root)))

    return parsed.model_copy(update={"resources": resources})


def to_skill_definition_dict(
    parsed: ParsedSkill,
    *,
    tenant_id: str,
    skill_id: str | None = None,
) -> dict[str, Any]:
    """Convert a ``ParsedSkill`` into a dict shaped for ``SkillDefinition``.

    Fields mapped
    -------------
    - ``id``            — provided ``skill_id`` or slugified ``name``
    - ``tenant_id``     — required caller argument
    - ``name``          — from parsed frontmatter
    - ``description``   — from parsed frontmatter
    - ``instructions``  — markdown body
    - ``triggers``      — from parsed frontmatter
    - ``enabled``       — True (default; caller may override)
    - ``metadata``      — ``activates`` list + source provenance stored here
                          because ``SkillDefinition`` has no first-class ``activates``
                          field yet (see recommendation below)
    - ``steps``         — [] (not used in v1 per D2; no code execution)

    Recommendation for integration layer
    -------------------------------------
    Add ``activates: list[str] = Field(default_factory=list)`` to ``SkillDefinition``
    so that the skill system can enable the declared tool-name globs / MCP server ids
    when a skill is loaded, without having to inspect ``metadata``.  The field is
    already part of the target architecture (§4.3) and is tracked in ``ParsedSkill``
    — it just isn't present on the current stored model.
    """
    resolved_id = skill_id or _slugify(parsed.name)

    metadata: dict[str, Any] = {}
    if parsed.activates:
        # Kept in metadata too for provenance; `activates` is now a first-class field.
        metadata["activates"] = parsed.activates
    if parsed.source_path is not None:
        metadata["imported_from"] = parsed.source_path
    if parsed.resources:
        metadata["resources"] = parsed.resources

    return {
        "id": resolved_id,
        "tenant_id": tenant_id,
        "name": parsed.name,
        "description": parsed.description,
        "instructions": parsed.instructions,
        "triggers": parsed.triggers,
        "activates": parsed.activates,
        "steps": [],
        "enabled": True,
        "metadata": metadata,
    }


# ---------------------------------------------------------------------------
# Trigger → rule synthesis  (T03.K1)
# ---------------------------------------------------------------------------

# Keys that RuleMatchConditions accepts — used to coerce string triggers.
_KNOWN_MATCH_KEYS = {
    "sender",
    "sender_domain",
    "recipient",
    "subject",
    "label",
    "tag",
    "missing_tag",
    "skill_active",
    "folder",
    "has_attachment",
    "attachment_type",
    "intent",
    "thread_length",
    "automation_mode",
    "time_of_day",
    "day_of_week",
    "conversation_age",
    "fired",
    "custom",
}

# Simple "field ~ value" string trigger (e.g. "subject ~ invoice").
_FIELD_TILDE_RE = re.compile(r"^(\w+)\s*~\s*(.+)$")


def _trigger_to_match_dict(trigger: dict[str, Any] | str) -> dict[str, Any]:
    """Convert a single trigger spec into a ``RuleMatchConditions``-compatible dict.

    Supported trigger forms
    -----------------------
    - ``dict`` whose keys are ``RuleMatchConditions`` fields  → used verbatim.
    - ``"field ~ value"`` string (e.g. ``"subject ~ invoice"``) → ``{field: value}``.
    - Bare string with no ``~`` → treated as a ``subject`` substring match.

    Raises ``SkillImportError`` on unrecognised dict keys or malformed strings.
    """
    if isinstance(trigger, dict):
        unknown = set(trigger.keys()) - _KNOWN_MATCH_KEYS
        if unknown:
            raise SkillImportError(
                f"Trigger dict contains unknown match condition key(s): {', '.join(sorted(unknown))}. "
                f"Allowed keys: {', '.join(sorted(_KNOWN_MATCH_KEYS))}."
            )
        return dict(trigger)

    # String trigger.
    m = _FIELD_TILDE_RE.match(trigger.strip())
    if m:
        field, value = m.group(1).strip(), m.group(2).strip()
        if field not in _KNOWN_MATCH_KEYS:
            raise SkillImportError(
                f"Trigger string references unknown match field '{field}'. "
                f"Allowed fields: {', '.join(sorted(_KNOWN_MATCH_KEYS))}."
            )
        return {field: value}

    # Bare string → subject substring match.
    stripped = trigger.strip()
    if not stripped:
        raise SkillImportError("Trigger string must not be empty.")
    return {"subject": stripped}


def synthesize_triggers_as_rules(
    parsed: "ParsedSkill",
    *,
    tenant_id: str,
    skill_id: str | None = None,
    actor: str = "skill-import",
) -> list[dict[str, Any]]:
    """Convert ``parsed.triggers`` into a list of ``RuleDefinition``-compatible dicts.

    Each trigger produces one rule whose effect is ``assign_skill: [<skill_id>]``.
    When a skill declares multiple triggers, each becomes its own rule so the
    priority cascade can handle them independently.

    Parameters
    ----------
    parsed:
        A ``ParsedSkill`` with zero or more triggers.
    tenant_id:
        The tenant that will own the synthesised rules.
    skill_id:
        Overrides the slugified name used as the rule id base.
    priority:
        Rule priority (default 100, matching the rules-engine default).
    actor:
        ``created_by`` value stamped on each rule.

    Returns an empty list when ``parsed.triggers`` is empty.

    Raises ``SkillImportError`` on invalid trigger shapes.
    """
    resolved_skill_id = skill_id or _slugify(parsed.name)
    rules: list[dict[str, Any]] = []
    for idx, trigger in enumerate(parsed.triggers):
        match_dict = _trigger_to_match_dict(trigger)
        suffix = f"_t{idx}" if len(parsed.triggers) > 1 else ""
        rule: dict[str, Any] = {
            "id": f"{resolved_skill_id}_activate{suffix}",
            "tenant_id": tenant_id,
            "name": f"Activate {parsed.name}" + (f" (trigger {idx + 1})" if len(parsed.triggers) > 1 else ""),
            "description": (
                f"Auto-synthesised activation rule for skill '{resolved_skill_id}'. "
                f"Source trigger: {trigger!r}."
            ),
            "match": match_dict,
            "effects": {"assign_skill": [resolved_skill_id]},
            "created_by": actor,
            "tags": ["skill-activation", resolved_skill_id, "synthesised"],
        }
        rules.append(rule)
    return rules


# ---------------------------------------------------------------------------
# Recommended first-class field (for the integration layer to action)
# ---------------------------------------------------------------------------
# When WS-T4/WS-T5 lands, add to SkillDefinition in setup_tools.py:
#
#   activates: list[str] = Field(default_factory=list)
#
# Then update to_skill_definition_dict to populate it directly instead of
# writing to metadata["activates"].
