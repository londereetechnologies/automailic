"""Typed, self-documenting tool input schemas.

See docs/tooling-skills-mcp-architecture.md §4.2. A tool's arguments are described
by a Pydantic model subclassing :class:`ToolInput`. Two views are derived from it:

- **Advertised** (what the LLM sees): a strict JSON Schema with
  ``additionalProperties: false`` and field descriptions — a precise, self-documenting
  contract, via :func:`strict_json_schema`.
- **Validated** (what we execute with): lenient/repairing — unknown fields are
  ignored and values are coerced by Pydantic — so a near-miss from the model doesn't
  derail the run. Missing *required* fields still raise (the model self-corrects).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError


class ToolInput(BaseModel):
    """Base class for tool argument models.

    ``extra="ignore"`` makes validation repairing: the model keeps only declared
    fields and drops anything extra rather than raising. Coercion (e.g. ``"993" ->
    993``) is Pydantic's default. The *advertised* schema is still strict — see
    :func:`strict_json_schema`.
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=True)


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Return a strict, self-documenting JSON Schema to advertise to the model.

    Even though validation ignores extras, the advertised contract sets
    ``additionalProperties: false`` on every object so the model is told exactly
    which fields are allowed.
    """
    schema = model.model_json_schema()
    _drop_agent_hidden(schema)
    _strictify(schema)
    return schema


# Fields the backend still accepts (rules, back-compat callers) but the model must never be
# offered — e.g. full RFC message ids, when every surface hands it a short agent handle.
AGENT_HIDDEN = {"agent_hidden": True}


def _drop_agent_hidden(node: Any) -> None:
    if not isinstance(node, dict):
        return
    props = node.get("properties")
    if isinstance(props, dict):
        for name in [k for k, v in props.items() if isinstance(v, dict) and v.get("agent_hidden")]:
            props.pop(name, None)
            if isinstance(node.get("required"), list) and name in node["required"]:
                node["required"].remove(name)
        for sub in props.values():
            _drop_agent_hidden(sub)
    for container in ("$defs",):
        for sub in (node.get(container) or {}).values():
            _drop_agent_hidden(sub)
    for combinator in ("anyOf", "oneOf", "allOf"):
        for sub in node.get(combinator) or []:
            _drop_agent_hidden(sub)
    items = node.get("items")
    if isinstance(items, dict):
        _drop_agent_hidden(items)


def _strictify(node: Any) -> None:
    if not isinstance(node, dict):
        return
    if node.get("type") == "object" and "additionalProperties" not in node:
        node["additionalProperties"] = False
    for container in ("properties", "$defs", "patternProperties"):
        for sub in (node.get(container) or {}).values():
            _strictify(sub)
    items = node.get("items")
    if isinstance(items, dict):
        _strictify(items)
    elif isinstance(items, list):
        for sub in items:
            _strictify(sub)
    for combinator in ("anyOf", "oneOf", "allOf"):
        for sub in node.get(combinator) or []:
            _strictify(sub)


class ToolArgumentError(ValueError):
    """Raised when arguments cannot be validated against a tool's input model."""


def repair_and_validate(model: type[BaseModel], arguments: Any) -> dict[str, Any]:
    """Validate + repair arguments against a tool input model.

    Ignores unknown fields and coerces values where Pydantic can. Raises
    :class:`ToolArgumentError` (with a concise message) when required fields are
    missing or a value can't be coerced — callers surface this as a failed tool
    outcome so the model can retry.
    """
    if not isinstance(arguments, dict):
        raise ToolArgumentError("arguments must be an object")
    try:
        instance = model.model_validate(arguments)
    except ValidationError as exc:
        raise ToolArgumentError(_summarize_validation_error(exc)) from exc
    return instance.model_dump(mode="json")


def _summarize_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "(root)"
        parts.append(f"{loc}: {err.get('msg', 'invalid')}")
    return "; ".join(parts) or "invalid arguments"
