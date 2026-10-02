"""Agent tools for signing in to hosted MCP servers (docs/mcp-oauth.md).

* ``mcp.sign_in`` — puts a "Sign in to <server>" card in this conversation for one server
  (``server_id``) or several at once (``server_ids``: one card each, sharing a ``group_id``,
  the tool call id) and tells the agent to stop: it is woken (``mcp.oauth_connected``) as each
  sign-in completes — in a popup, on the provider's own consent screen.
* ``mcp.sign_out`` — revokes (best effort) and deletes the stored tokens (``all_users``: every
  person's own sign-in to a per-user server — the Connections screen's "Sign everyone out").
* ``mcp.auth_status`` — read-only sign-in status of one or all MCP servers.
* ``mcp.set_connection`` — make a hosted server shared by everyone (``workspace``) or signed
  in per person (``per_user``); approval-gated, since switching signs people out.

Per-user servers (docs/mcp-oauth.md "Per-user connections"): every one of these acts on the
sign-in of the person the conversation belongs to — never anyone else's.

Named ``mcp.*`` so the Integrations skill (``builtin.integrations``, which activates
``mcp.*``) unlocks them; admin-tagged like the other MCP management tools. No tool here ever
sees or returns a token, code or client secret — the agent can't be handed one.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from pydantic import Field

from automailic.tool_framework import (
    ADMIN_TOOL_TAG,
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
)
from automailic.tool_schema import ToolInput


class SignInInput(ToolInput):
    server_id: str | None = Field(
        default=None, description="One registered MCP server id (see tools.list / mcp.auth_status)."
    )
    server_ids: list[str] | None = Field(
        default=None,
        description=(
            "Several server ids at once — pass EVERY server waiting for a sign-in in one call (the "
            "import / refresh results list them): the operator gets them as one group."
        ),
    )
    force: bool = Field(
        default=False,
        description="Ask for a sign-in even though the server is already connected (e.g. to switch accounts).",
    )


class SignOutInput(ToolInput):
    server_id: str = Field(description="The registered MCP server id.")
    # --- connections: chat parity --- the Connections screen's "Sign everyone out".
    all_users: bool = Field(
        default=False,
        description=(
            "Only for a tool each person signs in to, and only for an admin or the workspace owner: remove "
            "EVERYONE's own sign-in (e.g. someone left). Each person then signs in again themselves."
        ),
    )


class AuthStatusInput(ToolInput):
    server_id: str | None = Field(default=None, description="One server id; omit for every MCP server.")


class SetConnectionInput(ToolInput):
    server_id: str = Field(description="The registered hosted MCP server id.")
    connection: str = Field(
        description=(
            "'workspace' — one sign-in shared by everyone (a team CMS, a shared Figma team); 'per_user' — "
            "each person signs in with their own account (their own Drive, calendar or mail)."
        )
    )


def _tool(
    tenant_id: str,
    name: str,
    description: str,
    *,
    side_effects: bool,
    requires_approval: bool | None,
    required_permission: str | None = None,
) -> ToolDefinition:
    return ToolDefinition(
        id=f"builtin_{name.replace('.', '_')}",
        tenant_id=tenant_id,
        name=name,
        description=description,
        source=ToolSource.BUILTIN,
        category=ToolCategory.AUTOMATION,
        side_effects=side_effects,
        requires_approval=requires_approval,
        required_permission=required_permission,
        tags=[ADMIN_TOOL_TAG, SKILL_GATED_TAG],
    )


async def register_mcp_oauth_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    setup_service: Any,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    from automailic.mcp_oauth import McpOAuthError, McpOAuthNotFoundError, is_per_user_manifest  # noqa: PLC0415

    async def sign_in(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        wanted = [str(item).strip() for item in (args.get("server_ids") or []) if str(item).strip()]
        if args.get("server_id"):
            wanted.insert(0, str(args["server_id"]).strip())
        wanted = list(dict.fromkeys(wanted))
        if not wanted:
            return {"status": "error", "error": "give server_id or server_ids"}
        group_id = await _tool_call_id(context)
        results: list[dict[str, Any]] = []
        for server_id in wanted:
            try:
                results.append(
                    await setup_service.mcp_oauth.request_sign_in(
                        context.tenant_id, server_id, context.conversation_id,
                        force=bool(args.get("force")), group_id=group_id,
                    )
                )
            except McpOAuthNotFoundError as exc:
                results.append({"status": "error", "server_id": server_id, "error": str(exc)})
        requested = [item for item in results if item.get("status") == "sign_in_requested"]
        statuses = {item.get("status") for item in results}
        overall = "sign_in_requested" if requested else (statuses.pop() if len(statuses) == 1 else "nothing_to_do")
        response: dict[str, Any] = {"status": overall, "group_id": group_id, "servers": results}
        if len(results) == 1:
            # The single-server shape stays flat too: {status, server_id, server_name, …}.
            response = {**results[0], "group_id": group_id, "servers": results}
        if requested:
            labels = [str(item.get("server_name") or item.get("server_id")) for item in requested]
            names = ", ".join(
                f"{label} ({item.get('server_id')})" if labels.count(label) > 1 else label
                for label, item in zip(labels, requested)
            )
            response["instructions"] = (
                f"Sign in buttons for {names} are now shown in this conversation. STOP here: end your turn and "
                "tell the user to click them and approve access in the window that opens. You'll be woken "
                "automatically as each connection completes — don't poll, don't retry those servers' tools "
                "before then, and never ask for a password or token."
            )
            if any(item.get("connection") == "per_user" for item in requested):
                response["instructions"] += (
                    " Tools marked per person need the account of the person this conversation belongs to — "
                    "only they can finish those sign-ins."
                )
        return response

    async def sign_out(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        server_id = str(args.get("server_id") or "").strip()
        manager = setup_service.mcp_oauth
        try:
            manifest = await manager.load_manifest(context.tenant_id, server_id)
        except McpOAuthNotFoundError as exc:
            return {"status": "error", "server_id": server_id, "error": str(exc)}
        # --- connections: chat parity --- "Sign everyone out" (POST …/oauth/disconnect?all_users=true):
        # a per-user tool only, and only whoever manages the workspace's connections.
        if args.get("all_users"):
            if not is_per_user_manifest(manifest):
                return {
                    "status": "error",
                    "server_id": server_id,
                    "error": "this tool is shared by everyone: sign it out without all_users",
                }
            owner = await manager.conversation_owner(context.tenant_id, context.conversation_id)
            if not await manager.is_connection_manager(context.tenant_id, owner):
                return {
                    "status": "error",
                    "server_id": server_id,
                    "error": "only an admin or the workspace owner can sign everyone out",
                }
            removed = await manager.disconnect_all_users(context.tenant_id, server_id)
            return {
                "status": "needs_sign_in",
                "disconnected_users": removed,
                "connection": "per_user",
                "server_id": manifest.id,
                "server_name": await manager.display_name(context.tenant_id, manifest),
            }
        # --- end connections: chat parity ---
        # Per-user: the conversation owner's own sign-in (subject_for_call); shared: the one —
        # which only an org_admin or the workspace owner may end for everyone.
        subject = await manager.subject_for_call(context.tenant_id, manifest, conversation_id=context.conversation_id)
        if subject is None:
            return {
                "status": "error",
                "server_id": server_id,
                "error": "this tool is signed in per person, and this conversation doesn't belong to anyone who can sign in",
            }
        if not is_per_user_manifest(manifest):
            owner = await manager.conversation_owner(context.tenant_id, context.conversation_id)
            if not await manager.is_connection_manager(context.tenant_id, owner):
                return {
                    "status": "error",
                    "server_id": server_id,
                    "error": "only an admin or the workspace owner can disconnect a tool shared by everyone",
                }
        try:
            result = await manager.disconnect(context.tenant_id, server_id, subject=subject)
        except McpOAuthError as exc:
            return {"status": "error", "server_id": server_id, "error": str(exc)}
        extra = {"connection": "per_user"} if is_per_user_manifest(manifest) else {}
        return {
            **result,
            **extra,
            "server_id": manifest.id,
            "server_name": await manager.display_name(context.tenant_id, manifest),
        }

    async def auth_status(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        manager = setup_service.mcp_oauth
        wanted = str(args.get("server_id") or "").strip()
        servers = await setup_service.list_mcp_servers(context.tenant_id)
        if wanted:
            servers = [server for server in servers if server.id == wanted]
            if not servers:
                return {"status": "error", "error": f"MCP server {wanted!r} is not registered"}
        rows: list[dict[str, Any]] = []
        for server in servers:
            row: dict[str, Any] = {"server_id": server.id, "name": await manager.display_name(context.tenant_id, server)}
            if is_per_user_manifest(server):
                # Only the conversation owner's own sign-in — never anyone else's account.
                person = await manager.subject_for_call(context.tenant_id, server, conversation_id=context.conversation_id)
                row["connection"] = "per_user"
                row["auth"] = await manager.auth_summary(context.tenant_id, server, subject=person)
            else:
                row["auth"] = await manager.auth_summary(context.tenant_id, server)
            rows.append(row)
        return {"servers": rows}

    async def set_connection(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        from automailic.tool_framework import ToolValidationError  # noqa: PLC0415

        server_id = str(args.get("server_id") or "").strip()
        try:
            return await setup_service.set_mcp_connection(
                context.tenant_id,
                server_id,
                str(args.get("connection") or ""),
                actor=f"agent:{context.run_id}",
                conversation_id=context.conversation_id,
            )
        except ToolValidationError as exc:
            return {"status": "error", "server_id": server_id, "error": str(exc)}

    specs = [
        (
            _tool(
                tenant_id,
                "mcp.sign_in",
                (
                    "Ask the operator to sign in to hosted MCP servers (Figma, Canva, Notion, HubSpot, a hosted "
                    "CRM/CMS…) with their own account. Pass EVERY server waiting for a sign-in in ONE call "
                    "(server_ids) — they get one Sign in button per server, grouped, in this conversation; the "
                    "consent happens on the provider's page in a popup — you never see or handle credentials. "
                    "After calling this, STOP and wait: you are woken automatically as each connection completes "
                    "(the server's tools are then available)."
                ),
                side_effects=False,
                requires_approval=False,
            ),
            sign_in,
            SignInInput,
        ),
        (
            _tool(
                tenant_id,
                "mcp.sign_out",
                (
                    "Sign out of a hosted MCP server: revokes and deletes the stored sign-in; its tools stop working. "
                    "A tool each person signs in to: signs out the person this conversation belongs to; with "
                    "all_users (admins / the workspace owner) everyone's own sign-in is removed."
                ),
                side_effects=True,
                requires_approval=None,
            ),
            sign_out,
            SignOutInput,
        ),
        (
            _tool(
                tenant_id,
                "mcp.auth_status",
                (
                    "Sign-in status of MCP servers: type (oauth/headers/none), status (connected / needs_sign_in / "
                    "expired / error / not_applicable), signed-in account and granted scopes. For a server each "
                    "person signs in to (connection: per_user) it is the status of the person this conversation "
                    "belongs to. Read-only."
                ),
                side_effects=False,
                requires_approval=False,
            ),
            auth_status,
            AuthStatusInput,
        ),
        (
            _tool(
                tenant_id,
                "mcp.set_connection",
                (
                    "Choose how people sign in to a hosted MCP server: 'workspace' (one sign-in shared by "
                    "everyone — a team CMS or design tool) or 'per_user' (each person signs in with their own "
                    "account — their own Drive, calendar or mail; tools then always use the account of the "
                    "person the conversation belongs to). Switching signs people out: the shared sign-in, or "
                    "every personal one, is removed and never carried over."
                ),
                side_effects=True,
                requires_approval=True,
                required_permission="admin",
            ),
            set_connection,
            SetConnectionInput,
        ),
    ]
    registered: list[ToolDefinition] = []
    for definition, executor, input_model in specs:
        registered.append(
            await tool_registry.register_tool(definition, executor=executor, input_model=input_model, persist=persist)
        )
    return registered


async def _tool_call_id(context: ToolExecutionContext) -> str:
    """The id of this tool call (the group id of the cards it creates): from the context when
    the registry provides it, else from this run's latest ``tool.call_started`` for the tool."""
    call_id = context.metadata.get("call_id") if isinstance(context.metadata, dict) else None
    if isinstance(call_id, str) and call_id:
        return call_id
    from automailic.events import EventType  # noqa: PLC0415

    try:
        events = await context.persistence.list_events(
            context.tenant_id, context.conversation_id, types=[EventType.TOOL_CALL_STARTED]
        )
    except Exception:  # noqa: BLE001 - a fresh id groups the cards just as well
        events = []
    for event in reversed(events):
        payload = event.payload.model_dump()
        if payload.get("tool_name") == context.tool_name and event.source.identity == context.run_id:
            return str(payload.get("call_id"))
    return f"signin_{uuid4().hex[:16]}"
