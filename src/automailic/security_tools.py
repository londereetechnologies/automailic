"""Admin-gated key-rotation tools (Domain 03 T03.E4).

Break-glass operations, hidden unless admin mode is active (``ADMIN_TOOL_TAG``):

- ``security.rotate_dek`` — re-encrypt **this tenant's** secrets under a fresh DEK (the
  suspected-DEK-exposure response).
- ``security.rotate_kek`` — re-wrap **every tenant's** DEK under a freshly minted operational root
  (the departed-admin / host-key-compromise response). Deployment-wide by nature (one shared root).

Both protect *forward*: rotation cannot un-leak a secret an attacker already copied — those must be
rotated at the source (mailbox password, provider API key). See US-SEC-06.
"""

from __future__ import annotations

import asyncio
from typing import Any

from automailic.security.vault import SecretVault
from automailic.tool_framework import (
    ADMIN_TOOL_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
)


async def register_security_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    vault: SecretVault,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    async def rotate_dek(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        count = await asyncio.to_thread(vault.rotate_dek, context.tenant_id)
        return {"reencrypted": count, "scope": "tenant"}

    async def rotate_kek(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args, context
        count = await asyncio.to_thread(vault.rotate_kek)
        return {"rewrapped": count, "scope": "deployment"}

    empty_schema = {"type": "object", "properties": {}, "additionalProperties": False}
    definitions = [
        ToolDefinition(
            id="builtin_security_rotate_dek",
            tenant_id=tenant_id,
            name="security.rotate_dek",
            description=(
                "Re-encrypt all of THIS tenant's stored secrets under a freshly generated data key. "
                "Use after a suspected exposure of the data key. Forward-only: it cannot un-leak a "
                "secret already copied — rotate those at the source too. Returns {reencrypted}."
            ),
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
            # Destructive key operations: always ask a person first.
            side_effects=True,
            requires_approval=True,
            tags=[ADMIN_TOOL_TAG],
            parameters=empty_schema,
        ),
        ToolDefinition(
            id="builtin_security_rotate_kek",
            tenant_id=tenant_id,
            name="security.rotate_kek",
            description=(
                "Re-wrap EVERY tenant's data key under a freshly minted operational root, making "
                "any copied root key (e.g. a departed admin's) inert. Deployment-wide. The data is "
                "untouched; only the key wrapping changes. Run as a careful maintenance step. "
                "Fails if the root is injected via env/KMS (rotate it at the source). Returns "
                "{rewrapped}."
            ),
            source=ToolSource.BUILTIN,
            category=ToolCategory.AUTOMATION,
            # Destructive key operations: always ask a person first.
            side_effects=True,
            requires_approval=True,
            tags=[ADMIN_TOOL_TAG],
            parameters=empty_schema,
        ),
    ]
    executors = {"security.rotate_dek": rotate_dek, "security.rotate_kek": rotate_kek}
    registered: list[ToolDefinition] = []
    for definition in definitions:
        registered.append(
            await tool_registry.register_tool(definition, executor=executors[definition.name], persist=persist)
        )
    return registered
