"""Claude Code bridge: a two-way connection between automailic and a local Claude Code.

Three mechanisms (docs/claude-code-bridge.md):

1. **App registrations + scoped tokens** (:mod:`.apps`, :mod:`.scopes`) — a registered app acts
   as its owner, confined to a small route allowlist by scope.
2. **Delegated tasks** (:mod:`.tasks`, :mod:`.spawn`) — automailic's agent hands document work to
   Claude Code (a connected session claims it, or a headless worker is spawned); completion
   lands the outputs in the conversation's ``/workspace/claude-code/<task-id>/`` and wakes the
   agent.
3. **The MCP server + plugin** (:mod:`.mcp_server`, ``integrations/claude-code/``) — Claude Code
   reads conversations, moves files, posts messages and works the task queue, with optional
   channel push of new tasks / approvals into a running session.
"""

from __future__ import annotations

__all__ = ["BridgeService"]


def __getattr__(name: str):  # pragma: no cover - lazy re-export keeps package import light
    if name == "BridgeService":
        from automailic.bridge.service import BridgeService

        return BridgeService
    raise AttributeError(name)
