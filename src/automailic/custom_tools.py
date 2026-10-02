"""Generate simple custom tools from a chat description (US-QAF-13 / R17).

Scope is deliberately narrow and safe: a generated tool is *declarative*, never
arbitrary code. Two kinds are supported — a templated string transform over the
tool's inputs, and a constant response. Anything more complex should be served by
integrating an MCP server or a custom tool (see the Scope Boundary), not generated.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from automailic.tool_framework import ToolCategory, ToolDefinition, ToolSource

GENERATED_TOOL_TAG = "generated"
SUPPORTED_KINDS = {"template", "constant"}

_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")


class SimpleToolKind(StrEnum):
    TEMPLATE = "template"
    CONSTANT = "constant"


class SimpleToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_id: str
    name: str
    description: str
    kind: SimpleToolKind = SimpleToolKind.TEMPLATE
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": True}
    )
    template: str | None = None
    output: Any | None = None
    output_key: str = "result"
    side_effects: bool = False
    requires_approval: bool | None = None
    source_description: str | None = None

    @model_validator(mode="after")
    def _validate_kind(self) -> SimpleToolSpec:
        if self.kind is SimpleToolKind.TEMPLATE and not self.template:
            raise ValueError("a template tool requires a non-empty template")
        if self.kind is SimpleToolKind.CONSTANT and self.output is None:
            raise ValueError("a constant tool requires an output value")
        return self


def render_template(template: str, values: dict[str, Any]) -> str:
    return _VAR_RE.sub(lambda match: str(values.get(match.group(1), "")), template)


def build_simple_tool_definition(spec: SimpleToolSpec, tenant_id: str) -> ToolDefinition:
    return ToolDefinition(
        id=spec.tool_id,
        tenant_id=tenant_id,
        name=spec.name,
        description=spec.description,
        source=ToolSource.CUSTOM,
        parameters=spec.parameters,
        side_effects=spec.side_effects,
        requires_approval=spec.requires_approval,
        category=ToolCategory.CUSTOM,
        tags=[GENERATED_TOOL_TAG],
    )


def make_simple_tool_executor(spec: SimpleToolSpec):
    async def executor(args: dict[str, Any], context: Any) -> dict[str, Any]:
        del context
        if spec.kind is SimpleToolKind.CONSTANT:
            return {spec.output_key: spec.output}
        return {spec.output_key: render_template(spec.template or "", args)}

    return executor
