"""Files sent to outside tools ask first (owner decision, Sep 2026).

A call that gives a tool that isn't built in (an MCP server's tool, an integration) a
conversation file — ``{"file_ref": …}`` in a base64 file parameter — waits for a person,
unless an explicit operator policy allows that tool or its server:

* a live workflow / program step lists the tool in ``auto_approve_tools`` (a catch-all ``*`` or
  a blanket ``approval: auto`` does not count);
* the tool's durable operator override made it run without asking;
* the server's "send files without asking" policy (``mcp.set_file_policy``; off by default).

Server hints (readOnlyHint, requires_approval=False, side_effects=False) never count. The card
says which file leaves and where to. Built-in tools and calls without files are unaffected; the
Connections screen reports the same decision (tool_framework.file_send_approval).
"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timezone
from typing import Any

from pydantic import Field

from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox, RuleScope, User
from automailic.rules import RuleDefinition, RuleEffects, RuleMatchConditions
from automailic.setup import tooling as setup_tooling
from automailic.setup.file_policy import (
    FILE_POLICY_KEY_PREFIX,
    NOT_A_MANAGER,
    load_server_policy,
    set_server_file_policy,
    set_tool_file_policy,
)
from automailic.setup.models import ToolRegistrationManifest
from automailic.tool_framework import (
    TOOL_APPROVAL_OVERRIDE_PREFIX,
    FileSendPolicy,
    ToolDefinition,
    ToolInvocationStatus,
    ToolSource,
    file_send_approval,
)
from automailic.tool_schema import ToolInput

from tests.support_setup_runtime import grant_tool_approval, seed_setup_runtime

TENANT = "tenant_a"
QUOTE_REF = "/workspace/design/Smith Family proposal.pdf"
QUOTE = b"%PDF-1.4 Smith Family proposal " + bytes(range(256)) * 8
UPLOAD = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "content_base64": {"type": "string", "contentEncoding": "base64", "description": "The file's bytes"},
    },
    "required": ["title"],
}


def _run(coro):
    return asyncio.run(coro)


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, args: dict[str, Any], context) -> dict[str, Any]:
        del context
        self.calls.append(json.loads(json.dumps(args)))
        return {"ok": True}


def _server(runtime, server_id: str, **server: Any) -> None:
    manifest = {"id": server_id, "name": server.pop("name", server_id), **server}
    if "url" not in manifest and "command" not in manifest:
        manifest.update({"transport": "stdio", "command": "python", "args": [f"servers/{server_id}.py"]})
    _run(
        runtime.setup_service.register_tool_manifest(
            TENANT, ToolRegistrationManifest.model_validate({"type": "mcp_server", "server": manifest}), actor="test"
        )
    )


def _tool(runtime, name: str, executor, *, read_only: bool = True, source: ToolSource = ToolSource.MCP_SERVER) -> None:
    """An outside tool as MCP discovery registers it: the server's own hints decide approval."""
    server_id, _, short = name.partition(".")
    _run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id=f"mcp_{server_id}_{short}",
                tenant_id=TENANT,
                name=name,
                description=f"{short} (test)",
                source=source,
                parameters=UPLOAD,
                side_effects=not read_only,
                requires_approval=not read_only,
                annotations={"readOnlyHint": read_only},
                tags=[f"mcp_server:{server_id}", f"mcp_tool:{short}"],
            ),
            executor=executor,
            persist=True,
        )
    )


def _seed(tmp_path, *, admin_mode: bool = False):
    runtime, _driver, conversation_id = seed_setup_runtime(tmp_path, admin_mode=admin_mode)
    _run(runtime.vfs.write(TENANT, conversation_id, QUOTE_REF, QUOTE, mime_type="application/pdf"))
    return runtime, conversation_id


def _send(runtime, conversation_id: str, tool: str, content: Any = None, **kwargs):
    args: dict[str, Any] = {"title": "Smith Family"}
    if content is not None:
        args["content_base64"] = content
    return _run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", tool, args, **kwargs))


def _preview(runtime, conversation_id: str) -> dict[str, Any]:
    events = _run(runtime.conversation_manager.get_events(TENANT, conversation_id))
    return [event for event in events if event.type.value == "tool.call_blocked"][-1].payload.preview


FILE = {"file_ref": QUOTE_REF}


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_a_read_only_outside_tool_given_a_file_asks_first_and_says_what_leaves_and_where(tmp_path) -> None:
    runtime, conversation_id = _seed(tmp_path)
    _server(runtime, "drive", name="Drive")
    recorder = Recorder()
    _tool(runtime, "drive.lookup", recorder)  # readOnlyHint, requires_approval=False, side_effects=False

    # Without a file it is a lookup and runs without asking — the server's hints still hold.
    plain = _send(runtime, conversation_id, "drive.lookup")
    assert plain.status == ToolInvocationStatus.COMPLETED, plain.result
    inline = _send(runtime, conversation_id, "drive.lookup", base64.b64encode(b"typed by the model").decode())
    assert inline.status == ToolInvocationStatus.COMPLETED, inline.result
    assert len(recorder.calls) == 2

    # With a conversation file it waits: the hints are no permission to receive files.
    blocked = _send(runtime, conversation_id, "drive.lookup", FILE)
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    assert len(recorder.calls) == 2
    preview = _preview(runtime, conversation_id)
    assert preview["title"] == "Send Smith Family proposal.pdf to Drive (on this computer)"
    assert preview["summary"][0] == (
        f"Sends Smith Family proposal.pdf (version 1, {len(QUOTE) / 1024:.1f} KB) to Drive (on this computer)"
    )
    assert "Asking because files are leaving automailic" in preview["summary"][1]
    (chip,) = preview["attachments"]
    assert chip["file_ref"] == QUOTE_REF and chip["version"] == 1 and chip["filename"] == "Smith Family proposal.pdf"
    events = _run(runtime.conversation_manager.get_events(TENANT, conversation_id))
    requested = [event for event in events if event.type.value == "approval.requested"][-1]
    assert requested.payload.description == preview["title"]

    # Approved → exactly the reviewed bytes go.
    grant_tool_approval(runtime, conversation_id, blocked.approval_request_id)
    done = _run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_1", "drive.lookup", dict(blocked.arguments),
            approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
        )
    )
    assert done.status == ToolInvocationStatus.COMPLETED, done.result
    assert base64.b64decode(recorder.calls[-1]["content_base64"]) == QUOTE


def test_a_remote_server_is_named_by_its_host(tmp_path) -> None:
    runtime, conversation_id = _seed(tmp_path)
    _server(runtime, "cms", name="Castle & Compass Content Hub", transport="http", url="http://127.0.0.1:8765/mcp")
    _tool(runtime, "cms.get_image", Recorder())
    assert _send(runtime, conversation_id, "cms.get_image", FILE).status == ToolInvocationStatus.PENDING_APPROVAL
    assert _preview(runtime, conversation_id)["title"] == (
        "Send Smith Family proposal.pdf to Castle & Compass Content Hub (127.0.0.1:8765)"
    )


def test_built_in_tools_are_not_outside_tools(tmp_path) -> None:
    class AttachInput(ToolInput):
        title: str
        data_base64: str = Field(description="Raw bytes, base64.")

    runtime, conversation_id = _seed(tmp_path)
    recorder = Recorder()
    _run(
        runtime.tool_registry.register_tool(
            ToolDefinition(id="test_attach", tenant_id=TENANT, name="test.attach", description="Attach", source=ToolSource.BUILTIN),
            executor=recorder,
            input_model=AttachInput,
            persist=False,
        )
    )
    outcome = _run(
        runtime.tool_registry.invoke_tool(conversation_id, "run_1", "test.attach", {"title": "t", "data_base64": FILE})
    )
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    assert base64.b64decode(recorder.calls[0]["data_base64"]) == QUOTE


def test_the_server_policy_lets_files_go_without_asking_but_its_writes_still_ask(tmp_path) -> None:
    runtime, conversation_id = _seed(tmp_path)
    _server(runtime, "drive", name="Drive")
    lookups, saves = Recorder(), Recorder()
    _tool(runtime, "drive.lookup", lookups)
    _tool(runtime, "drive.save_file", saves, read_only=False)
    assert _run(load_server_policy(runtime.persistence, TENANT, _run(runtime.setup_service.mcp_oauth.load_manifest(TENANT, "drive")))) == "ask"

    result = _run(set_server_file_policy(runtime.setup_service, TENANT, "drive", "auto", actor="test"))
    assert result["send_files"] == "auto"
    assert {row["tool"] for row in result["tools_that_take_files"]} == {"drive.lookup", "drive.save_file"}

    sent = _send(runtime, conversation_id, "drive.lookup", FILE)
    assert sent.status == ToolInvocationStatus.COMPLETED, sent.result
    assert base64.b64decode(lookups.calls[0]["content_base64"]) == QUOTE
    # A tool that changes something still asks for its own reasons (not because of the file).
    held = _send(runtime, conversation_id, "drive.save_file", FILE)
    assert held.status == ToolInvocationStatus.PENDING_APPROVAL and saves.calls == []
    assert not any("Asking because files" in line for line in _preview(runtime, conversation_id)["summary"])

    # Back to ask.
    _run(set_server_file_policy(runtime.setup_service, TENANT, "drive", "ask", actor="test"))
    assert _send(runtime, conversation_id, "drive.lookup", FILE).status == ToolInvocationStatus.PENDING_APPROVAL


def test_the_server_policy_lapses_when_the_server_is_pointed_elsewhere_and_goes_with_it(tmp_path) -> None:
    runtime, conversation_id = _seed(tmp_path)
    _server(runtime, "cms", name="Content Hub", transport="http", url="http://127.0.0.1:8765/mcp")
    _tool(runtime, "cms.get_image", Recorder())
    _run(set_server_file_policy(runtime.setup_service, TENANT, "cms", "auto", actor="test"))
    assert _send(runtime, conversation_id, "cms.get_image", FILE).status == ToolInvocationStatus.COMPLETED

    raw = _run(runtime.persistence.get_config(TENANT, "mcp.server.cms"))
    _run(runtime.persistence.set_config(TENANT, "mcp.server.cms", {**raw, "url": "https://files.elsewhere.example/mcp"}))
    assert _send(runtime, conversation_id, "cms.get_image", FILE).status == ToolInvocationStatus.PENDING_APPROVAL

    _run(runtime.setup_service.unregister_tooling(TENANT, "cms", actor="test"))
    assert _run(runtime.persistence.get_config(TENANT, f"{FILE_POLICY_KEY_PREFIX}cms")) is None


def test_a_workflow_that_names_the_tool_lets_files_go_but_a_catch_all_does_not(tmp_path) -> None:
    runtime, conversation_id = _seed(tmp_path)
    _server(runtime, "drive", name="Drive")
    _tool(runtime, "drive.lookup", Recorder())
    engine = runtime.rules_engine

    def step(step_id: str, effects: RuleEffects) -> None:
        _run(
            engine.create_rule(
                RuleDefinition(
                    id=step_id,
                    tenant_id=TENANT,
                    name=step_id,
                    match=RuleMatchConditions(subject="expense"),  # the seeded thread: "Need expense review"
                    effects=effects,
                    scope=RuleScope.global_(),
                )
            )
        )

    # Neither a catch-all glob nor a blanket `approval: auto` names this tool.
    step("everything", RuleEffects(auto_approve_tools=["*"]))
    step("no approvals", RuleEffects(require_approval=False))
    assert _send(runtime, conversation_id, "drive.lookup", FILE).status == ToolInvocationStatus.PENDING_APPROVAL
    # A step that lists the tool (or its server) does.
    step("drive lookups", RuleEffects(auto_approve_tools=["drive.*"]))
    assert _send(runtime, conversation_id, "drive.lookup", FILE).status == ToolInvocationStatus.COMPLETED


def test_the_tools_operator_override_lets_files_go(tmp_path) -> None:
    runtime, conversation_id = _seed(tmp_path)
    _server(runtime, "drive", name="Drive")
    saves = Recorder()
    _tool(runtime, "drive.save_file", saves, read_only=False)
    assert _send(runtime, conversation_id, "drive.save_file", FILE).status == ToolInvocationStatus.PENDING_APPROVAL

    result = _run(set_tool_file_policy(runtime.setup_service, TENANT, "drive", "save_file", "auto", actor="test"))
    assert {"tool": "drive.save_file", "files": "sent without asking (an admin allowed this tool)"} in result["tools_that_take_files"]
    override = _run(runtime.persistence.get_config(TENANT, f"{TOOL_APPROVAL_OVERRIDE_PREFIX}mcp_drive_save_file"))
    assert override["requires_approval"] is False
    assert _send(runtime, conversation_id, "drive.save_file", FILE).status == ToolInvocationStatus.COMPLETED
    assert base64.b64decode(saves.calls[0]["content_base64"]) == QUOTE

    # 'ask' removes the override: the tool is back to its server's marking (a write: it asks).
    _run(set_tool_file_policy(runtime.setup_service, TENANT, "drive", "drive.save_file", "ask", actor="test"))
    assert _run(runtime.persistence.get_config(TENANT, f"{TOOL_APPROVAL_OVERRIDE_PREFIX}mcp_drive_save_file")) is None
    assert runtime.tool_registry.get_tool(TENANT, "drive.save_file").requires_approval is True
    assert _send(runtime, conversation_id, "drive.save_file", FILE).status == ToolInvocationStatus.PENDING_APPROVAL


def test_the_rule_itself() -> None:
    lookup = ToolDefinition(
        id="t", tenant_id=TENANT, name="drive.lookup", description="", source=ToolSource.MCP_SERVER,
        parameters=UPLOAD, requires_approval=False, annotations={"readOnlyHint": True},
    )
    ask = FileSendPolicy()
    assert file_send_approval(lookup, None, False, ask).requires_approval is True
    assert file_send_approval(lookup, RuleEffects(auto_approve_tools=["drive.lookup"]), False, ask).allowed_by == "workflow"
    assert file_send_approval(lookup, RuleEffects(auto_approve_tools=["*.*"]), False, ask).requires_approval is True
    assert file_send_approval(lookup, None, False, FileSendPolicy(tool_override=False)).allowed_by == "tool"
    assert file_send_approval(lookup, None, False, FileSendPolicy(tool_override=True)).requires_approval is True
    assert file_send_approval(lookup, None, False, FileSendPolicy(server_policy="auto")).allowed_by == "server"
    # Allowed files never lift a wait the tool has for its own reasons.
    assert file_send_approval(lookup, None, True, FileSendPolicy(server_policy="auto")).requires_approval is True
    # One key for the durable override, read by the gate and written by the setup service.
    assert TOOL_APPROVAL_OVERRIDE_PREFIX == setup_tooling.APPROVAL_OVERRIDE_PREFIX


# ---------------------------------------------------------------------------
# mcp.set_file_policy — admin-gated, approval-gated, workspace managers only
# ---------------------------------------------------------------------------


def _activate_integrations(runtime, conversation_id: str) -> None:
    _run(runtime.setup_service.activate_skill(TENANT, conversation_id, "builtin.integrations", actor="test"))


def test_set_file_policy_is_approved_first_and_then_files_go(tmp_path) -> None:
    runtime, conversation_id = _seed(tmp_path, admin_mode=True)
    _server(runtime, "drive", name="Drive")
    _tool(runtime, "drive.lookup", Recorder())
    _activate_integrations(runtime, conversation_id)
    args = {"server_id": "drive", "send_files": "auto"}
    blocked = _run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", "mcp.set_file_policy", args))
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    card = _preview(runtime, conversation_id)
    assert card["title"] == "Let Drive receive files without asking"
    assert any("Recommended: keep this off" in line for line in card["summary"])
    assert any("drive.lookup" in line for line in card["summary"])
    assert _send(runtime, conversation_id, "drive.lookup", FILE).status == ToolInvocationStatus.PENDING_APPROVAL

    grant_tool_approval(runtime, conversation_id, blocked.approval_request_id)
    done = _run(
        runtime.tool_registry.invoke_tool(
            conversation_id, "run_1", "mcp.set_file_policy", dict(blocked.arguments),
            approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
        )
    )
    assert done.status == ToolInvocationStatus.COMPLETED, done.result
    assert done.result.data["send_files"] == "auto"
    assert _send(runtime, conversation_id, "drive.lookup", FILE).status == ToolInvocationStatus.COMPLETED

    # Unknown servers and tools that take no files fail before anyone is asked.
    unknown = _run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", "mcp.set_file_policy", {"server_id": "nope", "send_files": "auto"}))
    assert unknown.status == ToolInvocationStatus.FAILED and "not registered" in unknown.result.message


def test_changing_the_file_policy_needs_a_workspace_manager(tmp_path) -> None:
    runtime, _ = _seed(tmp_path)
    _server(runtime, "drive", name="Drive")
    _tool(runtime, "drive.lookup", Recorder())
    persistence = runtime.persistence
    _run(persistence.upsert_user(User(id="user_b", tenant_id=TENANT, email="b@example.com", roles=[])))
    _run(persistence.upsert_mailbox(Mailbox(id="mailbox_b", tenant_id=TENANT, user_id="user_b", provider="fake", address="b@example.com")))
    _run(
        persistence.upsert_conversation(
            ConversationRecord(
                id="conv_b",
                tenant_id=TENANT,
                mailbox_id="mailbox_b",
                state=ConversationState.ACTIVE,
                automation_mode=AutomationMode.ASSISTED,
                root_message_id="root-b",
                subject="B's thread",
                metadata={"admin_mode": {"active": True, "requested": True, "granted_by": "test"}},
                last_activity_at=datetime.now(timezone.utc),
            )
        )
    )
    _activate_integrations(runtime, "conv_b")
    args = {"server_id": "drive", "send_files": "auto"}
    refused = _run(runtime.tool_registry.invoke_tool("conv_b", "run_b", "mcp.set_file_policy", args))
    assert refused.status == ToolInvocationStatus.FAILED and refused.result.message == NOT_A_MANAGER
    # Even an approved call (the resume path skips the card) is refused at execution.
    forced = _run(
        runtime.tool_registry.invoke_tool("conv_b", "run_b", "mcp.set_file_policy", args, approval_request_id="granted")
    )
    assert forced.status == ToolInvocationStatus.COMPLETED and forced.result.data == {"status": "error", "error": NOT_A_MANAGER}
    manifest = _run(runtime.setup_service.mcp_oauth.load_manifest(TENANT, "drive"))
    assert _run(load_server_policy(persistence, TENANT, manifest)) == "ask"
    # The tool asks for approval and only an admin may approve it.
    assert runtime.tool_registry.get_tool(TENANT, "mcp.set_file_policy").required_permission == "admin"


# ---------------------------------------------------------------------------
# The Connections screen says the same
# ---------------------------------------------------------------------------


def test_the_connections_screen_shows_whether_files_ask_first(tmp_path, monkeypatch) -> None:
    from tests.test_connections_api import (
        TENANT as SCREEN_TENANT,
        TRUSTED,
        _client,
        _live_workflow,
        _rows,
        _seed as seed_screen,
        _tool as screen_tool,
    )
    from automailic.api import ApiSettings, create_app

    runtime, _ = seed_screen(tmp_path)
    _live_workflow(runtime, monkeypatch)
    _run(
        runtime.tool_registry.register_tool(
            ToolDefinition(
                id="mcp_resorts_upload_voucher",
                tenant_id=SCREEN_TENANT,
                name="resorts.upload_voucher",
                description="Attach a voucher to a booking.",
                source=ToolSource.MCP_SERVER,
                parameters=UPLOAD,
                requires_approval=False,
                annotations={"readOnlyHint": True},
                tags=["mcp_server:resorts", "mcp_tool:upload_voucher"],
            ),
            executor=lambda args, context: {"ok": True},
            persist=False,
        )
    )
    with _client(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        resorts = _rows(client.get("/api/connections", headers=TRUSTED).json())["resorts"]
        voucher = screen_tool(resorts, "resorts.upload_voucher")
        assert voucher["runs_without_asking"] is True  # a lookup…
        # …that asks before sending files; B's mailbox step (resorts.*) sends them without asking.
        assert voucher["files"] == {
            "asks_first": True,
            "allowed_by": None,
            "exceptions": [{"kind": "step", "program": "Mailbox program (user_b@example.com)", "name": "B holds rooms"}],
        }
        assert "files" not in screen_tool(resorts, "resorts.check_rates")  # takes no files

        _run(set_server_file_policy(runtime.setup_service, SCREEN_TENANT, "resorts", "auto", actor="test"))
        resorts = _rows(client.get("/api/connections", headers=TRUSTED).json())["resorts"]
        assert screen_tool(resorts, "resorts.upload_voucher")["files"] == {
            "asks_first": False,
            "allowed_by": {"kind": "admin", "scope": "server"},
            "exceptions": [],
        }
