"""Tool calls a model makes side by side in one turn, and calls cut off mid-flight.

A call that ends the turn early (skills.activate reloading the toolset, a call that waits for
approval) used to make pydantic-ai cancel the calls running beside it: their work was lost and
their timeline cards stayed "running" forever (seen live: an email.list_folders card stuck on
"running · taking a while" next to a skills.activate). A call cancelled for any other reason
(Stop, shutdown) must still record how it ended.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from automailic.agent_runtime import AgentExecutionStatus, AgentRuntime, PydanticAIModelRunner
from automailic.conversation_manager import ConversationManager, WakeTrigger
from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox, Tenant, User
from automailic.events import EventType, create_user_chat_event
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.prompt_assembly import PromptAssembler
from automailic.tool_framework import INTERRUPTED_ERROR_CODE, ToolCategory, ToolDefinition, ToolRegistry, ToolSource

TENANT, CONVERSATION = "tenant_a", "conv_a"
FOLDERS = {"folders": ["Inbox", "Inbox/IP"]}


def _setup(tmp_path, script: list[ModelResponse] | None = None):
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id=TENANT, email="user@example.com"))
    driver.upsert_mailbox(Mailbox(id="mailbox_a", tenant_id=TENANT, user_id="user_a", provider="imap", address="user@example.com"))
    driver.upsert_conversation(
        ConversationRecord(
            id=CONVERSATION, tenant_id=TENANT, mailbox_id="mailbox_a", state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.AUTOMATED, root_message_id="root@example.com", subject="Hello",
            active_tools=["tool.*"],
        )
    )
    persistence = ensure_async_persistence(driver)
    manager = ConversationManager(persistence)
    trigger = create_user_chat_event(CONVERSATION, "user_a", "Route IP mail to the IP folder")
    asyncio.run(manager.append_event(TENANT, CONVERSATION, trigger))
    registry = ToolRegistry(persistence, manager)
    hanging: dict[str, asyncio.Event] = {}

    def tool(name: str, executor, **extra: Any) -> None:
        asyncio.run(registry.register_tool(
            ToolDefinition(
                id=name.replace(".", "_"), tenant_id=TENANT, name=name, description=name, source=ToolSource.BUILTIN,
                parameters={"type": "object", "properties": {}}, **extra,
            ),
            executor=executor,
        ))

    async def slow(args, context):
        await asyncio.sleep(0.05)  # still running when tool.unlock returns
        return FOLDERS

    async def hang(args, context):
        hanging["started"].set()
        await asyncio.Event().wait()

    tool("tool.unlock", lambda args, ctx: {"tools_now_available": ["tool.slow"]}, category=ToolCategory.AUTOMATION)
    tool("tool.slow", slow, category=ToolCategory.MEDIA_READING)
    tool("tool.hang", hang, category=ToolCategory.MEDIA_READING)
    tool("tool.hang_send", hang, category=ToolCategory.EMAIL_ACTIONS, side_effects=True, requires_approval=False)

    queue = deque(script or [])

    def model(messages, info: AgentInfo) -> ModelResponse:
        return queue.popleft()

    runner = PydanticAIModelRunner(FunctionModel(model), registry)
    runtime = AgentRuntime(persistence, manager, PromptAssembler(persistence), registry, runner)
    return runtime, manager, registry, trigger, hanging


def _events(manager: ConversationManager):
    return asyncio.run(manager.get_events(TENANT, CONVERSATION))


def test_a_call_beside_a_toolset_change_finishes_and_records_its_result(tmp_path) -> None:
    runtime, manager, _, trigger, _ = _setup(tmp_path, [
        ModelResponse(parts=[
            ToolCallPart(tool_name="tool_unlock", args={}, tool_call_id="call_unlock"),
            ToolCallPart(tool_name="tool_slow", args={}, tool_call_id="call_slow"),
        ]),
        ModelResponse(parts=[TextPart("Routed.")]),
    ])

    result = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.USER_CHAT, trigger))

    assert result.status == AgentExecutionStatus.COMPLETED, result
    events = _events(manager)
    started = {e.payload.call_id for e in events if e.type == EventType.TOOL_CALL_STARTED}
    ended = {e.payload.call_id for e in events if e.type in (EventType.TOOL_CALL_COMPLETED, EventType.TOOL_CALL_FAILED)}
    assert started == ended, "a call was left running"
    [slow] = [e.payload for e in events if e.type == EventType.TOOL_CALL_COMPLETED and e.payload.tool_name == "tool.slow"]
    assert slow.result == FOLDERS  # the next turn reads it from the log instead of asking again


@pytest.mark.parametrize(("tool_name", "retryable"), [("tool.hang", True), ("tool.hang_send", False)])
def test_a_call_cancelled_mid_flight_records_that_it_was_interrupted(tmp_path, tool_name, retryable) -> None:
    _, manager, registry, _, hanging = _setup(tmp_path)

    async def stop_mid_call() -> None:
        hanging["started"] = asyncio.Event()
        call = asyncio.ensure_future(registry.invoke_tool(CONVERSATION, "run_1", tool_name, {}))
        await hanging["started"].wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(stop_mid_call())

    [failed] = [e.payload for e in _events(manager) if e.type == EventType.TOOL_CALL_FAILED]
    assert failed.tool_name == tool_name
    assert failed.error_code == INTERRUPTED_ERROR_CODE
    assert failed.retryable is retryable
    if not retryable:
        assert "may or may not have taken effect" in failed.error_message
