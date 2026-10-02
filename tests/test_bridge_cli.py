"""Claude Code bridge — the CLI (``automailic apps …``, ``automailic bridge …``) and client config.

Operator commands run in-process against a (patched) saved workspace; app-client commands talk
HTTP to the real FastAPI app through ``httpx.ASGITransport``. Nothing touches the real
``~/.automailic`` (``AUTOMAILIC_HOME`` points into ``tmp_path``).
"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

import automailic.cli as cli_module
from automailic.api import ApiSettings, create_app
from automailic.bridge import cli as bridge_cli
from automailic.bridge.client import (
    BridgeClient,
    client_config_path,
    resolve_client_config,
    resolve_server_endpoint,
    write_client_config_file,
)

from tests.support_bridge import TENANT, USER, mail_attachment_ref, register_app, seed_bridge_runtime

runner = CliRunner()


@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("AUTOMAILIC_HOME", str(home_dir))
    for name in ("AUTOMAILIC_URL", "AUTOMAILIC_TOKEN", "AUTOMAILIC_CA_FILE", "CLAUDE_PLUGIN_OPTION_AUTOMAILIC_URL", "CLAUDE_PLUGIN_OPTION_AUTOMAILIC_TOKEN", "AUTOMAILIC_INSECURE_TLS"):
        monkeypatch.delenv(name, raising=False)
    return home_dir


@pytest.fixture()
def workspace(tmp_path, monkeypatch, home):
    """A seeded runtime standing in for the saved local workspace."""
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    config = cli_module.LocalCliConfig(tenant_id=TENANT, user_id=USER, data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(cli_module, "require_saved_runtime", lambda: (config, runtime))
    monkeypatch.setattr(cli_module, "close_runtime", lambda _runtime: None)
    return runtime, cid


@pytest.fixture()
def http_app(workspace, monkeypatch, tmp_path):
    """Route the bridge CLI's HTTP client into the in-process app."""
    runtime, cid = workspace
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    class ASGIBridgeClient(BridgeClient):
        def __init__(self, config, **kwargs):
            super().__init__(config, transport=httpx.ASGITransport(app=app), **kwargs)

    monkeypatch.setattr(bridge_cli, "BridgeClient", ASGIBridgeClient)
    monkeypatch.setenv("AUTOMAILIC_URL", "http://testserver")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("AUTOMAILIC_PROJECT_DIR", str(project))
    return runtime, cid, project


# --------------------------------------------------------------------------- operator commands


def test_apps_register_prints_the_token_once_and_writes_the_client_config(workspace, home) -> None:
    runtime, _cid = workspace
    result = runner.invoke(cli_module.app, ["apps", "register", "--name", "Claude Code", "--write-client-config"])
    assert result.exit_code == 0, result.output
    (app,) = asyncio.run(runtime.bridge.apps.list(TENANT))
    saved = json.loads(client_config_path().read_text())
    assert saved["app_id"] == app.id and saved["token"].startswith(f"{TENANT}.acapp_")
    assert saved["token"] in result.output  # shown once, on the operator's terminal
    assert stat.S_IMODE(client_config_path().stat().st_mode) == 0o600
    assert "claude plugin marketplace add" in result.output
    assert "claude plugin install automailic@automailic-local --scope user" in result.output
    assert "claude mcp add --transport stdio --scope user automailic" in result.output
    assert "--dangerously-load-development-channels" in result.output
    # With the client config written, the MCP command carries no token.
    mcp_line = next(line for line in result.output.splitlines() if "claude mcp add" in line)
    assert "AUTOMAILIC_TOKEN" not in mcp_line


def test_apps_register_variants(workspace) -> None:
    runtime, _cid = workspace
    only = runner.invoke(cli_module.app, ["apps", "register", "--print-mcp-command"])
    assert only.exit_code == 0 and only.output.startswith("claude mcp add --transport stdio")
    assert "AUTOMAILIC_TOKEN=" in only.output and "acapp_" in only.output

    as_json = runner.invoke(
        cli_module.app,
        ["apps", "register", "--name", "Worker", "--allow-approvals", "--allow-tool", "Bash(python3:*)", "--json"],
    )
    assert as_json.exit_code == 0, as_json.output
    data = json.loads(as_json.output)
    assert "approvals:decide" in data["app"]["scopes"]
    assert "Bash(python3:*)" in data["app"]["spawn"]["allowed_tools"]

    bad = runner.invoke(cli_module.app, ["apps", "register", "--scope", "mail:send"])
    assert bad.exit_code != 0


def test_apps_list_update_rotate_revoke(workspace) -> None:
    runtime, _cid = workspace
    app, old_token = register_app(runtime)
    listing = runner.invoke(cli_module.app, ["apps", "list"])
    assert listing.exit_code == 0 and app.id in listing.output and "[active]" in listing.output

    updated = runner.invoke(
        cli_module.app, ["apps", "update", app.id, "--no-spawn", "--allow-tool", "Bash(python3:*)", "--timeout", "120"]
    )
    assert updated.exit_code == 0, updated.output
    data = json.loads(updated.output)
    assert data["spawn"]["enabled"] is False and data["spawn"]["timeout_s"] == 120
    assert "Bash(python3:*)" in data["spawn"]["allowed_tools"]

    rotated = runner.invoke(cli_module.app, ["apps", "rotate", app.id, "--json"])
    assert rotated.exit_code == 0
    new_token = json.loads(rotated.output)["token"]
    assert new_token != old_token

    revoked = runner.invoke(cli_module.app, ["apps", "revoke", app.id])
    assert revoked.exit_code == 0 and "Revoked" in revoked.output
    assert asyncio.run(runtime.bridge.apps.get(TENANT, app.id)).revoked
    assert "[revoked]" in runner.invoke(cli_module.app, ["apps", "list", "--all"]).output


# --------------------------------------------------------------------------- app-client commands


def test_bridge_task_commands_round_trip(http_app, monkeypatch) -> None:
    runtime, cid, project = http_app
    app, token = register_app(runtime)
    monkeypatch.setenv("AUTOMAILIC_TOKEN", token)
    task, _ = asyncio.run(
        runtime.bridge.delegate(
            TENANT,
            cid,
            title="Accessibility guide",
            instructions="Large print, step-free routes.",
            input_file_refs=[mail_attachment_ref(runtime, cid)],
        )
    )

    who = runner.invoke(cli_module.app, ["bridge", "whoami"])
    assert who.exit_code == 0, who.output
    assert json.loads(who.output)["app"]["id"] == app.id

    brief = runner.invoke(cli_module.app, ["bridge", "tasks", "list", "--brief"])
    assert brief.exit_code == 0
    assert brief.output.startswith("automailic: 1 delegated task(s) waiting") and task.id in brief.output

    claimed = runner.invoke(cli_module.app, ["bridge", "tasks", "claim", task.id])
    assert claimed.exit_code == 0, claimed.output
    assert "Large print, step-free routes." in claimed.output
    inputs = project.resolve() / "automailic-files" / "tasks" / task.id / "inputs" / "expenses.csv"
    assert inputs.read_bytes() == b"name,amount\ntravel,1200\n"

    output = project / "guide.pdf"
    output.write_bytes(b"%PDF guide")
    done = runner.invoke(
        cli_module.app, ["bridge", "tasks", "complete", task.id, "--summary", "guide.pdf", "--output", str(output)]
    )
    assert done.exit_code == 0, done.output
    assert f"/workspace/claude-code/{task.id}/guide.pdf" in done.output

    refused = runner.invoke(
        cli_module.app, ["bridge", "tasks", "complete", task.id, "--summary", "x", "--output", str(project / ".env")]
    )
    assert refused.exit_code == 1 and "error:" in refused.output

    empty = runner.invoke(cli_module.app, ["bridge", "tasks", "list", "--brief"])
    assert empty.exit_code == 0 and empty.output == ""


def test_bridge_file_and_message_commands(http_app, monkeypatch) -> None:
    runtime, cid, project = http_app
    _app, token = register_app(runtime)
    monkeypatch.setenv("AUTOMAILIC_TOKEN", token)
    (project / "rates.csv").write_text("room,price\n")

    pushed = runner.invoke(cli_module.app, ["bridge", "files", "push", cid, str(project / "rates.csv")])
    assert pushed.exit_code == 0, pushed.output
    assert json.loads(pushed.output)["file_ref"] == "/workspace/claude-code/uploads/rates.csv"

    listing = runner.invoke(cli_module.app, ["bridge", "files", "list", cid])
    assert "/workspace/claude-code/uploads/rates.csv" in listing.output and "(untrusted)" in listing.output

    pulled = runner.invoke(cli_module.app, ["bridge", "files", "pull", cid, "/workspace/claude-code/uploads/rates.csv"])
    assert pulled.exit_code == 0, pulled.output
    assert Path(pulled.output.strip()).read_text() == "room,price\n"
    outside = runner.invoke(
        cli_module.app, ["bridge", "files", "pull", cid, "/workspace/claude-code/uploads/rates.csv", "--dest", "/tmp"]
    )
    assert outside.exit_code == 1 and "refusing" in outside.output

    sent = runner.invoke(cli_module.app, ["bridge", "send", cid, "Please attach the rates file."])
    assert sent.exit_code == 0, sent.output
    shown = runner.invoke(cli_module.app, ["bridge", "show", cid])
    assert "<untrusted_email" in shown.output and "[via Claude Code] Please attach the rates file." in shown.output


def test_brief_is_silent_without_a_token_or_server(home, monkeypatch) -> None:
    # No token anywhere: nothing printed, success exit (safe for a SessionStart hook).
    result = runner.invoke(cli_module.app, ["bridge", "tasks", "list", "--brief"])
    assert result.exit_code == 0 and result.output == ""
    # A token but nothing listening: still silent.
    monkeypatch.setenv("AUTOMAILIC_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AUTOMAILIC_TOKEN", "tenant_a.acapp_whatever")
    result = runner.invoke(cli_module.app, ["bridge", "tasks", "list", "--brief"])
    assert result.exit_code == 0 and result.output == ""
    loud = runner.invoke(cli_module.app, ["bridge", "tasks", "list"])
    assert loud.exit_code == 1 and "Can't reach automailic" in loud.output


def test_mcp_serve_is_registered() -> None:
    result = runner.invoke(cli_module.app, ["mcp-serve", "--help"])
    assert result.exit_code == 0 and "stdio" in result.output


# --------------------------------------------------------------------------- client config resolution


def test_client_config_resolution_order(home, monkeypatch, tmp_path) -> None:
    # Nothing configured: the default local URL, no token.
    config = resolve_client_config()
    assert config.url == "http://127.0.0.1:3000" and config.token is None

    # A saved `automailic serve` config → HTTPS with the local self-signed cert as the CA.
    cert = tmp_path / "data" / "tls" / "automailic-local-cert.pem"
    cert.parent.mkdir(parents=True)
    cert.write_text("-----BEGIN CERTIFICATE-----\n")
    (home / "config.json").write_text(json.dumps({"host": "127.0.0.1", "port": 3443, "data_dir": str(tmp_path / "data")}))
    endpoint = resolve_server_endpoint()
    assert endpoint.url == "https://127.0.0.1:3443" and endpoint.ca_file == str(cert)

    # The client config file (written by --write-client-config) beats the saved server config.
    write_client_config_file(url="https://localhost:4000", token="tenant_a.acapp_file", app_id="app_1")
    config = resolve_client_config()
    assert (config.url, config.token, config.token_source) == ("https://localhost:4000", "tenant_a.acapp_file", str(client_config_path()))

    # Plugin options (exported to hooks) beat the file; AUTOMAILIC_* beat plugin options.
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_AUTOMAILIC_URL", "https://127.0.0.1:5000")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_AUTOMAILIC_TOKEN", "tenant_a.acapp_plugin")
    config = resolve_client_config()
    assert (config.url, config.token, config.token_source) == ("https://127.0.0.1:5000", "tenant_a.acapp_plugin", "plugin option")
    monkeypatch.setenv("AUTOMAILIC_URL", "http://127.0.0.1:6000/")
    monkeypatch.setenv("AUTOMAILIC_TOKEN", "tenant_a.acapp_env")
    config = resolve_client_config()
    assert (config.url, config.token) == ("http://127.0.0.1:6000", "tenant_a.acapp_env")
    # Explicit arguments win over everything.
    config = resolve_client_config("http://example.test:1", "tenant_a.acapp_arg")
    assert (config.url, config.token, config.token_source) == ("http://example.test:1", "tenant_a.acapp_arg", "argument")
    # Empty values (an unset plugin option substitutes to "") fall through.
    monkeypatch.setenv("AUTOMAILIC_TOKEN", "")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_AUTOMAILIC_TOKEN", "")
    assert resolve_client_config().token == "tenant_a.acapp_file"
