"""Library-wide invariant: every registered tool advertises a concrete JSON Schema.

No tool may advertise an *undefined* shape to the model — an object with no
``properties`` / ``$ref`` / combinator and no ``additionalProperties`` decision, or
an array with neither ``items`` nor ``prefixItems``. Intentional open maps
(``additionalProperties: true``) and tuples (``prefixItems``) are allowed. This is
what lets the model author rules/skills/etc. from the schema instead of guessing.

See tool_schema.ToolInput / strict_json_schema and setup_tools._model_object_schema.
"""

from __future__ import annotations

from typing import Any

import pytest

from automailic.mcp_schema_guard import (
    MAX_REF_COUNT,
    MAX_SCHEMA_DEPTH,
    MAX_SCHEMA_SIZE,
    McpSchemaError,
    validate_mcp_schema,
)
from automailic.mcp_sandbox import (
    STDIO_COMMAND_ALLOWLIST,
    McpSandboxError,
    validate_stdio_command,
)
from support_setup_runtime import seed_setup_runtime


# ---------------------------------------------------------------------------
# T03.S2 — MCP schema guard unit tests
# ---------------------------------------------------------------------------


class TestValidateMcpSchema:
    def test_empty_object_schema_passes(self) -> None:
        schema = {"type": "object", "properties": {}}
        assert validate_mcp_schema(schema) is schema

    def test_simple_valid_schema_passes(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "recursive": {"type": "boolean"},
            },
            "required": ["path"],
            "additionalProperties": False,
        }
        result = validate_mcp_schema(schema)
        assert result == schema

    def test_returns_schema_unchanged(self) -> None:
        schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
        result = validate_mcp_schema(schema)
        assert result is schema

    def test_non_dict_root_rejected(self) -> None:
        with pytest.raises(McpSchemaError, match="root must be a JSON object"):
            validate_mcp_schema(["not", "a", "dict"])

    def test_string_root_rejected(self) -> None:
        with pytest.raises(McpSchemaError, match="root must be a JSON object"):
            validate_mcp_schema("nope")

    def test_none_root_rejected(self) -> None:
        with pytest.raises(McpSchemaError, match="root must be a JSON object"):
            validate_mcp_schema(None)

    def test_too_deep_schema_rejected(self) -> None:
        node: dict[str, Any] = {"type": "string"}
        for _ in range(MAX_SCHEMA_DEPTH + 3):
            node = {"type": "object", "properties": {"x": node}}
        with pytest.raises(McpSchemaError, match="maximum nesting depth"):
            validate_mcp_schema(node)

    def test_exactly_at_depth_limit_passes(self) -> None:
        """A schema at exactly MAX_SCHEMA_DEPTH deep should pass."""
        node: dict[str, Any] = {"type": "string"}
        # Build MAX_SCHEMA_DEPTH levels (root is depth=0, first child = depth=1, etc.)
        for _ in range(MAX_SCHEMA_DEPTH - 1):
            node = {"type": "object", "properties": {"x": node}}
        validate_mcp_schema(node)  # should not raise

    def test_oversized_schema_rejected(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                f"field_{i}": {"type": "string", "description": "x" * 300}
                for i in range(500)
            },
        }
        with pytest.raises(McpSchemaError, match="exceeds the limit"):
            validate_mcp_schema(schema)

    def test_repeated_ref_rejected(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "a": {"$ref": "#/$defs/Foo"},
                "b": {"$ref": "#/$defs/Foo"},  # repeat — rejected
            },
        }
        with pytest.raises(McpSchemaError, match="repeated \\$ref"):
            validate_mcp_schema(schema)

    def test_too_many_refs_rejected(self) -> None:
        props = {f"f{i}": {"$ref": f"#/$defs/T{i}"} for i in range(MAX_REF_COUNT + 2)}
        schema = {"type": "object", "properties": props}
        with pytest.raises(McpSchemaError, match="more than"):
            validate_mcp_schema(schema)

    def test_non_string_ref_rejected(self) -> None:
        schema = {"type": "object", "$ref": 42}
        with pytest.raises(McpSchemaError, match="non-string \\$ref"):
            validate_mcp_schema(schema)

    def test_anyof_schema_passes(self) -> None:
        schema = {
            "type": "object",
            "anyOf": [
                {"properties": {"a": {"type": "string"}}},
                {"properties": {"b": {"type": "integer"}}},
            ],
        }
        validate_mcp_schema(schema)  # should not raise

    def test_non_serialisable_rejected(self) -> None:
        with pytest.raises(McpSchemaError, match="not JSON-serialisable"):
            validate_mcp_schema({"key": object()})


# ---------------------------------------------------------------------------
# T03.S1 — MCP sandbox unit tests
# ---------------------------------------------------------------------------


class TestValidateStdioCommand:
    def test_allowlisted_commands_pass(self) -> None:
        for cmd in STDIO_COMMAND_ALLOWLIST:
            validate_stdio_command(cmd)  # should not raise

    def test_absolute_path_passes(self) -> None:
        validate_stdio_command("/usr/local/bin/my-server", ["--arg"])

    def test_relative_path_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="relative path"):
            validate_stdio_command("./server", [])

    def test_dot_dot_path_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="relative path"):
            validate_stdio_command("../bin/server", [])

    def test_unapproved_bare_command_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="approved command list"):
            validate_stdio_command("curl", [])

    def test_empty_command_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="must not be empty"):
            validate_stdio_command("", [])

    def test_whitespace_command_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="must not be empty"):
            validate_stdio_command("   ", [])

    def test_pipe_in_command_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="shell metacharacter"):
            validate_stdio_command("npx | cat /etc/passwd", [])

    def test_semicolon_in_command_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="shell metacharacter"):
            validate_stdio_command("node; rm -rf /", [])

    def test_backtick_in_arg_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="shell metacharacter"):
            validate_stdio_command("node", ["`whoami`"])

    def test_dollar_sign_in_arg_rejected(self) -> None:
        with pytest.raises(McpSandboxError, match="shell metacharacter"):
            validate_stdio_command("python3", ["$HOME"])

    def test_valid_args_pass(self) -> None:
        validate_stdio_command("npx", ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"])

    def test_returns_command_unchanged(self) -> None:
        result = validate_stdio_command("node", ["--version"])
        assert result == "node"


def _undefined_nodes(schema: Any, path: str = "") -> list[str]:
    bad: list[str] = []
    if not isinstance(schema, dict):
        return bad
    node_type = schema.get("type")
    props = schema.get("properties")
    has_struct = any(k in schema for k in ("$ref", "anyOf", "oneOf", "allOf", "patternProperties"))
    if node_type == "object" and props is None and not has_struct and "additionalProperties" not in schema:
        bad.append(f"{path or '(root)'} [undefined-object]")
    if node_type == "array" and "items" not in schema and "prefixItems" not in schema:
        bad.append(f"{path or '(root)'} [undefined-array]")
    for key, value in (props or {}).items():
        bad += _undefined_nodes(value, f"{path}.{key}" if path else key)
    if isinstance(schema.get("items"), dict):
        bad += _undefined_nodes(schema["items"], f"{path}[]")
    for combinator in ("anyOf", "oneOf", "allOf"):
        for index, sub in enumerate(schema.get(combinator, [])):
            bad += _undefined_nodes(sub, f"{path}|{combinator}{index}")
    for name, sub in (schema.get("$defs") or {}).items():
        bad += _undefined_nodes(sub, f"$defs.{name}")
    return bad


def test_every_tool_advertises_a_concrete_schema(tmp_path) -> None:
    runtime, _driver, _conversation_id = seed_setup_runtime(tmp_path)
    tools = runtime.tool_registry.list_tools("tenant_a")
    assert tools, "expected the bootstrapped tenant to have registered tools"

    offenders: dict[str, list[str] | str] = {}
    for definition in tools:
        params = definition.parameters or {}
        if params.get("type") != "object":
            offenders[definition.name] = f"top-level schema is not an object: {params!r}"
            continue
        undefined = _undefined_nodes(params)
        if undefined:
            offenders[definition.name] = undefined

    assert not offenders, "tools advertising under-specified schemas:\n" + "\n".join(
        f"  {name}: {detail}" for name, detail in sorted(offenders.items())
    )
