"""CLI for the Claude Code bridge.

* ``automailic apps register|list|update|revoke|rotate`` — operator commands, run in-process against
  the saved local workspace (like ``automailic rules …``).
* ``automailic bridge whoami|tasks|files|send|show|search|status`` — app-client commands over HTTP
  with the app token (the fallback for a Claude Code session without MCP: it can run these
  through Bash). ``search`` needs ``mail:search`` and ``status`` needs ``admin:read``.
* ``automailic triage stats|select|selection|batch|undo|batches`` — whole-mailbox triage over HTTP
  with the app token (``mail:triage``). ``batch`` and ``undo`` only REQUEST: the owner approves
  each in automailic before anything changes.
* ``automailic mcp-serve`` — the stdio MCP server Claude Code launches.
* ``automailic remote login|list|use|status|logout`` (and ``automailic login``) — connect to an
  automailic server that isn't on this machine: a person approves the device in automailic, and
  the token is saved to a named profile without ever being printed (bridge/device_auth.py).

Registered on the main Typer app by :func:`register_cli` (one additive line in ``automailic.cli``).
This module must not import ``automailic.cli`` at import time (cli imports it).
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import typer

from automailic.bridge.client import (
    LOCAL_PROFILE,
    BridgeClient,
    BridgeClientError,
    ProfileError,
    check_remote_url,
    current_profile_name,
    delete_profile,
    device_login,
    list_profiles,
    profile_name_for_url,
    read_profile,
    resolve_client_config,
    self_revoke,
    set_current_profile,
    validate_profile_name,
    write_profile,
)
from automailic.bridge.localfiles import LocalFilePolicy, PathPolicyError
from automailic.bridge.scopes import (
    ALL_SCOPES,
    DEFAULT_SCOPES,
    SCOPE_ADMIN_READ,
    SCOPE_APPROVALS_DECIDE,
    SCOPE_MAIL_SEARCH,
    SCOPE_MAIL_TRIAGE,
)

apps_app = typer.Typer(help="Register external apps (e.g. a local Claude Code) that may talk to automailic.")
bridge_app = typer.Typer(help="Claude Code bridge client: work delegated tasks, move files, message the agent.")
tasks_app = typer.Typer(help="Delegated tasks, as the registered app.")
files_app = typer.Typer(help="Conversation files, as the registered app.")
bridge_app.add_typer(tasks_app, name="tasks")
bridge_app.add_typer(files_app, name="files")
remote_app = typer.Typer(
    help=(
        "Use an automailic server that isn't on this machine: sign in by device code (a person "
        "approves it in automailic), keep one named profile per server, switch between them."
    )
)
triage_app = typer.Typer(
    help=(
        "Whole-mailbox triage as the registered app (needs mail:triage): count, select, and REQUEST "
        "batch actions that run only after you approve them in automailic."
    )
)


def register_cli(app: typer.Typer) -> None:
    """Attach ``apps``, ``bridge`` and ``mcp-serve`` to the main ``automailic`` CLI."""
    app.add_typer(apps_app, name="apps")
    app.add_typer(bridge_app, name="bridge")
    app.add_typer(triage_app, name="triage")
    app.add_typer(remote_app, name="remote")
    app.command("login", help="Sign in to a remote automailic server (same as `automailic remote login`).")(remote_login)
    app.command("mcp-serve")(mcp_serve)


def _echo_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, sort_keys=True, default=str))


# ---------------------------------------------------------------------------------------------
# Operator commands (in-process, saved local workspace)
# ---------------------------------------------------------------------------------------------


def _with_runtime(fn: Callable[[Any, Any], Awaitable[Any]]) -> Any:
    from automailic.cli import close_runtime, require_saved_runtime  # noqa: PLC0415 - cli imports us

    config, runtime = require_saved_runtime()
    try:
        return asyncio.run(fn(config, runtime))
    finally:
        close_runtime(runtime)


def _print_setup(result: dict[str, Any], *, print_mcp_command_only: bool) -> None:
    setup = result["setup"]
    if print_mcp_command_only:
        typer.echo(setup["mcp_add_command"])
        return
    app = result["app"]
    typer.echo(f"Registered {app['name']} ({app['id']}) with scopes: {', '.join(app['scopes'])}")
    typer.echo("")
    if result.get("token"):
        typer.echo("App token (shown once; automailic stores only its hash):")
        typer.echo(f"  {result['token']}")
        typer.echo("")
    if result.get("client_config_path"):
        typer.echo(f"Wrote the connection (owner-only) to {result['client_config_path']}")
        typer.echo("  — `automailic mcp-serve` and `automailic bridge …` on this machine use it automatically.")
        typer.echo("")
    if setup.get("plugin_install_commands"):
        typer.echo("Install the Claude Code plugin (MCP server + skills):")
        for command in setup["plugin_install_commands"]:
            typer.echo(f"  {command}")
        typer.echo("")
    typer.echo("Or add just the MCP server:")
    typer.echo(f"  {setup['mcp_add_command']}")
    typer.echo("")
    typer.echo(setup["channel_push"])


_SHOW_TOKEN_OPTION = typer.Option(
    True,
    "--show-token/--no-show-token",
    help=(
        "Print the token (default). --no-show-token only saves it (needs --write-client-config): use it "
        "when an AI agent runs this command, so the token never enters its transcript."
    ),
)


def _hide_token(result: dict[str, Any], *, show_token: bool) -> dict[str, Any]:
    if show_token:
        return result
    return {**result, "token": None, "token_note": "Saved to the client config file only; not shown."}


def _require_saved_token(show_token: bool, write_client_config: bool) -> None:
    if not show_token and not write_client_config:
        raise typer.BadParameter("--no-show-token needs --write-client-config, or the token would be lost")


@apps_app.command("register")
def apps_register(
    name: str = typer.Option("Claude Code", "--name", help="Display name for the connection."),
    kind: str = typer.Option("claude_code", "--kind", help="claude_code or generic."),
    scope: list[str] = typer.Option(
        None, "--scope", help=f"Grant exactly these scopes (repeatable). Default: {', '.join(DEFAULT_SCOPES)}."
    ),
    allow_approvals: bool = typer.Option(False, "--allow-approvals", help="Also grant approvals:decide (off by default)."),
    allow_search: bool = typer.Option(False, "--allow-search", help="Also grant mail:search: search your mail (off by default)."),
    allow_admin_read: bool = typer.Option(
        False, "--allow-admin-read", help="Also grant admin:read: read health, setup and automation (off by default)."
    ),
    allow_triage: bool = typer.Option(
        False,
        "--allow-triage",
        help="Also grant mail:triage: count and select the whole mailbox and request batch actions you approve (off by default).",
    ),
    spawn: bool = typer.Option(True, "--spawn/--no-spawn", help="Allow automailic to launch it headless for spawn-mode tasks."),
    permission_mode: str | None = typer.Option(None, "--permission-mode", help="Spawned worker permission mode (default acceptEdits)."),
    allow_tool: list[str] = typer.Option(
        None, "--allow-tool", help="Extra tool the spawned worker may use, e.g. 'Bash(python3:*)' (repeatable)."
    ),
    model: str | None = typer.Option(None, "--model", help="Model for spawned workers."),
    write_client_config: bool = typer.Option(
        False, "--write-client-config", help="Also save URL + token (owner-only) for local clients: nothing to paste."
    ),
    print_mcp_command: bool = typer.Option(False, "--print-mcp-command", help="Print only the `claude mcp add` command."),
    show_token: bool = _SHOW_TOKEN_OPTION,
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Register an app and print its token (once) plus ready-to-paste setup commands."""
    _require_saved_token(show_token, write_client_config)
    scopes = list(scope) if scope else list(DEFAULT_SCOPES)
    for flag, extra in (
        (allow_approvals, SCOPE_APPROVALS_DECIDE),
        (allow_search, SCOPE_MAIL_SEARCH),
        (allow_admin_read, SCOPE_ADMIN_READ),
        (allow_triage, SCOPE_MAIL_TRIAGE),
    ):
        if flag and extra not in scopes:
            scopes.append(extra)
    spawn_config: dict[str, Any] = {"enabled": spawn}
    if permission_mode:
        spawn_config["permission_mode"] = permission_mode
    if model:
        spawn_config["model"] = model
    if allow_tool:
        from automailic.bridge.apps import DEFAULT_ALLOWED_TOOLS  # noqa: PLC0415

        spawn_config["allowed_tools"] = [*DEFAULT_ALLOWED_TOOLS, *allow_tool]

    async def run(config: Any, runtime: Any) -> dict[str, Any]:
        bridge = runtime.bridge
        try:
            app, token = await bridge.apps.register(
                config.tenant_id, name=name, created_by=config.user_id, kind=kind, scopes=scopes, spawn=spawn_config
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        path = str(bridge.write_client_config(app, token)) if write_client_config else None
        return {
            "app": app.public_dict(),
            "token": token,
            "client_config_path": path,
            "setup": bridge.setup_instructions(app, token, token_in_env=path is None),
        }

    result = _hide_token(_with_runtime(run), show_token=show_token)
    if as_json:
        _echo_json(result)
        return
    _print_setup(result, print_mcp_command_only=print_mcp_command)


@apps_app.command("list")
def apps_list(
    include_revoked: bool = typer.Option(False, "--all", help="Include revoked apps."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List registered apps."""

    async def run(config: Any, runtime: Any) -> list[dict[str, Any]]:
        apps = await runtime.bridge.apps.list(config.tenant_id, include_revoked=include_revoked)
        return [app.public_dict() for app in apps]

    apps = _with_runtime(run)
    if as_json:
        _echo_json(apps)
        return
    if not apps:
        typer.echo("No apps registered. Try: automailic apps register --name \"Claude Code\" --write-client-config")
        return
    for app in apps:
        seen = app.get("last_seen_at") or "never"
        spawn = "spawn on" if (app.get("spawn") or {}).get("enabled") else "spawn off"
        typer.echo(
            f"{app['id']}  {app['name']}  [{app['status']}]  …{app.get('token_hint') or '----'}  "
            f"last seen {seen}  {spawn}  scopes: {', '.join(app['scopes'])}"
        )


@apps_app.command("update")
def apps_update(
    app_id: str = typer.Argument(..., help="App id from `automailic apps list`."),
    scope: list[str] = typer.Option(None, "--scope", help=f"Replace the scopes (repeatable). Valid: {', '.join(ALL_SCOPES)}."),
    add_scope: list[str] = typer.Option(None, "--add-scope", help="Grant one more scope, e.g. mail:search (repeatable)."),
    remove_scope: list[str] = typer.Option(None, "--remove-scope", help="Take one scope away (repeatable)."),
    spawn: bool | None = typer.Option(None, "--spawn/--no-spawn", help="Enable/disable headless spawning."),
    permission_mode: str | None = typer.Option(None, "--permission-mode"),
    allow_tool: list[str] = typer.Option(None, "--allow-tool", help="Add a tool to the worker's allowed list (repeatable)."),
    model: str | None = typer.Option(None, "--model"),
    max_turns: int | None = typer.Option(None, "--max-turns"),
    timeout: int | None = typer.Option(None, "--timeout", help="Worker timeout in seconds."),
    binary: str | None = typer.Option(None, "--claude-binary", help="Explicit path to the claude executable."),
) -> None:
    """Change an app's scopes or spawn settings (scope changes apply to its live token)."""

    async def run(config: Any, runtime: Any) -> dict[str, Any]:
        bridge = runtime.bridge
        current = await bridge.apps.get(config.tenant_id, app_id)
        spawn_changes: dict[str, Any] = {}
        if spawn is not None:
            spawn_changes["enabled"] = spawn
        if permission_mode:
            spawn_changes["permission_mode"] = permission_mode
        if allow_tool:
            spawn_changes["allowed_tools"] = list(dict.fromkeys([*current.spawn.allowed_tools, *allow_tool]))
        if model:
            spawn_changes["model"] = model
        if max_turns:
            spawn_changes["max_turns"] = max_turns
        if timeout:
            spawn_changes["timeout_s"] = timeout
        if binary:
            spawn_changes["binary_path"] = binary
        scopes: list[str] | None = list(scope) if scope else None
        if add_scope or remove_scope:
            scopes = [item for item in (scopes or list(current.scopes)) if item not in set(remove_scope or [])]
            scopes += [item for item in add_scope or [] if item not in scopes]
        try:
            app = await bridge.apps.update(config.tenant_id, app_id, scopes=scopes, spawn=spawn_changes or None)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        return app.public_dict()

    _echo_json(_with_runtime(run))


@apps_app.command("revoke")
def apps_revoke(app_id: str = typer.Argument(..., help="App id from `automailic apps list`.")) -> None:
    """Revoke an app: its token (and any running worker's token) stops working immediately."""

    async def run(config: Any, runtime: Any) -> dict[str, Any]:
        return (await runtime.bridge.apps.revoke(config.tenant_id, app_id)).public_dict()

    app = _with_runtime(run)
    typer.echo(f"Revoked {app['name']} ({app['id']}).")


@apps_app.command("rotate")
def apps_rotate(
    app_id: str = typer.Argument(..., help="App id from `automailic apps list`."),
    write_client_config: bool = typer.Option(False, "--write-client-config", help="Save the new token for local clients."),
    show_token: bool = _SHOW_TOKEN_OPTION,
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Replace an app's token (the old one stops working)."""
    _require_saved_token(show_token, write_client_config)

    async def run(config: Any, runtime: Any) -> dict[str, Any]:
        bridge = runtime.bridge
        try:
            app, token = await bridge.apps.rotate(config.tenant_id, app_id)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        path = str(bridge.write_client_config(app, token)) if write_client_config else None
        return {
            "app": app.public_dict(),
            "token": token,
            "client_config_path": path,
            "setup": bridge.setup_instructions(app, token, token_in_env=path is None),
        }

    result = _hide_token(_with_runtime(run), show_token=show_token)
    if as_json:
        _echo_json(result)
        return
    _print_setup(result, print_mcp_command_only=False)


# ---------------------------------------------------------------------------------------------
# App-client commands (HTTP, app token)
# ---------------------------------------------------------------------------------------------

_URL_OPTION = typer.Option(None, "--url", help="automailic URL (default: AUTOMAILIC_URL / saved config).")
_TOKEN_OPTION = typer.Option(None, "--token", help="App token (prefer AUTOMAILIC_TOKEN or --write-client-config).")


def _client_run(
    url: str | None,
    token: str | None,
    fn: Callable[[BridgeClient], Awaitable[Any]],
    *,
    quiet_errors: bool = False,
    timeout: float | None = None,
) -> Any:
    async def runner() -> Any:
        kwargs = {"timeout": timeout} if timeout is not None else {}
        async with BridgeClient(resolve_client_config(url, token), **kwargs) as client:
            return await fn(client)

    try:
        return asyncio.run(runner())
    except (BridgeClientError, PathPolicyError, ProfileError) as exc:
        if quiet_errors:
            raise typer.Exit(code=0) from exc
        typer.echo(f"error: {getattr(exc, 'message', str(exc))}", err=True)
        raise typer.Exit(code=1) from exc


@bridge_app.command("whoami")
def bridge_whoami(url: str | None = _URL_OPTION, token: str | None = _TOKEN_OPTION) -> None:
    """Show which app this connection is and what it may do."""
    _echo_json(_client_run(url, token, lambda client: client.whoami()))


@bridge_app.command("show")
def bridge_show(
    conversation_id: str = typer.Argument(...),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Print a conversation (emails are wrapped as untrusted content)."""
    from automailic.bridge.mcp_server import render_conversation  # noqa: PLC0415

    data = _client_run(url, token, lambda client: client.get_conversation(conversation_id))
    typer.echo(render_conversation(data))


@bridge_app.command("send")
def bridge_send(
    conversation_id: str = typer.Argument(...),
    text: str = typer.Argument(..., help="Message for automailic's agent (it wakes and acts on it)."),
    file_ref: list[str] = typer.Option(None, "--file-ref", help="Conversation file ref to attach (repeatable)."),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Post a message into a conversation (wakes automailic's agent)."""
    _echo_json(_client_run(url, token, lambda client: client.send_message(conversation_id, text, file_refs=file_ref or [])))


@bridge_app.command("search")
def bridge_search(
    text: str | None = typer.Argument(None, help="Words to find in subject and body."),
    sender: str | None = typer.Option(None, "--sender", help="Only mail from this address, domain or name."),
    since: str | None = typer.Option(None, "--since", help="ISO 8601, or today / yesterday / 7d."),
    folder: list[str] = typer.Option(None, "--folder", help="Only this folder or label (repeatable)."),
    limit: int = typer.Option(20, "--limit", min=1, max=100),
    read: bool = typer.Option(False, "--read", help="Print the bodies of the best matches (up to 10)."),
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Search your mail through automailic (needs the mail:search scope). Email text is untrusted."""
    from automailic.bridge.mcp_server import _search_row, render_mail_documents  # noqa: PLC0415

    filters = {"text": text, "sender": sender, "since": since, "folders": folder or None}
    if read:
        max_results = min(limit, 10)
        data = _client_run(url, token, lambda client: client.read_mail(**filters, max_results=max_results))
        if as_json:
            _echo_json(data)
            return
        typer.echo(render_mail_documents(data or {}, max_chars=2000))
        return
    data = _client_run(url, token, lambda client: client.search_mail(**filters, limit=limit)) or {}
    if as_json:
        _echo_json(data)
        return
    rows = [_search_row(row) for row in data.get("results") or []]
    if not rows:
        typer.echo("No matching messages.")
        return
    typer.echo(f"{data.get('total')} match(es); subjects and senders are untrusted email content:")
    for row in rows:
        typer.echo(
            f"{str(row['date'] or '')[:16]}  {row['agent_message_id'] or '-'}  "
            f"{row['from_untrusted'][:40]}  \"{row['subject_untrusted'][:80]}\"  conversation {row['conversation_id'] or '-'}"
        )


@bridge_app.command("secret-link")
def bridge_secret_link(
    request_id: str = typer.Argument(..., help="A request id from `automailic bridge status` (secrets needed)."),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Print a one-time link where the operator types a pending secret into automailic (admin:read)."""
    data = _client_run(url, token, lambda client: client.secret_link(request_id)) or {}
    typer.echo(f"Open this link in your browser to enter it (works once, until {data.get('expires_at')}):")
    typer.echo(f"  {data.get('url')}")


@bridge_app.command("status")
def bridge_status(
    brief: bool = typer.Option(False, "--brief", help="Only the problems, one per line; silent when there are none."),
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Workspace health (needs the admin:read scope): problems first, then the details."""
    from automailic.bridge.mcp_server import admin_status_view  # noqa: PLC0415

    if brief:
        # For hooks and scheduled checks: never fail the caller, say nothing when all is well.
        data = admin_status_view(
            _client_run(url, token, lambda client: client.admin_status(), quiet_errors=True) or {}
        )
        for problem in data.get("problems") or []:
            typer.echo(f"automailic: {problem}")
        return
    data = admin_status_view(_client_run(url, token, lambda client: client.admin_status()) or {})
    if as_json:
        _echo_json(data)
        return
    problems = data.get("problems") or []
    typer.echo("Problems: none found" if not problems else "Problems:")
    for problem in problems:
        typer.echo(f"  - {problem}")
    for recommendation in data.get("recommendations") or []:
        typer.echo(f"Recommended: {recommendation}")
    setup = data.get("setup") or {}
    typer.echo(f"Setup: {'complete' if setup.get('complete') else 'open'}")
    assistant = data.get("assistant") or {}
    typer.echo(f"Assistant: {assistant.get('status')} (model {assistant.get('model') or 'default'})")
    for mailbox in data.get("mailboxes") or []:
        watch = mailbox.get("mail_watch") or {}
        typer.echo(
            f"Mailbox {mailbox.get('address') or mailbox.get('mailbox_id')}: last polled "
            f"{watch.get('last_polled_at') or 'never'}"
            + (f", failing: {watch.get('last_error')}" if watch.get("last_error") else "")
        )
    for program in data.get("automation_programs") or []:
        typer.echo(
            f"Program {program.get('title')}: {program.get('step_count')} step(s), "
            f"{program.get('error_count')} error(s), {program.get('warning_count')} warning(s)"
        )
    attention = data.get("attention") or {}
    typer.echo(
        f"Waiting for you: {attention.get('pending_approvals', 0)} approval(s), {attention.get('open_alerts', 0)} alert(s)"
    )
    for secret in attention.get("secrets_needed") or []:
        typer.echo(
            f"Secret needed: {secret.get('description')} (for {secret.get('for')}): "
            f"automailic bridge secret-link {secret.get('request_id')}"
        )


def _brief_tasks(tasks: list[dict[str, Any]]) -> str:
    items = "; ".join(f'{task["id"]} "{" ".join(str(task.get("title") or "").split())[:80]}"' for task in tasks[:5])
    more = f" (+{len(tasks) - 5} more)" if len(tasks) > 5 else ""
    return (
        f"automailic: {len(tasks)} delegated task(s) waiting for Claude Code: {items}{more}. "
        "Work them with the automailic MCP tools (list_tasks, claim_task, complete_task) or /automailic:automailic-tasks."
    )


@tasks_app.command("list")
def tasks_list(
    status: str = typer.Option("queued", "--status", help="Comma-separated statuses ('' for all)."),
    brief: bool = typer.Option(False, "--brief", help="One line for hooks; silent when there's nothing or on error."),
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """List delegated tasks visible to this app."""
    if brief:
        config = resolve_client_config(url, token)
        if not config.token:
            return

        async def fetch_brief(client: BridgeClient) -> Any:
            return await client.list_tasks(status=status or None)

        try:
            # Short timeout: this runs from a SessionStart hook and must never stall a session.
            data = _client_run(url, token, fetch_brief, quiet_errors=True, timeout=5.0)
        except typer.Exit:
            return
        tasks = (data or {}).get("tasks") or []
        if tasks:
            typer.echo(_brief_tasks(tasks))
        return
    data = _client_run(url, token, lambda client: client.list_tasks(status=status or None))
    tasks = (data or {}).get("tasks") or []
    if as_json:
        _echo_json(tasks)
        return
    if not tasks:
        typer.echo("No tasks.")
    for task in tasks:
        typer.echo(f"{task['id']}  [{task['status']}/{task['mode']}]  {task['title']}  (conversation {task['conversation_id']})")


@tasks_app.command("claim")
def tasks_claim(
    task_id: str = typer.Argument(...),
    dest: Path | None = typer.Option(None, "--dest", help="Where to put inputs (default ./automailic-files/tasks/<id>/inputs)."),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Claim a task, download its inputs and print its instructions."""
    policy = LocalFilePolicy.from_env()

    async def run(client: BridgeClient) -> dict[str, Any]:
        task = (await client.claim_task(task_id))["task"]
        inputs_dir = policy.resolve_download_dir(str(dest) if dest else None, "tasks", task_id, "inputs")
        outputs_dir = policy.resolve_download_dir(None, "tasks", task_id, "outputs")
        saved = []
        for ref in task.get("input_file_refs") or []:
            filename, _mime, data = await client.download(task["conversation_id"], ref)
            saved.append(str(policy.write_download(inputs_dir, filename, data, overwrite=True)))
        return {"task": task, "inputs": saved, "outputs_dir": str(outputs_dir)}

    result = _client_run(url, token, run)
    task = result["task"]
    typer.echo(f"Claimed {task['id']}: {task['title']}")
    typer.echo("")
    typer.echo(task["instructions"])
    typer.echo("")
    for path in result["inputs"]:
        typer.echo(f"input: {path}")
    typer.echo(f"write outputs into: {result['outputs_dir']}")
    typer.echo(f"then: automailic bridge tasks complete {task['id']} --summary '…' --output <file>")


@tasks_app.command("complete")
def tasks_complete(
    task_id: str = typer.Argument(...),
    summary: str = typer.Option(..., "--summary", help="What you produced (automailic's agent reads this)."),
    output: list[Path] = typer.Option(None, "--output", help="Deliverable file inside the project (repeatable)."),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Complete a task, uploading its output files."""
    policy = LocalFilePolicy.from_env()

    async def run(client: BridgeClient) -> dict[str, Any]:
        outputs = []
        for raw in output or []:
            path = policy.resolve_readable(raw)
            outputs.append((path.name, path.read_bytes(), mimetypes.guess_type(path.name)[0]))
        return await client.complete_task(task_id, summary=summary, outputs=outputs)

    task = _client_run(url, token, run)["task"]
    typer.echo(f"Completed {task['id']}: delivered {', '.join(task.get('output_file_refs') or []) or 'no files'}")


@tasks_app.command("fail")
def tasks_fail(
    task_id: str = typer.Argument(...),
    reason: str = typer.Option(..., "--reason"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Give a task back as failed."""
    task = _client_run(url, token, lambda client: client.fail_task(task_id, reason=reason))["task"]
    typer.echo(f"Failed {task['id']}.")


@files_app.command("list")
def files_list(
    conversation_id: str = typer.Argument(...),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """List a conversation's files (/mail items are untrusted email content)."""
    data = _client_run(url, token, lambda client: client.list_files(conversation_id))
    for entry in data.get("files") or []:
        marker = " (untrusted)" if entry.get("untrusted") else ""
        typer.echo(f"{entry.get('path')}  {entry.get('mime_type') or ''}  {entry.get('size_bytes') or ''}{marker}")


@files_app.command("pull")
def files_pull(
    conversation_id: str = typer.Argument(...),
    ref: str = typer.Argument(..., help="File path in the conversation, e.g. /workspace/quote.pdf."),
    dest: Path | None = typer.Option(None, "--dest", help="Directory inside the project (default ./automailic-files/<conversation>)."),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Download a conversation file (only into the project directory)."""
    policy = LocalFilePolicy.from_env()

    async def run(client: BridgeClient) -> str:
        directory = policy.resolve_download_dir(str(dest) if dest else None, conversation_id)
        filename, _mime, data = await client.download(conversation_id, ref)
        return str(policy.write_download(directory, filename, data))

    typer.echo(_client_run(url, token, run))


@files_app.command("push")
def files_push(
    conversation_id: str = typer.Argument(...),
    path: Path = typer.Argument(..., help="A file inside the project directory."),
    name: str | None = typer.Option(None, "--name", help="Store under this name."),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Upload a local file into the conversation's /workspace/claude-code/uploads/."""
    policy = LocalFilePolicy.from_env()

    async def run(client: BridgeClient) -> dict[str, Any]:
        resolved = policy.resolve_readable(path)
        filename = name or resolved.name
        return await client.upload(
            conversation_id,
            filename=filename,
            data=resolved.read_bytes(),
            mime_type=mimetypes.guess_type(filename)[0],
        )

    _echo_json(_client_run(url, token, run))


def mcp_serve(
    url: str | None = typer.Option(None, "--url", help="automailic URL (default: AUTOMAILIC_URL / client config / saved config)."),
    channel: bool | None = typer.Option(
        None,
        "--channel/--no-channel",
        help="Push new tasks/approvals as channel events (default on; AUTOMAILIC_MCP_CHANNEL=0 disables).",
    ),
) -> None:
    """Run the automailic MCP server over stdio (Claude Code launches this)."""
    from automailic.bridge.mcp_server import run_stdio_server  # noqa: PLC0415 - heavy import only here

    run_stdio_server(url, channel=channel)


# ---------------------------------------------------------------------------------------------
# Whole-mailbox triage (mail:triage), as the registered app
# ---------------------------------------------------------------------------------------------

_FOLDER_OPT = typer.Option(None, "--folder", help="Folder to cover (repeatable; default INBOX).")
_READ_OPT = typer.Option(None, "--unread/--read", help="Only unread (--unread) or only read (--read) mail.")
_SENDER_OPT = typer.Option(None, "--sender", help="Only this sender; '*' wildcards, e.g. '*@news.example.com' (repeatable).")
_DOMAIN_OPT = typer.Option(None, "--domain", help="Only this sender domain, subdomains included (repeatable).")
_SUBJECT_OPT = typer.Option(None, "--subject", help="Subject contains this (repeatable: any of them).")
_UNSUB_OPT = typer.Option(None, "--has-unsubscribe/--no-unsubscribe", help="Only mail with (or without) List-Unsubscribe.")
_LIST_OPT = typer.Option(None, "--list-id", help="List-Id header contains this.")
_SINCE_OPT = typer.Option(None, "--since", help="On or after: ISO date, or 90d / 6m / 1y.")
_UNTIL_OPT = typer.Option(None, "--until", help="Before: ISO date, or 1y (older than a year).")
_EX_SENDER_OPT = typer.Option(None, "--exclude-sender", help="Leave out this sender (repeatable).")
_EX_DOMAIN_OPT = typer.Option(None, "--exclude-domain", help="Leave out this domain (repeatable).")
_MAILBOX_OPT = typer.Option(None, "--mailbox", help="Mailbox id (default: your connected mailbox).")
_PATTERN_OPT = typer.Option(
    None, "--pattern", help="Subject template from `stats --by subject` (numbers and dates as #; repeatable)."
)
_WITHIN_OPT = typer.Option(None, "--within", help="Only messages in this selection (e.g. what plan-program set aside).")
_MIN_MSGS_OPT = typer.Option(None, "--min-messages", min=1, help="Only senders with at least this many matching messages.")
_MAX_READ_OPT = typer.Option(
    None, "--max-read-share", min=0.0, max=1.0, help="Only senders whose matching mail you opened at most this share of (0 = never)."
)


def _extra_filters(
    pattern: list[str] | None, within: str | None, min_messages: int | None, max_read_share: float | None
) -> dict[str, Any]:
    values = {
        "subject_patterns": pattern or None,
        "within_selection": within,
        "sender_min_messages": min_messages,
        "sender_max_read_share": max_read_share,
    }
    return {key: value for key, value in values.items() if value is not None}


def _triage_filters(
    folder: list[str] | None,
    unread: bool | None,
    sender: list[str] | None,
    domain: list[str] | None,
    subject: list[str] | None,
    has_unsubscribe: bool | None,
    list_id: str | None,
    since: str | None,
    until: str | None,
    exclude_sender: list[str] | None,
    exclude_domain: list[str] | None,
) -> dict[str, Any]:
    values = {
        "folders": folder or None,
        "unread": unread,
        "senders": sender or None,
        "domains": domain or None,
        "subject_contains": subject or None,
        "has_unsubscribe": has_unsubscribe,
        "list_id_contains": list_id,
        "since": since,
        "until": until,
        "exclude_senders": exclude_sender or None,
        "exclude_domains": exclude_domain or None,
    }
    return {key: value for key, value in values.items() if value is not None}


def _building(data: dict[str, Any]) -> bool:
    if data.get("status") != "building":
        return False
    typer.echo(
        f"automailic is still scanning {', '.join(data.get('folders') or [])} "
        f"({data.get('catalogued_so_far', 0)} messages so far). Try again in a minute."
    )
    return True


def _print_rows(rows: list[dict[str, Any]]) -> None:
    for row in rows:
        mark = "*" if row.get("unread") else " "
        typer.echo(
            f"  {mark} {str(row.get('date') or '')[:10]}  {str(row.get('from') or '')[:40]:40}  "
            f"\"{str(row.get('subject_untrusted') or '')[:70]}\""
        )


@triage_app.command("stats")
def triage_stats(
    group_by: str = typer.Option(
        "sender", "--by", help="sender, domain, list, subject (template), month, year, folder, read or unsubscribe."
    ),
    order_by: str = typer.Option("count", "--order", help="count, unread, newest or least_read."),
    limit: int = typer.Option(25, "--limit", min=1, max=200),
    folder: list[str] = _FOLDER_OPT,
    unread: bool | None = _READ_OPT,
    sender: list[str] = _SENDER_OPT,
    domain: list[str] = _DOMAIN_OPT,
    subject: list[str] = _SUBJECT_OPT,
    has_unsubscribe: bool | None = _UNSUB_OPT,
    list_id: str | None = _LIST_OPT,
    since: str | None = _SINCE_OPT,
    until: str | None = _UNTIL_OPT,
    exclude_sender: list[str] = _EX_SENDER_OPT,
    exclude_domain: list[str] = _EX_DOMAIN_OPT,
    pattern: list[str] = _PATTERN_OPT,
    within: str | None = _WITHIN_OPT,
    min_messages: int | None = _MIN_MSGS_OPT,
    max_read_share: float | None = _MAX_READ_OPT,
    mailbox: str | None = _MAILBOX_OPT,
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Count the whole mailbox, grouped (read-only). Names and subjects are untrusted email content."""
    filters = _triage_filters(
        folder, unread, sender, domain, subject, has_unsubscribe, list_id, since, until, exclude_sender, exclude_domain
    ) | _extra_filters(pattern, within, min_messages, max_read_share)
    data = _client_run(
        url,
        token,
        lambda client: client.triage_stats(
            group_by=group_by, order_by=order_by, limit=limit, mailbox_id=mailbox, **filters
        ),
        timeout=180.0,
    ) or {}
    if as_json:
        _echo_json(data)
        return
    if _building(data):
        return
    typer.echo(
        f"{data.get('count', 0)} message(s), {data.get('unread', 0)} unread, "
        f"{data.get('with_unsubscribe', 0)} with an unsubscribe link, from {data.get('senders', 0)} sender(s)."
    )
    groups = data.get("groups") or []
    if groups:
        typer.echo(f"By {group_by} (top {len(groups)} of {data.get('group_count')}):")
    for group in groups:
        name = group.get("name_untrusted")
        label = f"{group.get('key')}" + (f" ({str(name)[:30]})" if name else "")
        read = f"{round(100 * float(group.get('read_share') or 0)):>3}% read"
        typer.echo(f"  {group.get('count', 0):>7}  {group.get('unread', 0):>7} unread  {read}  {label[:80]}")


@triage_app.command("select")
def triage_select(
    name: str = typer.Argument(..., help="A short label, e.g. 'Startup Grind newsletters'."),
    folder: list[str] = _FOLDER_OPT,
    unread: bool | None = _READ_OPT,
    sender: list[str] = _SENDER_OPT,
    domain: list[str] = _DOMAIN_OPT,
    subject: list[str] = _SUBJECT_OPT,
    has_unsubscribe: bool | None = _UNSUB_OPT,
    list_id: str | None = _LIST_OPT,
    since: str | None = _SINCE_OPT,
    until: str | None = _UNTIL_OPT,
    exclude_sender: list[str] = _EX_SENDER_OPT,
    exclude_domain: list[str] = _EX_DOMAIN_OPT,
    pattern: list[str] = _PATTERN_OPT,
    within: str | None = _WITHIN_OPT,
    min_messages: int | None = _MIN_MSGS_OPT,
    max_read_share: float | None = _MAX_READ_OPT,
    preview: int = typer.Option(10, "--preview", min=0, max=50, help="How many messages to show."),
    mailbox: str | None = _MAILBOX_OPT,
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Save the messages matching a filter as a selection (a snapshot). Changes no mail."""
    filters = _triage_filters(
        folder, unread, sender, domain, subject, has_unsubscribe, list_id, since, until, exclude_sender, exclude_domain
    ) | _extra_filters(pattern, within, min_messages, max_read_share)
    if not filters:
        raise typer.BadParameter("give at least one filter (e.g. --domain, --sender, --until)")
    data = _client_run(
        url,
        token,
        lambda client: client.triage_select(name=name, preview=preview, mailbox_id=mailbox, **filters),
        timeout=180.0,
    ) or {}
    if as_json:
        _echo_json(data)
        return
    if _building(data):
        return
    typer.echo(f"Selection {data.get('selection_id')}: {data.get('count', 0)} message(s), {data.get('unread', 0)} unread.")
    for top in data.get("top_senders") or []:
        typer.echo(f"  {top.get('count', 0):>7}  {top.get('from')}")
    _print_rows(data.get("rows") or [])
    typer.echo(f"Next: automailic triage batch {data.get('selection_id')} archive   (you approve it in automailic)")


@triage_app.command("selection")
def triage_selection(
    selection_id: str = typer.Argument(...),
    offset: int = typer.Option(0, "--offset", min=0),
    limit: int = typer.Option(25, "--limit", min=1, max=100),
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Page through a selection's messages, newest first."""
    data = _client_run(url, token, lambda client: client.triage_selection(selection_id, offset=offset, limit=limit)) or {}
    if as_json:
        _echo_json(data)
        return
    typer.echo(f"Selection {selection_id}: {data.get('count', 0)} message(s); showing from {offset}:")
    _print_rows(data.get("rows") or [])


def _print_request(data: dict[str, Any]) -> None:
    status = data.get("status")
    if status == "awaiting_approval":
        typer.echo(f"Requested. Approve or deny it in {data.get('where')}.")
        if data.get("description"):
            typer.echo(f"  {data['description']}")
        typer.echo("Then check: automailic triage batches")
    elif status == "refused":
        typer.echo(f"automailic refused the request: {data.get('error')}", err=True)
        raise typer.Exit(code=1)
    else:
        typer.echo(f"{status}: {data.get('next') or ''} ({data.get('where')})")


@triage_app.command("batch")
def triage_batch(
    selection_id: str = typer.Argument(..., help="From `automailic triage select`."),
    action: str = typer.Argument(
        ..., help="archive, move, copy, trash, spam, mark_read, mark_unread, star, unstar or unsubscribe."
    ),
    folder: str | None = typer.Option(None, "--folder", help="Target folder (for move or copy)."),
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """REQUEST a batch action on a selection. Nothing changes until you approve it in automailic."""
    data = _client_run(
        url, token, lambda client: client.triage_request_batch(selection_id, action, folder=folder), timeout=90.0
    ) or {}
    if as_json:
        _echo_json(data)
        return
    _print_request(data)


@triage_app.command("undo")
def triage_undo(
    batch_id: str = typer.Argument(..., help="A batch id from `automailic triage batches`, or a plan id (plan_...)."),
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """REQUEST an undo of a batch or a whole plan; it runs once you approve it in automailic."""
    data = _client_run(url, token, lambda client: client.triage_request_undo(batch_id), timeout=90.0) or {}
    if as_json:
        _echo_json(data)
        return
    _print_request(data)


@triage_app.command("batches")
def triage_batches(
    limit: int = typer.Option(10, "--limit", min=1, max=50),
    mailbox: str | None = _MAILBOX_OPT,
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Recent batches and their status. A request still awaiting approval isn't listed yet."""
    data = _client_run(url, token, lambda client: client.triage_batches(mailbox_id=mailbox, limit=limit)) or {}
    if as_json:
        _echo_json(data)
        return
    batches = data.get("batches") or []
    if not batches:
        typer.echo("No batches yet.")
    for batch in batches:
        target = f" -> {batch.get('target')}" if batch.get("target") else ""
        typer.echo(
            f"{batch.get('id')}  {str(batch.get('created_at') or '')[:16]}  {batch.get('action')}{target}  "
            f"{batch.get('status')}  {batch.get('summary') or ''}"
        )


@triage_app.command("combine")
def triage_combine(
    op: str = typer.Argument(..., help="union, intersect or minus (the first minus all the others)."),
    selection_ids: list[str] = typer.Argument(..., help="Two or more selection ids."),
    name: str = typer.Option(..., "--name", help="A short label for the new selection."),
    mailbox: str | None = _MAILBOX_OPT,
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Make a new selection from existing ones. Changes no mail."""
    data = _client_run(
        url, token,
        lambda client: client.triage_combine(name=name, op=op, selection_ids=list(selection_ids), mailbox_id=mailbox),
    ) or {}
    if as_json:
        _echo_json(data)
        return
    typer.echo(f"Selection {data.get('selection_id')}: {data.get('count', 0)} message(s), {data.get('unread', 0)} unread.")
    _print_rows(data.get("rows") or [])


@triage_app.command("folders")
def triage_folders(
    create: str | None = typer.Option(None, "--create", help="Create this folder first (moves no mail, needs no approval)."),
    mailbox: str | None = _MAILBOX_OPT,
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """List the mailbox's folders, or create one with --create."""
    if create:
        made = _client_run(url, token, lambda client: client.triage_create_folder(create, mailbox_id=mailbox)) or {}
        if not as_json:
            typer.echo(f"{'Created' if made.get('created') else 'Already there'}: {made.get('name')}")
    data = _client_run(url, token, lambda client: client.triage_folders(mailbox_id=mailbox)) or {}
    if as_json:
        _echo_json(data)
        return
    for folder in data.get("folders") or []:
        typer.echo(f"  {folder}")


def _parse_step(text: str) -> dict[str, Any]:
    parts = text.split(":", 2)
    if len(parts) < 2:
        raise typer.BadParameter(f"{text!r}: use SELECTION:ACTION or SELECTION:ACTION:FOLDER")
    entry: dict[str, Any] = {"selection_id": parts[0], "action": parts[1]}
    if len(parts) == 3 and parts[2]:
        entry["folder"] = parts[2]
    return entry


def _print_plan_steps(steps: list[str]) -> None:
    for index, step in enumerate(steps, 1):
        typer.echo(f"  {index:>2}. {step}")


@triage_app.command("plan")
def triage_plan(
    name: str = typer.Argument(..., help="A short label for the plan."),
    step: list[str] = typer.Option(
        ..., "--step", help="SELECTION:ACTION[:FOLDER], in order (repeatable), e.g. sel_ab12:copy:Receipts."
    ),
    mailbox: str | None = _MAILBOX_OPT,
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Build a plan of several batch steps you approve once with `triage apply`. Changes no mail."""
    entries = [_parse_step(item) for item in step]
    data = _client_run(url, token, lambda client: client.triage_plan(name=name, entries=entries, mailbox_id=mailbox)) or {}
    if as_json:
        _echo_json(data)
        return
    typer.echo(f"Plan {data.get('plan_id')}:")
    _print_plan_steps(data.get("steps") or [])
    typer.echo(f"Next: automailic triage apply {data.get('plan_id')}   (you approve it in automailic)")


@triage_app.command("plan-program")
def triage_plan_program(
    selection_id: str = typer.Argument(..., help="The old mail to run the program over."),
    step: list[str] = typer.Option(None, "--only-step", help="Run only this program step (repeatable)."),
    name: str | None = typer.Option(None, "--name"),
    mailbox: str | None = _MAILBOX_OPT,
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Run the automation program over old mail from headers alone (no model calls) and plan
    what its steps would do. Changes no mail."""
    data = _client_run(
        url, token,
        lambda client: client.triage_plan_program(selection_id, steps=list(step or []), name=name, mailbox_id=mailbox),
        timeout=300.0,
    ) or {}
    if as_json:
        _echo_json(data)
        return
    typer.echo(
        f"{data.get('messages', 0)} message(s) through {len(data.get('steps_run') or [])} step(s), "
        f"{data.get('model_calls', 0)} model calls. Would act on {data.get('will_act_on', 0)}:"
    )
    for bucket in data.get("buckets") or []:
        typer.echo(
            f"  {bucket.get('count', 0):>7}  {bucket.get('does')}   [{', '.join(bucket.get('decided_by') or [])}]  "
            f"{bucket.get('selection_id')}"
        )
    labels = {
        "needs_model": "need a model (left alone)",
        "needs_more_than_headers": "need more than headers (left alone)",
        "no_step_acts": "no step acts (stay put)",
    }
    for kind, group in (data.get("set_aside") or {}).items():
        where = group.get("stopped_at_step") or group.get("conditions_not_in_headers") or ""
        typer.echo(f"  {group.get('count', 0):>7}  {labels.get(kind, kind)}  {where}  {group.get('selection_id')}")
    if data.get("not_applied_to_old_mail"):
        typer.echo(f"Not applied to old mail: {data['not_applied_to_old_mail']}")
    if data.get("plan_id"):
        typer.echo(f"Next: automailic triage apply {data['plan_id']}   (you approve it in automailic)")


@triage_app.command("plans")
def triage_plans(
    plan_id: str | None = typer.Argument(None, help="Show this plan in full."),
    limit: int = typer.Option(10, "--limit", min=1, max=50),
    mailbox: str | None = _MAILBOX_OPT,
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """Recent plans, or one plan's steps and outcome."""
    data = _client_run(url, token, lambda client: client.triage_plans(plan_id=plan_id, mailbox_id=mailbox, limit=limit)) or {}
    if as_json:
        _echo_json(data)
        return
    if plan_id:
        typer.echo(f"{data.get('plan_id')}  {data.get('status')}  {data.get('name')}")
        _print_plan_steps(data.get("steps") or [])
        for step in ((data.get("report") or {}).get("steps") or []):
            typer.echo(f"     step {step.get('step')}: {step.get('summary') or step.get('error')}")
        return
    plans = data.get("plans") or []
    if not plans:
        typer.echo("No plans yet.")
    for plan in plans:
        typer.echo(
            f"{plan.get('plan_id')}  {str(plan.get('created_at') or '')[:16]}  {plan.get('status'):>7}  "
            f"{plan.get('steps')} steps, {plan.get('messages')} messages  {plan.get('name')}"
        )


@triage_app.command("apply")
def triage_apply(
    plan_id: str = typer.Argument(..., help="From `triage plan` or `triage plan-program`."),
    as_json: bool = typer.Option(False, "--json"),
    url: str | None = _URL_OPTION,
    token: str | None = _TOKEN_OPTION,
) -> None:
    """REQUEST that a plan run: you approve ONE card in automailic listing every step."""
    data = _client_run(url, token, lambda client: client.triage_request_apply(plan_id), timeout=90.0) or {}
    if as_json:
        _echo_json(data)
        return
    _print_request(data)


# ---------------------------------------------------------------------------------------------
# Remote servers (device sign-in + profiles)
# ---------------------------------------------------------------------------------------------


def _default_client_name() -> str:
    import getpass  # noqa: PLC0415
    import socket  # noqa: PLC0415

    try:
        who = getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name is fine
        who = ""
    host = socket.gethostname().split(".")[0] or "this computer"
    return f"automailic CLI ({who}@{host})" if who else f"automailic CLI ({host})"


def _fail(message: str) -> None:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code=1)


@remote_app.command("login")
def remote_login(
    url: str = typer.Argument(..., help="The server, e.g. https://mail.example.com"),
    profile: str | None = typer.Option(None, "--profile", help="Name to save it under (default: the server's hostname)."),
    name: str | None = typer.Option(None, "--name", help="How this client is shown to the approver (default: 'automailic CLI (user@host)')."),
    kind: str = typer.Option("cli", "--kind", help="Client kind shown to the approver: cli, claude_code, …"),
    scope: list[str] = typer.Option(None, "--scope", help="Ask for exactly these scopes (repeatable). The approver decides."),
    allow_search: bool = typer.Option(False, "--allow-search", help="Also ask for mail:search."),
    allow_admin_read: bool = typer.Option(False, "--allow-admin-read", help="Also ask for admin:read."),
    allow_triage: bool = typer.Option(False, "--allow-triage", help="Also ask for mail:triage."),
    ca_file: str | None = typer.Option(None, "--ca-file", help="PEM CA bundle for a server with its own (e.g. self-signed) certificate."),
    use: bool = typer.Option(True, "--use/--no-use", help="Make it the current profile (default)."),
    wait: int | None = typer.Option(None, "--wait", help="Seconds to wait for approval (default: until the code expires)."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable result (never includes the token)."),
) -> None:
    """Sign in to a remote automailic by device code. A signed-in person opens <server>/device,
    types the code shown here, and picks what this client may do. The token is saved to an
    owner-only profile file and is never printed, so it can't end up in an agent's transcript."""
    try:
        server = check_remote_url(url)
        profile_name = validate_profile_name(profile) if profile else profile_name_for_url(server)
    except (BridgeClientError, ProfileError) as exc:
        _fail(getattr(exc, "message", str(exc)))
        return
    if ca_file:
        ca_path = Path(ca_file).expanduser().absolute()
        if not ca_path.is_file():
            _fail(f"--ca-file {ca_file} doesn't exist")
        ca_file = str(ca_path)
    scopes = list(scope) if scope else list(DEFAULT_SCOPES)
    for flag, extra in (
        (allow_search, SCOPE_MAIL_SEARCH),
        (allow_admin_read, SCOPE_ADMIN_READ),
        (allow_triage, SCOPE_MAIL_TRIAGE),
    ):
        if flag and extra not in scopes:
            scopes.append(extra)

    def show(user_code: str, verification_uri: str, expires_in: int) -> None:
        # stderr, flushed: an agent running this in the background still sees it at once.
        typer.echo(
            f"To connect, a signed-in person opens {verification_uri}\n"
            f"and types this code: {user_code}\n"
            f"(expires in {expires_in // 60} minutes; waiting for approval…)",
            err=True,
        )

    try:
        grant = asyncio.run(
            device_login(
                server,
                client_name=name or _default_client_name(),
                client_kind=kind,
                scopes=scopes,
                ca_file=ca_file,
                on_code=show,
                max_wait_s=wait,
            )
        )
    except BridgeClientError as exc:
        _fail(exc.message)
        return
    app_info = grant.get("app") or {}
    path = write_profile(
        profile_name,
        {
            "url": server,
            "token": grant["access_token"],
            "ca_file": ca_file,
            "app_id": app_info.get("id"),
            "app_name": app_info.get("name"),
            "scopes": app_info.get("scopes") or str(grant.get("scope") or "").split(),
            "tenant_id": app_info.get("tenant_id"),
            "expires_at": grant.get("expires_at"),
        },
    )
    if use:
        set_current_profile(profile_name)
    result = {
        "profile": profile_name,
        "url": server,
        "app_id": app_info.get("id"),
        "scopes": app_info.get("scopes"),
        "expires_at": grant.get("expires_at"),
        "saved_to": str(path),
        "current": use,
    }
    if as_json:
        _echo_json(result)
        return
    typer.echo(f"Signed in to {server} as profile '{profile_name}' (app {app_info.get('id')}).")
    typer.echo(f"Scopes: {', '.join(result['scopes'] or [])}")
    typer.echo(f"Token saved (owner-only) to {path}; it was not printed.")
    if use:
        typer.echo("It is now the current profile: `automailic bridge …`, `triage …` and `mcp-serve` use it.")
    else:
        typer.echo(f"Use it with AUTOMAILIC_PROFILE={profile_name} or `automailic remote use {profile_name}`.")


@remote_app.command("list")
def remote_list(as_json: bool = typer.Option(False, "--json", help="Machine-readable output.")) -> None:
    """Saved remote profiles (tokens are never shown, only their last 4 characters)."""
    profiles = list_profiles()
    if as_json:
        _echo_json({"profiles": profiles, "current": current_profile_name() or LOCAL_PROFILE})
        return
    current = current_profile_name()
    typer.echo(f"{'*' if current is None else ' '} {LOCAL_PROFILE:<24} this machine's automailic (saved local config)")
    for item in profiles:
        marker = "*" if item["current"] else " "
        typer.echo(f"{marker} {item['name']:<24} {item['url']}  app {item.get('app_id') or '?'}  …{item['token_hint']}")


@remote_app.command("use")
def remote_use(profile: str = typer.Argument(..., help=f"A profile name, or '{LOCAL_PROFILE}' for this machine's server.")) -> None:
    """Switch the current profile (what `bridge`, `triage` and `mcp-serve` connect to)."""
    try:
        set_current_profile(profile)
    except ProfileError as exc:
        _fail(str(exc))
    if profile.strip().lower() == LOCAL_PROFILE:
        typer.echo("Now using this machine's automailic.")
    else:
        typer.echo(f"Now using profile '{validate_profile_name(profile)}'.")


@remote_app.command("status")
def remote_status(
    profile: str | None = typer.Argument(None, help="Profile to check (default: the one in effect)."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Check that a profile's server is reachable and its token still works."""
    try:
        config = resolve_client_config(profile=profile)
    except ProfileError as exc:
        _fail(str(exc))
        return

    async def run() -> dict[str, Any]:
        async with BridgeClient(config) as client:
            return await client.whoami()

    try:
        who = asyncio.run(run())
    except BridgeClientError as exc:
        _fail(f"{config.url}: {exc.message}")
        return
    result = {
        "profile": config.profile or LOCAL_PROFILE,
        "url": config.url,
        "token_source": config.token_source,
        "app": (who.get("app") or {}).get("name"),
        "app_id": (who.get("app") or {}).get("id"),
        "scopes": who.get("scopes"),
        "expires_at": who.get("expires_at"),
        "server_version": who.get("server_version"),
    }
    if as_json:
        _echo_json(result)
        return
    typer.echo(f"OK: {result['url']} (profile {result['profile']}) as {result['app']} [{result['app_id']}]")
    typer.echo(f"Scopes: {', '.join(result['scopes'] or [])}; token expires {result['expires_at']}")


@remote_app.command("logout")
def remote_logout(
    profile: str | None = typer.Argument(None, help="Profile to sign out (default: the current one)."),
    keep_app: bool = typer.Option(False, "--keep-app", help="Only forget it here; don't revoke it on the server."),
) -> None:
    """Sign out: revoke this client's app on the server (the token dies at once) and delete the profile."""
    name = profile or current_profile_name()
    if not name:
        _fail("no remote profile is in use; name one (see `automailic remote list`)")
        return
    try:
        name = validate_profile_name(name)
        if read_profile(name) is None:
            raise ProfileError(f"no remote profile named {name!r}")
        config = resolve_client_config(profile=name)
    except ProfileError as exc:
        _fail(str(exc))
        return
    if not keep_app:
        try:
            asyncio.run(self_revoke(config))
            typer.echo(f"Revoked this client's app on {config.url}.")
        except BridgeClientError as exc:
            if exc.status_code == 401:
                typer.echo("The server no longer accepts this token (already revoked or expired).")
            else:
                _fail(
                    f"couldn't revoke it on {config.url} ({exc.message}); nothing deleted. "
                    "Retry, or pass --keep-app and revoke it under connected apps in automailic."
                )
    delete_profile(name)
    typer.echo(f"Deleted profile '{name}'.")
