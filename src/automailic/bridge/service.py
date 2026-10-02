"""The bridge facade wired into ``RuntimeServices`` (registrations + tasks + spawner)."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any

from automailic.auth import AppSessionService
from automailic.bridge.apps import AppKind, AppRegistration, AppRegistry
from automailic.bridge.client import ServerEndpoint, resolve_server_endpoint, write_client_config_file
from automailic.bridge.scopes import SCOPE_TASKS_WORK
from automailic.bridge.spawn import ClaudeCodeSpawner, _agent_sdk_available, console_script_path, mcp_server_command
from automailic.bridge.tasks import BridgeError, BridgeTask, BridgeTaskMode, BridgeTaskService, TaskNotifier
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError
from automailic.visibility import access_for_app_owner  # Domain 14 — delegation reach

SYSTEM_MAILBOX_ID = "__system__"
MARKETPLACE_NAME = "automailic-local"
PLUGIN_NAME = "automailic"


def default_bridge_dir(persistence: Any) -> Path:
    """``<db dir>/bridge`` beside a file-backed store; a temp dir otherwise."""
    db_path = getattr(persistence, "_db_path", None)
    inner = getattr(persistence, "_inner", None) or getattr(persistence, "sync_driver", None)
    if not isinstance(db_path, str) and inner is not None:
        db_path = getattr(inner, "_db_path", None)
        deeper = getattr(inner, "_inner", None)
        if not isinstance(db_path, str) and deeper is not None:
            db_path = getattr(deeper, "_db_path", None)
    if isinstance(db_path, str) and db_path != ":memory:":
        return Path(db_path).parent / "bridge"
    return Path(tempfile.gettempdir()) / "automailic-bridge"


def plugin_marketplace_dir() -> Path | None:
    """``integrations/claude-code`` in a source checkout (absent in a wheel install)."""
    candidate = Path(__file__).resolve().parents[3] / "integrations" / "claude-code"
    return candidate if (candidate / ".claude-plugin" / "marketplace.json").is_file() else None


class BridgeService:
    """Everything the Claude Code bridge needs, shared by the API routes and the agent tools."""

    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        conversation_manager: Any,
        vfs: Any,
        *,
        data_dir: Path | None = None,
        sessions: AppSessionService | None = None,
    ) -> None:
        self.persistence = persistence
        self.conversation_manager = conversation_manager
        self.apps = AppRegistry(persistence, sessions)
        self.notifier = TaskNotifier()
        self.tasks = BridgeTaskService(persistence, conversation_manager, vfs, notifier=self.notifier)
        self.data_dir = data_dir or default_bridge_dir(persistence)
        self.spawner = ClaudeCodeSpawner(
            self.tasks,
            self.apps,
            base_dir=self.data_dir / "tasks",
            endpoint_provider=self.server_endpoint,
            persistence=persistence,
        )
        # Set by the HTTP layer / tests when the served URL is known precisely.
        self.server_url: str | None = None
        self.server_ca_file: str | None = None
        # True when this server is the operator's own machine (loopback, no enforced sessions):
        # then an agent-driven registration writes the client config file instead of revealing.
        self.local_client_config: bool = False

    # ------------------------------------------------------------------ endpoint

    def server_endpoint(self) -> ServerEndpoint:
        if self.server_url:
            return ServerEndpoint(url=self.server_url.rstrip("/"), ca_file=self.server_ca_file)
        return resolve_server_endpoint()

    # ------------------------------------------------------------------ delegation

    # --- Domain 14: a delegated task (its title, instructions and input files come from its
    # conversation) only ever goes to an app whose owner may see that conversation — the app
    # token's own reach (automailic.visibility.access_for_app_owner): the owner's own mailboxes
    # and chats. In practice: the conversation owner's Claude Code.
    async def app_can_see(self, app: AppRegistration, conversation: Any) -> bool:
        if conversation is None:
            return True  # no stored conversation to protect (the task create fails on its own)
        access = await access_for_app_owner(self.persistence, conversation.tenant_id, app.created_by)
        return await access.can_see(conversation)

    async def _delegating_conversation(self, tenant_id: str, conversation_id: str) -> Any:
        try:
            return await self.persistence.get_conversation(tenant_id, conversation_id)
        except PersistenceNotFoundError:
            return None

    @staticmethod
    def _unreachable_app_error(app: AppRegistration) -> BridgeError:
        return BridgeError(
            f"app {app.id} ({app.name}) belongs to someone who can't see this conversation, so it can't "
            "take its task. Delegate to the conversation owner's own Claude Code (connect one with "
            "apps.register if there is none)."
        )

    NO_REACHABLE_APP = (
        "None of the connected Claude Code apps belongs to someone who can see this conversation, so "
        "the task was not delegated. The conversation's owner can connect their own Claude Code "
        "(apps.register) and delegate again."
    )
    # --- end Domain 14

    async def pick_spawn_app(self, tenant_id: str, app_id: str | None, conversation: Any = None) -> AppRegistration:
        if app_id:
            app = await self.apps.get(tenant_id, app_id)
            if app.revoked:
                raise BridgeError(f"app {app_id} has been revoked")
            if not app.spawn.enabled:
                raise BridgeError(f"app {app_id} ({app.name}) is not set up to spawn headless workers")
            if not await self.app_can_see(app, conversation):  # Domain 14
                raise self._unreachable_app_error(app)
            return app
        candidates = [
            app
            for app in await self.apps.list(tenant_id, include_revoked=False)
            if app.kind == AppKind.CLAUDE_CODE and app.spawn.enabled
        ]
        if not candidates:
            raise BridgeError(
                "No Claude Code app is registered for spawning. Connect Claude Code first "
                "(apps.register, or `automailic apps register --name \"Claude Code\"`), or delegate "
                "with mode='queue' so a running Claude Code session picks the task up."
            )
        candidates = [app for app in candidates if await self.app_can_see(app, conversation)]  # Domain 14
        if not candidates:
            raise BridgeError(self.NO_REACHABLE_APP)
        return sorted(candidates, key=lambda item: item.created_at)[-1]

    async def delegate(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        title: str,
        instructions: str,
        input_file_refs: list[str] | None = None,
        expected_outputs: list[str] | None = None,
        mode: str = "queue",
        app_id: str | None = None,
        created_by: str = "agent",
        source: Any = None,
    ) -> tuple[BridgeTask, dict[str, Any]]:
        """Create a task (and start its worker in spawn mode). Returns ``(task, hints)``."""
        resolved_mode = BridgeTaskMode(mode)
        hints: dict[str, Any] = {}
        spawn_app: AppRegistration | None = None
        conversation = await self._delegating_conversation(tenant_id, conversation_id)  # Domain 14
        if resolved_mode == BridgeTaskMode.SPAWN:
            spawn_app = await self.pick_spawn_app(tenant_id, app_id, conversation)
            use_sdk = spawn_app.spawn.use_agent_sdk
            if use_sdk is None:
                use_sdk = _agent_sdk_available()
            if not use_sdk and self.spawner.binary_resolver(spawn_app.spawn) is None:
                raise BridgeError(
                    "Claude Code isn't installed where automailic can find it (set CLAUDE_CODE_BIN or "
                    "the app's spawn binary_path), so a headless worker can't be started. Use "
                    "mode='queue' to hand the task to a running Claude Code session instead."
                )
            app_id = spawn_app.id
        else:
            if app_id:
                app = await self.apps.get(tenant_id, app_id)
                if app.revoked:
                    raise BridgeError(f"app {app_id} has been revoked")
                if SCOPE_TASKS_WORK not in app.scopes:
                    raise BridgeError(f"app {app_id} ({app.name}) can't work tasks (no tasks:work scope)")
                if not await self.app_can_see(app, conversation):  # Domain 14
                    raise self._unreachable_app_error(app)
            workers = [
                app
                for app in await self.apps.list(tenant_id, include_revoked=False)
                if SCOPE_TASKS_WORK in app.scopes and (app_id is None or app.id == app_id)
            ]
            # Domain 14: only apps that could read this conversation are offered it (the
            # bridge routes hide the task from every other app anyway).
            reachable = [app for app in workers if await self.app_can_see(app, conversation)]
            if workers and not reachable:
                raise BridgeError(self.NO_REACHABLE_APP)
            workers = reachable
            if not workers:
                hints["warning"] = (
                    "No connected app can work tasks yet — the task will wait in the queue until "
                    "Claude Code is connected (apps.register) and claims it."
                )
            else:
                seen = [app.last_seen_at for app in workers if app.last_seen_at is not None]
                hints["connected_apps"] = [app.name for app in workers]
                if not seen:
                    hints["warning"] = (
                        "Claude Code is registered but hasn't connected yet; the task waits until a "
                        "Claude Code session claims it."
                    )
        task = await self.tasks.create(
            tenant_id,
            conversation_id,
            title=title,
            instructions=instructions,
            input_file_refs=input_file_refs,
            expected_outputs=expected_outputs,
            mode=resolved_mode,
            app_id=app_id,
            created_by=created_by,
            source=source,
        )
        if resolved_mode == BridgeTaskMode.SPAWN:
            self.spawner.start(tenant_id, task, spawn_app)
        return task, hints

    async def cancel_task(self, tenant_id: str, task_id: str, *, actor: str, reason: str | None = None) -> BridgeTask:
        task = await self.tasks.cancel(tenant_id, task_id, actor=actor, reason=reason)
        await self.spawner.cancel(task_id)
        return task

    async def drain(self) -> None:
        await self.tasks.drain()

    # ------------------------------------------------------------------ approvals snapshot

    async def pending_approvals(
        self, tenant_id: str, *, mailbox_ids: set[str] | None = None, access: Any = None
    ) -> list[dict[str, Any]]:
        """Pending approvals visible to an app (its owner's mailboxes + tenant-level chats).

        ``access`` (Domain 14: an ``automailic.visibility.ConversationAccess``) supersedes
        ``mailbox_ids``: only conversations it may see, so an app never lists the approvals
        waiting in another user's chats."""
        rows: list[dict[str, Any]] = []
        for conversation in await self.persistence.list_conversations(tenant_id):
            if conversation.pending_approvals <= 0:
                continue
            if access is not None:
                if not await access.can_see(conversation):
                    continue
            elif (
                mailbox_ids is not None
                and conversation.mailbox_id != SYSTEM_MAILBOX_ID
                and conversation.mailbox_id not in mailbox_ids
            ):
                continue
            for event in await self.conversation_manager.get_pending_approvals(tenant_id, conversation.id):
                payload = event.payload.model_dump(mode="json")
                rows.append(
                    {
                        "request_id": payload.get("request_id"),
                        "conversation_id": conversation.id,
                        "subject": conversation.subject,
                        "action_type": payload.get("action_type"),
                        "description": payload.get("description"),
                        "required_permission": payload.get("required_permission"),
                        "preview": payload.get("preview"),
                        "requested_at": event.timestamp.isoformat(),
                    }
                )
        rows.sort(key=lambda row: row["requested_at"])
        return rows

    @staticmethod
    def approvals_digest(rows: list[dict[str, Any]]) -> str:
        ids = sorted(str(row.get("request_id")) for row in rows)
        return hashlib.sha256(json.dumps(ids).encode("utf-8")).hexdigest()[:16]

    # ------------------------------------------------------------------ setup instructions

    def setup_instructions(
        self, app: AppRegistration, token: str | None, *, token_in_env: bool = True
    ) -> dict[str, Any]:
        """Ready-to-paste commands for connecting Claude Code to this automailic.

        ``token_in_env=False`` when the token was written to the local client config file:
        the MCP server finds it there, so the commands carry no secret at all.
        """
        endpoint = self.server_endpoint()
        command, args, extra_env = mcp_server_command(prefer_console_script=True)
        env_pairs = {"AUTOMAILIC_URL": endpoint.url}
        if token_in_env:
            env_pairs["AUTOMAILIC_TOKEN"] = token or "<APP_TOKEN>"
        if endpoint.ca_file:
            env_pairs["AUTOMAILIC_CA_FILE"] = endpoint.ca_file
        env_pairs.update(extra_env)
        env_flags = " ".join(f"--env {shlex.quote(f'{key}={value}')}" for key, value in env_pairs.items())
        mcp_add = (
            f"claude mcp add --transport stdio --scope user automailic {env_flags} -- "
            + " ".join(shlex.quote(part) for part in [command, *args])
        )
        instructions: dict[str, Any] = {
            "server_url": endpoint.url,
            "mcp_add_command": mcp_add,
            "mcp_json": {
                "mcpServers": {
                    "automailic": {"type": "stdio", "command": command, "args": args, "env": env_pairs}
                }
            },
            "channel_push": (
                "Optional (research preview): start Claude Code with "
                "`claude --dangerously-load-development-channels server:automailic` (or "
                f"`plugin:{PLUGIN_NAME}@{MARKETPLACE_NAME}` when installed as a plugin) so new tasks "
                "and approvals are pushed into the session."
            ),
            "verify": "In Claude Code, run /mcp (the automailic server should be connected) and ask it to call whoami.",
        }
        marketplace = plugin_marketplace_dir()
        if marketplace is not None:
            instructions["plugin_install_commands"] = [
                f"claude plugin marketplace add {shlex.quote(str(marketplace))}",
                f"claude plugin install {PLUGIN_NAME}@{MARKETPLACE_NAME} --scope user",
            ]
            script = console_script_path()
            instructions["plugin_note"] = (
                "The plugin adds the automailic MCP server plus skills for working delegated tasks. It "
                "reads the token from the client config file, or from the plugin's automailic_token option."
                + (
                    f" If `automailic` isn't on your PATH, set the plugin's automailic_command option to {script} "
                    "(Claude Code asks when you enable the plugin; later via /config)."
                    if script
                    else ""
                )
            )
            if script:
                instructions["plugin_automailic_command"] = script
        if sys.platform == "darwin" and not os.environ.get("CLAUDE_CODE_BIN"):
            instructions["spawn_note"] = (
                "Headless workers use `claude` from PATH, CLAUDE_CODE_BIN, or the Claude desktop app's "
                "bundled copy."
            )
        return instructions

    def write_client_config(self, app: AppRegistration, token: str) -> Path:
        endpoint = self.server_endpoint()
        return write_client_config_file(
            url=endpoint.url, token=token, app_id=app.id, app_name=app.name, ca_file=endpoint.ca_file
        )
