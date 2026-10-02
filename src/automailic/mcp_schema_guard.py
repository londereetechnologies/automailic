"""MCP-discovered input_schema sanitiser — depth cap, size cap, ``$ref`` cycle guard.

MCP servers advertise their tools as JSON Schema objects.  A hostile or buggy server
can send:
- An arbitrarily deeply nested schema (stack overflow during traversal).
- A schema with ``$ref`` cycles (infinite recursion during de-referencing).
- A schema that is gigantic in serialised size (memory exhaustion).
- A non-dict root (crashes callers that assume a ``dict``).

This module provides :func:`validate_mcp_schema` which rejects all of the above with
a clear :class:`McpSchemaError` **before** the schema reaches the tool registry.  The
check is fast (single linear pass, no de-referencing) and runs synchronously.

Design choices
--------------
* **No de-referencing** — ``$ref`` values are inspected for structural validity but
  never resolved.  This means a ``$ref`` cycle is detected by checking whether the
  same ``$ref`` string appears more than once in the schema tree, not by following
  pointers.  False positives (legitimate use of the same ``$def`` from two places) are
  accepted: MCP tool schemas rarely need that pattern, and the cost of misclassification
  (registration failure) is low.
* **Fail-closed** — any exception during validation causes a rejection, never a crash.
* **Limits are generous defaults** — operators can tighten them but the defaults are
  designed not to reject legitimate MCP tool schemas from well-known packages.

Public API
----------
- :data:`MAX_SCHEMA_DEPTH` — maximum nesting depth (default 20).
- :data:`MAX_SCHEMA_SIZE` — maximum serialised character count (default 64 KiB).
- :data:`MAX_REF_COUNT` — maximum total ``$ref`` occurrences (default 32).
- :class:`McpSchemaError` — raised on validation failure.
- :func:`validate_mcp_schema` — entry point; returns the schema unchanged on success.
"""

from __future__ import annotations

import json
from typing import Any

# ---------------------------------------------------------------------------
# Tuneable limits
# ---------------------------------------------------------------------------

#: Maximum nesting depth (object/array nesting, combinators, ``$defs`` entries).
MAX_SCHEMA_DEPTH: int = 20

#: Maximum serialised JSON size in characters.  Protects against huge schemas that
#: would allocate large dicts during traversal.
MAX_SCHEMA_SIZE: int = 64 * 1024  # 64 KiB

#: Maximum total number of ``$ref`` occurrences anywhere in the tree.  Each extra
#: ``$ref`` adds traversal cost at runtime; a large count hints at a generated or
#: adversarial schema.
MAX_REF_COUNT: int = 32


class McpSchemaError(ValueError):
    """Raised when an MCP-discovered schema fails safety validation.

    Callers should reject the schema registration and surface this message to the
    operator/agent so they know why the tool was not registered.
    """


# ---------------------------------------------------------------------------
# Internal traversal helpers
# ---------------------------------------------------------------------------

# Keys whose values are child schema nodes (single or list).
_SINGLE_CHILD_KEYS = ("items", "additionalProperties", "not", "if", "then", "else")
_LIST_CHILD_KEYS = ("anyOf", "oneOf", "allOf", "prefixItems")
# Keys whose values are dicts of child schema nodes.
_MAP_CHILD_KEYS = ("properties", "patternProperties", "$defs", "definitions")


def _walk(node: Any, depth: int, ref_seen: set[str], ref_total: list[int]) -> None:
    """Recursively walk *node*, enforcing depth/ref limits.

    Args:
        node: Current schema node.
        depth: Current nesting depth (0 = root).
        ref_seen: Set of ``$ref`` strings seen so far (for duplicate detection).
        ref_total: Single-element list used as a mutable counter for ``$ref`` total.

    Raises:
        McpSchemaError: on any limit violation.
    """
    if depth > MAX_SCHEMA_DEPTH:
        raise McpSchemaError(
            f"MCP input_schema exceeds maximum nesting depth of {MAX_SCHEMA_DEPTH}. "
            "This schema cannot be registered safely."
        )

    if not isinstance(node, dict):
        # Primitive or array at a schema position — not invalid per se (e.g. boolean
        # schemas like ``true``/``false`` in JSON Schema), just nothing to traverse.
        return

    # Check $ref
    ref = node.get("$ref")
    if ref is not None:
        if not isinstance(ref, str):
            raise McpSchemaError(
                f"MCP input_schema contains a non-string $ref value ({ref!r}). "
                "Only string $ref values are permitted."
            )
        ref_total[0] += 1
        if ref_total[0] > MAX_REF_COUNT:
            raise McpSchemaError(
                f"MCP input_schema contains more than {MAX_REF_COUNT} $ref occurrences. "
                "This may indicate a generated or adversarial schema."
            )
        if ref in ref_seen:
            raise McpSchemaError(
                f"MCP input_schema contains a repeated $ref {ref!r}. "
                "Repeated $ref values can indicate a cycle and are not permitted."
            )
        ref_seen.add(ref)

    # Single child keys
    for key in _SINGLE_CHILD_KEYS:
        child = node.get(key)
        if child is not None:
            _walk(child, depth + 1, ref_seen, ref_total)

    # List child keys
    for key in _LIST_CHILD_KEYS:
        children = node.get(key)
        if isinstance(children, list):
            for child in children:
                _walk(child, depth + 1, ref_seen, ref_total)

    # Map child keys
    for key in _MAP_CHILD_KEYS:
        mapping = node.get(key)
        if isinstance(mapping, dict):
            for child in mapping.values():
                _walk(child, depth + 1, ref_seen, ref_total)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def validate_mcp_schema(schema: Any) -> dict[str, Any]:
    """Validate an MCP-discovered ``input_schema`` and return it unchanged.

    Checks:
    1. Size — serialised JSON must be at most :data:`MAX_SCHEMA_SIZE` chars.
    2. Root type — must be a ``dict`` (JSON object).
    3. Depth — tree traversal must not exceed :data:`MAX_SCHEMA_DEPTH`.
    4. ``$ref`` count / uniqueness — total ``$ref`` occurrences ≤ :data:`MAX_REF_COUNT`;
       no repeated ``$ref`` string (cycle proxy).

    Args:
        schema: The raw ``input_schema`` value from an MCP tool description.

    Returns:
        The schema ``dict`` unchanged (allows ``schema = validate_mcp_schema(schema)``).

    Raises:
        McpSchemaError: if any check fails.  Always raises on error — never silently
            returns a modified or empty schema.
    """
    # Fast-path: guard against non-JSON-serialisable objects (e.g. pydantic models
    # accidentally passed).  We convert to JSON to both size-check and canonicalise.
    try:
        serialised = json.dumps(schema, separators=(",", ":"))
    except (TypeError, ValueError, OverflowError) as exc:
        raise McpSchemaError(
            f"MCP input_schema is not JSON-serialisable: {exc}. "
            "The schema cannot be registered."
        ) from exc

    # 1. Size check.
    if len(serialised) > MAX_SCHEMA_SIZE:
        raise McpSchemaError(
            f"MCP input_schema is {len(serialised):,} characters, which exceeds the "
            f"limit of {MAX_SCHEMA_SIZE:,} characters. "
            "Register a smaller schema or contact the MCP server author."
        )

    # 2. Root type check.
    if not isinstance(schema, dict):
        raise McpSchemaError(
            f"MCP input_schema root must be a JSON object (dict), got {type(schema).__name__!r}. "
            "MCP tool schemas must describe an object of named parameters."
        )

    # 3 + 4. Depth and $ref checks via tree walk.
    try:
        _walk(schema, depth=0, ref_seen=set(), ref_total=[0])
    except McpSchemaError:
        raise
    except Exception as exc:  # defensive: never let traversal crash the caller
        raise McpSchemaError(
            f"MCP input_schema traversal raised an unexpected error: {exc}. "
            "The schema cannot be registered."
        ) from exc

    return schema
