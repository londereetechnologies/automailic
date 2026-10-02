"""Agent runtime package (split out of the former agent_runtime module)."""

from __future__ import annotations

# Re-export the pydantic-ai SDK symbols the model runners look up at call time. These must
# be bound on the package *before* model_runners is imported below: that module resolves
# them via ``automailic.agent_runtime`` so tests can monkeypatch them here (the patch point
# predates the module split).
from pydantic_ai import Agent
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from automailic.agent_runtime.models import AgentExecutionResult, AgentExecutionStatus, AgentModelResponse, AgentModelRunner, AgentRuntimeConfig, AgentToolCall, DRAFT_EDIT_SELECTION_SYSTEM, DRAFT_EDIT_SYSTEM, DraftEditResult, RuntimeModel, StreamingModelRunner
from automailic.agent_runtime.model_runners import ConfiguredPydanticAIModelRunner, PydanticAIModelRunner
from automailic.agent_runtime.runtime import AgentRuntime

__all__ = [
    "Agent",
    "AnthropicModel",
    "AnthropicProvider",
    "AgentExecutionResult",
    "AgentExecutionStatus",
    "AgentModelResponse",
    "AgentModelRunner",
    "AgentRuntime",
    "AgentRuntimeConfig",
    "AgentToolCall",
    "ConfiguredPydanticAIModelRunner",
    "DRAFT_EDIT_SELECTION_SYSTEM",
    "DRAFT_EDIT_SYSTEM",
    "DraftEditResult",
    "PydanticAIModelRunner",
    "RuntimeModel",
    "StreamingModelRunner",
]
