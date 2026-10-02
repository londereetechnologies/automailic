"""Which config keys hold secrets, and how env vars map to them.

Secret-classified keys are encrypted at rest (§3) and resolve env-first (§3.4). The four families
mirror the call sites that exist today:

- ``email.credentials.*`` — mailbox ``CredentialBundle`` (passwords / OAuth tokens)
- ``secure_input.bundle.*`` — in-flight secret bundles mid secure-input flow
- ``mcp.secret.*`` — MCP server env secrets
- ``*.secret.*`` — ``secret_ref`` keys (the agent-runtime and embedding API keys default to
  ``…​.secret.default.api_key``)

Deliberately *not* secret: ``secure_input.request.*`` (metadata, no plaintext) and the vault's own
``security.dek.wrapped`` (already wrapped — would otherwise recurse).
"""

from __future__ import annotations

import os

_SECRET_PREFIXES = ("email.credentials.", "secure_input.bundle.", "mcp.secret.")

# Well-known refs get a friendly env alias in addition to the derived name.
_CANONICAL_ALIASES = {
    "agent.runtime.secret.default.api_key": "AUTOMAILIC_LLM_API_KEY",
    "embedding.runtime.secret.default.api_key": "AUTOMAILIC_EMBEDDING_API_KEY",
    "decision.runtime.secret.default.api_key": "AUTOMAILIC_DECISION_API_KEY",
}

_ENV_PREFIX = "AUTOMAILIC_SECRET__"


def is_secret_key(key: str) -> bool:
    """True when a config key holds a secret that must be encrypted at rest."""
    if key.startswith(_SECRET_PREFIXES):
        return True
    return ".secret." in key or key.endswith(".secret")


def env_name_for(key: str) -> str:
    """The derived env var name for a secret ref (``a.b.secret`` → ``AUTOMAILIC_SECRET__A__B__SECRET``)."""
    return _ENV_PREFIX + key.upper().replace(".", "__")


def secret_env_value(key: str) -> str | None:
    """The env override for a secret key, if set — canonical alias first, then derived name.

    Returns ``None`` when no env var is present (so the caller falls through to the vault).
    """
    alias = _CANONICAL_ALIASES.get(key)
    if alias and (value := os.environ.get(alias)) is not None:
        return value
    return os.environ.get(env_name_for(key))
