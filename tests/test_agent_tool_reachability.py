"""Items 1–3 of the surface audit: discovered MCP tools are reachable through a
per-server skill, custom tools registered via tools.register actually execute (and
survive a restart), and a rule-forced skill-gated tool is unlocked instead of failing."""

from __future__ import annotations

import asyncio

import pytest

from automailic.setup.models import ToolRegistrationManifest
from automailic.tool_framework import ToolValidationError

from tests.support_setup_runtime import invoke_with_approval, seed_setup_runtime


def _visible(runtime, conversation_id: str) -> set[str]:
    return {t.name for t in asyncio.run(runtime.tool_registry.get_tools_for_conversation("tenant_a", conversation_id))}


# --- 1. MCP -----------------------------------------------------------------------------


def test_mcp_server_gets_a_skill_that_unlocks_its_discovered_tools(tmp_path, monkeypatch) -> None:
    import automailic.mcp_runtime as mcp
    from automailic.mcp_runtime import McpToolInfo

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test"))
    invoke_with_approval(
        runtime, conversation_id, "run_1", "tools.register",
        {"manifest": {"type": "mcp_server", "server": {
            "id": "crm", "name": "CRM", "transport": "stdio", "command": "npx", "args": ["-y", "crm-mcp"]}}},
    )
    # Registration alone already creates the server's skill (empty tool list until refresh).
    skill = asyncio.run(runtime.setup_service.get_skill("tenant_a", "mcp.crm"))
    assert "crm.*" in skill.activates

    monkeypatch.setattr(mcp, "build_mcp_server", lambda manifest, *, secret_resolver: object())

    async def fake_list(server):
        return [McpToolInfo(name="search", description="Search CRM accounts", input_schema={"type": "object", "properties": {"q": {"type": "string"}}})]

    monkeypatch.setattr(mcp, "list_mcp_tools", fake_list)
    assert asyncio.run(runtime.setup_service.refresh_mcp_server("tenant_a", "crm"))["connected"] is True

    # Hidden before the skill, visible after — no manual active_tools surgery needed.
    assert "crm.search" not in _visible(runtime, conversation_id)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "mcp.crm", actor="test"))
    assert "crm.search" in _visible(runtime, conversation_id)
    skill = asyncio.run(runtime.setup_service.get_skill("tenant_a", "mcp.crm"))
    assert "crm.search" in skill.instructions and "Search CRM accounts" in skill.instructions
    # And it is in the catalog the agent sees.
    catalog = {s["skill_id"] for s in asyncio.run(runtime.setup_service.list_skill_summaries("tenant_a"))}
    assert "mcp.crm" in catalog


# --- 2. custom tools ----------------------------------------------------------------------


def test_custom_tool_with_template_body_executes_and_survives_restart(tmp_path) -> None:
    from automailic.bootstrap import bootstrap_all_tenants, build_encrypting_persistence, build_runtime_services
    from automailic.persistence import SQLitePersistenceDriver

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test"))
    result = asyncio.run(
        runtime.setup_service.register_tool_manifest(
            "tenant_a",
            ToolRegistrationManifest.model_validate({"type": "custom", "tool": {
                "id": "greet", "name": "greet.user", "description": "Greets by name",
                "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
                "template": "Hello {{name}}!",
            }}),
            actor="test",
        )
    )
    assert result["type"] == "custom"
    tool = runtime.tool_registry.get_tool("tenant_a", "greet.user")
    assert tool.health == "healthy"

    outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", "greet.user", {"name": "Alex"}))
    assert outcome.result.data["result"] == "Hello Alex!"

    # "Restart": a fresh runtime over the same DB must re-bind the executor.
    db_path = runtime.persistence.sync_driver._db_path
    fresh = build_runtime_services(build_encrypting_persistence(SQLitePersistenceDriver(db_path)))
    asyncio.run(bootstrap_all_tenants(fresh))
    outcome = asyncio.run(fresh.tool_registry.invoke_tool(conversation_id, "run_2", "greet.user", {"name": "Sam"}))
    assert outcome.result.data["result"] == "Hello Sam!"


def test_custom_tool_without_a_body_is_rejected_with_guidance(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    with pytest.raises(ToolValidationError, match="nothing to execute"):
        asyncio.run(
            runtime.setup_service.register_tool_manifest(
                "tenant_a",
                ToolRegistrationManifest.model_validate({"type": "custom", "tool": {
                    "id": "ghost", "name": "ghost.tool", "description": "Declared but not runnable"}}),
                actor="test",
            )
        )


# --- 3. rule-forced skill-gated tools -------------------------------------------------------


def test_forced_skill_gated_tool_is_unlocked_via_its_skill(tmp_path) -> None:
    from automailic.agent_runtime import AgentRuntime
    from tests.test_agent_runtime import ScriptedModelRunner

    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    # The seeded runtime has no model; build the agent runtime over the same services.
    agent_runtime = AgentRuntime(
        runtime.persistence, runtime.conversation_manager, runtime.prompt_assembler, runtime.tool_registry,
        ScriptedModelRunner([]), rules_engine=runtime.rules_engine, setup_service=runtime.setup_service,
    )
    assert "program.get" not in _visible(runtime, conversation_id)

    conversation = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
    updated = asyncio.run(agent_runtime._ensure_forced_tool_reachable("tenant_a", conversation, "program.get"))
    assert "builtin.automation_rules" in updated.active_skills  # the owning skill, not a bare glob
    assert "program.get" in _visible(runtime, conversation_id)


def test_force_tool_compile_refuses_unregistered_tool(tmp_path) -> None:
    """The program compiler refuses a step whose `run:` names a tool that is not
    registered (with a did-you-mean hint) — an error, not a warning, so the step is never
    written. A registered tool compiles clean; skill reachability is resolved at run time
    by `_ensure_forced_tool_reachable`, not by an authoring lint."""
    from automailic.tool_framework import ToolValidationError

    runtime, _, _ = seed_setup_runtime(tmp_path)
    service = runtime.setup_service
    with pytest.raises(ToolValidationError) as raised:
        asyncio.run(service.create_rule(
            "tenant_a",
            {"id": "f1", "name": "Force unknown", "match": {"subject": "x"},
             "effects": {"force_tool": {"tool_name": "program.gt", "arguments": {}}}},
            actor="test",
        ))
    message = str(raised.value)
    assert "not registered" in message and "program.get" in message, message
    assert asyncio.run(runtime.rules_engine.list_rules("tenant_a")) == []

    fine = asyncio.run(service.create_rule(
        "tenant_a",
        {"id": "f3", "name": "Force with skill", "match": {"subject": "z"},
         "effects": {"force_tool": {"tool_name": "program.get", "arguments": {}}, "assign_skill": ["builtin.automation_rules"]}},
        actor="test",
    ))
    assert "warnings" not in fine, fine
    assert [r.id for r in asyncio.run(runtime.rules_engine.list_rules("tenant_a"))] == ["force-with-skill"]


# --- Toolset refresh: tools unlocked mid-turn become callable ---------------------------


def test_skills_activate_ends_the_runner_turn_so_tools_refresh(tmp_path) -> None:
    """Inside pydantic-ai's loop the toolset is fixed at turn start. skills.activate must
    end that run (ToolsetChangedError) so the outer loop rebuilds the agent with the
    tools it unlocked — otherwise the model correctly reports them missing (seen live:
    'the web call tool isn't available in the current environment')."""
    from automailic.tool_framework import ToolsetChangedError

    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    definition = runtime.tool_registry.get_tool("tenant_a", "skills.activate")
    executor = runtime.tool_registry._make_pydantic_ai_executor("tenant_a", conversation_id, "run_1", definition)
    with pytest.raises(ToolsetChangedError) as raised:
        asyncio.run(executor(skill_id="builtin.unsubscribe"))
    assert "web.call_url" in raised.value.data["tools_now_available"]
    # The activation itself was applied and recorded before the run was cut short.
    assert "web.call_url" in _visible(runtime, conversation_id)


def test_outer_loop_runs_another_turn_after_toolset_change(tmp_path) -> None:
    from automailic.agent_runtime import AgentRuntime
    from automailic.agent_runtime.models import AgentModelResponse
    from automailic.conversation_manager.models import WakeTrigger
    from automailic.events import EventType, create_user_chat_event
    from tests.test_agent_runtime import ScriptedModelRunner

    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    agent_runtime = AgentRuntime(
        runtime.persistence, runtime.conversation_manager, runtime.prompt_assembler, runtime.tool_registry,
        ScriptedModelRunner([
            AgentModelResponse(model_name="scripted", toolset_changed=True),
            AgentModelResponse(text="Unsubscribed and filed.", model_name="scripted"),
        ]),
        rules_engine=runtime.rules_engine, setup_service=runtime.setup_service,
    )
    trigger = create_user_chat_event(conversation_id, "user_a", "Please unsubscribe me")
    asyncio.run(runtime.conversation_manager.append_event("tenant_a", conversation_id, trigger, dispatch_wake=False))
    result = asyncio.run(agent_runtime.handle_trigger("tenant_a", conversation_id, WakeTrigger.USER_CHAT, trigger))
    assert result.status.value == "completed", result
    texts = [
        e.payload.model_dump().get("text")
        for e in asyncio.run(runtime.persistence.list_events("tenant_a", conversation_id))
        if e.type == EventType.AGENT_RESPONSE
    ]
    assert texts[-1] == "Unsubscribed and filed."


# --- Prompt ladder: old emails are previews -----------------------------------------------


def test_email_body_budget_ladder() -> None:
    from automailic.prompt_assembly import EMAIL_PREVIEW_FLOOR_CHARS, email_body_budget

    full = 15_000
    assert email_body_budget(position_from_newest=1, full_budget=full) == full  # only the newest is full
    assert email_body_budget(position_from_newest=2, full_budget=full) == 7_500
    assert email_body_budget(position_from_newest=3, full_budget=full) == 3_750
    assert email_body_budget(position_from_newest=12, full_budget=full) == EMAIL_PREVIEW_FLOOR_CHARS
    assert email_body_budget(position_from_newest=9, full_budget=400) == 400  # never above the rule's cap


def test_email_budgets_are_sticky_while_the_thread_is_active() -> None:
    """A new message must not re-render every older one at a smaller budget — that
    would change the prompt prefix and miss the cache on the whole history."""
    from datetime import datetime, timedelta, timezone

    from automailic.prompt_assembly import EMAIL_BUDGET_STICKY_WINDOW_S, resolve_email_budgets

    t0 = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)
    budgets, record, changed = resolve_email_budgets(["m1", "m2"], full_budget=15_000, recorded=None, now=t0)
    assert changed and budgets == {"m1": 7_500, "m2": 15_000}

    # m3 arrives a minute later: m1/m2 keep their budgets (cache-stable), m3 is full.
    t1 = t0 + timedelta(minutes=1)
    budgets, record, _ = resolve_email_budgets(["m1", "m2", "m3"], full_budget=15_000, recorded=record, now=t1)
    assert budgets == {"m1": 7_500, "m2": 15_000, "m3": 15_000}

    # After the thread has been quiet past the window, older messages decay to the ladder.
    t2 = t1 + timedelta(seconds=EMAIL_BUDGET_STICKY_WINDOW_S + 1)
    budgets, record, _ = resolve_email_budgets(["m1", "m2", "m3"], full_budget=15_000, recorded=record, now=t2)
    assert budgets == {"m1": 3_750, "m2": 7_500, "m3": 15_000}

    # Records for messages no longer in the thread are dropped.
    _, record, changed = resolve_email_budgets(["m2", "m3"], full_budget=15_000, recorded=record, now=t2)
    assert changed and set(record) == {"m2", "m3"}


# --- A failed tool call is a result, not the end of the run --------------------------------


def test_failed_tool_is_reported_to_the_model_not_raised(tmp_path) -> None:
    """Inside the runner's loop a provider failure (throttling, unknown folder) used to
    raise and abort the whole run (`agent.run_failed`) — mid-way through a batch of
    archives. The model must get the error as a result so it can retry or report."""
    from automailic.tool_framework import ToolCategory, ToolDefinition, ToolSource

    runtime, _, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)

    async def boom(args, context):
        raise RuntimeError("Application is over its MailboxConcurrency limit.")

    asyncio.run(runtime.tool_registry.register_tool(
        ToolDefinition(id="t_boom", tenant_id="tenant_a", name="test.boom", description="always fails",
                       source=ToolSource.BUILTIN, category=ToolCategory.CUSTOM, parameters={"type": "object", "properties": {}}),
        executor=boom, persist=False,
    ))
    definition = runtime.tool_registry.get_tool("tenant_a", "test.boom")
    executor = runtime.tool_registry._make_pydantic_ai_executor("tenant_a", conversation_id, "run_1", definition)
    result = asyncio.run(executor())
    assert isinstance(result, dict) and "MailboxConcurrency" in result["error"], result
    assert "hint" in result


def test_runtime_set_model_changes_the_configured_model(tmp_path) -> None:
    """'I'd like to change to a different model' must be a tool call, not a deployment
    explanation (seen live 2026-09-14)."""
    from automailic.runtime_bootstrap import AGENT_RUNTIME_CONFIG_KEY
    from tests.test_tool_readiness import _system_conversation

    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    conversation_id = _system_conversation(runtime)
    assert "runtime.set_model" in _visible(runtime, conversation_id)
    outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_m", "runtime.set_model", {"model": "claude-sonnet-5"}))
    assert outcome.result is not None and outcome.result.data["model"] == "claude-sonnet-5", outcome
    stored = asyncio.run(runtime.persistence.get_config("tenant_a", AGENT_RUNTIME_CONFIG_KEY))
    assert stored["model"] == "claude-sonnet-5"


# --- Search: forced tool alias + structured results survive ---------------------------------


def test_forced_search_tool_uses_the_provider_alias() -> None:
    """Anthropic rejects dotted names in tool_choice; the forced first call must use the
    same alias the tool is advertised under (seen live: 'Invalid tool names in tool_choice')."""
    from automailic.agent_runtime.model_runners import _force_tool_caps

    caps = _force_tool_caps("search.query")
    assert caps is not None and caps[0].tool_name == "search_query"
    assert _force_tool_caps(None) is None


def test_search_results_are_never_replaced_by_a_preview(tmp_path) -> None:
    """A big search.query result was artifact-wrapped into {'preview': '<json string>'},
    which the results pane cannot read ('No matches yet' while the agent listed hits)."""
    from automailic.tool_framework import MAX_INLINE_TOOL_RESULT_BYTES, ToolResult

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    conversation = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
    rows = [{"agent_message_id": f"{i:08x}", "subject": "x" * 200, "snippet": "y" * 300} for i in range(60)]
    result = ToolResult(success=True, data={"results": rows, "total": 60})
    assert len(str(result.data)) > MAX_INLINE_TOOL_RESULT_BYTES
    kept = asyncio.run(runtime.tool_registry._store_large_result_if_needed(conversation, result, tool_name="search.query"))
    assert kept.data["results"] == rows and not kept.truncated
    wrapped = asyncio.run(runtime.tool_registry._store_large_result_if_needed(conversation, result, tool_name="other.tool"))
    assert wrapped.truncated and "preview" in wrapped.data


def test_an_oversized_result_is_saved_where_file_read_can_page_through_it(tmp_path) -> None:
    """The agent got {'preview', 'artifact_id': '<long id>'} and nothing that read it, so it
    guessed file.read('/workspace/<id>') and attachment tools. Now it gets a short path that
    file.read pages by lines, each chunk small enough not to be spilled again."""
    import json

    from automailic.tool_framework import MAX_INLINE_TOOL_RESULT_BYTES, ToolResult
    from automailic.vfs import READ_CHUNK_CHARS, VirtualFileSystem

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    conversation = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
    steps = [{"name": f"Step {i}", "when": {"sender": f"s{i}@x.com"}, "do": ["stop"]} for i in range(200)]
    result = ToolResult(success=True, data={"steps": steps})
    registry = runtime.tool_registry
    first = asyncio.run(registry._store_large_result_if_needed(conversation, result, tool_name="rules.list"))
    second = asyncio.run(registry._store_large_result_if_needed(conversation, result, tool_name="rules.list"))
    assert first.truncated and "artifact_id" not in first.data
    assert first.data["full_result"] == "/workspace/results/rules.list-1.json"
    assert second.data["full_result"] == "/workspace/results/rules.list-2.json"
    assert "file.read" in first.data["how_to_read"]
    assert len(json.dumps(first.data)) <= MAX_INLINE_TOOL_RESULT_BYTES

    vfs = VirtualFileSystem(runtime.persistence, None)
    text, lines, chunks = "", "1-200", 0
    while lines:
        chunk = asyncio.run(vfs.read("tenant_a", conversation_id, first.data["full_result"], lines=lines))
        assert len(chunk["content"]) <= READ_CHUNK_CHARS
        assert len(json.dumps(chunk)) <= MAX_INLINE_TOOL_RESULT_BYTES
        text += chunk["content"]
        lines = chunk.get("next_lines")
        chunks += 1
    assert chunks > 1 and json.loads(text) == {"steps": steps}


def test_a_long_text_field_is_saved_on_its_own_and_no_long_line_is_cut(tmp_path) -> None:
    """program.get's `text` is a whole markdown program in one JSON string: one line of the
    saved JSON. It is also saved as its own file, and paging splits long lines, never cuts them."""
    from automailic.tool_framework import ToolResult
    from automailic.vfs import READ_CHUNK_CHARS, VirtualFileSystem

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    conversation = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
    program = "".join(f"## Step {i}\n\n```yaml\nwhen:\n  sender: s{i}@x.com\ndo: [stop]\n```\n\n" for i in range(300))
    result = ToolResult(success=True, data={"text": program, "scope": "mailbox:primary"})
    saved = asyncio.run(runtime.tool_registry._store_large_result_if_needed(conversation, result, tool_name="rules.list"))
    text_ref = saved.data["text_fields"]["text"]
    assert text_ref == "/workspace/results/rules.list-1.text.md" and text_ref in saved.data["how_to_read"]

    vfs = VirtualFileSystem(runtime.persistence, None)

    def read_all(ref: str) -> str:
        out, lines = "", "1-200"
        while lines:
            chunk = asyncio.run(vfs.read("tenant_a", conversation_id, ref, lines=lines))
            assert len(chunk["content"]) <= READ_CHUNK_CHARS
            out += chunk["content"]
            lines = chunk.get("next_lines")
        return out

    assert read_all(text_ref) == program
    # The JSON copy holds the same text on one very long line; paging still returns all of it.
    import json

    assert json.loads(read_all(saved.data["full_result"]))["text"] == program
