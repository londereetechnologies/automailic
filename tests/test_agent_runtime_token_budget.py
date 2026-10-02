"""The per-run token budget is a runaway guard, not a limit an ordinary run can hit.

``AgentRuntimeConfig.max_token_budget`` is checked against the run's CUMULATIVE input + output
tokens (every model request, across an approval pause and its resume). Each request re-sends the
whole context, so an ordinary multi-step run adds up to a few hundred thousand tokens; the old
128k default stopped such runs ("Run stopped after reaching the configured token budget.").
The default is 1,000,000 now: a normal run finishes, a runaway one is stopped with a plain note.
``context_window_tokens`` (how much prompt fits) is a separate setting and unchanged.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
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


def _lookup(input_tokens: int) -> ModelResponse:
    return _response(ToolCallPart(tool_name="tool_lookup", args={"name": "Smith"}), input_tokens, 400)


def _unlock(input_tokens: int, output_tokens: int = 300) -> ModelResponse:
    # A tool that unlocks tools ends the model turn; the run starts another (and checks the budget).
    return _response(ToolCallPart(tool_name="tool_unlock", args={}), input_tokens, output_tokens)


def _setup(tmp_path, model, *, config: AgentRuntimeConfig | None = None):
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id=TENANT, email="user@example.com"))
    driver.upsert_mailbox(Mailbox(id="mailbox_a", tenant_id=TENANT, user_id="user_a", provider="imap", address="user@example.com"))
    driver.upsert_conversation(
        ConversationRecord(
            id=CONVERSATION, tenant_id=TENANT, mailbox_id="mailbox_a", state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.AUTOMATED, root_message_id="root@example.com", subject="Quote request",
            active_tools=["tool.*"],
        )
    )
    persistence = ensure_async_persistence(driver)
    manager = ConversationManager(persistence)
    trigger = create_user_chat_event(CONVERSATION, "user_a", "Price the Smiths' trip and send the quote")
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

    tool("tool.lookup", lambda args, ctx: {"client": args.get("name"), "rate": 412}, category=ToolCategory.AUTOMATION)
    tool("tool.send", lambda args, ctx: {"sent": args.get("body")}, category=ToolCategory.EMAIL_ACTIONS, side_effects=True)
    tool("tool.unlock", lambda args, ctx: {"tools_now_available": ["tool.lookup"]}, category=ToolCategory.AUTOMATION)

    runner = PydanticAIModelRunner(FunctionModel(model), registry)
    runtime = AgentRuntime(persistence, manager, PromptAssembler(persistence), registry, runner, config=config)
    return runtime, manager, trigger


def _scripted(script: list[ModelResponse]):
    queue = deque(script)

    def model(messages, info: AgentInfo) -> ModelResponse:
        return queue.popleft()

    return model, queue


def _payloads(manager: ConversationManager, kind: EventType) -> list[dict[str, Any]]:
    return [e.payload.model_dump(mode="json") for e in asyncio.run(manager.get_events(TENANT, CONVERSATION)) if e.type == kind]


def _budget_notes(manager: ConversationManager) -> list[str]:
    return [note["message"] for note in _payloads(manager, EventType.SYSTEM_NOTE) if note["category"] == "budget"]


def _grant(manager: ConversationManager):
    [pending] = asyncio.run(manager.get_pending_approvals(TENANT, CONVERSATION))
    event = create_event(
        CONVERSATION, EventType.APPROVAL_GRANTED, EventSource(kind="user", identity="user_a"),
        ApprovalGrantedPayload(request_id=pending.payload.model_dump(mode="json")["request_id"], granted_by="user_a"),
    )
    asyncio.run(manager.append_event(TENANT, CONVERSATION, event))
    return event


def test_the_defaults_keep_the_budget_separate_from_the_context_window() -> None:
    config = AgentRuntimeConfig()
    assert config.max_token_budget == 1_000_000
    assert config.context_window_tokens == 128_000  # prompt fitting: unchanged
    assert AgentRuntimeConfig(max_token_budget=250_000).max_token_budget == 250_000


def test_a_normal_multi_step_run_over_a_pause_and_resume_is_not_stopped(tmp_path) -> None:
    # Ten model requests re-sending a growing ~20-36k context: ~256k cumulative, twice the old
    # 128k budget, with an approval pause in the middle and toolset changes forcing new turns.
    model, queue = _scripted([
        _lookup(20_000), _lookup(22_000), _unlock(24_000),  # turn 1 ends: new tools
        _lookup(26_000), _response(ToolCallPart(tool_name="tool_send", args={"body": "quote"}), 28_000, 500),  # pause
        _lookup(30_000), _unlock(32_000),  # the resumed run: ~185k so far — the old budget stopped here
        _lookup(34_000), _response(TextPart("The Smiths' quote is sent."), 36_000, 600),
    ])
    runtime, manager, trigger = _setup(tmp_path, model)

    first = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.USER_CHAT, trigger))
    assert first.status == AgentExecutionStatus.WAITING_APPROVAL
    second = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.APPROVAL_RESOLVED, _grant(manager)))

    assert second.status == AgentExecutionStatus.COMPLETED and second.run_id == first.run_id
    assert second.final_text == "The Smiths' quote is sent."
    assert not queue  # every scripted request ran
    assert _budget_notes(manager) == []
    [completed] = _payloads(manager, EventType.AGENT_RUN_COMPLETED)
    assert (completed["input_tokens"], completed["output_tokens"]) == (252_000, 3_700)
    assert completed["tokens_used"] == 255_700 > 128_000


def test_a_runaway_run_is_stopped_at_the_limit_with_a_plain_note(tmp_path) -> None:
    calls: list[int] = []

    def looping(messages, info: AgentInfo) -> ModelResponse:
        calls.append(1)
        return _unlock(300_000, 1_000)  # never finishes: every turn asks for another

    runtime, manager, trigger = _setup(tmp_path, looping)
    result = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.USER_CHAT, trigger))

    assert result.status == AgentExecutionStatus.COMPLETED
    assert len(calls) == 4  # stopped once past 1,000,000 (4 x 301k), long before max_turns (25)
    assert _budget_notes(manager) == [
        "Stopped this run: it used more than 1,000,000 tokens (the per-run safety limit)."
    ]
    [completed] = _payloads(manager, EventType.AGENT_RUN_COMPLETED)
    assert completed["tokens_used"] == 1_204_000


def test_the_limit_is_configurable_and_the_note_names_it(tmp_path) -> None:
    model, queue = _scripted([_lookup(20_000), _lookup(22_000), _unlock(24_000), _lookup(26_000)])
    runtime, manager, trigger = _setup(tmp_path, model, config=AgentRuntimeConfig(max_token_budget=50_000))

    result = asyncio.run(runtime.handle_trigger(TENANT, CONVERSATION, WakeTrigger.USER_CHAT, trigger))

    assert result.status == AgentExecutionStatus.COMPLETED
    assert len(queue) == 1  # stopped after the first turn (67,100 tokens), before another request
    assert _budget_notes(manager) == ["Stopped this run: it used more than 50,000 tokens (the per-run safety limit)."]
