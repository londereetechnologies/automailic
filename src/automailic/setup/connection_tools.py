"""The Connections screen, by talking to the assistant (owner decision, Sep 2026).

The owner kept the Connections screen on one condition: nobody may ever NEED it. Everything it
does is also reachable in chat, or from the alert or card that raised the issue:

=====================================  =====================================================
Connections screen                     in chat
=====================================  =====================================================
Sign in / Reconnect                    ``mcp.sign_in`` (a Sign in card in the chat); the
                                       Finish connecting / Reconnect alert's own Sign in
Sign out / Disconnect                  ``mcp.sign_out``
Sign everyone out (per-person tools)   ``mcp.sign_out`` with ``all_users`` (managers only)
Check now — a tool server or mailbox   ``connections.check``
What runs without asking / asks first  ``connections.list``
/ asks before sending files
Change what may send files             ``mcp.set_file_policy`` (setup/file_policy.py)
Revoke a Claude Code app               ``apps.revoke`` (the Claude Code bridge skill)
=====================================  =====================================================

``connections.list`` and ``connections.check`` run the screen's own read model and Check now
(``api/routes/connections.py``, imported lazily; everything used there is HTTP-free), acting
as the person the conversation belongs to with the screen's permission rules: shared
connections are checked by a workspace manager, a per-person connection is that person's own,
mailboxes need visibility (a stopped mail watch is restarted only with mailbox authority), and
Claude Code apps are the ones that person registered.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

from pydantic import Field

from automailic.authz import ROLE_ORG_ADMIN, mailbox_admin_role
from automailic.persistence.base import PersistenceNotFoundError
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

logger = logging.getLogger(__name__)

# Tool-row keys worth the model's tokens (the screen's row minus layout-only fields).
_ROW_KEYS = (
    "id", "name", "runs_on", "connection", "auth", "status", "account", "error", "checked_at",
    "connected_users", "can_manage", "read_only_reason", "actions", "tool_count", "available_tool_count",
)
_TOOL_KEYS = ("name", "label", "available", "read_only", "runs_without_asking", "set_by", "exceptions", "files")


def attach_mail_watch(runtime: Any, supervisor: Any) -> None:
    """Let the assistant's mailbox Check now restart a stopped mail watch, as the screen's does
    (the supervisor lives with the web app: api/app.py hands it over)."""
    setup = getattr(runtime, "setup_service", None)
    if setup is None:
        return
    try:
        setup.mail_watch_supervisor = supervisor
    except AttributeError:  # a stand-in runtime (tests) that can't take the attribute
        logger.debug("connections: no place to attach the mail watch supervisor")


class ConnectionsListInput(ToolInput):
    pass


class ConnectionsCheckInput(ToolInput):
    server_id: str | None = Field(default=None, description="A tool server to re-check (see connections.list).")
    mailbox_id: str | None = Field(default=None, description="A mailbox to re-check (see connections.list).")


def _screen() -> Any:
    from automailic.api.routes import connections  # noqa: PLC0415 - the screen's read model

    return connections


async def _caller(runtime: Any, context: ToolExecutionContext) -> Any:
    """The screen's ``_Caller`` for the person this conversation belongs to."""
    from automailic.visibility import access_for_conversation, is_workspace_manager  # noqa: PLC0415

    screen = _screen()
    persistence = runtime.persistence
    conversation = await persistence.get_conversation(context.tenant_id, context.conversation_id)
    owner = context.actor_user_id or await runtime.setup_service.mcp_oauth.conversation_owner(
        context.tenant_id, conversation=conversation
    )
    mailboxes = await persistence.list_mailboxes(context.tenant_id)
    return screen._Caller(
        request=None,
        tenant=context.tenant_id,
        runtime=runtime,
        access=await access_for_conversation(persistence, conversation),
        user_id=owner,
        session_user_id=owner,
        workspace_manager=await is_workspace_manager(persistence, context.tenant_id, owner),
        addresses={mailbox.id: mailbox.address for mailbox in mailboxes},
    )


def _compact_tool_row(row: dict[str, Any]) -> dict[str, Any]:
    compact = {key: row[key] for key in _ROW_KEYS if row.get(key) not in (None, "")}
    compact["tools"] = [
        {key: tool[key] for key in _TOOL_KEYS if key in tool and tool[key] not in (None, [])}
        for tool in row.get("tools") or []
    ]
    return compact


async def _mailbox_authority(runtime: Any, tenant_id: str, user_id: str | None, mailbox: Any) -> bool:
    """``require_mailbox_authority`` for a person (not a request): the mailbox's owner, a
    ``mailbox_admin:<id>`` holder or an org_admin — read live."""
    if not user_id:
        return False
    if mailbox.user_id == user_id:
        return True
    from automailic.visibility import live_roles  # noqa: PLC0415

    try:
        roles = await live_roles(runtime.persistence, tenant_id, user_id)
    except Exception:  # noqa: BLE001 - a lookup failure grants nothing
        return False
    return ROLE_ORG_ADMIN in roles or mailbox_admin_role(mailbox.id) in roles


async def _watch(runtime: Any, tenant_id: str, mailbox_id: str) -> Any:
    from automailic.ingest.contract import WatchStateStore  # noqa: PLC0415

    try:
        return await WatchStateStore(runtime.persistence).get(tenant_id, mailbox_id)
    except Exception:  # noqa: BLE001 - an unreadable watch state reads as "not checked yet"
        return None


async def _mailbox_row(runtime: Any, caller: Any, mailbox: Any, *, pending: set[str]) -> dict[str, Any]:
    """The screen's mailbox row (``connections._mailbox_row``) for a person, not a request."""
    screen = _screen()
    watch = await _watch(runtime, caller.tenant, mailbox.id)
    last = await screen._load_check(runtime.persistence, caller.tenant, "mailbox", mailbox.id)
    status, error, checked_at = screen._mailbox_status(pending_secret=mailbox.id in pending, watch=watch, last=last)
    can_manage = await _mailbox_authority(runtime, caller.tenant, caller.user_id, mailbox)
    provider = str(mailbox.provider or "")
    row: dict[str, Any] = {
        "id": mailbox.id,
        "address": screen._text(mailbox.address, 200),
        "provider": screen._PROVIDER_LABELS.get(provider.lower(), screen._humanize(provider) or "Mailbox"),
        "owned": bool(caller.user_id) and mailbox.user_id == caller.user_id,
        "status": status,
        "error": error,
        "checked_at": checked_at,
        "can_manage": can_manage,
        "actions": ["check", *(["reconnect"] if can_manage and status in ("needs_sign_in", "reconnect", "error") else [])],
    }
    if not can_manage:
        row["read_only_reason"] = screen.READ_ONLY_MAILBOX
    return {key: value for key, value in row.items() if value is not None}


async def _visible_mailboxes(runtime: Any, caller: Any) -> list[Any]:
    screen = _screen()
    return [
        mailbox
        for mailbox in await runtime.persistence.list_mailboxes(caller.tenant)
        if not screen._is_system(mailbox) and caller.access.can_see_mailbox(mailbox.id)
    ]


async def _app_rows(runtime: Any, caller: Any) -> list[dict[str, Any]]:
    """The Claude Code apps this person registered (the screen shows the caller's own)."""
    bridge = getattr(runtime, "bridge", None)
    if bridge is None or not caller.user_id:
        return []
    screen = _screen()
    rows: list[dict[str, Any]] = []
    for registration in await bridge.apps.list(caller.tenant, include_revoked=False):
        if registration.created_by != caller.user_id:
            continue
        _, summary = screen._scope_summary(list(registration.scopes or []))
        rows.append(
            {
                "id": registration.id,
                "name": screen._text(registration.name, 80) or registration.id,
                "summary": summary,
                "last_used_at": screen._iso(registration.last_seen_at),
                "actions": ["revoke"],
            }
        )
    return rows


async def register_connection_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    runtime: Any,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    async def connections_list(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        del args
        screen = _screen()
        caller = await _caller(runtime, context)
        index = await screen._approval_index(caller)
        secret_servers, secret_mailboxes = await screen._pending_secrets(caller)
        rows = [
            await screen._tool_row(caller, manifest, index, secret_servers=secret_servers)
            for manifest in await runtime.setup_service.list_mcp_servers(context.tenant_id)
        ]
        rows.sort(key=lambda row: str(row["name"]).lower())
        return {
            "tool_servers": [_compact_tool_row(row) for row in rows],
            "mailboxes": [
                await _mailbox_row(runtime, caller, mailbox, pending=secret_mailboxes)
                for mailbox in await _visible_mailboxes(runtime, caller)
            ],
            "claude_code_apps": await _app_rows(runtime, caller),
        }

    async def connections_check(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        server_id = str(args.get("server_id") or "").strip()
        mailbox_id = str(args.get("mailbox_id") or "").strip()
        if bool(server_id) == bool(mailbox_id):
            return {"status": "error", "error": "give server_id or mailbox_id (one of them)"}
        screen = _screen()
        caller = await _caller(runtime, context)
        if server_id:
            try:
                manifest = await runtime.setup_service.mcp_oauth.load_manifest(context.tenant_id, server_id)
            except Exception:  # noqa: BLE001 - McpOAuthNotFoundError
                return {"status": "error", "error": f"no tool server {server_id!r} (see connections.list)"}
            secret_servers, _ = await screen._pending_secrets(caller)
            row = await screen._tool_row(caller, manifest, await screen._approval_index(caller), secret_servers=secret_servers)
            if not row["can_manage"]:
                return {"status": "error", "server_id": server_id, "error": row["read_only_reason"] or screen.READ_ONLY_SHARED}
            if manifest.enabled:
                await screen._run_mcp_check(caller, manifest, row, actor=f"agent:{context.run_id}")
                manifest = await runtime.setup_service.mcp_oauth.load_manifest(context.tenant_id, server_id)
            row = await screen._tool_row(caller, manifest, await screen._approval_index(caller), secret_servers=secret_servers)
            return {"checked": True, "tool_server": _compact_tool_row(row)}
        try:
            mailbox = await runtime.persistence.get_mailbox(context.tenant_id, mailbox_id)
        except PersistenceNotFoundError:
            mailbox = None
        if mailbox is None or screen._is_system(mailbox):
            return {"status": "error", "error": f"no mailbox {mailbox_id!r} (see connections.list)"}
        if not caller.access.can_see_mailbox(mailbox.id):
            return {"status": "error", "error": screen.MAILBOX_NOT_VISIBLE_DETAIL}
        result = await runtime.setup_service.healthcheck_mailbox(context.tenant_id, mailbox.id)
        ok = bool(result.get("ok"))
        await screen._save_check(
            runtime.persistence, context.tenant_id, "mailbox", mailbox.id,
            ok=ok, error=result.get("error"), reason=result.get("reason"),
        )
        watch = await _watch(runtime, context.tenant_id, mailbox.id)
        restarted = False
        if ok and watch is not None and (not watch.enabled or watch.last_error):
            supervisor = getattr(runtime.setup_service, "mail_watch_supervisor", None)
            if supervisor is not None and await _mailbox_authority(runtime, context.tenant_id, caller.user_id, mailbox):
                # It works again: bring the mail watch the supervisor stopped back to life, with
                # the screen's own helper (as a fresh sign-in does).
                from automailic.api.routes.mail import _restart_watch_if_connected  # noqa: PLC0415

                await _restart_watch_if_connected(
                    SimpleNamespace(mail_watch_supervisor=supervisor), context.tenant_id, mailbox.id, result
                )
                restarted = True
        _, secret_mailboxes = await screen._pending_secrets(caller)
        response: dict[str, Any] = {
            "checked": True,
            "mailbox": await _mailbox_row(runtime, caller, mailbox, pending=secret_mailboxes),
        }
        if restarted:
            response["mail_watch_restarted"] = True
        return response

    definitions = [
        (
            ToolDefinition(
                id="builtin_connections_list",
                tenant_id=tenant_id,
                name="connections.list",
                description=(
                    "What the Connections screen shows, for the person this conversation belongs to: every tool "
                    "server (status, which account, the problem if any, and each tool — whether it runs without "
                    "asking or asks first, where a live workflow or program step changes that, and for tools that "
                    "take files whether files are sent without asking and who allowed it), the mailboxes they may "
                    "see, and the Claude Code apps they connected. Read-only. Each row's `actions` are what they may "
                    "do now: sign_in / reconnect → mcp.sign_in; disconnect → mcp.sign_out; disconnect_all → "
                    "mcp.sign_out with all_users; check → connections.check; reconnect (mailbox) → reconnect it in "
                    "this chat; revoke → apps.revoke."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=False,
                requires_approval=False,
                tags=[ADMIN_TOOL_TAG, SKILL_GATED_TAG],
            ),
            connections_list,
            ConnectionsListInput,
        ),
        (
            ToolDefinition(
                id="builtin_connections_check",
                tenant_id=tenant_id,
                name="connections.check",
                description=(
                    "Check now: re-check one connection, exactly like the Connections screen's Check now — a tool "
                    "server (server_id: renews a hosted sign-in ahead of expiry, then reconnects and rediscovers its "
                    "tools) or a mailbox (mailbox_id: a live sign-in test; if it works again, a stopped mail watch "
                    "is restarted). Returns the fresh row. A shared tool server is checked by an admin or the "
                    "workspace owner; a per-person one checks this person's own sign-in."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.AUTOMATION,
                side_effects=False,
                requires_approval=False,
                tags=[ADMIN_TOOL_TAG, SKILL_GATED_TAG],
            ),
            connections_check,
            ConnectionsCheckInput,
        ),
    ]
    registered: list[ToolDefinition] = []
    for definition, executor, input_model in definitions:
        registered.append(
            await tool_registry.register_tool(definition, executor=executor, input_model=input_model, persist=persist)
        )
    return registered
