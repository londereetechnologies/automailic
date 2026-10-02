"""End-to-end MCP tests against a real stdio server (tests/fixtures/mcp_demo_server.py).

Everything runs through the real stack: manifest registration → refresh (discovery over
a live subprocess) → ``ToolRegistry.invoke_tool`` (approval gate, events) → the MCP
executor (pooled session, raw ``CallToolResult``) → files in the conversation's VFS.

Each test drives one event loop (``asyncio.run``) so a pooled session is observable
across calls, and closes the pool before the loop ends. The last two tests exercise the
delivery/override helpers directly (no subprocess).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp")
pytest.importorskip("fastmcp")

from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event  # noqa: E402
from automailic.setup.models import ToolRegistrationManifest  # noqa: E402
from automailic.tool_framework import ToolInvocationStatus  # noqa: E402

from tests.support_setup_runtime import seed_setup_runtime  # noqa: E402

FIXTURE_SERVER = str(Path(__file__).resolve().parent / "fixtures" / "mcp_demo_server.py")
# An absolute interpreter path passes the stdio sandbox allowlist; the fixture only needs
# the `mcp` package from this interpreter's site-packages (no PYTHONPATH).
PYTHON = sys.executable
PDF_NAME = "Smith Family - Walt Disney World Proposal (CC-2027-0142).pdf"
PREVIEW_NAME = "Smith Family - Walt Disney World Proposal (CC-2027-0142)-preview-1.png"


def _demo_manifest(server_id: str = "demo") -> ToolRegistrationManifest:
    return ToolRegistrationManifest.model_validate(
        {
            "type": "mcp_server",
            "server": {
                "id": server_id,
                "name": "Demo Agency",
                "transport": "stdio",
                "command": PYTHON,
                "args": [FIXTURE_SERVER],
            },
        }
    )


async def _connect(runtime, conversation_id: str, server_id: str = "demo") -> dict[str, Any]:
    setup = runtime.setup_service
    await setup.register_tool_manifest("tenant_a", _demo_manifest(server_id), actor="test")
    refreshed = await setup.refresh_mcp_server("tenant_a", server_id, actor="test")
    assert refreshed["connected"] is True, refreshed
    # MCP tools are skill-gated: the server's generated skill unlocks them.
    await setup.activate_skill("tenant_a", conversation_id, f"mcp.{server_id}", actor="test")
    return refreshed


async def _invoke(runtime, conversation_id: str, tool: str, args: dict[str, Any], *, approve: bool = True):
    registry = runtime.tool_registry
    outcome = await registry.invoke_tool(conversation_id, "run_1", tool, args)
    if outcome.status != ToolInvocationStatus.PENDING_APPROVAL or not approve:
        return outcome
    await runtime.conversation_manager.append_event(
        "tenant_a",
        conversation_id,
        create_event(
            conversation_id,
            EventType.APPROVAL_GRANTED,
            EventSource(kind="user", identity="user_a"),
            ApprovalGrantedPayload(request_id=outcome.approval_request_id or "", granted_by="user_a"),
        ),
        dispatch_wake=False,
    )
    return await registry.invoke_tool(
        conversation_id,
        "run_1",
        tool,
        args,
        approval_request_id=outcome.approval_request_id,
        call_id=outcome.call_id,
    )


def test_real_server_results_tools_files_and_approval(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    setup = runtime.setup_service

    async def scenario() -> None:
        try:
            refreshed = await _connect(runtime, conversation_id)
            by_name = {tool["name"]: tool for tool in refreshed["tools"]}
            # Annotation-driven approval: readOnlyHint tools run without approval.
            assert by_name["demo.quote_price"]["requires_approval"] is False
            assert by_name["demo.whoami"]["requires_approval"] is False
            assert by_name["demo.render_quote"]["requires_approval"] is True
            assert refreshed["auto_run_count"] == 2
            quote_def = runtime.tool_registry.get_tool("tenant_a", "demo.quote_price")
            assert quote_def.side_effects is False
            assert quote_def.annotations == {"title": "Quote a package price", "readOnlyHint": True, "openWorldHint": False}
            listed = {tool["name"]: tool for tool in setup.list_tools("tenant_a")}
            assert listed["demo.quote_price"]["annotations"]["readOnlyHint"] is True
            assert listed["demo.quote_price"]["requires_approval"] is False
            assert listed["demo.notify"]["requires_approval"] is True
            skill = await setup.get_skill("tenant_a", "mcp.demo")
            assert "`demo.quote_price` (read-only, runs without approval)" in skill.instructions
            assert "`demo.render_quote` (needs approval)" in skill.instructions
            assert "/workspace/demo/" in skill.instructions and "file_ref" in skill.instructions

            # (a) read-only JSON-text tool: no approval round-trip, JSON parsed.
            quote = await _invoke(runtime, conversation_id, "demo.quote_price", {"package": "MK"}, approve=False)
            assert quote.status == ToolInvocationStatus.COMPLETED
            assert quote.result.data == {"package": "MK", "nights": 3, "total": 3750.0, "currency": "USD"}

            # (b) a plain dict carrying a `message` key passes through (not a ToolResult envelope).
            blocked = await _invoke(runtime, conversation_id, "demo.notify", {"text": "x"}, approve=False)
            assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
            notify = await _invoke(runtime, conversation_id, "demo.notify", {"text": "x"})
            assert notify.status == ToolInvocationStatus.COMPLETED
            assert notify.result.data == {"message": "hi x", "count": 2}

            # (c) PDF blob + PNG preview + text → versioned /workspace files.
            first = await _invoke(runtime, conversation_id, "demo.render_quote", {"quote_id": "CC-2027-0142"})
            assert first.status == ToolInvocationStatus.COMPLETED, first.result
            data = first.result.data
            assert data["content"] == "Rendered quote CC-2027-0142 (2 pages)"
            pdf, preview = data["files"]
            assert pdf["file_ref"] == f"/workspace/demo/{PDF_NAME}"
            assert (pdf["filename"], pdf["mime_type"], pdf["version"], pdf["pages"]) == (PDF_NAME, "application/pdf", 1, 2)
            assert pdf["artifact_id"] and pdf["size_bytes"] > 0
            assert preview["file_ref"] == f"/workspace/demo/{PREVIEW_NAME}"
            # The preview is handed to the model as an image; results/events keep a marker.
            assert len(first.model_image_data_urls) == 1
            assert preview["image"].startswith("<image image/png")
            second = await _invoke(runtime, conversation_id, "demo.render_quote", {"quote_id": "CC-2027-0142"})
            assert [f["version"] for f in second.result.data["files"]] == [2, 2]  # re-render supersedes

            filename, mime, pdf_bytes = await runtime.vfs.resolve_bytes("tenant_a", conversation_id, pdf["file_ref"])
            assert (filename, mime) == (PDF_NAME, "application/pdf") and pdf_bytes.startswith(b"%PDF")
            stat = await runtime.vfs.stat("tenant_a", conversation_id, pdf["file_ref"])
            provenance = stat.metadata["provenance"]
            assert provenance["server_id"] == "demo" and provenance["tool"] == "demo.render_quote"
            assert provenance["arguments"] == {"quote_id": "CC-2027-0142"}
            assert provenance["resource_uri"].startswith("design://exports/CC-2027-0142/")
            assert provenance["pages"] == 2
            if hasattr(runtime.vfs, "resolve_file"):  # the attachment path reads pages back
                assert (await runtime.vfs.resolve_file("tenant_a", conversation_id, pdf["file_ref"])).pages == 2
            artifacts = await runtime.persistence.list_artifacts_by_conversation("tenant_a", conversation_id)
            assert {a.content.get("file_ref") for a in artifacts if a.state == "current"} >= {pdf["file_ref"], preview["file_ref"]}

            # Never base64 in the event log.
            events = await runtime.conversation_manager.get_events("tenant_a", conversation_id)
            completed = [e for e in events if e.type == EventType.TOOL_CALL_COMPLETED]
            assert completed and all(";base64," not in json.dumps(e.payload.model_dump(), default=str) for e in completed)

            # (d) a ResourceLink is fetched over the same session into a file.
            link = await _invoke(runtime, conversation_id, "demo.brochure_link", {"name": "Polynesian Village Resort"})
            [brochure] = link.result.data["files"]
            assert brochure["file_ref"] == "/workspace/demo/Polynesian Village Resort - Resort Spotlight.pdf"
            assert brochure["pages"] == 1
            # ...and an unreadable one is passed through as data.
            dead = await _invoke(runtime, conversation_id, "demo.dead_link", {})
            assert dead.result.data["files"] == []
            assert dead.result.data["links"][0]["uri"] == "https://files.example.invalid/offline/brochure.pdf"

            # (e) isError → a FAILED outcome the model sees, not a crash.
            boom = await _invoke(runtime, conversation_id, "demo.explode", {})
            assert boom.status == ToolInvocationStatus.FAILED
            assert boom.result.error_code == "McpToolCallError"
            assert "pricing engine unavailable" in boom.result.message

            # One warm subprocess served every call above.
            pids = {(await _invoke(runtime, conversation_id, "demo.whoami", {})).result.data["pid"] for _ in range(3)}
            assert len(pids) == 1
            assert setup._mcp_pool.active_session_count() == 1
        finally:
            await setup.close_mcp_sessions()

    asyncio.run(scenario())


def test_model_receives_preview_images_via_tool_return(tmp_path) -> None:
    from pydantic_ai import BinaryContent
    from pydantic_ai.messages import ToolReturn

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    setup = runtime.setup_service

    async def scenario() -> None:
        try:
            await _connect(runtime, conversation_id)
            # An operator relaxes the gate so the agent can call it inside a run.
            await setup.apply_approval_default(
                "tenant_a", "mcp_demo_render_quote", requires_approval=False, rationale="demo", actor="test"
            )
            tools = await runtime.tool_registry.build_pydantic_ai_tools("tenant_a", conversation_id, "run_1")
            render = next(tool for tool in tools if tool.name == "demo_render_quote")
            returned = await render.function(quote_id="CC-2027-0142")
            assert isinstance(returned, ToolReturn)
            assert returned.return_value["files"][1]["image"].startswith("<image image/png")
            [image] = returned.content
            assert isinstance(image, BinaryContent) and image.media_type == "image/png"
            assert image.data.startswith(b"\x89PNG")
            # A tool-level error comes back to the model as a result, not an exception.
            await setup.apply_approval_default(
                "tenant_a", "mcp_demo_explode", requires_approval=False, rationale="demo", actor="test"
            )
            tools = await runtime.tool_registry.build_pydantic_ai_tools("tenant_a", conversation_id, "run_1")
            explode = next(tool for tool in tools if tool.name == "demo_explode")
            failure = await explode.function()
            assert failure["error_code"] == "McpToolCallError" and "pricing engine unavailable" in failure["error"]
        finally:
            await setup.close_mcp_sessions()

    asyncio.run(scenario())


def test_pool_reuse_refresh_and_one_shot_fallback(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    setup = runtime.setup_service

    async def pid() -> int:
        outcome = await _invoke(runtime, conversation_id, "demo.whoami", {}, approve=False)
        assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
        return outcome.result.data["pid"]

    async def scenario() -> None:
        try:
            await _connect(runtime, conversation_id)
            warm = {await pid() for _ in range(3)}
            assert len(warm) == 1 and setup._mcp_pool.active_session_count() == 1
            # A refresh reconnects from scratch: the next call talks to a new process.
            await setup.refresh_mcp_server("tenant_a", "demo", actor="test")
            assert setup._mcp_pool.active_session_count() == 0
            assert await pid() not in warm
            # Without a pool each call is a one-shot connection (and still works).
            pool, setup._mcp_pool = setup._mcp_pool, None
            try:
                assert await pid() not in warm
                assert pool.active_session_count() == 1  # the one-shot never touched the pool
            finally:
                setup._mcp_pool = pool
        finally:
            await setup.close_mcp_sessions()
        assert setup._mcp_pool.active_session_count() == 0

    asyncio.run(scenario())


def test_operator_approval_overrides_survive_refresh_and_restart(tmp_path) -> None:
    from automailic.bootstrap import bootstrap_tenant

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    setup = runtime.setup_service

    async def scenario() -> None:
        try:
            await _connect(runtime, conversation_id)
            await setup.apply_approval_default(
                "tenant_a", "mcp_demo_notify", requires_approval=False, rationale="trusted", actor="test"
            )
            await setup.apply_approval_default(
                "tenant_a", "mcp_demo_quote_price", requires_approval=True, rationale="audit pricing", actor="test"
            )
            # A built-in tool too (built-ins are re-registered from code on every boot).
            await setup.apply_approval_default(
                "tenant_a", "builtin_config_set_branding", requires_approval=True, rationale="audit", actor="test"
            )
            refreshed = await setup.refresh_mcp_server("tenant_a", "demo", actor="test")
            by_name = {tool["name"]: tool for tool in refreshed["tools"]}
            assert by_name["demo.notify"]["requires_approval"] is False
            assert by_name["demo.quote_price"]["requires_approval"] is True
            stored = await runtime.persistence.get_config("tenant_a", "tool.approval_override.mcp_demo_notify")
            assert stored["requires_approval"] is False and stored["actor"] == "test"
            notify = await _invoke(runtime, conversation_id, "demo.notify", {"text": "y"}, approve=False)
            assert notify.status == ToolInvocationStatus.COMPLETED

            await bootstrap_tenant(runtime, "tenant_a")  # "restart": built-ins re-registered
            assert runtime.tool_registry.get_tool("tenant_a", "config.set_branding").requires_approval is True
            assert runtime.tool_registry.get_tool("tenant_a", "demo.notify").requires_approval is False

            # Removing the server drops its tools, overrides and generated skill.
            removed = await setup.unregister_tooling("tenant_a", "demo", actor="test")
            assert "mcp_demo_notify" in removed["removed_tool_ids"]
            assert await runtime.persistence.get_config("tenant_a", "tool.approval_override.mcp_demo_notify") is None
            assert "mcp.demo" not in {skill.id for skill in await setup.list_skills("tenant_a")}
        finally:
            await setup.close_mcp_sessions()

    asyncio.run(scenario())


def _sample_claude_config(project_dir_ref: str = "${CLAUDE_PROJECT_DIR}") -> dict[str, Any]:
    return {
        "mcpServers": {
            "Demo Agency": {
                "type": "stdio",
                "command": PYTHON,
                "args": [f"{project_dir_ref}/mcp_demo_server.py"],
                "env": {"DEMO_STATE_DIR": "${DEMO_STATE_DIR:-${CLAUDE_PROJECT_DIR}/.state}"},
            },
            "github": {
                "type": "http",
                "url": "https://api.githubcopilot.example/mcp/",
                "headers": {"Authorization": "Bearer ${GITHUB_PAT}"},
            },
            "crm": {
                "command": PYTHON,
                "args": [f"{project_dir_ref}/mcp_demo_server.py"],
                "env": {"CRM_API_KEY": "sk-live-do-not-store"},
            },
            "containers": {"command": "docker", "args": ["run", "-i", "some/mcp"]},
            "broken": {"command": "node", "args": ["${UNSET_SERVER_JS}"]},
        }
    }


def test_import_claude_mcp_config(tmp_path) -> None:
    runtime, _, _conversation_id = seed_setup_runtime(tmp_path)
    setup = runtime.setup_service
    config_file = tmp_path / "project" / ".mcp.json"
    config_file.parent.mkdir()
    config_file.write_text(json.dumps(_sample_claude_config()))
    fixtures_dir = str(Path(FIXTURE_SERVER).parent)

    async def scenario() -> None:
        try:
            report = await setup.import_mcp_config("tenant_a", path=str(config_file), project_dir=fixtures_dir, actor="test")
            servers = {item["name"]: item for item in report["servers"]}
            assert report["project_dir"] == fixtures_dir

            demo = servers["Demo Agency"]
            assert (demo["server_id"], demo["status"], demo["tools_discovered"]) == ("demo-agency", "connected", 7)
            assert sorted(demo["auto_run_tools"]) == ["demo-agency.quote_price", "demo-agency.whoami"]
            assert (demo["auto_run_count"], demo["approval_gated_count"]) == (2, 5)
            manifest = (await setup.list_mcp_servers("tenant_a"))[[s.id for s in await setup.list_mcp_servers("tenant_a")].index("demo-agency")]
            assert manifest.args == [FIXTURE_SERVER]
            assert manifest.env["DEMO_STATE_DIR"].value == f"{fixtures_dir}/.state"

            github = servers["github"]
            assert github["status"] == "pending_secrets"
            assert [item["field_name"] for item in github["pending_secure_inputs"]] == ["Authorization"]

            crm = servers["crm"]
            assert crm["status"] == "pending_secrets"
            assert any("not stored" in warning for warning in crm["warnings"])

            assert servers["containers"]["status"] == "error"
            assert "approved command list" in servers["containers"]["errors"][0]
            assert servers["broken"]["status"] == "error"
            assert servers["broken"]["unresolved_variables"] == ["UNSET_SERVER_JS"]
            assert report["summary"] == {"connected": 1, "pending_secrets": 2, "error": 2}

            # The literal secret never reached storage.
            for key in await runtime.persistence.list_config_keys("tenant_a"):
                assert "sk-live-do-not-store" not in json.dumps(await runtime.persistence.get_config("tenant_a", key), default=str)

            # Re-import: skipped unless overwrite.
            again = await setup.import_mcp_config("tenant_a", path=str(config_file), project_dir=fixtures_dir, only=["Demo Agency"], actor="test")
            assert [item["status"] for item in again["servers"]] == ["skipped"]
            replaced = await setup.import_mcp_config(
                "tenant_a", json.dumps(_sample_claude_config()), project_dir=fixtures_dir, only=["demo-agency"], overwrite=True, actor="test"
            )
            assert [item["status"] for item in replaced["servers"]] == ["connected"]
        finally:
            await setup.close_mcp_sessions()

    asyncio.run(scenario())


def test_import_via_rest_and_cli(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from automailic import cli
    from automailic.api import ApiSettings, create_app

    fixtures_dir = str(Path(FIXTURE_SERVER).parent)
    only_demo = {"mcpServers": {"Demo Agency": _sample_claude_config()["mcpServers"]["Demo Agency"]}}

    # REST: POST /api/mcp/import (inline config), then the tools are listed with annotations.
    runtime, _, _ = seed_setup_runtime(tmp_path / "api")
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        headers = {"X-Tenant-Id": "tenant_a"}
        resp = client.post("/api/mcp/import", json={"config": only_demo, "project_dir": fixtures_dir}, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["servers"][0]["status"] == "connected"
        tools = {tool["name"]: tool for tool in client.get("/api/tools", headers=headers).json()["tools"]}
        assert tools["demo-agency.quote_price"]["annotations"]["readOnlyHint"] is True
        assert tools["demo-agency.quote_price"]["requires_approval"] is False
        bad = client.post("/api/mcp/import", json={}, headers=headers)
        assert bad.status_code == 400

    # CLI: automailic mcp import <path> --project-dir … / automailic mcp remove <id>.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "is_server_running", lambda config: False)
    runner = CliRunner()
    assert runner.invoke(cli.app, ["quickstart", "--configure-only"]).exit_code == 0
    config_file = tmp_path / "cli.mcp.json"
    config_file.write_text(json.dumps(only_demo))
    imported = runner.invoke(cli.app, ["mcp", "import", str(config_file), "--project-dir", fixtures_dir, "--only", "Demo Agency"])
    assert imported.exit_code == 0, imported.output
    assert json.loads(imported.stdout)["servers"][0]["status"] == "connected"
    removed = runner.invoke(cli.app, ["mcp", "remove", "demo-agency"])
    assert removed.exit_code == 0, removed.output
    assert "mcp_demo-agency_quote_price" in json.loads(removed.stdout)["removed_tool_ids"]
    missing = runner.invoke(cli.app, ["mcp", "remove", "demo-agency"])
    assert missing.exit_code != 0


def test_large_file_bearing_result_keeps_files_inline(tmp_path) -> None:
    """A result over the gateway's inline cap would be swapped for a sorted-keys preview
    that pushes ``files`` out; instead the content is saved as a file and clipped."""
    from automailic.mcp_runtime import McpFilePart, McpToolOutput
    from automailic.setup.models import McpServerManifest
    from automailic.tool_framework import MAX_INLINE_TOOL_RESULT_BYTES, ToolExecutionContext

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    manifest = McpServerManifest(id="demo", name="Demo", transport="stdio", command=PYTHON)
    context = ToolExecutionContext(
        conversation_id=conversation_id,
        run_id="run_1",
        tenant_id="tenant_a",
        tool_name="demo.report",
        persistence=runtime.persistence,
    )
    rows = [{"row": index, "text": "x" * 40} for index in range(400)]
    output = McpToolOutput(
        content={"rows": rows},
        files=[McpFilePart(b"%PDF-1.4", "application/pdf", "report.pdf", "resource")],
    )
    result = asyncio.run(runtime.setup_service._deliver_mcp_output(context, manifest, "report", {}, output))

    assert len(json.dumps(result, sort_keys=True).encode()) <= MAX_INLINE_TOOL_RESULT_BYTES
    assert [f["filename"] for f in result["files"]] == ["report.pdf", "report-output.json"]
    assert "truncated" in result["content"] and "/workspace/demo/report-output.json" in result["content"]
    _, mime, full = asyncio.run(runtime.vfs.resolve_bytes("tenant_a", conversation_id, "/workspace/demo/report-output.json"))
    assert mime == "application/json" and json.loads(full) == {"rows": rows}


def test_restore_approval_override_semantics(tmp_path) -> None:
    """Change-set rollback hook: None clears the durable override; so does the value an
    MCP tool's annotations would give it anyway; anything else is pinned."""
    from automailic.mcp_runtime import McpToolInfo

    runtime, _, _ = seed_setup_runtime(tmp_path)
    setup = runtime.setup_service
    key = "tool.approval_override.mcp_demo_lookup"

    async def scenario() -> None:
        await setup._register_discovered_mcp_tool(
            "tenant_a",
            "demo",
            McpToolInfo(name="lookup", input_schema={"type": "object"}, annotations={"readOnlyHint": True}),
        )
        await setup.apply_approval_default("tenant_a", "mcp_demo_lookup", requires_approval=True, rationale="x", actor="t")
        assert (await runtime.persistence.get_config("tenant_a", key))["requires_approval"] is True
        await setup.restore_approval_override("tenant_a", "mcp_demo_lookup", False, actor="rollback")
        assert await runtime.persistence.get_config("tenant_a", key) is None  # == annotation default
        await setup.restore_approval_override("tenant_a", "mcp_demo_lookup", True, actor="rollback")
        assert (await runtime.persistence.get_config("tenant_a", key))["requires_approval"] is True
        await setup.restore_approval_override("tenant_a", "mcp_demo_lookup", None, actor="rollback")
        assert await runtime.persistence.get_config("tenant_a", key) is None

    asyncio.run(scenario())


def test_import_config_agent_tool_is_admin_gated(tmp_path) -> None:
    """mcp.import_config runs through the gateway with tools.register's posture (admin
    permission, approval-gated). Entries here need no subprocess (error / pending secret)."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    config = {
        "mcpServers": {
            "github": _sample_claude_config()["mcpServers"]["github"],
            "containers": _sample_claude_config()["mcpServers"]["containers"],
        }
    }

    async def scenario() -> None:
        await runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.integrations", actor="test")
        definition = runtime.tool_registry.get_tool("tenant_a", "mcp.import_config")
        assert definition.required_permission == "admin" and definition.default_requires_approval is True
        blocked = await _invoke(runtime, conversation_id, "mcp.import_config", {"config_json": json.dumps(config)}, approve=False)
        assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
        done = await _invoke(runtime, conversation_id, "mcp.import_config", {"config_json": json.dumps(config)})
        assert done.status == ToolInvocationStatus.COMPLETED, done.result
        statuses = {item["server_id"]: item["status"] for item in done.result.data["servers"]}
        assert statuses == {"github": "pending_secrets", "containers": "error"}
        bad = await _invoke(runtime, conversation_id, "mcp.import_config", {})
        assert bad.status == ToolInvocationStatus.FAILED and "exactly one of" in bad.result.message

    asyncio.run(scenario())
