"""Models and constants for gated agent runtime bootstrap."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator


AGENT_RUNTIME_CONFIG_KEY = "agent.runtime.default"
DEFAULT_AGENT_RUNTIME_SECRET_REF = "agent.runtime.secret.default.api_key"
DEFAULT_OPENAI_COMPATIBLE_BASE_URL = "https://api.openai.com/v1"
DEFAULT_AGENT_MODEL = "gpt-5.4-mini"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5"


class RuntimeBootstrapModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentRuntimeProvider(StrEnum):
    OPENAI_COMPATIBLE = "openai_compatible"
    ANTHROPIC = "anthropic"


class AgentRuntimeStatus(StrEnum):
    NEEDS_CONFIGURATION = "needs_configuration"
    AWAITING_SECRET = "awaiting_secret"
    READY = "ready"
    DISABLED = "disabled"


class AgentRuntimeBootstrapConfig(RuntimeBootstrapModel):
    enabled: bool = True
    provider: AgentRuntimeProvider = AgentRuntimeProvider.OPENAI_COMPATIBLE
    model: str = Field(default=DEFAULT_AGENT_MODEL, min_length=1)
    base_url: str = Field(default=DEFAULT_OPENAI_COMPATIBLE_BASE_URL, min_length=1)
    secret_ref: str = Field(default=DEFAULT_AGENT_RUNTIME_SECRET_REF, min_length=1)

    @field_validator("model", "base_url", "secret_ref")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("value must not be empty")
        return normalized


class AgentRuntimeBootstrapSummary(RuntimeBootstrapModel):
    enabled: bool = False
    ready: bool = False
    status: AgentRuntimeStatus = AgentRuntimeStatus.NEEDS_CONFIGURATION
    provider: AgentRuntimeProvider | None = None
    model: str | None = None
    base_url: str | None = None
    secret_ref: str | None = None
    secret_configured: bool = False
    blocked_reason: str | None = None
    pending_secure_inputs: list[dict[str, object]] = Field(default_factory=list)


# --- Embedding runtime bootstrap (RAG / Domain 09) -------------------------------
#
# Sibling of the agent-runtime bootstrap above: the embedding model is *infrastructure*
# the indexer/retriever depend on, configured by the operator (API/CLI/setup UI), not an
# agent tool — same chicken-and-egg reason the LLM runtime isn't. The API key never
# travels inline; it rides the secure-input flow into ``secret_ref`` (the config store —
# the never-indexed zone, see docs/rag-and-memory.md §5 L0).
#
# Local hosting is the *same* surface pointed at a localhost URL (Ollama, text-embeddings-
# inference, vLLM, LM Studio, LocalAI all expose an OpenAI-compatible ``/embeddings``), so
# one ``openai_compatible`` provider covers remote and local; local URLs don't require a key.

EMBEDDING_CONFIG_KEY = "embedding.runtime.default"
DEFAULT_EMBEDDING_SECRET_REF = "embedding.runtime.secret.default.api_key"
DEFAULT_EMBEDDING_BASE_URL = "https://api.openai.com/v1"
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"


class EmbeddingProvider(StrEnum):
    OPENAI_COMPATIBLE = "openai_compatible"


class EmbeddingRuntimeStatus(StrEnum):
    NEEDS_CONFIGURATION = "needs_configuration"
    AWAITING_SECRET = "awaiting_secret"
    NEEDS_PROBE = "needs_probe"  # configured + secret, but dimensions not yet verified
    READY = "ready"
    DISABLED = "disabled"


def embedding_secret_required(base_url: str) -> bool:
    """Whether an API key is required for *base_url*.

    Loopback / ``.local`` hosts are treated as local servers (Ollama, TEI, vLLM, LM
    Studio…) that typically ignore auth, so the key is optional there. Everything else
    is treated as a remote provider that needs a key.
    """
    host = (urlparse(base_url).hostname or "").lower()
    if not host:
        return True
    if host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"} or host.endswith(".local"):
        return False
    return True


class EmbeddingBootstrapConfig(RuntimeBootstrapModel):
    enabled: bool = True
    provider: EmbeddingProvider = EmbeddingProvider.OPENAI_COMPATIBLE
    model: str = Field(default=DEFAULT_EMBEDDING_MODEL, min_length=1)
    base_url: str = Field(default=DEFAULT_EMBEDDING_BASE_URL, min_length=1)
    # Locked by a probe (a one-input test embed) so the vector column is sized to the
    # model's true output; None until verified. A model/base_url change resets it.
    dimensions: int | None = None
    # Some providers (Voyage/Cohere) embed queries vs documents differently; "none" = no
    # distinction (OpenAI and most local servers).
    input_type: Literal["none", "query_document"] = "none"
    timeout_s: float = Field(default=30.0, gt=0)
    secret_ref: str = Field(default=DEFAULT_EMBEDDING_SECRET_REF, min_length=1)

    @field_validator("model", "base_url", "secret_ref")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("value must not be empty")
        return normalized


class EmbeddingBootstrapSummary(RuntimeBootstrapModel):
    enabled: bool = False
    ready: bool = False
    status: EmbeddingRuntimeStatus = EmbeddingRuntimeStatus.NEEDS_CONFIGURATION
    provider: EmbeddingProvider | None = None
    model: str | None = None
    base_url: str | None = None
    dimensions: int | None = None
    secret_ref: str | None = None
    secret_required: bool = True
    secret_configured: bool = False
    blocked_reason: str | None = None
    pending_secure_inputs: list[dict[str, object]] = Field(default_factory=list)

# --- Decision model bootstrap (lightweight classifiers) ------------------------------
#
# A decision model is a small, fast model that answers typed questions with probabilities
# ("System One": TypeSafe Jev and compatible servers, or any OpenAI-compatible chat model
# scored by token log-probabilities). When one is connected AND has passed its check, the
# automation program runs its classify steps on it instead of the assistant's model: far
# cheaper, faster, and it says how sure it is (program words `min_confidence` / `uncertain`,
# and the `check` of a tool policy). Configured like the embedding model: non-secret values
# via decision.configure / the API, the key via secure input, verified by decision.healthcheck.

DECISION_CONFIG_KEY = "decision.runtime.default"
DEFAULT_DECISION_SECRET_REF = "decision.runtime.secret.default.api_key"
DEFAULT_SYSTEMONE_BASE_URL = "https://api.typesafe.ai/v1"
DEFAULT_DECISION_MODEL = "jev-latest"
# Classify steps run on the mail watcher's path: a slow endpoint must not stall ingest.
DEFAULT_DECISION_TIMEOUT_S = 8.0


class DecisionProvider(StrEnum):
    # The System One API (POST <base>/systemone): TypeSafe Jev, simple-jev, Laya, Cloudflare.
    SYSTEMONE = "systemone"
    # An OpenAI-compatible chat model scored by token log-probabilities (Ollama, vLLM, ...).
    OPENAI_LOGPROBS = "openai_logprobs"
    # The assistant's own provider and key with a smaller model (reports no confidence).
    SAME_AS_ASSISTANT = "same_as_assistant"


class DecisionRuntimeStatus(StrEnum):
    NEEDS_CONFIGURATION = "needs_configuration"
    AWAITING_SECRET = "awaiting_secret"
    NEEDS_CHECK = "needs_check"  # configured (+ key), not yet verified by a healthcheck
    FAILING = "failing"  # the last healthcheck failed
    READY = "ready"
    DISABLED = "disabled"


def decision_secret_required(provider: DecisionProvider | str, base_url: str) -> bool:
    """Whether a decision model needs an API key: never on the assistant's own provider,
    and not for a local server (localhost / .local), like the embedding model."""
    if DecisionProvider(provider) == DecisionProvider.SAME_AS_ASSISTANT:
        return False
    return embedding_secret_required(base_url)


class DecisionBootstrapConfig(RuntimeBootstrapModel):
    enabled: bool = True
    provider: DecisionProvider = DecisionProvider.SYSTEMONE
    model: str = Field(default=DEFAULT_DECISION_MODEL, min_length=1)
    base_url: str = Field(default=DEFAULT_SYSTEMONE_BASE_URL, min_length=1)
    timeout_s: float = Field(default=DEFAULT_DECISION_TIMEOUT_S, gt=0, le=60)
    secret_ref: str = Field(default=DEFAULT_DECISION_SECRET_REF, min_length=1)
    # The last healthcheck: {"ok", "checked_at", "latency_ms"?, "sample"?, "warning"?, "error"?}.
    # Classify steps move to the decision model only once a check has passed; a change of
    # provider, model or base_url clears it.
    last_check: dict[str, object] | None = None

    @field_validator("model", "base_url", "secret_ref")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("value must not be empty")
        return normalized

    @property
    def verified(self) -> bool:
        return bool(self.last_check and self.last_check.get("ok"))


class DecisionBootstrapSummary(RuntimeBootstrapModel):
    enabled: bool = False
    ready: bool = False
    status: DecisionRuntimeStatus = DecisionRuntimeStatus.NEEDS_CONFIGURATION
    provider: DecisionProvider | None = None
    model: str | None = None
    base_url: str | None = None
    timeout_s: float | None = None
    secret_ref: str | None = None
    secret_required: bool = True
    secret_configured: bool = False
    last_check: dict[str, object] | None = None
    # What classify steps run on right now, in plain words (the program document says it too).
    classify_steps_run_on: str | None = None
    blocked_reason: str | None = None
    pending_secure_inputs: list[dict[str, object]] = Field(default_factory=list)
