"""Token usage of agent runs that stop early (approval gate, new toolset) is recorded.

pydantic-ai runs the tool loop inside ``agent.run``; when a tool needs approval (or unlocks
new tools) the run raises out of ``agent.run`` and never returns ``result.usage``. The model
runner counts those requests from ``capture_run_messages``, the run's stats accumulate across
the pause and the resume (the resumed run is the same run record), and the run events carry
input and output tokens next to the combined total.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.usage import RequestUsage

from automailic.agent_runtime import AgentExecutionStatus, AgentRuntime, AgentRuntimeConfig, PydanticAIModelRunner
from automailic.conversation_manager import ConversationManager, WakeTrigger
from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox, Tenant, User
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event, create_user_chat_event
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.prompt_assembly import PromptAssembler
from automailic.tool_framework import ToolCategory, ToolDefinition, ToolRegistry, ToolSource

TENANT, CONVERSATION = "tenant_a", "conv_a"


def _response(part: Any, input_tokens: int, output_tokens: int) -> ModelResponse:
    # FunctionModel keeps a usage the script sets (it only estimates when there is none).
    return ModelResponse(parts=[part], usage=RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens))


def _setup(tmp_path, script: list[ModelResponse] | None = None, *, stream_function=None, config: AgentRuntimeConfig | None = None):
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
    trigger = create_user_chat_event(CONVERSATION, "user_a", "Handle this thread")
    asyncio.run(manager.append_event(TENANT, CONVERSATION, trigger))
    registry = ToolRegistry(persistence, manager)

    def tool(name: str, executor, **extra: Any) -> None:
        asyncio.run(registry.register_tool(
            ToolDefinition(
                id=name.replace(".", "_"), tenant_id=TENANT, name=name, description=name, source=ToolSource.BUILTIN,
                parameters={"type": "object", "properties": {"name": {"type": "string"}, "body": {"type": "string"}}},
                **extra,
            ),
            executor=executor,
        ))

    tool("tool.lookup", lambda args, ctx: {"account": args.get("name"), "status": "active"}, category=ToolCategory.AUTOMATION)
    tool("tool.send", lambda args, ctx: {"sent": args.get("body")}, category=ToolCategory.EMAIL_ACTIONS, side_effects=True)
    tool("tool.unlock", lambda args, ctx: {"tools_now_available": ["tool.lookup"]}, category=ToolCategory.AUTOMATION)

    queue = deque(script or [])

    def model(messages, info: AgentInfo) -> ModelResponse:
        return queue.popleft()

    runner = PydanticAIModelRunner(FunctionModel(model, stream_function=stream_function), registry)
    runtime = AgentRuntime(persistence, manager, PromptAssembler(persistence), registry, runner, config=config)
    return runtime, manager, persistence, trigger


def _payloads(manager: ConversationManager, kind: EventType) -> list[dict[str, Any]]:
    return [e.payload.model_dump(mode="json") for e in asyncio.run(manager.get_events(TENANT, CONVERSATION)) if e.type == kind]


def _grant(manager: ConversationManager):
    [pending] = asyncio.run(manager.get_pending_approvals(TENANT, CONVERSATION))
    event = create_event(
        CONVERSATION, EventType.APPROVAL_GRANTED, EventSource(kind="user", identity="user_a"),
        ApprovalGrantedPayload(request_id=pending.payload.model_dump(mode="json")["request_id"], granted_by="user_a"),
    )
    asyncio.run(manager.append_event(TENANT, CONVERSATION, event))
    return event


def test_a_run_paused_at_an_approval_records_usage_and_the_resume_adds_to_it(tmp_path) -> None:
    runtime, manager, persistence, trigger = _setup(tmp_path, [
        _response(ToolCallPart(tool_name="tool_lookup", args={"name": "ACME"}), 100, 10),  # runs
        _response(ToolCallPart(tool_name="tool_send", args={"body": "hello"}), 120, 12),  # approval gate
        _response(TextPart("Sent."), 300, 30),  # after the approval
    ])

    first = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.USER_CHAT, trigger))
    assert first.status == AgentExecutionStatus.WAITING_APPROVAL
    [paused] = _payloads(manager, EventType.AGENT_CHECKPOINT)
    assert paused["state_summary"] == "awaiting approval"
    assert (paused["input_tokens"], paused["output_tokens"], paused["tokens_so_far"]) == (220, 22, 242)
    [run] = [r for r in asyncio.run(persistence.list_runs(TENANT, CONVERSATION)) if r.id == first.run_id]
    assert (run.stats["input_tokens"], run.stats["output_tokens"]) == (220, 22)

    second = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.APPROVAL_RESOLVED, _grant(manager)))
    assert second.status == AgentExecutionStatus.COMPLETED and second.run_id == first.run_id
    [completed] = _payloads(manager, EventType.AGENT_RUN_COMPLETED)
    # Cumulative over the pause and the resume — not reset by the resume.
    assert (completed["input_tokens"], completed["output_tokens"], completed["tokens_used"]) == (520, 52, 572)
    last = _payloads(manager, EventType.AGENT_CHECKPOINT)[-1]
    assert (last["input_tokens"], last["output_tokens"], last["tokens_so_far"]) == (520, 52, 572)
    [answer] = _payloads(manager, EventType.AGENT_RESPONSE)
    assert answer["token_usage"] == 330  # the resumed turn on its own


def test_a_run_that_unlocks_tools_keeps_the_usage_of_the_interrupted_turn(tmp_path) -> None:
    runtime, manager, _, trigger = _setup(tmp_path, [
        _response(ToolCallPart(tool_name="tool_unlock", args={}), 50, 5),  # ToolsetChangedError
        _response(TextPart("Done."), 70, 7),
    ])

    result = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.USER_CHAT, trigger))

    assert result.status == AgentExecutionStatus.COMPLETED
    first_turn = _payloads(manager, EventType.AGENT_CHECKPOINT)[0]
    assert (first_turn["input_tokens"], first_turn["output_tokens"]) == (50, 5)
    [completed] = _payloads(manager, EventType.AGENT_RUN_COMPLETED)
    assert (completed["input_tokens"], completed["output_tokens"], completed["tokens_used"]) == (120, 12, 132)


def test_a_streamed_run_paused_at_an_approval_records_usage(tmp_path) -> None:
    async def stream(messages, info: AgentInfo):
        yield {0: DeltaToolCall(name="tool_send", json_args='{"body": "hello"}', tool_call_id="call_1")}

    runtime, manager, _, trigger = _setup(tmp_path, stream_function=stream, config=AgentRuntimeConfig(stream_tokens=True))

    result = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.USER_CHAT, trigger))

    assert result.status == AgentExecutionStatus.WAITING_APPROVAL
    [paused] = _payloads(manager, EventType.AGENT_CHECKPOINT)
    # FunctionModel estimates a streamed request's usage; both halves are counted.
    assert paused["input_tokens"] > 0 and paused["output_tokens"] > 0
    assert paused["tokens_so_far"] == paused["input_tokens"] + paused["output_tokens"]


def test_events_recorded_before_the_split_still_load() -> None:
    from automailic.events import AgentCheckpointPayload, AgentRunCompletedPayload

    old = AgentRunCompletedPayload.model_validate(
        {"run_id": "r", "duration_ms": 1, "turns": 1, "tool_calls": 0, "tokens_used": 5, "outcome": "completed"}
    )
    assert old.input_tokens is None and old.output_tokens is None
    assert AgentCheckpointPayload.model_validate({"run_id": "r", "checkpoint_number": 0, "state_summary": "x"}).input_tokens is None
