"""WS-D: strict-schema contract tests for the Agentic Inbox Search tools.

These validate that the advertised JSON Schemas of ``search.query`` and
``search.reveal`` match ``docs/agentic-search.md`` §4.2 — required keys, types,
strictness (``additionalProperties: false``), and the approval expectation on
``search.reveal`` (``side_effects=true``).

The implementation (``automailic.search_tools``) is built by WS-A on a sibling
branch and is not present in this worktree yet. Tests that need the real module
are guarded with ``importorskip`` so this file is green standalone and the
assertions activate automatically once WS-A is integrated.

Where the schema can be asserted against the *frozen contract* without the
implementation, we do so directly (the contract shape itself is the artifact
under test). Those checks are also routed through the implementation so they
fail loudly if WS-A drifts from the spec.
"""

from __future__ import annotations

import pytest

# The strict-schema machinery itself lives in tool_schema.py and IS present here,
# so we can exercise the strictifier against the documented contract shape even
# before WS-A lands.
from automailic.tool_schema import strict_json_schema
from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Frozen-contract reference shapes (docs/agentic-search.md §4.2).
#
# These mirror the documented input contracts. They are NOT the production
# models (those are WS-A's). They let us assert that strictification produces
# the advertised contract the model will see, and they serve as the spec the
# live tests below compare the real schemas against.
# ---------------------------------------------------------------------------


class _RefSearchQueryInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str | None = None
    semantic: str | None = None
    tags: list[str] = Field(default_factory=list)
    mailbox_ids: list[str] = Field(default_factory=list)
    folders: list[str] = Field(default_factory=list)
    since: str | None = None
    until: str | None = None
    awaiting_approval: bool | None = None
    pending_tool: str | None = None
    scope_to_origin: bool = False
    limit: int = 50


class _RefSearchRevealInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    agent_message_id: str
    reason: str


# The documented field inventory, per §4.2.
QUERY_FIELDS = {
    "text",
    "semantic",
    "tags",
    "mailbox_ids",
    "folders",
    "since",
    "until",
    "awaiting_approval",
    "pending_tool",
    "scope_to_origin",
    "limit",
}

QUERY_OUTPUT_RESULT_FIELDS = {
    "agent_message_id",
    "conversation_id",
    "mailbox_id",
    "subject",
    "snippet",
    "from",
    "date",
    "tags",
    "pending_tool",
    "score",
}

REVEAL_FIELDS = {"agent_message_id", "reason"}


# ---------------------------------------------------------------------------
# Contract-shape tests against the reference models. These are LIVE (no skip):
# they assert that the strictifier yields the advertised contract the spec
# requires, independent of WS-A.
# ---------------------------------------------------------------------------


def test_reference_query_schema_is_strict_and_complete() -> None:
    schema = strict_json_schema(_RefSearchQueryInput)
    assert schema["type"] == "object"
    # Advertised contract must lock the field set.
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == QUERY_FIELDS


def test_reference_reveal_schema_is_strict_and_requires_both_fields() -> None:
    schema = strict_json_schema(_RefSearchRevealInput)
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == REVEAL_FIELDS
    # Both reveal inputs are documented as required (no defaults in §4.2).
    assert set(schema.get("required", [])) == REVEAL_FIELDS


def test_strictifier_recurses_into_nested_objects() -> None:
    # The query output nests result objects; ensure additionalProperties is
    # stamped at every object level so the advertised contract is fully strict.
    class _Nested(BaseModel):
        inner: _RefSearchRevealInput

    schema = strict_json_schema(_Nested)
    assert schema["additionalProperties"] is False
    defs = schema.get("$defs", {})
    assert any(d.get("additionalProperties") is False for d in defs.values())


# ---------------------------------------------------------------------------
# Live tests against the real implementation (WS-A). Skipped until integrated.
# ---------------------------------------------------------------------------


def _load_search_tools():
    return pytest.importorskip(
        "automailic.search_tools",
        reason="WS-A search_tools not present in this worktree yet",
    )


def _build_registered_definitions():
    """Register the search tools against an in-memory stack and return the
    ToolDefinitions keyed by name. Skips if WS-A (or its contract surface) is
    absent or shaped differently than the frozen contract."""
    search_tools = _load_search_tools()

    register = getattr(search_tools, "register_search_tools", None)
    service_cls = getattr(search_tools, "SearchService", None)
    if register is None or service_cls is None:
        pytest.skip("search_tools missing register_search_tools/SearchService contract")

    import asyncio

    from automailic.conversation_manager import ConversationManager
    from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
    from automailic.tool_framework import ToolRegistry

    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp()) / "search_schema.db"
    driver = SQLitePersistenceDriver(tmp)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)

    service = service_cls(async_driver, manager)

    async def _go():
        defns = await register(registry, "tenant_a", service)
        return {d.name: d for d in defns}

    return asyncio.run(_go())


def test_live_query_schema_matches_contract() -> None:
    defns = _build_registered_definitions()
    assert "search.query" in defns, "search.query must be registered"
    schema = defns["search.query"].parameters
    assert schema.get("type") == "object"
    assert schema.get("additionalProperties") is False
    assert QUERY_FIELDS <= set(schema.get("properties", {})), (
        "search.query must advertise every documented filter field"
    )


def test_live_reveal_schema_and_approval_gating() -> None:
    defns = _build_registered_definitions()
    assert "search.reveal" in defns, "search.reveal must be registered"
    reveal = defns["search.reveal"]
    schema = reveal.parameters
    assert schema.get("additionalProperties") is False
    assert REVEAL_FIELDS <= set(schema.get("properties", {}))
    # D4 / US-AIS-F03: reveal is approval-gated by side_effects.
    assert reveal.side_effects is True, "search.reveal must set side_effects=True"
    assert reveal.default_requires_approval is True
    # Single-user per approval-authorization: no standing permission required.
    assert reveal.required_permission is None


def test_live_query_is_read_only() -> None:
    # US-AIS-F01 / guardrail: query never mutates, so it is not approval-gated.
    defns = _build_registered_definitions()
    query = defns["search.query"]
    assert query.side_effects is False
    assert query.default_requires_approval is False
