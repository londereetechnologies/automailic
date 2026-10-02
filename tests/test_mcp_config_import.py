"""Claude-compatible MCP config import planning (``automailic.mcp_config_import``).

Pure translation tests — no persistence, no subprocess. The register/refresh flow over a
real server is covered in ``tests/test_mcp_e2e.py``.
"""

from __future__ import annotations

import json

import pytest

from automailic.mcp_config_import import (
    McpConfigImportError,
    load_mcp_config,
    plan_mcp_import,
    resolve_project_dir,
    slugify_server_id,
)
from automailic.setup.models import McpTransport


def _plan(servers: dict, **kwargs):
    kwargs.setdefault("environ", {})
    return {plan.name: plan for plan in plan_mcp_import({"mcpServers": servers}, **kwargs)}


def test_demo_style_config_expands_project_dir_and_normalises_paths() -> None:
    """The travel-agency demo shape: ${CLAUDE_PROJECT_DIR}/../../.venv/bin/python plus a
    nested default in env."""
    plans = _plan(
        {
            "resorts": {
                "type": "stdio",
                "command": "${CLAUDE_PROJECT_DIR}/../../.venv/bin/python",
                "args": ["${CLAUDE_PROJECT_DIR}/servers/resorts.py"],
                "env": {"AGENCY_STATE_DIR": "${AGENCY_STATE_DIR:-${CLAUDE_PROJECT_DIR}/.state}"},
            }
        },
        project_dir="/repo/demo/travel_agency",
    )
    manifest = plans["resorts"].manifest
    assert plans["resorts"].errors == []
    assert manifest.transport == McpTransport.STDIO
    assert manifest.command == "/repo/.venv/bin/python"
    assert manifest.args == ["/repo/demo/travel_agency/servers/resorts.py"]
    assert manifest.env["AGENCY_STATE_DIR"].value == "/repo/demo/travel_agency/.state"
    assert manifest.metadata["imported_from"] == "claude_mcp_config"


def test_non_secret_variables_expand_from_the_environment() -> None:
    plans = _plan(
        {"svc": {"command": "npx", "args": ["-y", "${PKG}"], "env": {"STATE": "${STATE_DIR:-/tmp/x}", "LOG": "${LEVEL}"}}},
        environ={"PKG": "my-mcp", "STATE_DIR": "/var/state"},
    )
    plan = plans["svc"]
    assert plan.manifest.args == ["-y", "my-mcp"]
    assert plan.manifest.env["STATE"].value == "/var/state"
    # A plain env var that can't be resolved is left unset and reported — not a secret.
    assert "LOG" not in plan.manifest.env
    assert plan.unresolved_variables == ["LEVEL"]
    assert any("LOG" in warning for warning in plan.warnings)


def test_secrets_become_secure_fields_and_are_never_read_from_this_process() -> None:
    plans = _plan(
        {
            "gh": {
                "command": "npx",
                "args": ["-y", "server-github"],
                "env": {
                    "GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_literal_secret",
                    "API_KEY": "${API_KEY}",
                    "DATABASE_URL": "postgres://u:${DB_PASSWORD}@db/app",
                    "REGION": "us-east-1",
                },
            }
        },
        # Even when this process has them, credential-like variables are not copied.
        environ={"API_KEY": "process-secret", "DB_PASSWORD": "pw"},
    )
    plan = plans["gh"]
    env = plan.manifest.env
    assert env["REGION"].value == "us-east-1"
    for name in ("GITHUB_PERSONAL_ACCESS_TOKEN", "API_KEY", "DATABASE_URL"):
        assert env[name].secure_field is not None and env[name].value is None
    assert sorted(plan.secure_fields) == ["API_KEY", "DATABASE_URL", "GITHUB_PERSONAL_ACCESS_TOKEN"]
    dumped = plan.manifest.model_dump_json()
    assert "ghp_literal_secret" not in dumped and "process-secret" not in dumped and ":pw@" not in dumped
    assert any("literal value" in warning for warning in plan.warnings)


def test_remote_servers_headers_and_transport_inference() -> None:
    plans = _plan(
        {
            "remote": {
                "type": "http",
                "url": "https://mcp.example.com/mcp",
                "headers": {"Authorization": "Bearer ${TOKEN}", "X-Region": "${REGION:-eu}", "X-Team": "${TEAM}"},
            },
            "legacy": {"url": "https://old.example.com/sse"},
            "inferred": {"url": "https://new.example.com/mcp/"},
        }
    )
    remote = plans["remote"].manifest
    assert remote.transport == McpTransport.HTTP
    assert remote.headers["Authorization"].secure_field is not None
    assert "Bearer ${TOKEN}" in remote.headers["Authorization"].secure_field.description
    assert remote.headers["X-Region"].value == "eu"
    # An unresolved reference in a header value is collected as a secret.
    assert remote.headers["X-Team"].secure_field is not None
    assert plans["legacy"].manifest.transport == McpTransport.SSE
    assert plans["inferred"].manifest.transport == McpTransport.HTTP


def test_problems_are_reported_per_server() -> None:
    plans = _plan(
        {
            "docker": {"command": "docker", "args": ["run", "x"]},
            "unresolved": {"command": "node", "args": ["${SERVER_JS}"]},
            "relative": {"command": "node", "args": ["a.js"], "cwd": "relative/dir"},
            "weird": {"type": "websocket-ish", "url": "wss://x"},
            "ok": {"command": "node", "args": ["/srv/a.js"], "cwd": "/srv"},
        }
    )
    assert plans["docker"].manifest is None and "approved command list" in plans["docker"].errors[0]
    assert plans["unresolved"].manifest is None and plans["unresolved"].unresolved_variables == ["SERVER_JS"]
    assert plans["relative"].manifest is None and "relative path" in plans["relative"].errors[0]
    assert plans["weird"].manifest is None and "unsupported server type" in plans["weird"].errors[0]
    assert plans["ok"].manifest.cwd == "/srv" and plans["ok"].errors == []


def test_server_ids_are_slugs_and_avoid_builtin_families() -> None:
    assert slugify_server_id("Castle & Compass Design!") == "castle-compass-design"
    plans = plan_mcp_import(
        {"mcpServers": {"Calendar": {"command": "node"}, "calendar ": {"command": "node"}, "Drive": {"command": "node"}}},
        reserved_ids={"calendar"},
        environ={},
    )
    assert [plan.server_id for plan in plans] == ["calendar-mcp", "calendar-mcp-2", "drive"]


def test_only_filter_and_missing_names() -> None:
    plans = plan_mcp_import(
        {"mcpServers": {"alpha": {"command": "node"}, "beta": {"command": "node"}}},
        only=["beta", "gamma"],
        environ={},
    )
    assert [(plan.name, bool(plan.manifest)) for plan in plans] == [("beta", True), ("gamma", False)]
    assert plans[1].errors == ["not found in the config"]


def test_load_and_project_dir_resolution(tmp_path) -> None:
    config = {"mcpServers": {"a": {"command": "node"}}}
    project = tmp_path / "proj"
    (project / ".claude").mkdir(parents=True)
    root_file = project / ".mcp.json"
    root_file.write_text(json.dumps(config))
    nested_file = project / ".claude" / "mcp.json"
    nested_file.write_text(json.dumps(config))

    document, source = load_mcp_config(path=str(root_file))
    assert document == config and source == str(root_file)
    assert resolve_project_dir(None, source) == str(project)
    assert resolve_project_dir(None, str(nested_file)) == str(project)  # parent of .claude/
    assert resolve_project_dir("~/elsewhere", source).endswith("/elsewhere")
    assert load_mcp_config(json.dumps(config))[1] is None

    with pytest.raises(McpConfigImportError):
        load_mcp_config("{not json")
    with pytest.raises(McpConfigImportError):
        load_mcp_config(path=str(tmp_path / "missing.json"))
    with pytest.raises(McpConfigImportError):
        plan_mcp_import({"servers?": {}})
