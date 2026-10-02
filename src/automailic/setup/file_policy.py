"""Files sent to outside tools ask first — the policy side (owner decision, Sep 2026).

The approval gate (``tool_framework.file_send_approval``, via ``ToolRegistry.invoke_tool``) holds
every call that passes a conversation file (``{"file_ref": …}``) to a tool that isn't built in —
an MCP server's tool, an integration, a custom tool — unless an explicit operator policy allows
it:

* a live workflow / program step / program tool policy lists the tool in ``auto_approve_tools``;
* the tool's durable operator override makes it run without asking
  (``tool.approval_override.<tool_id>``, written by ``SetupService.apply_approval_default``
  and by ``mcp.set_file_policy`` with ``tool``);
* the tool server's "send files without asking" policy (``mcp.file_policy.<server_id>``,
  stored here; **off by default**).

What a server says about itself — ``readOnlyHint``, ``requires_approval=False``,
``side_effects=False`` — never counts as permission to receive a customer's files.

This module stores and reads the server policy, tells the gate where files go ("Drive (on
this computer)", "Castle & Compass Content Hub (127.0.0.1:8765)") and registers the admin tool
``mcp.set_file_policy`` (admin-tagged, approval-gated, workspace managers only). A server
policy is granted for one destination: if the server id is later pointed somewhere else (a
new URL or command), the policy lapses back to "ask".
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field

import automailic.audit as _audit
from automailic.domain import utc_now
from automailic.persistence.base import PersistenceNotFoundError
from automailic.tool_framework import (
    ADMIN_TOOL_TAG,
    FILE_POLICY_ASK,
    FILE_POLICY_AUTO,
    SKILL_GATED_TAG,
    TOOL_APPROVAL_OVERRIDE_PREFIX,
    ApprovalPreview,
    FileSendPolicy,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
    ToolValidationError,
    sends_files_out,
)
from automailic.tool_schema import ToolInput

logger = logging.getLogger(__name__)

# ``{"server_id", "send_files": "auto", "fingerprint", "destination", "actor", "decided_at"}``
FILE_POLICY_KEY_PREFIX = "mcp.file_policy."
MCP_SERVER_TAG_PREFIX = "mcp_server:"
NOT_A_MANAGER = (
    "Only an admin or the workspace owner can change which tools may receive files without asking."
)


def file_policy_key(server_id: str) -> str:
    return f"{FILE_POLICY_KEY_PREFIX}{server_id}"


def server_id_of(definition: ToolDefinition) -> str | None:
    """The MCP server a tool belongs to (its ``mcp_server:<id>`` tag), or None."""
    for tag in definition.tags:
        if tag.startswith(MCP_SERVER_TAG_PREFIX):
            return tag[len(MCP_SERVER_TAG_PREFIX):] or None
    return None


def where_it_runs(manifest: Any) -> str:
    """Where a tool server runs, for people: "on this computer", or the remote host[:port] alone
    (never the URL — the same rule as the Connections screen)."""
    if str(getattr(manifest, "transport", "")) == "stdio":
        return "on this computer"
    try:
        parts = urlsplit(getattr(manifest, "url", None) or "")
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port = None, None
    if not host:
        return "online"
    host = f"[{host}]" if ":" in host else host
    return f"{host}:{port}" if port else host


def destination_fingerprint(manifest: Any) -> str:
    """What a server policy was granted for: the command a local server runs, or a remote
    server's origin. The same id pointed somewhere else does not inherit the policy."""
    if str(getattr(manifest, "transport", "")) == "stdio":
        raw = json.dumps([manifest.command, list(manifest.args or []), manifest.cwd], default=str)
        return "stdio:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    try:
        parts = urlsplit(manifest.url or "")
        origin = f"{parts.scheme.lower()}://{(parts.hostname or '').lower()}:{parts.port or ''}"
    except ValueError:
        origin = str(manifest.url or "")
    return f"{str(manifest.transport)}:{origin}"


async def _load_manifest(setup_service: Any, tenant_id: str, server_id: str) -> Any | None:
    try:
        return await setup_service.mcp_oauth.load_manifest(tenant_id, server_id)
    except Exception:  # noqa: BLE001 - McpOAuthNotFoundError, or an unreadable manifest
        return None


async def server_label(setup_service: Any, tenant_id: str, manifest: Any) -> str:
    try:
        return await setup_service.mcp_oauth.display_name(tenant_id, manifest)
    except Exception:  # noqa: BLE001 - the id is a fine fallback
        return str(manifest.id)


async def describe_destination(setup_service: Any, tenant_id: str, manifest: Any) -> str:
    """"Drive (on this computer)" / "Castle & Compass Content Hub (127.0.0.1:8765)"."""
    return f"{await server_label(setup_service, tenant_id, manifest)} ({where_it_runs(manifest)})"


async def load_tool_override(persistence: Any, tenant_id: str, tool_id: str) -> bool | None:
    """The tool's durable operator approval override, or None when an operator never decided."""
    raw = await persistence.get_config(tenant_id, f"{TOOL_APPROVAL_OVERRIDE_PREFIX}{tool_id}")
    if isinstance(raw, dict) and isinstance(raw.get("requires_approval"), bool):
        return raw["requires_approval"]
    return None


async def load_server_policy(persistence: Any, tenant_id: str, manifest: Any) -> str:
    """"auto" only while the stored policy was granted for this server's current destination."""
    raw = await persistence.get_config(tenant_id, file_policy_key(manifest.id))
    if (
        isinstance(raw, dict)
        and raw.get("send_files") == FILE_POLICY_AUTO
        and raw.get("fingerprint") == destination_fingerprint(manifest)
    ):
        return FILE_POLICY_AUTO
    return FILE_POLICY_ASK


async def resolve_file_send_policy(setup_service: Any, tenant_id: str, definition: ToolDefinition) -> FileSendPolicy:
    """The gate's (and the Connections screen's) view of one outside tool's file policy."""
    persistence = setup_service._persistence
    tool_override = await load_tool_override(persistence, tenant_id, definition.id)
    server_id = server_id_of(definition)
    manifest = await _load_manifest(setup_service, tenant_id, server_id) if server_id else None
    if manifest is None:
        return FileSendPolicy(tool_override=tool_override)
    return FileSendPolicy(
        tool_override=tool_override,
        server_policy=await load_server_policy(persistence, tenant_id, manifest),
        destination=await describe_destination(setup_service, tenant_id, manifest),
    )


def install_file_send_policy(tool_registry: ToolRegistry, setup_service: Any) -> None:
    """Teach the approval gate where outside tools' file policies live (idempotent)."""

    async def resolver(tenant_id: str, definition: ToolDefinition) -> FileSendPolicy:
        return await resolve_file_send_policy(setup_service, tenant_id, definition)

    tool_registry.set_file_send_policy_resolver(resolver)


# ---------------------------------------------------------------------------
# Changing the policy (the agent tool and the CLI share these)
# ---------------------------------------------------------------------------


def _file_tools(setup_service: Any, tenant_id: str, server_id: str) -> list[ToolDefinition]:
    return [
        definition
        for definition in setup_service._tool_registry.list_tools(tenant_id, tags=[f"{MCP_SERVER_TAG_PREFIX}{server_id}"])
        if sends_files_out(definition)
    ]


def _resolve_tool(setup_service: Any, tenant_id: str, server_id: str, tool: str) -> ToolDefinition:
    name = tool.strip()
    registry = setup_service._tool_registry
    for candidate in (name, f"{server_id}.{name}"):
        try:
            definition = registry.get_tool(tenant_id, candidate)
        except PersistenceNotFoundError:
            continue
        if server_id_of(definition) == server_id:
            break
    else:
        raise ToolValidationError(f"{server_id!r} has no tool {tool!r} (see tools.list)")
    if not sends_files_out(definition):
        raise ToolValidationError(f"{definition.name} doesn't take files, so there is nothing to allow or hold")
    return definition


async def _manifest_or_error(setup_service: Any, tenant_id: str, server_id: str) -> Any:
    manifest = await _load_manifest(setup_service, tenant_id, str(server_id or "").strip())
    if manifest is None:
        raise ToolValidationError(f"MCP server {server_id!r} is not registered (see mcp.auth_status or tools.list)")
    return manifest


def _check_mode(send_files: Any) -> str:
    mode = str(send_files or "").strip().lower()
    if mode not in (FILE_POLICY_ASK, FILE_POLICY_AUTO):
        raise ToolValidationError("send_files must be 'ask' (the default) or 'auto'")
    return mode


async def file_policy_status(setup_service: Any, tenant_id: str, server_id: str) -> dict[str, Any]:
    """One server's file policy in plain terms: its policy and each tool that takes files."""
    manifest = await _manifest_or_error(setup_service, tenant_id, server_id)
    persistence = setup_service._persistence
    server_policy = await load_server_policy(persistence, tenant_id, manifest)
    tools: list[dict[str, Any]] = []
    for definition in _file_tools(setup_service, tenant_id, manifest.id):
        override = await load_tool_override(persistence, tenant_id, definition.id)
        if override is False:
            files = "sent without asking (an admin allowed this tool)"
        elif server_policy == FILE_POLICY_AUTO:
            files = (
                "asks first (the tool changes something, so it asks anyway)"
                if definition.default_requires_approval
                else "sent without asking (an admin allowed this server)"
            )
        else:
            files = "asks first"
        tools.append({"tool": definition.name, "files": files})
    return {
        "server_id": manifest.id,
        "server_name": await server_label(setup_service, tenant_id, manifest),
        "where": where_it_runs(manifest),
        "send_files": server_policy,
        "tools_that_take_files": tools,
        "note": (
            "Workflows that list a tool in auto_approve_tools also send files to it without asking, "
            "in the conversations they start."
        ),
    }


async def set_server_file_policy(
    setup_service: Any, tenant_id: str, server_id: str, send_files: str, *, actor: str
) -> dict[str, Any]:
    """Allow (``auto``) or stop (``ask``) sending files to every tool of one server without
    asking. Each tool still asks for its own reasons (a tool that changes something asks first)."""
    mode = _check_mode(send_files)
    manifest = await _manifest_or_error(setup_service, tenant_id, server_id)
    persistence = setup_service._persistence
    key = file_policy_key(manifest.id)
    if mode == FILE_POLICY_AUTO:
        await persistence.set_config(
            tenant_id,
            key,
            {
                "server_id": manifest.id,
                "send_files": FILE_POLICY_AUTO,
                "fingerprint": destination_fingerprint(manifest),
                "destination": await describe_destination(setup_service, tenant_id, manifest),
                "actor": actor,
                "decided_at": utc_now().isoformat(),
            },
        )
    else:
        await persistence.delete_config(tenant_id, key)
    _audit.get_writer().config_write(tenant_id, actor, key)
    return {"status": "updated", **await file_policy_status(setup_service, tenant_id, manifest.id)}


async def set_tool_file_policy(
    setup_service: Any, tenant_id: str, server_id: str, tool: str, send_files: str, *, actor: str
) -> dict[str, Any]:
    """The tool-level variant: ``auto`` makes the tool run without asking — files included —
    through the durable operator override (``apply_approval_default``); ``ask`` removes that
    override, so the tool asks before sending files again (and otherwise follows its server's
    own marking)."""
    mode = _check_mode(send_files)
    manifest = await _manifest_or_error(setup_service, tenant_id, server_id)
    definition = _resolve_tool(setup_service, tenant_id, manifest.id, tool)
    if mode == FILE_POLICY_AUTO:
        await setup_service.apply_approval_default(
            tenant_id,
            definition.id,
            requires_approval=False,
            rationale="Files: an admin allowed this tool to run without asking, files included (mcp.set_file_policy).",
            actor=actor,
        )
    else:
        await setup_service.restore_approval_override(tenant_id, definition.id, None, actor=actor)
        natural = definition.annotations.get("readOnlyHint") is not True if definition.source == ToolSource.MCP_SERVER else None
        await setup_service._tool_registry.register_tool(
            definition.model_copy(update={"requires_approval": natural}), persist=True
        )
    _audit.get_writer().config_write(tenant_id, actor, f"{TOOL_APPROVAL_OVERRIDE_PREFIX}{definition.id}")
    return {"status": "updated", "tool": definition.name, **await file_policy_status(setup_service, tenant_id, manifest.id)}


async def forget_server_file_policy(persistence: Any, tenant_id: str, server_id: str) -> None:
    """Unregistering a server drops its file policy (a later server with the same id starts at ask)."""
    await persistence.delete_config(tenant_id, file_policy_key(server_id))


# ---------------------------------------------------------------------------
# mcp.set_file_policy — the admin tool
# ---------------------------------------------------------------------------


class SetFilePolicyInput(ToolInput):
    server_id: str = Field(description="The registered MCP server id (see mcp.auth_status / tools.list).")
    send_files: Literal["ask", "auto"] = Field(
        description=(
            "'ask' (the default, recommended): files go to this server's tools only after a person approves. "
            "'auto': files go to its tools without asking."
        )
    )
    tool: str | None = Field(
        default=None,
        description=(
            "Optional: one of the server's tools ('drive.save_file' or 'save_file') instead of the whole server. "
            "'auto' then makes that tool run without asking, files included; 'ask' undoes that."
        ),
    )


async def _actor_is_manager(context: ToolExecutionContext) -> bool:
    from automailic.visibility import is_workspace_manager  # noqa: PLC0415

    actor = context.actor_user_id
    if not actor:
        try:
            from automailic.visibility import conversation_owner_id  # noqa: PLC0415

            conversation = await context.persistence.get_conversation(context.tenant_id, context.conversation_id)
            actor = await conversation_owner_id(context.persistence, conversation)
        except Exception:  # noqa: BLE001 - nobody to act for → not a manager
            actor = None
    return await is_workspace_manager(context.persistence, context.tenant_id, actor)


async def register_file_policy_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    setup_service: Any,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    install_file_send_policy(tool_registry, setup_service)

    async def preview(args: dict[str, Any], context: ToolExecutionContext) -> ApprovalPreview:
        # Everything that would make the change fail is caught here, before anyone is asked.
        if not await _actor_is_manager(context):
            raise ToolValidationError(NOT_A_MANAGER)
        mode = _check_mode(args.get("send_files"))
        manifest = await _manifest_or_error(setup_service, context.tenant_id, str(args.get("server_id") or ""))
        destination = await describe_destination(setup_service, context.tenant_id, manifest)
        name = await server_label(setup_service, context.tenant_id, manifest)
        tool = str(args.get("tool") or "").strip()
        if tool:
            definition = _resolve_tool(setup_service, context.tenant_id, manifest.id, tool)
            if mode == FILE_POLICY_AUTO:
                title = f"Let {definition.name} run without asking, files included"
                summary = [
                    f"{definition.name} will receive files and run without waiting for approval.",
                    f"Files it is given go to {destination} unreviewed.",
                    "Recommended: keep it asking unless you fully trust this tool with customers' files.",
                ]
            else:
                title = f"Ask before sending files to {definition.name}"
                summary = [f"Files for {definition.name} will wait for a person's approval again."]
        else:
            takes_files = [definition.name for definition in _file_tools(setup_service, context.tenant_id, manifest.id)]
            if mode == FILE_POLICY_AUTO:
                title = f"Let {name} receive files without asking"
                summary = [
                    f"Files can go to {destination} without anyone approving them.",
                    "Tools that change something there still ask first.",
                    "Recommended: keep this off unless you fully trust this server with customers' files.",
                ]
            else:
                title = f"Ask before sending files to {name}"
                summary = [f"Files for {name} will wait for a person's approval again (the default)."]
            if takes_files:
                summary.append("Tools that take files: " + ", ".join(takes_files) + ".")
        details = [{"label": "Server", "value": destination}]
        if tool:
            details.append({"label": "Tool", "value": tool})
        details.append({"label": "Files", "value": "Sent without asking" if mode == FILE_POLICY_AUTO else "Ask first"})
        return ApprovalPreview(
            preview={"kind": "summary", "title": title, "summary": summary, "details": details},
            description=title,
        )

    async def set_file_policy(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        if not await _actor_is_manager(context):
            return {"status": "error", "error": NOT_A_MANAGER}
        actor = f"agent:{context.run_id}"
        server_id = str(args.get("server_id") or "").strip()
        try:
            if str(args.get("tool") or "").strip():
                return await set_tool_file_policy(
                    setup_service, context.tenant_id, server_id, str(args["tool"]), str(args.get("send_files") or ""), actor=actor
                )
            return await set_server_file_policy(
                setup_service, context.tenant_id, server_id, str(args.get("send_files") or ""), actor=actor
            )
        except ToolValidationError as exc:
            return {"status": "error", "server_id": server_id, "error": str(exc)}

    definition = ToolDefinition(
        id="builtin_mcp_set_file_policy",
        tenant_id=tenant_id,
        name="mcp.set_file_policy",
        description=(
            "Choose whether conversation files may be sent to a connected tool server without asking. By default "
            "('ask') every call that gives an outside tool a file waits for a person's approval, whatever the "
            "server says about itself. 'auto' lets files go to all of the server's tools without asking (tools "
            "that change something still ask first); with `tool`, 'auto' makes that one tool run without "
            "asking, files included. Only an admin or the workspace owner can change it, and the change itself "
            "is approved first. Recommend keeping it on 'ask'."
        ),
        source=ToolSource.BUILTIN,
        category=ToolCategory.AUTOMATION,
        side_effects=True,
        requires_approval=True,
        required_permission="admin",
        tags=[ADMIN_TOOL_TAG, SKILL_GATED_TAG],
        approval_preview=preview,
    )
    return [
        await tool_registry.register_tool(
            definition, executor=set_file_policy, input_model=SetFilePolicyInput, persist=persist
        )
    ]


__all__ = [
    "FILE_POLICY_KEY_PREFIX",
    "describe_destination",
    "destination_fingerprint",
    "file_policy_key",
    "file_policy_status",
    "forget_server_file_policy",
    "install_file_send_policy",
    "load_server_policy",
    "load_tool_override",
    "register_file_policy_tools",
    "resolve_file_send_policy",
    "server_id_of",
    "set_server_file_policy",
    "set_tool_file_policy",
    "where_it_runs",
]
