"""The travel-agency demo's MCP config, runnable wherever the tests run.

``demo/travel_agency/.mcp.json`` starts each server with the repo's ``.venv/bin/python``,
which is right for someone running the demo from a checkout but does not exist on CI (the
runner installs into its own Python). Tests import the same config with each server run by
the interpreter running the tests (locally, that is the same ``.venv`` Python).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

DEMO = Path(__file__).resolve().parents[1] / "demo" / "travel_agency"
_VENV_PYTHON = "${CLAUDE_PROJECT_DIR}/../../.venv/bin/python"


def demo_mcp_config() -> dict[str, Any]:
    """The demo's ``.mcp.json`` as a dict, its servers run by an interpreter that exists.
    Import it with ``project_dir=str(DEMO)`` so ``${CLAUDE_PROJECT_DIR}`` still means the demo."""
    config = json.loads((DEMO / ".mcp.json").read_text())
    for server in config["mcpServers"].values():
        if server.get("command") == _VENV_PYTHON:
            server["command"] = sys.executable
    return config
