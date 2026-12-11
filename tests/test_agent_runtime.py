from __future__ import annotations

import asyncio
from collections import deque

from pydantic_ai.models.test import TestModel

from automailic.agent_runtime import (
    AgentExecutionStatus,
    AgentModelResponse,
    AgentRuntime,
    AgentRuntimeConfig,
    AgentToolCall,
    PydanticAIModelRunner,
)
from automailic.bootstrap import build_runtime_services
from automailic.conversation_manager import ConversationManager, WakeTrigger
from automailic.domain import (
    AgentRunState,
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MessageRecord,
    Tenant,
    User,
)
from automailic.events import ApprovalDeniedPayload, ApprovalGrantedPayload, EventSource, EventType, create_event, create_user_chat_event, get_event_bus
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.prompt_assembly import PromptAssembler
from automailic.rules import RulesEngine
from automailic.tool_framework import ToolCategory, ToolDefinition, ToolRegistry, ToolSource


class ScriptedModelRunner:
    def __init__(self, responses: list[AgentModelResponse]) -> None:
        self._responses = deque(responses)

    async def run(self, assembly, *, conversation, run_id, tool_definitions, model_override=None):
        del assembly, conversation, run_id, tool_definitions, model_override
        return self._responses.popleft()


class StreamingScriptedRunner:
    """A model runner that emits *deltas* then a terminal response (T02.6)."""

    def __init__(self, deltas: list[str]) -> None:
        self._deltas = deltas

    async def run(self, assembly, *, conversation, run_id, tool_definitions, model_override=None):
        del assembly, conversation, run_id, tool_definitions, model_override
        return AgentModelResponse(text="".join(self._deltas), model_name="scripted")

    async def run_stream(self, assembly, *, conversation, run_id, tool_definitions, model_override=None):
        del assembly, conversation, run_id, tool_definitions, model_override
        for delta in self._deltas:
            yield delta
        yield AgentModelResponse(text="".join(self._deltas), model_name="scripted")


def seed_conversation(driver: SQLitePersistenceDriver) -> tuple[str, object]:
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
    trigger_event = create_user_chat_event("conv_a", "user_a", "Handle this thread")
    asyncio.run(ConversationManager(ensure_async_persistence(driver)).append_event("tenant_a", "conv_a", trigger_event))
    return conversation.id, trigger_event


def test_agent_runtime_executes_tool_loop_and_completes(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_lookup",
            tenant_id="tenant_a",
            name="tool.lookup",
            description="Lookup account context",
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
            parameters={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        ),
        executor=lambda args, ctx: {"account": args["name"], "status": "active"},
    ))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner(
            [
                AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[AgentToolCall(tool_name="tool.lookup", arguments={"name": "ACME"})],
                ),
                AgentModelResponse(text="ACME is active.", model_name="scripted"),
            ]
        ),
    )

    result = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))

    assert result.status == AgentExecutionStatus.COMPLETED
    event_types = [event.type for event in asyncio.run(manager.get_events("tenant_a", conversation_id))]
    assert EventType.AGENT_RUN_STARTED in event_types
    assert EventType.TOOL_CALL_STARTED in event_types
    assert EventType.TOOL_CALL_COMPLETED in event_types
    assert EventType.AGENT_CHECKPOINT in event_types
    assert EventType.AGENT_RESPONSE in event_types
    assert EventType.AGENT_RUN_COMPLETED in event_types


def test_contended_trigger_is_durably_queued_and_drained(tmp_path) -> None:
    """T01.6: a trigger that arrives while another worker holds the lock is

    persisted (not dropped in-process) and re-dispatched when the lock frees.
    """
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner(
            [
                AgentModelResponse(text="First run.", model_name="scripted"),
                AgentModelResponse(text="Drained follow-up run.", model_name="scripted"),
            ]
        ),
    )

    # A different worker holds the conversation lock.
    driver.acquire_lock("tenant_a", conversation_id, holder="other-worker", ttl_ms=60_000)

    queued = asyncio.run(
        runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event)
    )
    assert queued.status == AgentExecutionStatus.QUEUED
    assert queued.queued_triggers == 1
    # The trigger is durable — visible to any worker via persistence.
    assert [r.id for r in driver.list_queued_triggers("tenant_a", conversation_id)] != []

    # The other worker finishes and releases; a fresh trigger now drains the queue.
    driver.release_lock("tenant_a", conversation_id, holder="other-worker")
    follow_event = create_user_chat_event(conversation_id, "user_a", "second message")
    asyncio.run(manager.append_event("tenant_a", conversation_id, follow_event))
    result = asyncio.run(
        runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, follow_event)
    )

    assert result.status == AgentExecutionStatus.COMPLETED
    # Queue fully drained; nothing stranded.
    assert driver.list_queued_triggers("tenant_a", conversation_id) == []
    assert driver.inspect_lock("tenant_a", conversation_id) is None


def test_concurrent_runs_on_same_conversation_do_not_interleave(tmp_path) -> None:
    """Regression: two agent runs on the same conversation must serialize.

    Each handle_trigger presents a *unique* lock holder, so a second trigger that
    arrives while the first run is executing contends and is durably queued instead
    of running alongside it. With the old constant "agent-runtime" holder the lock
    never contended with itself, so both invocations re-acquired and ran interleaved
    (and the loser would even release the winner's lock on the way out). This test
    fails against that bug — the second run reports COMPLETED instead of QUEUED.
    """
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)

    first_in_model = asyncio.Event()
    release_first = asyncio.Event()
    calls = 0

    class GatedRunner:
        async def run(self, assembly, *, conversation, run_id, tool_definitions, model_override=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                # Run A is now executing its turn while holding the conversation lock.
                first_in_model.set()
                await release_first.wait()
            return AgentModelResponse(text=f"run {calls}", model_name="scripted")

    runtime = AgentRuntime(async_driver, manager, prompt_assembler, registry, GatedRunner())

    async def scenario():
        run_a = asyncio.ensure_future(
            runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event)
        )
        await asyncio.wait_for(first_in_model.wait(), timeout=5)

        # A concurrent trigger for the same conversation arrives mid-run.
        b_event = create_user_chat_event(conversation_id, "user_a", "second message")
        await manager.append_event("tenant_a", conversation_id, b_event)
        b_result = await runtime.handle_trigger(
            "tenant_a", conversation_id, WakeTrigger.USER_CHAT, b_event
        )
        # It could not run alongside A — it was durably queued, not executed.
        assert b_result.status == AgentExecutionStatus.QUEUED
        assert b_result.queued_triggers == 1

        # Let A finish; its finally releases the lock and drains the queued B trigger,
        # which now runs to completion.
        release_first.set()
        a_result = await run_a
        assert a_result.status == AgentExecutionStatus.COMPLETED
        return a_result

    asyncio.run(scenario())

    # Exactly two model turns ran (A, then the drained B) — never concurrently — and
    # the conversation is left clean: no stranded lock, no stranded queued trigger.
    assert calls == 2
    assert driver.list_queued_triggers("tenant_a", conversation_id) == []
    assert driver.inspect_lock("tenant_a", conversation_id) is None


def test_token_streaming_emits_deltas_coalesced_into_final_response(tmp_path) -> None:
    """T02.6: with streaming enabled, partial text is published as ephemeral

    AGENT_RESPONSE_DELTA events whose concatenation equals the final, durable
    AGENT_RESPONSE text.
    """
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)
    deltas = ["Hello", ", ", "world", "!"]
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        StreamingScriptedRunner(deltas),
        config=AgentRuntimeConfig(stream_tokens=True),
    )

    # Subscribe to the live bus before the run so we capture ephemeral deltas
    # (deltas are never persisted, so they only exist on the bus).
    bus = get_event_bus()
    queue = bus.subscribe(conversation_id)
    try:
        result = asyncio.run(
            runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event)
        )
    finally:
        bus.unsubscribe(conversation_id, queue)

    assert result.status == AgentExecutionStatus.COMPLETED

    streamed = []
    while not queue.empty():
        event = queue.get_nowait()
        if event.type == EventType.AGENT_RESPONSE_DELTA:
            streamed.append(event)
    # Deltas arrived progressively, in order, with no sequence (ephemeral).
    assert [e.payload.model_dump(mode="json")["delta"] for e in streamed] == deltas
    assert [e.payload.model_dump(mode="json")["index"] for e in streamed] == [0, 1, 2, 3]
    assert all(e.sequence is None for e in streamed)

    # Exactly one durable AGENT_RESPONSE persisted, equal to the concatenated deltas.
    persisted = asyncio.run(manager.get_events("tenant_a", conversation_id))
    responses = [e for e in persisted if e.type == EventType.AGENT_RESPONSE]
    assert len(responses) == 1
    assert responses[0].payload.model_dump(mode="json")["text"] == "".join(deltas)
    # Deltas are NOT persisted.
    assert all(e.type != EventType.AGENT_RESPONSE_DELTA for e in persisted)


def test_streaming_disabled_runner_uses_plain_run_path(tmp_path) -> None:
    """A streaming-capable runner with stream_tokens off emits no deltas."""
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    runtime = AgentRuntime(
        async_driver,
        manager,
        PromptAssembler(async_driver),
        registry,
        StreamingScriptedRunner(["a", "b"]),
    )

    bus = get_event_bus()
    queue = bus.subscribe(conversation_id)
    try:
        result = asyncio.run(
            runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event)
        )
    finally:
        bus.unsubscribe(conversation_id, queue)

    assert result.status == AgentExecutionStatus.COMPLETED
    drained = []
    while not queue.empty():
        drained.append(queue.get_nowait())
    assert all(e.type != EventType.AGENT_RESPONSE_DELTA for e in drained)


def test_agent_runtime_waits_for_approval_and_resumes(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_send",
            tenant_id="tenant_a",
            name="tool.send",
            description="Send email",
            source=ToolSource.BUILTIN,
            category=ToolCategory.EMAIL_ACTIONS,
            parameters={"type": "object", "properties": {"body": {"type": "string"}}},
            side_effects=True,
        ),
        executor=lambda args, ctx: {"sent": args.get("body")},
    ))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner(
            [
                AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[AgentToolCall(tool_name="tool.send", arguments={"body": "hello"}, call_id="call_1")],
                ),
                AgentModelResponse(text="Approval processed.", model_name="scripted"),
            ]
        ),
    )

    first = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))
    pending_request = asyncio.run(manager.get_pending_approvals("tenant_a", conversation_id))[0]
    approval_event = create_event(
        conversation_id,
        EventType.APPROVAL_GRANTED,
        EventSource(kind="user", identity="user_a"),
        ApprovalGrantedPayload(
            request_id=pending_request.payload.model_dump(mode="json")["request_id"],
            granted_by="user_a",
        ),
    )
    asyncio.run(manager.append_event("tenant_a", conversation_id, approval_event))
    second = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.APPROVAL_RESOLVED, approval_event))

    assert first.status == AgentExecutionStatus.WAITING_APPROVAL
    assert second.status == AgentExecutionStatus.COMPLETED
    events = asyncio.run(manager.get_events("tenant_a", conversation_id))
    event_types = [event.type for event in events]
    assert EventType.APPROVAL_REQUESTED in event_types
    assert EventType.APPROVAL_GRANTED in event_types
    assert EventType.TOOL_CALL_COMPLETED in event_types
    assert EventType.AGENT_RUN_COMPLETED in event_types
    completed_event = next(event for event in events if event.type == EventType.TOOL_CALL_COMPLETED)
    assert completed_event.payload.model_dump(mode="json")["result"]["sent"] == "hello"


def test_pending_approval_suppresses_competing_wake(tmp_path) -> None:
    """A run parked in WAITING_APPROVAL owns the conversation: a non-resume trigger
    (the idempotent USER_VIEW re-wake the UI emits while the operator sits on the
    approval card) must NOT start a fresh run that re-proposes the same tool call and
    stacks a duplicate approval. The trigger is enqueued, not run."""
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_send",
            tenant_id="tenant_a",
            name="tool.send",
            description="Send email",
            source=ToolSource.BUILTIN,
            category=ToolCategory.EMAIL_ACTIONS,
            parameters={"type": "object", "properties": {"body": {"type": "string"}}},
            side_effects=True,
        ),
        executor=lambda args, ctx: {"sent": args.get("body")},
    ))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner(
            [
                AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[AgentToolCall(tool_name="tool.send", arguments={"body": "hello"}, call_id="call_1")],
                ),
            ]
        ),
    )

    first = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))
    assert first.status == AgentExecutionStatus.WAITING_APPROVAL

    # The UI re-emits a view wake while the approval card is on screen.
    viewed = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_VIEW, trigger_event))

    # No competing run, no duplicate approval — the parked run is reported back and
    # the view trigger is held in the durable queue.
    assert viewed.status == AgentExecutionStatus.WAITING_APPROVAL
    assert viewed.run_id == first.run_id
    runs = asyncio.run(async_driver.list_runs("tenant_a", conversation_id))
    assert len(runs) == 1
    pending = asyncio.run(manager.get_pending_approvals("tenant_a", conversation_id))
    assert len(pending) == 1
    queued = asyncio.run(async_driver.list_queued_triggers("tenant_a", conversation_id))
    assert len(queued) == 1


def test_out_of_order_approvals_resume_their_own_run(tmp_path) -> None:
    """Finding #2/#3: when two runs on one conversation are each awaiting approval,
    resolving one approval must resume the run that *requested* it — matched by
    request_id, not by recency. The old code resumed the newest waiting run and
    ignored the event's request_id, so granting the older approval fired the *newer*
    run's tool (and stranded the older run forever).
    """
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_a = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)

    sent_order: list[str] = []

    def _send(args, ctx):
        del ctx
        sent_order.append(args.get("body"))
        return {"sent": args.get("body")}

    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_send",
            tenant_id="tenant_a",
            name="tool.send",
            description="Send email",
            source=ToolSource.BUILTIN,
            category=ToolCategory.EMAIL_ACTIONS,
            parameters={"type": "object", "properties": {"body": {"type": "string"}}},
            side_effects=True,
        ),
        executor=_send,
    ))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner(
            [
                # Run A parks on a tool call, then run B parks on its own.
                AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[AgentToolCall(tool_name="tool.send", arguments={"body": "from-A"}, call_id="call_a")],
                ),
                AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[AgentToolCall(tool_name="tool.send", arguments={"body": "from-B"}, call_id="call_b")],
                ),
                # Continuations after each resume.
                AgentModelResponse(text="A resumed.", model_name="scripted"),
                AgentModelResponse(text="B resumed.", model_name="scripted"),
            ]
        ),
    )

    def request_id_of(event) -> str:
        return event.payload.model_dump(mode="json")["request_id"]

    # Run A parks awaiting approval req_a.
    run_a = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_a))
    assert run_a.status == AgentExecutionStatus.WAITING_APPROVAL
    req_a = request_id_of(asyncio.run(manager.get_pending_approvals("tenant_a", conversation_id))[0])

    # A second trigger starts run B, which parks awaiting its own approval req_b.
    trigger_b = create_user_chat_event(conversation_id, "user_a", "second order")
    asyncio.run(manager.append_event("tenant_a", conversation_id, trigger_b))
    run_b = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_b))
    assert run_b.status == AgentExecutionStatus.WAITING_APPROVAL
    pending_ids = {request_id_of(e) for e in asyncio.run(manager.get_pending_approvals("tenant_a", conversation_id))}
    assert pending_ids == {req_a, req_b_known := next(i for i in pending_ids if i != req_a)}
    req_b = req_b_known
    conv = asyncio.run(async_driver.get_conversation("tenant_a", conversation_id))
    assert conv.pending_approvals == 2

    # Grant the OLDER approval (req_a). It must resume run A and fire run A's tool.
    grant_a = create_event(
        conversation_id, EventType.APPROVAL_GRANTED, EventSource(kind="user", identity="user_a"),
        ApprovalGrantedPayload(request_id=req_a, granted_by="user_a"),
    )
    asyncio.run(manager.append_event("tenant_a", conversation_id, grant_a))
    resumed_a = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.APPROVAL_RESOLVED, grant_a))
    assert resumed_a.status == AgentExecutionStatus.COMPLETED
    # The correct tool fired — A's body, not B's (the core of the bug).
    assert sent_order == ["from-A"]

    # Grant req_b → resumes run B.
    grant_b = create_event(
        conversation_id, EventType.APPROVAL_GRANTED, EventSource(kind="user", identity="user_a"),
        ApprovalGrantedPayload(request_id=req_b, granted_by="user_a"),
    )
    asyncio.run(manager.append_event("tenant_a", conversation_id, grant_b))
    resumed_b = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.APPROVAL_RESOLVED, grant_b))
    assert resumed_b.status == AgentExecutionStatus.COMPLETED
    assert sent_order == ["from-A", "from-B"]

    # Neither run is stranded, and the pending-approval counter drained to zero.
    states = {r.state for r in driver.list_runs("tenant_a", conversation_id)}
    assert states == {AgentRunState.COMPLETED}
    conv = asyncio.run(async_driver.get_conversation("tenant_a", conversation_id))
    assert conv.pending_approvals == 0


def test_agent_runtime_applies_force_tool_rule_before_model_turn(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    rules_engine = RulesEngine(async_driver)
    manager = ConversationManager(async_driver, rules_engine=rules_engine)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager, rules_engine=rules_engine)
    asyncio.run(rules_engine.create_rule(
        {
            "id": "force_lookup",
            "tenant_id": "tenant_a",
            "name": "Force lookup",
            "match": {"subject": "Hello"},
            "effects": {"force_tool": {"tool_name": "tool.lookup", "arguments": {"name": "ACME"}}},
            "created_by": "test",
        }
    ))
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_lookup",
            tenant_id="tenant_a",
            name="tool.lookup",
            description="Lookup account context",
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
            parameters={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        ),
        executor=lambda args, ctx: {"account": args["name"], "status": "active"},
    ))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner([AgentModelResponse(text="Forced lookup completed.", model_name="scripted")]),
        rules_engine=rules_engine,
    )

    result = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))

    assert result.status == AgentExecutionStatus.COMPLETED
    events = asyncio.run(manager.get_events("tenant_a", conversation_id))
    event_types = [event.type for event in events]
    assert EventType.RULE_FIRED in event_types
    assert EventType.TOOL_CALL_STARTED in event_types
    assert EventType.TOOL_CALL_COMPLETED in event_types
    started_event = next(event for event in events if event.type == EventType.TOOL_CALL_STARTED)
    assert started_event.payload.model_dump(mode="json")["reason"] == "run by program step Force lookup"
    completed_event = next(event for event in events if event.type == EventType.TOOL_CALL_COMPLETED)
    assert completed_event.payload.model_dump(mode="json")["result"]["account"] == "ACME"


def test_force_tool_captures_resolved_entity_into_conversation(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    # Allow all tools for this conversation (seed restricts to tool.*).
    driver.upsert_conversation(
        driver.get_conversation("tenant_a", conversation_id).model_copy(update={"active_tools": []})
    )
    async_driver = ensure_async_persistence(driver)
    rules_engine = RulesEngine(async_driver)
    manager = ConversationManager(async_driver, rules_engine=rules_engine)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager, rules_engine=rules_engine)
    asyncio.run(rules_engine.create_rule(
        {
            "id": "force_resolve",
            "tenant_id": "tenant_a",
            "name": "Resolve counterparty",
            "match": {"subject": "Hello"},
            "effects": {
                "force_tool": {
                    "tool_name": "entity.resolve",
                    "arguments": {"sender": "vip@client.com"},
                    "capture_as": "customer",
                }
            },
            "created_by": "test",
        }
    ))
    # Downstream tool reads the captured entity from its execution context.
    seen: dict[str, object] = {}

    def resolve_executor(args, ctx):
        return {"customer_id": "C-42", "name": "Jane Broker", "matched_on": args["sender"]}

    def downstream_executor(args, ctx):
        seen["entities"] = ctx.metadata.get("entities")
        return {"ok": True}

    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="entity_resolve",
            tenant_id="tenant_a",
            name="entity.resolve",
            description="Resolve the counterparty",
            source=ToolSource.CUSTOM,
            category=ToolCategory.AUTOMATION,
            parameters={"type": "object", "properties": {"sender": {"type": "string"}}, "required": ["sender"]},
        ),
        executor=resolve_executor,
    ))
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="downstream",
            tenant_id="tenant_a",
            name="downstream.tool",
            description="Downstream tool",
            source=ToolSource.CUSTOM,
            category=ToolCategory.AUTOMATION,
        ),
        executor=downstream_executor,
    ))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner([AgentModelResponse(text="Resolved.", model_name="scripted")]),
        rules_engine=rules_engine,
    )

    asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))

    conversation = driver.get_conversation("tenant_a", conversation_id)
    assert conversation.metadata["entities"]["customer"]["customer_id"] == "C-42"

    # A later tool call receives the resolved entity programmatically.
    asyncio.run(registry.invoke_tool(conversation_id, "run_after", "downstream.tool", {}))
    assert seen["entities"]["customer"]["name"] == "Jane Broker"


def test_agent_runtime_handles_denial_and_pydantic_ai_runner(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_safe",
            tenant_id="tenant_a",
            name="tool.safe",
            description="Safe lookup",
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
        ),
        executor=lambda args, ctx: {"ok": True},
    ))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner(
            [
                AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[AgentToolCall(tool_name="tool.safe", arguments={})],
                ),
                AgentModelResponse(text="Denied path handled.", model_name="scripted"),
            ]
        ),
    )
    result = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))
    denial = create_event(
        conversation_id,
        EventType.APPROVAL_DENIED,
        EventSource(kind="user", identity="user_a"),
        ApprovalDeniedPayload(request_id="req_denied", denied_by="user_a", reason="no"),
    )
    asyncio.run(manager.append_event("tenant_a", conversation_id, denial))

    pydantic_runner = PydanticAIModelRunner(TestModel(), registry)
    assembly = asyncio.run(prompt_assembler.assemble("tenant_a", conversation_id, tool_definitions=[]))
    model_response = asyncio.run(pydantic_runner.run(
        assembly,
        conversation=driver.get_conversation("tenant_a", conversation_id),
        run_id="run_test",
        tool_definitions=[],
    ))

    assert result.status == AgentExecutionStatus.COMPLETED
    assert model_response.text is not None
    assert model_response.model_name == "test"


def test_build_runtime_services_wires_agent_runtime_dispatcher(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, _ = seed_conversation(driver)
    runtime = build_runtime_services(
        driver,
        model_runner=ScriptedModelRunner([AgentModelResponse(text="Handled from dispatcher.", model_name="scripted")]),
    )

    try:
        assert runtime.agent_runtime is not None

        trigger_event = create_user_chat_event(conversation_id, "user_a", "Please handle this automatically")
        asyncio.run(runtime.conversation_manager.append_event("tenant_a", conversation_id, trigger_event))

        events = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
        event_types = [event.type for event in events]
        assert EventType.AGENT_RUN_STARTED in event_types
        assert EventType.AGENT_RESPONSE in event_types
        assert EventType.AGENT_RUN_COMPLETED in event_types
    finally:
        asyncio.run(runtime.persistence.close())

def test_agent_runtime_run_started_reflects_rule_assigned_model(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    rules_engine = RulesEngine(async_driver)
    manager = ConversationManager(async_driver, rules_engine=rules_engine)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager, rules_engine=rules_engine)
    asyncio.run(rules_engine.create_rule(
        {
            "id": "premium_model",
            "tenant_id": "tenant_a",
            "name": "Use premium model for these threads",
            "match": {"subject": "Hello"},
            "effects": {"assign_model": "claude-sonnet-4-6"},
            "created_by": "test",
        }
    ))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner([AgentModelResponse(text="done", model_name="scripted")]),
        rules_engine=rules_engine,
    )

    asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))

    events = asyncio.run(manager.get_events("tenant_a", conversation_id))
    run_started = next(event for event in events if event.type == EventType.AGENT_RUN_STARTED)
    assert run_started.payload.model == "claude-sonnet-4-6"


def test_classify_step_tags_drive_skill_activation_at_ingest(tmp_path) -> None:
    """Classification happens at message arrival, not in the agent runtime: a `classify`
    step in the program runs the classifier the ConversationManager was given, its tags
    become facts for the steps below, and a tag-conditioned step assigns a skill. On the
    next agent run that assigned skill's `activates` tool globs are enabled too (WS-T4
    parity with an explicit activate_skill)."""
    from automailic.email import RawMessage
    from automailic.setup_tools import SetupService, SkillDefinition

    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    rules_engine = RulesEngine(async_driver)
    manager = ConversationManager(async_driver, rules_engine=rules_engine)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager, rules_engine=rules_engine)
    setup_service = SetupService(async_driver, manager, registry, rules_engine=rules_engine)

    asyncio.run(
        setup_service.register_skill(
            "tenant_a",
            SkillDefinition(
                id="quoting",
                tenant_id="tenant_a",
                name="Quoting",
                instructions="Help build quotes.",
                activates=["crm.lookup", "crm.*"],
            ),
            actor="test",
        )
    )

    # Org program: a classify step, then a step that reads the tag it declares.
    asyncio.run(rules_engine.create_rule(
        {
            "id": "classify_inbound",
            "tenant_id": "tenant_a",
            "name": "Classify inbound",
            "match": {"subject": "Hello"},
            "effects": {"classify": [{"name": "intent", "classes": {"quote": "Wants a price"}}]},
            "created_by": "test",
        }
    ))
    asyncio.run(rules_engine.create_rule(
        {
            "id": "tag_skill",
            "tenant_id": "tenant_a",
            "name": "Quote tag activates skill",
            "match": {"tag": "quote"},
            "effects": {"assign_skill": ["quoting"]},
            "created_by": "test",
        }
    ))

    seen: list[tuple[str, str]] = []

    async def classify(spec, text, *, tenant_id):
        seen.append((spec.name, tenant_id))
        assert "Hello" in text and spec.tags == ["quote"]
        return ["quote"]

    manager.set_classifier(classify)

    ingest = asyncio.run(manager.ingest_message(
        "mailbox_a",
        RawMessage(
            provider_message_id="provider-quote-1",
            message_id="quote-1@example.com",
            raw_headers={
                "Message-ID": "<quote-1@example.com>",
                "From": "Buyer <buyer@acme.com>",
                "To": "Ops <user@example.com>",
                "Subject": "Hello",
                "Date": "Wed, 10 Jun 2026 12:00:00 +0000",
            },
            text_body="How much for 40 valves?",
            attachments=[],
            flags={"read": False},
            folders=["INBOX"],
            labels=[],
        ),
    ))

    assert seen == [("intent", "tenant_a")]  # the classify step ran exactly once, at arrival
    conversation = driver.get_conversation("tenant_a", ingest.conversation_id)
    assert conversation.metadata["tags"] == ["quote"]  # the classifier's tag is a fact on the thread
    assert "quoting" in conversation.active_skills  # the tag-conditioned step fired below it
    # Steps are identified by their names ("Classify inbound", "Quote tag activates skill").
    assert "classify-inbound" in conversation.rules_applied and "quote-tag-activates-skill" in conversation.rules_applied

    # The next agent run re-evaluates deterministically (tags come from the thread) and
    # enables the assigned skill's declared tool globs.
    trigger_event = create_user_chat_event(ingest.conversation_id, "user_a", "Quote this")
    asyncio.run(manager.append_event("tenant_a", ingest.conversation_id, trigger_event, dispatch_wake=False))
    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner([AgentModelResponse(text="Quoted.", model_name="scripted")]),
        rules_engine=rules_engine,
        setup_service=setup_service,
    )
    asyncio.run(runtime.handle_trigger("tenant_a", ingest.conversation_id, WakeTrigger.USER_CHAT, trigger_event))

    conversation = driver.get_conversation("tenant_a", ingest.conversation_id)
    assert "quoting" in conversation.active_skills
    assert "crm.lookup" in conversation.active_tools
    assert "crm.*" in conversation.active_tools
    assert seen == [("intent", "tenant_a")]  # the runtime never re-runs classification


def test_routing_effect_enacted_through_email_action_tool(tmp_path) -> None:
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    driver.upsert_conversation(
        driver.get_conversation("tenant_a", conversation_id).model_copy(update={"active_tools": []})
    )
    driver.upsert_message(
        MessageRecord(
            tenant_id="tenant_a",
            message_id="root@example.com",
            conversation_id=conversation_id,
            mailbox_id="mailbox_a",
            subject="Hello",
            from_address="customer@x.com",
        )
    )
    async_driver = ensure_async_persistence(driver)
    rules_engine = RulesEngine(async_driver)
    manager = ConversationManager(async_driver, rules_engine=rules_engine)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager, rules_engine=rules_engine)

    asyncio.run(rules_engine.create_rule(
        {
            "id": "route_quotes",
            "tenant_id": "tenant_a",
            "name": "Route quotes",
            "match": {"subject": "Hello"},
            "effects": {
                "route": {"action": "move_to_folder", "folder": "Quotes"},
                "auto_approve_tools": ["email.move"],
            },
            "created_by": "test",
        }
    ))
    calls: list[dict] = []
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="email_move",
            tenant_id="tenant_a",
            name="email.move",
            description="Move a message",
            source=ToolSource.BUILTIN,
            category=ToolCategory.EMAIL_ACTIONS,
            side_effects=True,
            parameters={
                "type": "object",
                "properties": {"message_id": {"type": "string"}, "folder": {"type": "string"}},
            },
        ),
        executor=lambda args, ctx: calls.append(args) or {"moved": True},
    ))

    def fresh_runtime() -> AgentRuntime:
        return AgentRuntime(
            async_driver,
            manager,
            prompt_assembler,
            registry,
            ScriptedModelRunner([AgentModelResponse(text="done", model_name="scripted")]),
            rules_engine=rules_engine,
        )

    asyncio.run(fresh_runtime().handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))

    assert len(calls) == 1  # routing enacted the move through the email tool
    assert calls[0]["folder"] == "Quotes"
    conversation = driver.get_conversation("tenant_a", conversation_id)
    assert any(sig.startswith("route:") for sig in conversation.metadata.get("applied_routing", []))

    # Idempotent: a second run does not re-move.
    asyncio.run(fresh_runtime().handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))
    assert len(calls) == 1


def test_runner_passes_multimodal_list_when_turns_carry_images(tmp_path, monkeypatch) -> None:
    """WS-ER-F: the in-process runner renders image turns into a multimodal list.

    We mock pydantic-ai's Agent so no live model call is made; we only assert the
    value the runner hands to ``agent.run`` is a list containing a
    BinaryContent (not the flat string the legacy path always passed).
    """
    import base64

    from pydantic_ai import BinaryContent

    import automailic.agent_runtime as agent_runtime
    from automailic.email_rendering import ContentPart
    from automailic.prompt_assembly import ProjectedMessage, PromptAssemblyResult

    png = b"\x89PNG\r\n\x1a\n"
    data_url = "data:image/png;base64," + base64.b64encode(png).decode()

    captured: dict = {}

    class _FakeResult:
        class response:  # noqa: N801 - mimic pydantic-ai result.response shape
            parts = []
            model_name = "fake"

        usage = type("U", (), {"input_tokens": 1, "output_tokens": 1})()

    class _FakeAgent:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(self, prompt, **_kwargs):
            captured["prompt"] = prompt
            return _FakeResult()

    monkeypatch.setattr(agent_runtime, "Agent", _FakeAgent)

    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, _ = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)

    image_turn = ProjectedMessage(
        role="user",
        content=[
            ContentPart(type="text", text="[INBOUND] see attached", token_estimate=4),
            ContentPart(type="image", image_data_url=data_url, token_estimate=10),
        ],
        source_event_id="img_event",
        source_event_type=EventType.EMAIL_RECEIVED,
    )
    assembly = PromptAssemblyResult(
        conversation_id=conversation_id,
        system_prompt="sys",
        user_prompt="[USER] see attached [image]",
        turns=[image_turn],
    )

    from pydantic_ai.models.test import TestModel

    runner = PydanticAIModelRunner(TestModel(), registry)
    asyncio.run(
        runner.run(
            assembly,
            conversation=driver.get_conversation("tenant_a", conversation_id),
            run_id="run_img",
            tool_definitions=[],
        )
    )

    prompt = captured["prompt"]
    assert isinstance(prompt, list)
    assert any(isinstance(item, BinaryContent) for item in prompt)


def test_runner_passes_string_when_no_images(tmp_path, monkeypatch) -> None:
    """WS-ER-F: text-only turns keep the flat-string path (no behaviour change)."""
    import automailic.agent_runtime as agent_runtime
    from automailic.prompt_assembly import ProjectedMessage, PromptAssemblyResult

    captured: dict = {}

    class _FakeResult:
        class response:  # noqa: N801
            parts = []
            model_name = "fake"

        usage = type("U", (), {"input_tokens": 1, "output_tokens": 1})()

    class _FakeAgent:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(self, prompt, **_kwargs):
            captured["prompt"] = prompt
            return _FakeResult()

    monkeypatch.setattr(agent_runtime, "Agent", _FakeAgent)

    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, _ = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)

    text_turn = ProjectedMessage(
        role="user",
        content="just text",
        source_event_id="t_event",
        source_event_type=EventType.USER_CHAT,
    )
    assembly = PromptAssemblyResult(
        conversation_id=conversation_id,
        system_prompt="sys",
        user_prompt="[USER] just text",
        turns=[text_turn],
    )

    from pydantic_ai.models.test import TestModel

    runner = PydanticAIModelRunner(TestModel(), registry)
    asyncio.run(
        runner.run(
            assembly,
            conversation=driver.get_conversation("tenant_a", conversation_id),
            run_id="run_txt",
            tool_definitions=[],
        )
    )

    assert isinstance(captured["prompt"], str)
    assert "just text" in captured["prompt"]


# ---------------------------------------------------------------------------
# WS-ER-H: Anthropic-native runtime path tests
# ---------------------------------------------------------------------------


def test_anthropic_provider_enum_value() -> None:
    """AgentRuntimeProvider accepts the 'anthropic' string value."""
    from automailic.runtime_bootstrap import AgentRuntimeProvider

    assert AgentRuntimeProvider("anthropic") == AgentRuntimeProvider.ANTHROPIC
    assert AgentRuntimeProvider.ANTHROPIC == "anthropic"


def test_anthropic_bootstrap_config_round_trips() -> None:
    """AgentRuntimeBootstrapConfig round-trips for the Anthropic provider."""
    from automailic.runtime_bootstrap import (
        AgentRuntimeBootstrapConfig,
        AgentRuntimeProvider,
        DEFAULT_ANTHROPIC_BASE_URL,
        DEFAULT_ANTHROPIC_MODEL,
    )

    cfg = AgentRuntimeBootstrapConfig(
        provider=AgentRuntimeProvider.ANTHROPIC,
        model=DEFAULT_ANTHROPIC_MODEL,
        base_url=DEFAULT_ANTHROPIC_BASE_URL,
        secret_ref="agent.runtime.secret.default.api_key",
    )
    as_dict = cfg.model_dump()
    restored = AgentRuntimeBootstrapConfig.model_validate(as_dict)
    assert restored.provider == AgentRuntimeProvider.ANTHROPIC
    assert restored.model == DEFAULT_ANTHROPIC_MODEL
    assert restored.base_url == DEFAULT_ANTHROPIC_BASE_URL


def test_build_model_anthropic_returns_anthropic_family(tmp_path, monkeypatch) -> None:
    """_build_model with ANTHROPIC provider returns ANTHROPIC_FAMILY (no live API call).

    Both AnthropicProvider and AnthropicModel construction are intercepted so the
    test never touches the network; we only verify that the returned family flag
    correctly reflects the Anthropic-native capability.
    """
    import automailic.agent_runtime as agent_runtime_mod
    from automailic.agent_runtime import ConfiguredPydanticAIModelRunner
    from automailic.model_inputs import ANTHROPIC_FAMILY
    from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
    from automailic.runtime_bootstrap import (
        AgentRuntimeBootstrapConfig,
        AgentRuntimeProvider,
        DEFAULT_ANTHROPIC_MODEL,
        DEFAULT_ANTHROPIC_BASE_URL,
        AGENT_RUNTIME_CONFIG_KEY,
        DEFAULT_AGENT_RUNTIME_SECRET_REF,
    )

    captured_provider: dict = {}
    captured_model: dict = {}

    class _FakeAnthropicProvider:
        def __init__(self, *, api_key: str) -> None:
            captured_provider["api_key"] = api_key

    class _FakeAnthropicModel:
        def __init__(self, model_name: str, *, provider: object) -> None:
            captured_model["model_name"] = model_name
            captured_model["provider"] = provider

    monkeypatch.setattr(agent_runtime_mod, "AnthropicProvider", _FakeAnthropicProvider)
    monkeypatch.setattr(agent_runtime_mod, "AnthropicModel", _FakeAnthropicModel)

    driver = SQLitePersistenceDriver(tmp_path / "build_model_anthropic.db")
    async_driver = ensure_async_persistence(driver)

    cfg = AgentRuntimeBootstrapConfig(
        provider=AgentRuntimeProvider.ANTHROPIC,
        model=DEFAULT_ANTHROPIC_MODEL,
        base_url=DEFAULT_ANTHROPIC_BASE_URL,
        secret_ref=DEFAULT_AGENT_RUNTIME_SECRET_REF,
    )

    async def _setup_and_build():
        await async_driver.set_config("tenant_x", AGENT_RUNTIME_CONFIG_KEY, cfg.model_dump())
        await async_driver.set_config("tenant_x", DEFAULT_AGENT_RUNTIME_SECRET_REF, "sk-ant-test-key")

        runner = ConfiguredPydanticAIModelRunner(
            async_driver,
            ToolRegistry(async_driver, ConversationManager(async_driver)),
        )
        return await runner._build_model("tenant_x")

    model, family = asyncio.run(_setup_and_build())

    assert family is ANTHROPIC_FAMILY
    assert family.supports_image_tool_results is True
    assert isinstance(model, _FakeAnthropicModel)
    assert captured_model["model_name"] == DEFAULT_ANTHROPIC_MODEL
    assert captured_provider["api_key"] == "sk-ant-test-key"


def test_build_model_anthropic_honors_model_override(tmp_path, monkeypatch) -> None:
    """model_override is passed to AnthropicModel instead of the configured default."""
    import automailic.agent_runtime as agent_runtime_mod
    from automailic.agent_runtime import ConfiguredPydanticAIModelRunner
    from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
    from automailic.runtime_bootstrap import (
        AgentRuntimeBootstrapConfig,
        AgentRuntimeProvider,
        DEFAULT_ANTHROPIC_MODEL,
        DEFAULT_ANTHROPIC_BASE_URL,
        AGENT_RUNTIME_CONFIG_KEY,
        DEFAULT_AGENT_RUNTIME_SECRET_REF,
    )

    captured_model: dict = {}

    class _FakeAnthropicProvider:
        def __init__(self, *, api_key: str) -> None:
            pass

    class _FakeAnthropicModel:
        def __init__(self, model_name: str, *, provider: object) -> None:
            captured_model["model_name"] = model_name

    monkeypatch.setattr(agent_runtime_mod, "AnthropicProvider", _FakeAnthropicProvider)
    monkeypatch.setattr(agent_runtime_mod, "AnthropicModel", _FakeAnthropicModel)

    driver = SQLitePersistenceDriver(tmp_path / "build_model_override.db")
    async_driver = ensure_async_persistence(driver)

    cfg = AgentRuntimeBootstrapConfig(
        provider=AgentRuntimeProvider.ANTHROPIC,
        model=DEFAULT_ANTHROPIC_MODEL,
        base_url=DEFAULT_ANTHROPIC_BASE_URL,
        secret_ref=DEFAULT_AGENT_RUNTIME_SECRET_REF,
    )

    async def _setup_and_build():
        await async_driver.set_config("tenant_x", AGENT_RUNTIME_CONFIG_KEY, cfg.model_dump())
        await async_driver.set_config("tenant_x", DEFAULT_AGENT_RUNTIME_SECRET_REF, "sk-ant-test-key")

        runner = ConfiguredPydanticAIModelRunner(
            async_driver,
            ToolRegistry(async_driver, ConversationManager(async_driver)),
        )
        return await runner._build_model("tenant_x", model_override="claude-opus-4-5")

    _model, _family = asyncio.run(_setup_and_build())
    assert captured_model["model_name"] == "claude-opus-4-5"


def test_build_model_openai_path_unchanged(tmp_path, monkeypatch) -> None:
    """The OPENAI_COMPATIBLE branch is byte-for-byte unchanged after WS-ER-H.

    Verify: OPENAI_FAMILY is returned and no Anthropic class is instantiated.
    """
    import automailic.agent_runtime as agent_runtime_mod
    from automailic.agent_runtime import ConfiguredPydanticAIModelRunner
    from automailic.model_inputs import OPENAI_FAMILY
    from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
    from automailic.runtime_bootstrap import (
        AgentRuntimeBootstrapConfig,
        AgentRuntimeProvider,
        AGENT_RUNTIME_CONFIG_KEY,
        DEFAULT_AGENT_RUNTIME_SECRET_REF,
        DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
        DEFAULT_AGENT_MODEL,
    )

    anthropic_instantiated: list[str] = []

    class _GuardAnthropicProvider:
        def __init__(self, **kwargs):  # type: ignore[no-untyped-def]
            anthropic_instantiated.append("AnthropicProvider")

    class _GuardAnthropicModel:
        def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            anthropic_instantiated.append("AnthropicModel")

    monkeypatch.setattr(agent_runtime_mod, "AnthropicProvider", _GuardAnthropicProvider)
    monkeypatch.setattr(agent_runtime_mod, "AnthropicModel", _GuardAnthropicModel)

    driver = SQLitePersistenceDriver(tmp_path / "openai_unchanged.db")
    async_driver = ensure_async_persistence(driver)

    cfg = AgentRuntimeBootstrapConfig(
        provider=AgentRuntimeProvider.OPENAI_COMPATIBLE,
        model=DEFAULT_AGENT_MODEL,
        base_url=DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
        secret_ref=DEFAULT_AGENT_RUNTIME_SECRET_REF,
    )

    async def _setup_and_build():
        await async_driver.set_config("tenant_x", AGENT_RUNTIME_CONFIG_KEY, cfg.model_dump())
        await async_driver.set_config("tenant_x", DEFAULT_AGENT_RUNTIME_SECRET_REF, "sk-openai-test")

        runner = ConfiguredPydanticAIModelRunner(
            async_driver,
            ToolRegistry(async_driver, ConversationManager(async_driver)),
        )
        return await runner._build_model("tenant_x")

    _model, family = asyncio.run(_setup_and_build())

    assert family is OPENAI_FAMILY
    assert family.supports_image_tool_results is False
    assert anthropic_instantiated == [], "Anthropic classes must not be touched for OPENAI_COMPATIBLE"


# ---------------------------------------------------------------------------
# T02.3 — parallel tool dispatch + approval-safe multi-call turns
# ---------------------------------------------------------------------------


def test_multi_call_turn_siblings_not_dropped_on_approval(tmp_path) -> None:
    """T02.3: when call #1 of a 3-call turn needs approval, calls #2 and #3 must
    still execute after approval is granted — they must not be silently dropped.
    """
    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)

    executed: list[str] = []

    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_send",
            tenant_id="tenant_a",
            name="tool.send",
            description="Send email — requires approval",
            source=ToolSource.BUILTIN,
            category=ToolCategory.EMAIL_ACTIONS,
            side_effects=True,
            parameters={"type": "object", "properties": {"body": {"type": "string"}}},
        ),
        executor=lambda args, ctx: executed.append("send") or {"sent": True},
    ))
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_lookup_a",
            tenant_id="tenant_a",
            name="tool.lookup_a",
            description="Independent lookup A",
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
            parameters={"type": "object", "properties": {}},
        ),
        executor=lambda args, ctx: executed.append("lookup_a") or {"ok": "a"},
    ))
    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_lookup_b",
            tenant_id="tenant_a",
            name="tool.lookup_b",
            description="Independent lookup B",
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
            parameters={"type": "object", "properties": {}},
        ),
        executor=lambda args, ctx: executed.append("lookup_b") or {"ok": "b"},
    ))

    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner(
            [
                # Turn 1: three tool calls; first one needs approval.
                AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[
                        AgentToolCall(tool_name="tool.send", arguments={"body": "hello"}, call_id="call_send"),
                        AgentToolCall(tool_name="tool.lookup_a", arguments={}),
                        AgentToolCall(tool_name="tool.lookup_b", arguments={}),
                    ],
                ),
                # After approval + siblings dispatched, model produces a text response.
                AgentModelResponse(text="All done.", model_name="scripted"),
            ]
        ),
    )

    # --- first pass: approval gate fires on tool.send ---
    first = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))
    assert first.status == AgentExecutionStatus.WAITING_APPROVAL

    # Siblings must NOT have been executed yet (they are deferred).
    assert "lookup_a" not in executed
    assert "lookup_b" not in executed

    # --- grant approval ---
    pending_request = asyncio.run(manager.get_pending_approvals("tenant_a", conversation_id))[0]
    approval_event = create_event(
        conversation_id,
        EventType.APPROVAL_GRANTED,
        EventSource(kind="user", identity="user_a"),
        ApprovalGrantedPayload(
            request_id=pending_request.payload.model_dump(mode="json")["request_id"],
            granted_by="user_a",
        ),
    )
    asyncio.run(manager.append_event("tenant_a", conversation_id, approval_event))
    second = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.APPROVAL_RESOLVED, approval_event))

    # After approval the run must complete (not stay pending).
    assert second.status == AgentExecutionStatus.COMPLETED

    # Both sibling calls must have been executed after approval.
    assert "send" in executed
    assert "lookup_a" in executed
    assert "lookup_b" in executed

    # All tool-call events present in the event log.
    events = asyncio.run(manager.get_events("tenant_a", conversation_id))
    event_types = [e.type for e in events]
    assert EventType.AGENT_RUN_COMPLETED in event_types
    completed_events = [e for e in events if e.type == EventType.TOOL_CALL_COMPLETED]
    # Three tool calls must appear as TOOL_CALL_COMPLETED (send + lookup_a + lookup_b).
    assert len(completed_events) >= 3


# ---------------------------------------------------------------------------
# T02.4 — honor model_override in PydanticAIModelRunner
# ---------------------------------------------------------------------------


def test_pydantic_ai_runner_honors_model_override(tmp_path, monkeypatch) -> None:
    """T02.4: PydanticAIModelRunner.run must reflect model_override in the response
    model_name even when the backing model is a TestModel (no live provider).
    """
    import automailic.agent_runtime as agent_runtime_mod

    captured: dict = {}

    class _FakeResult:
        class response:  # noqa: N801
            parts = []
            model_name = "test"  # TestModel always returns "test"

        usage = type("U", (), {"input_tokens": 0, "output_tokens": 0})()

    class _FakeAgent:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(self, prompt, **_kwargs):
            captured["prompt"] = prompt
            return _FakeResult()

    monkeypatch.setattr(agent_runtime_mod, "Agent", _FakeAgent)

    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, _ = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)

    from pydantic_ai.models.test import TestModel

    runner = PydanticAIModelRunner(TestModel(), registry)
    assembly = asyncio.run(PromptAssembler(async_driver).assemble("tenant_a", conversation_id, tool_definitions=[]))

    response = asyncio.run(
        runner.run(
            assembly,
            conversation=driver.get_conversation("tenant_a", conversation_id),
            run_id="run_override",
            tool_definitions=[],
            model_override="claude-sonnet-4-6",
        )
    )

    # The runner must not silently use the constructed model name when override is set.
    assert response.model_name == "claude-sonnet-4-6", (
        f"model_override was not reflected in response.model_name: got {response.model_name!r}"
    )


def test_pydantic_ai_runner_no_override_uses_model_default(tmp_path, monkeypatch) -> None:
    """T02.4 negative: without model_override the runner keeps the original model name."""
    import automailic.agent_runtime as agent_runtime_mod

    class _FakeResult:
        class response:  # noqa: N801
            parts = []
            model_name = "test"

        usage = type("U", (), {"input_tokens": 0, "output_tokens": 0})()

    class _FakeAgent:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(self, prompt, **_kwargs):
            return _FakeResult()

    monkeypatch.setattr(agent_runtime_mod, "Agent", _FakeAgent)

    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, _ = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)

    from pydantic_ai.models.test import TestModel

    runner = PydanticAIModelRunner(TestModel(), registry)
    assembly = asyncio.run(PromptAssembler(async_driver).assemble("tenant_a", conversation_id, tool_definitions=[]))

    response = asyncio.run(
        runner.run(
            assembly,
            conversation=driver.get_conversation("tenant_a", conversation_id),
            run_id="run_no_override",
            tool_definitions=[],
        )
    )

    # model_name should come from the response (FakeResult returns "test").
    assert response.model_name == "test"


# ---------------------------------------------------------------------------
# T02.5 — runtime instrumentation: real duration_ms, no NameError
# ---------------------------------------------------------------------------


def test_agent_run_completed_has_nonzero_duration_ms(tmp_path) -> None:
    """T02.5: AGENT_RUN_COMPLETED payload must carry a positive duration_ms."""
    import time

    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)

    # Add a tiny sleep so the wall clock definitely advances.
    def slow_executor(args, ctx):
        time.sleep(0.02)
        return {"ok": True}

    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="tool_slow",
            tenant_id="tenant_a",
            name="tool.slow",
            description="Slow tool",
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
        ),
        executor=slow_executor,
    ))

    runtime = AgentRuntime(
        async_driver,
        manager,
        prompt_assembler,
        registry,
        ScriptedModelRunner(
            [
                AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[AgentToolCall(tool_name="tool.slow", arguments={})],
                ),
                AgentModelResponse(text="Done.", model_name="scripted"),
            ]
        ),
    )

    result = asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event))
    assert result.status == AgentExecutionStatus.COMPLETED

    events = asyncio.run(manager.get_events("tenant_a", conversation_id))
    completed_event = next(e for e in events if e.type == EventType.AGENT_RUN_COMPLETED)
    payload = completed_event.payload.model_dump(mode="json")
    assert payload["duration_ms"] > 0, (
        f"AGENT_RUN_COMPLETED duration_ms must be > 0, got {payload['duration_ms']}"
    )


def test_datetime_import_no_nameerror() -> None:
    """T02.5: importing agent_runtime must not raise a NameError for 'datetime'.

    With `from __future__ import annotations` the type hints are strings at
    runtime, but `datetime` must still be importable as a name so that any
    introspection that evaluates annotations (e.g. pydantic, get_type_hints)
    does not raise a NameError.
    """
    import importlib
    import automailic.agent_runtime as mod

    # Force a re-evaluation of annotations on the AgentRuntime class — this
    # exercises the `datetime | None` hints on _emit_lock_event and
    # _update_conversation_run_state.
    import typing
    hints = typing.get_type_hints(mod.AgentRuntime._emit_lock_event)
    assert "started_at" in hints  # confirms the hint exists and is resolvable


def test_cancel_run_stops_after_turn_1(tmp_path) -> None:
    """T02.2: Cancelling mid-run stops further turns at the next turn boundary.

    Turn 1 returns a tool call; the tool executor itself signals cancel_run().
    The cancellation flag is then checked at the post-tool-dispatch point inside
    the same turn, so the runtime stops before beginning turn 2.  The test
    asserts that AGENT_RUN_CANCELLED is emitted and AGENT_RUN_COMPLETED is NOT.
    """
    driver = SQLitePersistenceDriver(tmp_path / "cancel.db")
    conversation_id, trigger_event = seed_conversation(driver)
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    prompt_assembler = PromptAssembler(async_driver)
    registry = ToolRegistry(async_driver, manager)

    # The agent_runtime is referenced from inside the tool executor closure, so
    # we use a one-element list to work around the forward reference.
    runtime_ref: list = []

    asyncio.run(registry.register_tool(
        ToolDefinition(
            id="noop",
            tenant_id="tenant_a",
            name="tool.noop",
            description="No-op tool — signals cancel on execution",
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
            parameters={"type": "object", "properties": {}},
        ),
        executor=lambda args, ctx: (runtime_ref[0].cancel_run(conversation_id), {"ok": True})[1],
    ))

    turn_count = 0

    class CountingScriptedRunner:
        async def run(self, assembly, *, conversation, run_id, tool_definitions, model_override=None):
            nonlocal turn_count
            turn_count += 1
            if turn_count == 1:
                return AgentModelResponse(
                    model_name="scripted",
                    tool_calls=[AgentToolCall(tool_name="tool.noop", arguments={})],
                )
            # turn 2 — should never be reached after cancellation
            return AgentModelResponse(text="Should not reach turn 2", model_name="scripted")

    agent_runtime = AgentRuntime(
        async_driver, manager, prompt_assembler, registry, CountingScriptedRunner()
    )
    runtime_ref.append(agent_runtime)

    asyncio.run(
        agent_runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger_event)
    )

    events = asyncio.run(manager.get_events("tenant_a", conversation_id))
    event_types = [e.type for e in events]

    # The run was cancelled — CANCELLED must be emitted, COMPLETED must NOT.
    assert EventType.AGENT_RUN_CANCELLED in event_types, "AGENT_RUN_CANCELLED must be emitted"
    assert EventType.AGENT_RUN_COMPLETED not in event_types, "Must not emit COMPLETED when cancelled"
    # Turn 1 tool call did complete before cancellation took effect.
    assert EventType.TOOL_CALL_COMPLETED in event_types
    # Turn 2 never ran.
    assert turn_count == 1, f"Expected exactly 1 turn; got {turn_count}"



def test_search_opening_turn_forces_only_search_query_then_full_bundle(tmp_path) -> None:
    """Opening message of a search conversation: the model turn is given ONLY search.query
    and force_tool=search.query (guaranteed first search, model-authored args). Follow-up
    messages get the full search bundle (retrieve/reveal for RAG Q&A) and no forcing."""
    from automailic.tool_framework import SKILL_GATED_TAG, ToolCategory, ToolDefinition, ToolSource

    seen: list[tuple[list[str], str | None]] = []

    class RecordingRunner:
        async def run(self, assembly, *, conversation, run_id, tool_definitions, model_override=None, force_tool=None):
            del assembly, conversation, run_id, model_override
            seen.append(([d.name for d in tool_definitions], force_tool))
            return AgentModelResponse(text="ok", model_name="rec")

    driver = SQLitePersistenceDriver(tmp_path / "runtime.db")
    conversation_id, _ = seed_conversation(driver)
    conv = driver.get_conversation("tenant_a", conversation_id)
    driver.upsert_conversation(
        conv.model_copy(
            update={"metadata": {**conv.metadata, "conversation_type": "search"}, "active_tools": ["search.*"]}
        )
    )
    async_driver = ensure_async_persistence(driver)
    manager = ConversationManager(async_driver)
    registry = ToolRegistry(async_driver, manager)
    for name in ("search.query", "search.retrieve", "search.reveal"):
        asyncio.run(registry.register_tool(
            ToolDefinition(
                id=f"tool_{name.replace('.', '_')}",
                tenant_id="tenant_a",
                name=name,
                description=name,
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                tags=[SKILL_GATED_TAG],
                parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            ),
            executor=lambda args, ctx: {"ok": True},
        ))
    runtime = AgentRuntime(async_driver, manager, PromptAssembler(async_driver), registry, RecordingRunner())

    first = create_user_chat_event(conversation_id, "user_a", "find anything about AI")
    asyncio.run(manager.append_event("tenant_a", conversation_id, first, dispatch_wake=False))
    asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, first))

    follow = create_user_chat_event(conversation_id, "user_a", "now just the ones from last week")
    asyncio.run(manager.append_event("tenant_a", conversation_id, follow, dispatch_wake=False))
    asyncio.run(runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, follow))

    # Opening turn: only search.query, forced.
    assert seen[0] == (["search.query"], "search.query")
    # Follow-up: full search bundle, no forcing.
    assert sorted(seen[1][0]) == ["search.query", "search.retrieve", "search.reveal"]
    assert seen[1][1] is None
