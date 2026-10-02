from __future__ import annotations

import asyncio

from automailic.artifacts import ArtifactManager
from automailic.conversation_manager import ConversationManager
from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    Tenant,
    User,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.tool_framework import ToolCategory, ToolDefinition, ToolRegistry, ToolSource


def _seed(driver: SQLitePersistenceDriver) -> str:
    driver.upsert_tenant(Tenant(id="t", name="T"))
    driver.upsert_user(User(id="u", tenant_id="t", email="u@e.com"))
    driver.upsert_mailbox(Mailbox(id="m", tenant_id="t", user_id="u", provider="imap", address="u@e.com"))
    driver.upsert_conversation(
        ConversationRecord(
            id="c",
            tenant_id="t",
            mailbox_id="m",
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.AUTOMATED,
            root_message_id="r@e.com",
            subject="Quote",
            active_tools=[],
        )
    )
    return "c"


def test_artifact_versioning_and_rerun(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "artifacts.db")
    conversation_id = _seed(driver)
    async_driver = ensure_async_persistence(driver)
    conversation_manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, conversation_manager)
    manager = ArtifactManager(async_driver, tool_registry=registry)

    v1 = asyncio.run(manager.capture(
        "t", conversation_id, lineage="quote_doc", content={"template": "generic"},
        provenance={"tool_name": "docs.make", "template": "generic"},
    ))
    assert v1.version == 1
    assert v1.state == "current"

    v2 = asyncio.run(manager.capture(
        "t", conversation_id, lineage="quote_doc", content={"template": "disney"},
        provenance={"tool_name": "docs.make", "template": "disney"},
    ))
    assert v2.version == 2
    assert v2.metadata["supersedes"] == v1.id
    # The prior version is superseded, not erased.
    assert asyncio.run(async_driver.get_artifact("t", v1.id)).state == "superseded"

    versions = asyncio.run(manager.list_versions("t", conversation_id, "quote_doc"))
    assert [item.version for item in versions] == [1, 2]
    assert asyncio.run(manager.current("t", conversation_id, "quote_doc")).id == v2.id

    # Re-run the producing tool with revised inputs → a superseding version 3.
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="docs_make",
            tenant_id="t",
            name="docs.make",
            description="Make a document",
            source=ToolSource.CUSTOM,
            category=ToolCategory.CUSTOM,
            parameters={"type": "object", "properties": {"template": {"type": "string"}}},
        ),
        executor=lambda args, ctx: {"template": args.get("template"), "rendered": True},
    ))
    result = asyncio.run(manager.rerun(
        "t", conversation_id, "run_x", lineage="quote_doc", tool_name="docs.make",
        arguments={"template": "resort"},
    ))
    assert result["version"] == 3
    assert result["supersedes"] == v2.id

    v3 = asyncio.run(async_driver.get_artifact("t", result["artifact_id"]))
    assert v3.content["result"] == {"template": "resort", "rendered": True}
    assert v3.metadata["provenance"]["tool_name"] == "docs.make"
    assert v3.metadata["provenance"]["arguments"] == {"template": "resort"}
