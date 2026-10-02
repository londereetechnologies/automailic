from __future__ import annotations

import asyncio
import base64

from automailic.conversation_manager import ConversationManager
from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MessageRecord,
    Tenant,
    User,
)
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import RuleDefinition, RuleEffects, RuleMatchConditions, RulesEngine
from automailic.tool_framework import ToolCategory, ToolDefinition, ToolInvocationStatus, ToolRegistry, ToolSource


def seed_conversation(driver: SQLitePersistenceDriver) -> str:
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
    conversation = ConversationRecord(
        id="conv_a",
        tenant_id="tenant_a",
        mailbox_id="mailbox_a",
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.AUTOMATED,
        root_message_id="root@example.com",
        subject="Hello",
        active_tools=["tool.*"],
    )
    driver.upsert_conversation(conversation)
    return conversation.id


# 1x1 transparent PNG.
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_TINY_PNG_DATA_URL = f"data:image/png;base64,{_TINY_PNG_B64}"


def _register_image_tool(registry, *, payload) -> None:
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_view",
            tenant_id="tenant_a",
            name="tool.view",
            description="Return an image",
            source=ToolSource.BUILTIN,
            category=ToolCategory.CUSTOM,
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        executor=lambda args, ctx: payload,
    ))


def test_image_result_is_compacted_in_event_and_carried_for_model(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    _register_image_tool(
        registry,
        payload={"filename": "scan.png", "mode": "image", "data_url": _TINY_PNG_DATA_URL},
    )

    outcome = asyncio.run(registry.invoke_tool(conversation_id, "run_1", "tool.view", {}))

    assert outcome.status == ToolInvocationStatus.COMPLETED
    # The base64 is pulled out for the model...
    assert outcome.model_image_data_urls == [_TINY_PNG_DATA_URL]
    # ...and replaced with a compact marker in the stored/result data.
    assert "base64" not in outcome.result.data["data_url"]
    assert outcome.result.data["data_url"].startswith("<image image/png")
    # The event log must not carry the base64 blob.
    events = asyncio.run(manager.get_events("tenant_a", conversation_id))
    completed = [event for event in events if event.type == EventType.TOOL_CALL_COMPLETED][0]
    assert _TINY_PNG_B64 not in str(completed.payload.model_dump())


def test_executor_returns_tool_return_with_binary_image(tmp_path) -> None:
    from pydantic_ai import BinaryContent
    from pydantic_ai.messages import ToolReturn

    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    _register_image_tool(
        registry,
        payload={"filename": "scan.png", "mode": "image", "data_url": _TINY_PNG_DATA_URL},
    )

    tools = asyncio.run(registry.build_pydantic_ai_tools("tenant_a", conversation_id, "run_1"))
    view_tool = [tool for tool in tools if tool.name == "tool_view" or tool.name == "tool.view"][0]
    returned = asyncio.run(view_tool.function())

    assert isinstance(returned, ToolReturn)
    assert "base64" not in returned.return_value["data_url"]
    assert len(returned.content) == 1
    assert isinstance(returned.content[0], BinaryContent)
    assert returned.content[0].media_type == "image/png"
    assert returned.content[0].data == base64.b64decode(_TINY_PNG_B64)


def test_tool_that_goes_unavailable_mid_run_returns_an_error_instead_of_aborting(tmp_path) -> None:
    # The model was handed the schema, then the tool dropped out (its hosted MCP server now
    # needs sign-in, say): the call must come back as a model-visible error, not kill the run.
    from automailic.tool_framework import ToolHealth

    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    _register_image_tool(registry, payload={"ok": True})
    tools = asyncio.run(registry.build_pydantic_ai_tools("tenant_a", conversation_id, "run_1"))
    view_tool = [tool for tool in tools if tool.name in ("tool_view", "tool.view")][0]

    definition = registry.get_tool("tenant_a", "tool.view")
    asyncio.run(registry.register_tool(definition.model_copy(update={"health": ToolHealth.UNAVAILABLE}), persist=False))
    returned = asyncio.run(view_tool.function())

    assert returned["error_code"] == "ToolUnavailable"
    assert returned["retryable"] is False
    assert "tool.view" in returned["error"]


def test_text_only_result_returns_plain_data_not_tool_return(tmp_path) -> None:
    from pydantic_ai.messages import ToolReturn

    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_echo",
            tenant_id="tenant_a",
            name="tool.echo",
            description="Echo",
            source=ToolSource.BUILTIN,
            category=ToolCategory.CUSTOM,
            parameters={"type": "object", "properties": {"text": {"type": "string"}}, "additionalProperties": False},
        ),
        executor=lambda args, ctx: {"echo": args.get("text", "")},
    ))

    tools = asyncio.run(registry.build_pydantic_ai_tools("tenant_a", conversation_id, "run_1"))
    echo_tool = [tool for tool in tools if tool.name in {"tool_echo", "tool.echo"}][0]
    returned = asyncio.run(echo_tool.function(text="hi"))

    assert not isinstance(returned, ToolReturn)
    assert returned == {"echo": "hi"}


def test_tool_invocation_lifecycle_and_argument_validation(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_echo",
            tenant_id="tenant_a",
            name="tool.echo",
            description="Echo input",
            source=ToolSource.BUILTIN,
            category=ToolCategory.CUSTOM,
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        ),
        executor=lambda args, ctx: {"echo": args["text"]},
    ))

    outcome = asyncio.run(registry.invoke_tool(conversation_id, "run_1", "tool.echo", {"text": "hello"}))

    assert outcome.status == ToolInvocationStatus.COMPLETED
    assert outcome.result.data == {"echo": "hello"}
    event_types = [event.type for event in asyncio.run(manager.get_events("tenant_a", conversation_id))]
    assert EventType.TOOL_CALL_STARTED in event_types
    assert EventType.TOOL_CALL_COMPLETED in event_types


def test_tool_context_exposes_inbound_email_object(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    driver.upsert_message(
        MessageRecord(
            tenant_id="tenant_a",
            message_id="root@example.com",
            conversation_id=conversation_id,
            mailbox_id="mailbox_a",
            subject="Need a quote",
            from_address="vip@client.com",
            to=["ops@example.com"],
        )
    )
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    seen: dict[str, object] = {}

    def executor(args, ctx):
        seen["email"] = ctx.metadata.get("email")
        return {"ok": True}

    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_peek",
            tenant_id="tenant_a",
            name="tool.peek",
            description="Peek at the email object",
            source=ToolSource.CUSTOM,
            category=ToolCategory.CUSTOM,
        ),
        executor=executor,
    ))

    asyncio.run(registry.invoke_tool(conversation_id, "run_1", "tool.peek", {}))

    assert seen["email"]["from_address"] == "vip@client.com"
    assert seen["email"]["subject"] == "Need a quote"


def test_tool_approval_block_and_resume(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_send",
            tenant_id="tenant_a",
            name="tool.send",
            description="Send message",
            source=ToolSource.BUILTIN,
            category=ToolCategory.EMAIL_ACTIONS,
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            side_effects=True,
        ),
        executor=lambda args, ctx: {"sent": args.get("text")},
    ))

    blocked = asyncio.run(registry.invoke_tool(conversation_id, "run_1", "tool.send", {"text": "hello"}))
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    asyncio.run(manager.append_event(
        "tenant_a",
        conversation_id,
        create_event(
            conversation_id,
            EventType.APPROVAL_GRANTED,
            EventSource(kind="user", identity="user_a"),
            ApprovalGrantedPayload(request_id=blocked.approval_request_id or "req", granted_by="user_a"),
        ),
    ))

    resumed = asyncio.run(registry.invoke_tool(
        conversation_id,
        "run_1",
        "tool.send",
        {"text": "hello"},
        approval_request_id=blocked.approval_request_id,
        call_id=blocked.call_id,
    ))

    assert resumed.status == ToolInvocationStatus.COMPLETED
    event_types = [event.type for event in asyncio.run(manager.get_events("tenant_a", conversation_id))]
    assert EventType.TOOL_CALL_BLOCKED in event_types
    assert EventType.APPROVAL_REQUESTED in event_types
    assert EventType.TOOL_CALL_COMPLETED in event_types


def test_rule_defaults_fill_tool_arguments_and_context(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    rules = RulesEngine(async_driver)
    asyncio.run(rules.create_rule(
        RuleDefinition(
            id="rule_defaults",
            tenant_id="tenant_a",
            name="Default echo args",
            match=RuleMatchConditions(subject="Hello"),
            effects=RuleEffects(
                tool_argument_defaults={"tool.echo": {"text": "default text"}},
                tool_context_overlays={"tool.echo": {"mailbox_tier": "vip"}},
            ),
        )
    ))
    manager = ConversationManager(async_driver, rules_engine=rules)
    registry = ToolRegistry(async_driver, manager, rules_engine=rules)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_echo",
            tenant_id="tenant_a",
            name="tool.echo",
            description="Echo input",
            source=ToolSource.BUILTIN,
            category=ToolCategory.CUSTOM,
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        ),
        executor=lambda args, ctx: {
            "echo": args["text"],
            "tier": ctx.metadata["rule_context_overlays"]["mailbox_tier"],
        },
    ))

    outcome = asyncio.run(registry.invoke_tool(conversation_id, "run_1", "tool.echo", {}))

    assert outcome.status == ToolInvocationStatus.COMPLETED
    assert outcome.arguments == {"text": "default text"}
    assert outcome.result.data == {"echo": "default text", "tier": "vip"}
    started_event = next(
        event for event in asyncio.run(manager.get_events("tenant_a", conversation_id))
        if event.type == EventType.TOOL_CALL_STARTED
    )
    assert started_event.metadata == {
        "rule_argument_defaults": {"text": "default text"},
        "rule_context_overlays": {"mailbox_tier": "vip"},
    }


def test_provider_safe_tool_name_sanitizes_dotted_names_and_disambiguates() -> None:
    import re as _re

    from automailic.tool_framework import _provider_safe_tool_name

    pattern = _re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
    used: set[str] = set()

    first = _provider_safe_tool_name("email.reply", used)
    assert first == "email_reply"
    assert pattern.match(first)
    used.add(first)

    # A different dotted name that sanitizes to the same alias must be disambiguated.
    second = _provider_safe_tool_name("email_reply", used)
    assert second != first
    assert pattern.match(second)

    # Other disallowed characters (spaces, colons) are also replaced.
    assert pattern.match(_provider_safe_tool_name("auto.classify:v2 beta", set()))


def test_build_pydantic_ai_tools_does_not_use_native_deferral(tmp_path) -> None:
    """Regression: approval-required tools must NOT set pydantic-ai's native
    `requires_approval` (which would defer the call and demand a
    DeferredToolRequests output type). Automailic runs its own approval flow."""
    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_send",
            tenant_id="tenant_a",
            name="tool.send",
            description="Send message",
            source=ToolSource.BUILTIN,
            category=ToolCategory.EMAIL_ACTIONS,
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            side_effects=True,  # -> default_requires_approval True
        ),
        executor=lambda args, ctx: {"sent": args.get("text")},
    ))

    tools = asyncio.run(registry.build_pydantic_ai_tools("tenant_a", conversation_id, "run_1"))
    assert tools, "expected at least one built tool"
    assert all(getattr(tool, "requires_approval", False) is False for tool in tools)


def test_arguments_are_repaired_extras_ignored_and_types_coerced(tmp_path) -> None:
    """Lenient validation: unknown fields are dropped (not hard-failed) and obvious
    type mismatches are coerced, so a near-miss from the model still runs."""
    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_cfg",
            tenant_id="tenant_a",
            name="tool.cfg",
            description="Configure",
            source=ToolSource.BUILTIN,
            category=ToolCategory.CUSTOM,
            parameters={
                "type": "object",
                "properties": {"port": {"type": "integer"}, "hosts": {"type": "array"}},
                "required": ["port"],
                "additionalProperties": False,
            },
        ),
        executor=lambda args, ctx: {"received": args},
    ))

    outcome = asyncio.run(registry.invoke_tool(
        conversation_id,
        "run_1",
        "tool.cfg",
        {"port": "993", "hosts": "imap.host", "driver": "imap_smtp"},  # str port, scalar hosts, extra key
    ))

    assert outcome.status == ToolInvocationStatus.COMPLETED
    received = outcome.result.data["received"]
    assert received["port"] == 993  # coerced "993" -> 993
    assert received["hosts"] == ["imap.host"]  # scalar -> array
    assert "driver" not in received  # unknown field dropped, not a hard failure


def test_missing_required_argument_still_fails(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_req",
            tenant_id="tenant_a",
            name="tool.req",
            description="Requires field",
            source=ToolSource.BUILTIN,
            category=ToolCategory.CUSTOM,
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        executor=lambda args, ctx: {"ok": True},
    ))

    outcome = asyncio.run(registry.invoke_tool(conversation_id, "run_1", "tool.req", {"other": "x"}))
    assert outcome.status == ToolInvocationStatus.FAILED
    assert "required" in (outcome.result.message or "")


def test_typed_tool_advertises_strict_schema_and_validates_leniently(tmp_path) -> None:
    """WS-T0: a tool defined by a Pydantic input model advertises a strict schema
    (additionalProperties:false + descriptions) but validates leniently (ignore
    extras, coerce types); missing required still fails."""
    from pydantic import Field

    from automailic.tool_schema import ToolInput

    class ConnectInput(ToolInput):
        host: str = Field(description="IMAP host")
        port: int = Field(description="IMAP port")

    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    definition = asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_connect",
            tenant_id="tenant_a",
            name="tool.connect",
            description="Connect",
            source=ToolSource.BUILTIN,
            category=ToolCategory.CUSTOM,
        ),
        executor=lambda args, ctx: {"got": args},
        input_model=ConnectInput,
    ))

    # Advertised schema is generated from the model and is strict + documented.
    assert definition.parameters["additionalProperties"] is False
    assert definition.parameters["properties"]["host"]["description"] == "IMAP host"
    assert set(definition.parameters["required"]) == {"host", "port"}

    # Lenient validation: extra dropped, "993" coerced to int.
    outcome = asyncio.run(registry.invoke_tool(
        conversation_id, "run_1", "tool.connect", {"host": "imap.x", "port": "993", "extra": "drop"}
    ))
    assert outcome.status == ToolInvocationStatus.COMPLETED
    assert outcome.result.data["got"] == {"host": "imap.x", "port": 993}

    # Missing required field still fails (model self-corrects on retry).
    missing = asyncio.run(registry.invoke_tool(conversation_id, "run_1", "tool.connect", {"host": "imap.x"}))
    assert missing.status == ToolInvocationStatus.FAILED


def test_plain_dict_results_with_envelope_like_keys_pass_through(tmp_path) -> None:
    """Regression: a result dict that merely *uses* ToolResult key names ("message",
    "data", "success", "error_code") is plain data — it must not be parsed as a ToolResult
    envelope (extra="forbid" used to raise and fail the call)."""
    from automailic.tool_framework import TOOL_RESULT_ENVELOPE_MARKER, ToolResult

    driver = SQLitePersistenceDriver(tmp_path / "tools.db")
    conversation_id = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    registry = ToolRegistry(async_driver, ConversationManager(async_driver))
    payloads = [
        {"message": "hi"},
        {"data": [1, 2], "count": 2},
        {"success": True, "message": "archived 3"},
        {"success": False, "error_code": "E1", "detail": "x"},
    ]
    for index, payload in enumerate(payloads):
        asyncio.run(registry.register_tool(
            ToolDefinition(
                id=f"tool_plain_{index}",
                tenant_id="tenant_a",
                name=f"tool.plain{index}",
                description="Plain dict result",
                source=ToolSource.BUILTIN,
                category=ToolCategory.CUSTOM,
                parameters={"type": "object", "properties": {}},
            ),
            executor=lambda args, ctx, payload=payload: payload,
        ))
        outcome = asyncio.run(registry.invoke_tool(conversation_id, "run_1", f"tool.plain{index}", {}))
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
        assert outcome.result.data == payload

    # Genuine envelopes are still honoured: a ToolResult, a marked dict, or a full dump.
    assert registry._normalize_result(ToolResult(success=True, data=1)).data == 1
    marked = registry._normalize_result({TOOL_RESULT_ENVELOPE_MARKER: True, "success": True, "data": {"x": 1}})
    assert marked.data == {"x": 1}
    dumped = registry._normalize_result(ToolResult(success=True, data=[3], message="m").model_dump())
    assert dumped.data == [3] and dumped.message == "m"
