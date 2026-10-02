"""CLI for the Claude Code bridge.

* ``automailic apps register|list|update|revoke|rotate`` — operator commands, run in-process against
  the saved local workspace (like ``automailic rules …``).
* ``automailic bridge whoami|tasks|files|send|show|search|status`` — app-client commands over HTTP
  with the app token (the fallback for a Claude Code session without MCP: it can run these
  through Bash). ``search`` needs ``mail:search`` and ``status`` needs ``admin:read``.
* ``automailic mcp-serve`` — the stdio MCP server Claude Code launches.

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

from automailic.bridge.client import BridgeClient, BridgeClientError, resolve_client_config
from automailic.bridge.localfiles import LocalFilePolicy, PathPolicyError
from automailic.bridge.scopes import (
    ALL_SCOPES,
    DEFAULT_SCOPES,
    SCOPE_ADMIN_READ,
    SCOPE_APPROVALS_DECIDE,
    SCOPE_MAIL_SEARCH,
)

apps_app = typer.Typer(help="Register external apps (e.g. a local Claude Code) that may talk to automailic.")
bridge_app = typer.Typer(help="Claude Code bridge client: work delegated tasks, move files, message the agent.")
tasks_app = typer.Typer(help="Delegated tasks, as the registered app.")
files_app = typer.Typer(help="Conversation files, as the registered app.")
bridge_app.add_typer(tasks_app, name="tasks")
bridge_app.add_typer(files_app, name="files")


def register_cli(app: typer.Typer) -> None:
    """Attach ``apps``, ``bridge`` and ``mcp-serve`` to the main ``automailic`` CLI."""
    app.add_typer(apps_app, name="apps")
    app.add_typer(bridge_app, name="bridge")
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
    except (BridgeClientError, PathPolicyError) as exc:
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
