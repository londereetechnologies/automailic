"""AgentRuntime: the composed runtime (split into concern mixins)."""

from __future__ import annotations

from automailic.agent_runtime.base import AgentRuntimeBase
from automailic.agent_runtime.trigger import TriggerMixin
from automailic.agent_runtime.execution import ExecutionMixin
from automailic.agent_runtime.rules import RuntimeRulesMixin
from automailic.agent_runtime.tools import ToolTurnMixin


class AgentRuntime(
    TriggerMixin,
    ExecutionMixin,
    RuntimeRulesMixin,
    ToolTurnMixin,
    AgentRuntimeBase,
):
    """Drives a conversation's agent run: triggers, execution, rules, and tool turns."""
