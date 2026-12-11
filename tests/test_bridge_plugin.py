"""The Claude Code plugin + local marketplace under ``integrations/claude-code`` stay in step with
the code: the MCP command and tool names it references exist, and the SessionStart hook is safe.

(Offline schema validation is done with ``claude plugin validate --strict``; see
docs/claude-code-bridge.md. These tests only guard against drift from the Python side.)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from automailic.bridge.client import BridgeClient, BridgeClientConfig
from automailic.bridge.localfiles import LocalFilePolicy
from automailic.bridge.mcp_server import build_server
from automailic.bridge.service import MARKETPLACE_NAME, PLUGIN_NAME, plugin_marketplace_dir

ROOT = Path(__file__).resolve().parents[1] / "integrations" / "claude-code"
PLUGIN = ROOT / "plugins" / "automailic"


def _frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text()
    assert text.startswith("---\n"), path
    block = text.split("---\n", 2)[1]
    fields: dict[str, str] = {}
    for line in block.splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def test_marketplace_and_manifest_are_consistent() -> None:
    marketplace = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert marketplace["name"] == MARKETPLACE_NAME
    (entry,) = marketplace["plugins"]
    assert entry["name"] == manifest["name"] == PLUGIN_NAME
    assert (ROOT / entry["source"]).resolve() == PLUGIN.resolve()
    assert plugin_marketplace_dir() == ROOT.resolve()
    for key, option in manifest["userConfig"].items():
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        assert {"type", "title", "description"} <= set(option), key
    assert manifest["userConfig"]["automailic_token"]["sensitive"] is True
    assert manifest["channels"] == [{"server": "automailic", "displayName": "Automailic"}]


def test_mcp_config_launches_mcp_serve_with_user_config() -> None:
    config = json.loads((PLUGIN / ".mcp.json").read_text())
    server = config["mcpServers"]["automailic"]
    assert server["type"] == "stdio" and server["args"] == ["mcp-serve"]
    assert server["command"] == "${user_config.automailic_command}"
    assert server["env"] == {
        "AUTOMAILIC_URL": "${user_config.automailic_url}",
        "AUTOMAILIC_TOKEN": "${user_config.automailic_token}",
    }


def test_skill_allowed_tools_exist_on_the_server(tmp_path) -> None:
    client = BridgeClient(BridgeClientConfig(url="http://x", token=None))
    server = build_server(
        client,
        LocalFilePolicy([tmp_path], project=tmp_path),
        scopes={"approvals:decide", "mail:search", "admin:read", "mail:triage"},  # every scope-gated tool
    )
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    asyncio.run(client.aclose())
    skills = sorted((PLUGIN / "skills").glob("*/SKILL.md"))
    assert [path.parent.name for path in skills] == ["automailic", "automailic-admin", "automailic-documents"]
    for path in skills:
        fields = _frontmatter(path)
        assert fields["name"] == path.parent.name and fields["description"]
        for tool in fields.get("allowed-tools", "").split():
            prefix = "mcp__plugin_automailic_automailic__"
            assert tool.startswith(prefix), tool
            assert tool.removeprefix(prefix) in names, tool
            # Never pre-approve anything that acts on automailic.
            assert tool.removeprefix(prefix) not in {
                "decide_approval", "send_message", "upload_file", "complete_task", "request_batch", "request_undo",
            }
    command = _frontmatter(PLUGIN / "commands" / "automailic-tasks.md")
    assert command["description"]


def test_session_start_hook_runs_the_brief_listing(tmp_path) -> None:
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())
    (entry,) = hooks["hooks"]["SessionStart"]
    (hook,) = entry["hooks"]
    assert hook["command"] == "${CLAUDE_PLUGIN_ROOT}/scripts/session-start.sh"
    assert hook["args"] == ["${user_config.automailic_command}"]
    script = PLUGIN / "scripts" / "session-start.sh"
    assert os.access(script, os.X_OK)

    fake = tmp_path / "automailic"
    fake.write_text('#!/bin/sh\necho "called: $*"\n')
    fake.chmod(0o755)
    ran = subprocess.run([str(script), str(fake)], capture_output=True, text=True, timeout=10)
    assert ran.returncode == 0 and ran.stdout.strip() == "called: bridge tasks list --brief"

    # A missing CLI never breaks the session: silent success.
    missing = subprocess.run([str(script), str(tmp_path / "nope")], capture_output=True, text=True, timeout=10)
    assert missing.returncode == 0 and missing.stdout == ""
    bare = subprocess.run(
        [str(script), "definitely-not-installed-automailic"], capture_output=True, text=True, timeout=10
    )
    assert bare.returncode == 0 and bare.stdout == ""


@pytest.mark.parametrize("path", sorted(str(p.relative_to(PLUGIN)) for p in PLUGIN.rglob("*") if p.is_file()))
def test_plugin_files_have_no_secrets(path: str) -> None:
    text = (PLUGIN / path).read_text(errors="replace")
    assert "acapp_" not in text
