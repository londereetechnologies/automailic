"""Integration tests for the automailic tooling re-platform.

Covers: MCP graceful failure, skills.import from a folder path, progressive
disclosure for a custom gated tool, skill catalog prompt rendering, and typed
input_model validation on a custom tool.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from automailic.prompt_assembly import PromptAssembler
from automailic.setup_tools import SkillDefinition
from automailic.tool_framework import (
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolHealth,
    ToolInvocationStatus,
    ToolSource,
)
from automailic.tool_schema import ToolInput

from tests.support_setup_runtime import seed_setup_runtime


# ---------------------------------------------------------------------------
# Test 1 — MCP refresh failure is graceful
# ---------------------------------------------------------------------------


def test_mcp_refresh_failure_returns_connected_false_without_raising(
    tmp_path, monkeypatch
) -> None:
    """Monkeypatch list_mcp_tools (called inside _discover_mcp_tools) to raise
    MCPConnectionError.  refresh_mcp_server must return connected=False, not raise.
    """
    import automailic.mcp_runtime as mcp
    from automailic.mcp_runtime import MCPConnectionError

    runtime, _fake_driver, conversation_id = seed_setup_runtime(tmp_path)

    # Register an MCP server manifest so refresh_mcp_server has something to load.
    from tests.support_setup_runtime import invoke_with_approval
    import asyncio as _asyncio
    _asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test"))

    invoke_with_approval(
        runtime,
        conversation_id,
        "run_1",
        "tools.register",
        {
            "manifest": {
                "type": "mcp_server",
                "server": {
                    "id": "broken_crm",
                    "name": "Broken CRM",
                    "transport": "stdio",
                    "command": "nonexistent-mcp-command",
                },
            }
        },
    )

    # build_mcp_server must not crash — make it return a dummy object.
    monkeypatch.setattr(mcp, "build_mcp_server", lambda manifest, *, secret_resolver: object())

    # list_mcp_tools raises MCPConnectionError — simulates a transport failure.
    async def fail_list(server):
        raise MCPConnectionError("simulated transport failure")

    monkeypatch.setattr(mcp, "list_mcp_tools", fail_list)

    # Should not raise; should return connected=False with a descriptive message.
    result = asyncio.run(
        runtime.setup_service.refresh_mcp_server("tenant_a", "broken_crm", actor="test")
    )

    assert result["connected"] is False or not result["connected"]
    assert result["server_id"] == "broken_crm"
    assert isinstance(result.get("message"), str)
    assert len(result.get("tool_ids", [])) == 0


# ---------------------------------------------------------------------------
# Test 2 — skills.import from a folder path captures refs/
# ---------------------------------------------------------------------------


def test_import_skill_from_folder_captures_refs_resources(tmp_path) -> None:
    """Create a temp dir with SKILL.md + refs/note.md, import via path.

    Asserts activates is first-class and refs/note.md is stored in
    SkillDefinition.metadata["resources"].
    """
    runtime, _fake_driver, _conversation_id = seed_setup_runtime(tmp_path)

    # Build the SKILL.md directory structure.
    skill_dir = tmp_path / "my_skill"
    skill_dir.mkdir()
    skill_md = (
        "---\n"
        "name: CRM Ops\n"
        "description: Runs CRM operations.\n"
        "activates:\n"
        "  - crm.*\n"
        "---\n"
        "When a contact emails, look them up in CRM and enrich the thread.\n"
    )
    (skill_dir / "SKILL.md").write_text(skill_md)
    refs_dir = skill_dir / "refs"
    refs_dir.mkdir()
    (refs_dir / "note.md").write_text("# Reference note\nSome detail here.")

    summary = asyncio.run(
        runtime.setup_service.import_skill(
            "tenant_a", path=str(skill_dir), actor="test"
        )
    )

    assert summary["name"] == "CRM Ops"

    skill = asyncio.run(runtime.setup_service.get_skill("tenant_a", summary["skill_id"]))
    assert skill.activates == ["crm.*"]

    resources = skill.metadata.get("resources", [])
    assert any("note.md" in r for r in resources), (
        f"refs/note.md should be in metadata['resources'], got: {resources}"
    )


# ---------------------------------------------------------------------------
# Test 3 — Progressive disclosure for a custom skill-gated tool
# ---------------------------------------------------------------------------


def test_progressive_disclosure_custom_gated_tool(tmp_path) -> None:
    """Register a tool tagged SKILL_GATED_TAG + HEALTHY.

    On a non-privileged conversation it must be absent from
    get_tools_for_conversation; after registering a skill whose activates
    matches it and calling activate_skill, it must be present.
    """
    runtime, _fake_driver, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)

    asyncio.run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id="custom_ticket_create",
                tenant_id="tenant_a",
                name="tickets.create",
                description="Create a support ticket",
                source=ToolSource.CUSTOM,
                category=ToolCategory.CUSTOM,
                tags=[SKILL_GATED_TAG],
                health=ToolHealth.HEALTHY,
            ),
            executor=lambda args, ctx: {"ticket_id": "t-1"},
            persist=False,
        )
    )

    def advertised_names() -> set[str]:
        tools = asyncio.run(
            runtime.tool_registry.get_tools_for_conversation("tenant_a", conversation_id)
        )
        return {t.name for t in tools}

    # Before skill activation the gated tool must be hidden.
    assert "tickets.create" not in advertised_names()

    # Register a skill whose activates glob matches the tool name.
    asyncio.run(
        runtime.setup_service.register_skill(
            "tenant_a",
            SkillDefinition(
                id="support-skill",
                tenant_id="tenant_a",
                name="Support Skill",
                instructions="Create tickets when a user reports an issue.",
                activates=["tickets.*"],
            ),
            actor="test",
        )
    )
    asyncio.run(
        runtime.setup_service.activate_skill(
            "tenant_a", conversation_id, "support-skill", actor="test"
        )
    )

    # After activation the tool must be advertised.
    assert "tickets.create" in advertised_names()


# ---------------------------------------------------------------------------
# Test 4 — Skill catalog presence/absence in assembled prompt
# ---------------------------------------------------------------------------


def test_skill_catalog_present_and_absent_in_prompt(tmp_path) -> None:
    """PromptAssembler.assemble should include a Skill Catalog section when
    skill_catalog is provided and omit it when skill_catalog=None."""
    from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox, Tenant, User
    from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence

    driver = SQLitePersistenceDriver(tmp_path / "prompt_catalog.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="imap",
            address="user@example.com",
        )
    )
    driver.upsert_conversation(
        ConversationRecord(
            id="conv_catalog",
            tenant_id="tenant_a",
            mailbox_id="mailbox_a",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.ASSISTED,
            root_message_id="root-catalog",
            subject="Catalog test",
            participants=[],
        )
    )

    async_driver = ensure_async_persistence(driver)
    assembler = PromptAssembler(async_driver)

    catalog = [
        {"skill_id": "skill.crm", "name": "CRM Ops", "description": "Look up contacts"},
        {"skill_id": "skill.billing", "name": "Billing", "description": "Handle invoices"},
    ]

    # With catalog — section must appear.
    result_with = asyncio.run(
        assembler.assemble("tenant_a", "conv_catalog", skill_catalog=catalog)
    )
    assert "Skill Catalog" in result_with.system_prompt
    assert "skill.crm: CRM Ops" in result_with.system_prompt
    assert "skill.billing: Billing" in result_with.system_prompt

    # Without catalog — section must be absent.
    result_without = asyncio.run(
        assembler.assemble("tenant_a", "conv_catalog", skill_catalog=None)
    )
    assert "Skill Catalog" not in result_without.system_prompt


# ---------------------------------------------------------------------------
# Test 5 — Typed input_model validation (custom tool with ToolInput subclass)
# ---------------------------------------------------------------------------


def test_typed_input_model_validation_missing_required_and_extra_ignored(
    tmp_path,
) -> None:
    """Register a custom tool with an input_model that has a required field.

    a) Invoking with the required field missing → ToolInvocationStatus.FAILED,
       error message mentions the missing field.
    b) Invoking with the required field + an extra unknown field → validation
       passes (extra ignored), status COMPLETED.
    """
    from pydantic import Field as PydanticField

    runtime, _fake_driver, conversation_id = seed_setup_runtime(tmp_path)

    class GreetInput(ToolInput):
        name: str = PydanticField(description="The name to greet.")

    tool_def = ToolDefinition(
        id="test_greet",
        tenant_id="tenant_a",
        name="test.greet",
        description="Return a greeting",
        source=ToolSource.CUSTOM,
        category=ToolCategory.CUSTOM,
        health=ToolHealth.HEALTHY,
    )

    asyncio.run(
        runtime.tool_registry.register_tool(
            tool_def,
            executor=lambda args, ctx: {"greeting": f"Hello {args['name']}"},
            input_model=GreetInput,
            persist=False,
        )
    )

    # Case a: missing required field 'name' → FAILED outcome.
    outcome_missing = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_v1", "test.greet", {}
        )
    )
    assert outcome_missing.status == ToolInvocationStatus.FAILED
    error_msg = outcome_missing.result.message or ""
    assert "name" in error_msg.lower(), (
        f"Expected 'name' in error message, got: {error_msg!r}"
    )

    # Case b: required field present + extra unknown field → COMPLETED (extra ignored).
    outcome_extra = asyncio.run(
        runtime.tool_registry.invoke_tool(
            conversation_id,
            "run_v2",
            "test.greet",
            {"name": "Alice", "unknown_extra_field": "should be ignored"},
        )
    )
    assert outcome_extra.status == ToolInvocationStatus.COMPLETED
    assert outcome_extra.result.data["greeting"] == "Hello Alice"


# ---------------------------------------------------------------------------
# Test 6 — WS-T6: built-in skill bundles gate secondary built-ins (additively)
# ---------------------------------------------------------------------------


def test_builtin_artifacts_skill_gates_artifact_tools_additively(tmp_path) -> None:
    """The artifacts built-in skill is registered at bootstrap; artifact tools are
    hidden on a non-privileged conversation until it's activated, and activation is
    additive (the core tool surface is preserved, not replaced)."""
    runtime, _fake_driver, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)

    skills = asyncio.run(runtime.setup_service.list_skills("tenant_a"))
    assert "builtin.artifacts" in {s.id for s in skills}

    def advertised() -> set[str]:
        tools = asyncio.run(
            runtime.tool_registry.get_tools_for_conversation("tenant_a", conversation_id)
        )
        return {t.name for t in tools}

    core = advertised()
    assert "artifact.capture" not in core  # gated, not yet activated

    asyncio.run(
        runtime.setup_service.activate_skill(
            "tenant_a", conversation_id, "builtin.artifacts", actor="test"
        )
    )

    after = advertised()
    assert "artifact.capture" in after  # unlocked by activation
    assert core <= after  # additive: nothing from the core surface was dropped
