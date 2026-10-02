"""ToolingMixin for SetupService."""

from __future__ import annotations

import base64
import json
import logging
import re

from typing import TYPE_CHECKING

from automailic.domain import utc_now
from automailic.events import EventSource, EventType, SecureInputRequestedPayload, ToolDisabledPayload, ToolEnabledPayload, create_event, generate_event_id
from automailic.persistence.base import PersistenceNotFoundError
from automailic.risk import assess_tools
from automailic.tool_framework import MAX_INLINE_TOOL_RESULT_BYTES, SKILL_GATED_TAG, ToolCategory, ToolDefinition, ToolExecutionContext, ToolFrameworkError, ToolHealth, ToolSource, ToolUnavailableError, ToolValidationError
from typing import Any
from automailic.setup.models import ManagedToolManifest, McpEnvVarSpec, McpServerManifest, SecureFieldSpec, SecureInputRequestRecord, ToolRegistrationManifest, is_sensitive_header

if TYPE_CHECKING:
    from automailic.mcp_runtime import McpFilePart, McpToolInfo, McpToolOutput

logger = logging.getLogger(__name__)

# Discovered MCP tools get more time than the 60s default: the first call may cold-start
# the server (npx/uvx), and document renders are slow.
MCP_TOOL_TIMEOUT_S = 120.0
# Images handed to the model as vision content (the file is saved regardless): formats the
# model providers accept, each under their per-image size limit, a few per result.
_MODEL_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_MODEL_IMAGE_MAX_BYTES = 3_750_000
_MODEL_IMAGES_PER_RESULT = 4
# Operator approval decisions that survive re-registration (MCP refresh, restart).
APPROVAL_OVERRIDE_PREFIX = "tool.approval_override."
# Built-in tool families an imported MCP server id must not shadow (its tools are named
# "<server_id>.<tool>"). Unioned with the live registry at import time; this static list
# covers runtimes that haven't registered the built-ins (the CLI).
_BUILTIN_TOOL_FAMILIES = frozenset(
    {
        "admin", "alert", "alerts", "artifact", "attachment", "audit", "backup", "calendar",
        "changeset", "config", "contacts", "debrief", "documents", "drivers", "email",
        "embedding", "entity", "examples", "file", "mail", "mcp", "message", "program", "rag",
        "requirements", "rules", "runtime", "search", "security", "sheet", "signatures",
        "skills", "tools", "web", "workflow",
    }
)


def _clip(text: str | None, limit: int = 2000) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"

class ToolingMixin:
    async def register_tool_manifest(
        self,
        tenant_id: str,
        manifest: ToolRegistrationManifest,
        *,
        actor: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        if manifest.type == "custom":
            assert manifest.tool is not None
            tool = manifest.tool
            if not tool.has_declarative_body:
                raise ToolValidationError(
                    f"custom tool {tool.name!r} has nothing to execute: give it a `template` "
                    "(rendered over its arguments, e.g. 'Hello {{name}}') or a constant `output`, "
                    "or integrate it as an MCP server (type='mcp_server') so the server runs it."
                )
            # Route through the generated-tool path: it attaches a real executor, persists
            # the spec so the executor is re-bound on restart, and registers HEALTHY.
            result = await self.generate_simple_tool(
                tenant_id,
                {
                    "tool_id": f"managed_{tool.id}",
                    "name": tool.name,
                    "description": tool.description,
                    "kind": tool.kind or ("template" if tool.template else "constant"),
                    "parameters": tool.parameters or {"type": "object", "properties": {}, "additionalProperties": True},
                    "template": tool.template,
                    "output": tool.output,
                    "output_key": tool.output_key,
                    "side_effects": tool.side_effects,
                    "requires_approval": tool.requires_approval,
                },
                actor=actor,
                register=True,
            )
            definition = self._tool_registry.get_tool(tenant_id, tool.name)
            await self._emit_tool_registered(tenant_id, conversation_id, definition, actor)
            return {"type": "custom", "tool_ids": [result.get("tool_id", definition.id)], "pending_secure_inputs": []}

        assert manifest.server is not None
        server = manifest.server.model_copy(update={"tenant_id": tenant_id, "updated_at": utc_now()})
        # Headers (http/sse) take the same value sources as env; credential headers
        # (Authorization, Cookie, X-Api-Key…) must arrive as secret refs / secure fields,
        # never literals. Checked before any secure-input request is created.
        for header_name, spec in server.headers.items():
            if spec.value is not None and is_sensitive_header(header_name):
                raise ToolValidationError(
                    f"mcp header {header_name!r} carries a credential and must be collected through secure input"
                )
        # --- mcp oauth --- a pre-registered OAuth client secret is a credential too.
        if server.auth is not None and server.auth.client_secret is not None and server.auth.client_secret.value is not None:
            raise ToolValidationError(
                "mcp auth.client_secret is a credential and must be collected through secure input"
            )
        # Tools are named "<server_id>.<tool>" and sign-ins are stored per server id: a dot
        # would make both ambiguous (and could name another server's per-person sign-in).
        if "." in server.id or not server.id.strip():
            raise ToolValidationError(f"MCP server id {server.id!r} must be non-empty and contain no '.'")
        # --- end mcp oauth ---
        # --- mcp oauth: per-user connections --- (docs/mcp-oauth.md "Per-user connections")
        explicit_connection = "connection" in manifest.server.model_fields_set
        # --- end mcp oauth: per-user connections ---
        pending_requests: list[SecureInputRequestRecord] = []
        redacted_env: dict[str, McpEnvVarSpec] = {}
        for env_name, spec in server.env.items():
            if spec.value is not None:
                self._ensure_non_sensitive_name(env_name, source="mcp env")
                redacted_env[env_name] = spec
                continue
            if spec.secret_ref is not None:
                redacted_env[env_name] = spec
                continue
            assert spec.secure_field is not None
            secret_ref = f"mcp.secret.{server.id}.{env_name.lower()}"
            redacted_env[env_name] = McpEnvVarSpec(secret_ref=secret_ref)
            pending_requests.append(
                await self._create_secure_input_request(
                    tenant_id,
                    spec.secure_field,
                    target_config_key=secret_ref,
                    bundle_key=None,
                    conversation_id=conversation_id,
                    metadata={"server_id": server.id, "env_name": env_name},
                    actor=actor,
                    source_kind="tool",
                )
            )
        redacted_headers: dict[str, McpEnvVarSpec] = {}
        for header_name, spec in server.headers.items():
            if spec.value is not None or spec.secret_ref is not None:
                redacted_headers[header_name] = spec
                continue
            assert spec.secure_field is not None
            secret_ref = f"mcp.secret.{server.id}.header.{header_name.lower()}"
            redacted_headers[header_name] = McpEnvVarSpec(secret_ref=secret_ref)
            pending_requests.append(
                await self._create_secure_input_request(
                    tenant_id,
                    spec.secure_field,
                    target_config_key=secret_ref,
                    bundle_key=None,
                    conversation_id=conversation_id,
                    metadata={"server_id": server.id, "header_name": header_name},
                    actor=actor,
                    source_kind="tool",
                )
            )
        # --- mcp oauth --- (docs/mcp-oauth.md)
        redacted_auth = server.auth
        if server.auth is not None and server.auth.client_secret is not None and server.auth.client_secret.secure_field is not None:
            secret_ref = f"mcp.secret.{server.id}.oauth_client_secret"
            redacted_auth = server.auth.model_copy(update={"client_secret": McpEnvVarSpec(secret_ref=secret_ref)})
            pending_requests.append(
                await self._create_secure_input_request(
                    tenant_id,
                    server.auth.client_secret.secure_field,
                    target_config_key=secret_ref,
                    bundle_key=None,
                    conversation_id=conversation_id,
                    metadata={"server_id": server.id, "oauth": "client_secret"},
                    actor=actor,
                    source_kind="tool",
                )
            )
        previous_raw = await self._persistence.get_config(tenant_id, self._mcp_server_key(server.id))
        previous_connection = "workspace"
        if isinstance(previous_raw, dict):
            previous_connection = "per_user" if previous_raw.get("connection") == "per_user" else "workspace"
            if previous_raw.get("url") != server.url:
                # Moved to another URL/resource: the old sign-in must not follow it.
                await self.mcp_oauth.forget_server(tenant_id, server.id)
            elif redacted_auth is None and previous_raw.get("auth") and server.transport != "stdio":
                # Re-registered (e.g. an import --overwrite) without auth: keep the OAuth
                # marking an earlier 401 challenge put there, so its sign-in keeps working.
                redacted_auth = McpServerManifest.model_validate(previous_raw).auth
        # --- end mcp oauth ---
        # --- mcp oauth: per-user connections --- a re-registration that doesn't say (an
        # import, an older client) keeps the mode an admin chose; a per-user server always
        # signs in with OAuth and never carries a shared credential.
        connection = server.connection if explicit_connection else previous_connection
        if connection == "per_user":
            self._check_per_user_manifest(server)
            if redacted_auth is None:
                from automailic.setup.models import McpAuthConfig

                redacted_auth = McpAuthConfig()
        # --- end mcp oauth: per-user connections ---
        persisted_server = server.model_copy(
            update={"env": redacted_env, "headers": redacted_headers, "auth": redacted_auth, "connection": connection}
        )
        # A changed manifest must never keep talking to the old process/connection.
        await self.close_mcp_sessions(tenant_id, server.id)
        await self._persistence.set_config(
            tenant_id,
            self._mcp_server_key(server.id),
            persisted_server.model_dump(mode="json"),
        )
        # --- mcp oauth: per-user connections --- switching modes never carries a token over
        if isinstance(previous_raw, dict) and previous_connection != connection:
            await self.mcp_oauth.switch_connection_mode(tenant_id, server.id, connection)
        # --- end mcp oauth: per-user connections ---
        # Declared tools are registered UNAVAILABLE — known, but not callable until the
        # server is actually connected. Connecting (and discovering live tools) happens
        # via refresh_mcp_server() once any required secrets are provided; we don't spawn
        # the server at registration time (it may need secrets / shouldn't block setup).
        registered_tool_ids: list[str] = []
        for tool_manifest in persisted_server.tools:
            definition = await self._register_managed_tool(
                tenant_id,
                tool_manifest,
                source=ToolSource.MCP_SERVER,
                tags=[f"mcp_server:{persisted_server.id}", f"mcp_tool:{tool_manifest.name}", SKILL_GATED_TAG],
            )
            registered_tool_ids.append(definition.id)
            await self._emit_tool_registered(tenant_id, conversation_id, definition, actor)
        await self._ensure_mcp_server_skill(
            tenant_id, persisted_server, [t.name for t in persisted_server.tools], actor=actor
        )
        return {
            "type": "mcp_server",
            "server_id": persisted_server.id,
            "tool_ids": registered_tool_ids,
            "pending_secure_inputs": [self._request_summary(item) for item in pending_requests],
            "connection": persisted_server.connection,  # --- mcp oauth: per-user connections ---
        }

    # --- MCP runtime wiring -----------------------------------------------------------

    def configure_mcp_runtime(self, *, pool: Any | None = None, artifact_manager: Any | None = None) -> None:
        """Attach the MCP connection pool and the file sink (an ``ArtifactManager`` with a
        VFS) used to save files MCP tools return. Called once by bootstrap."""
        if pool is not None:
            self._mcp_pool = pool
        if artifact_manager is not None:
            self._mcp_artifact_manager = artifact_manager
        self._install_mcp_availability_filter()  # --- mcp oauth: per-user connections ---

    async def close_mcp_sessions(
        self, tenant_id: str | None = None, server_id: str | None = None, *, subject: str | None = None
    ) -> None:
        """Close warm MCP sessions — one server's (after a config change / refresh /
        unregister), one person's sessions to it (*subject*: a per-user sign-out) or, with no
        arguments, all of them (app shutdown)."""
        pool = getattr(self, "_mcp_pool", None)
        if pool is None:
            return
        try:
            if tenant_id is None or server_id is None:
                await pool.close_all()
            elif subject is not None:
                from automailic.mcp_oauth import pool_identity  # noqa: PLC0415

                await pool.close_server(tenant_id, server_id, identity=pool_identity(tenant_id, server_id, subject))
            else:
                await pool.close_server(tenant_id, server_id)
        except Exception:  # noqa: BLE001 - closing is best-effort
            logger.warning("MCP: closing pooled sessions failed", exc_info=True)

    # --- mcp oauth --- hosted-server sign-in (automailic.mcp_oauth, docs/mcp-oauth.md) -----

    @property
    def mcp_oauth(self) -> Any:
        """The runtime's :class:`~automailic.mcp_oauth.McpOAuthManager` (created lazily)."""
        manager = getattr(self, "_mcp_oauth_manager", None)
        if manager is None:
            from automailic.mcp_oauth import McpOAuthManager

            manager = McpOAuthManager(self._persistence, self._conversation_manager, setup_service=self)
            self._mcp_oauth_manager = manager
            self._install_mcp_availability_filter()
        return manager

    def _mcp_auth_kwargs(self, tenant_id: str, manifest: McpServerManifest, subject: str | None = None) -> dict[str, Any]:
        """``{"auth": McpOAuthHttpAuth}`` for OAuth servers, else ``{}`` (kept out of the call
        entirely so ``(manifest, *, secret_resolver)`` test doubles keep working).

        *subject*: whose sign-in (``McpOAuthManager.subject_for_call``); a per-user server
        with nobody to act for raises ``McpSignInRequired`` — never an unauthenticated call."""
        from automailic.mcp_oauth import WORKSPACE_SUBJECT  # noqa: PLC0415

        auth = self.mcp_oauth.http_auth(tenant_id, manifest, subject=subject or WORKSPACE_SUBJECT)
        return {"auth": auth} if auth is not None else {}

    async def set_mcp_tools_available(self, tenant_id: str, server_id: str, available: bool) -> int:
        """Hide (UNAVAILABLE) or restore (HEALTHY) a server's discovered tools — they stay
        registered while the server waits for a sign-in. Returns how many changed."""
        health = ToolHealth.HEALTHY if available else ToolHealth.UNAVAILABLE
        changed = 0
        for definition in self._tool_registry.list_tools(tenant_id):
            if f"mcp_server:{server_id}" not in definition.tags or definition.health == health:
                continue
            if available and definition.id.startswith("managed_"):
                continue  # declared placeholders have no executor until discovery
            await self._tool_registry.register_tool(definition.model_copy(update={"health": health}), persist=True)
            changed += 1
        return changed

    async def _mcp_sign_in_result(
        self,
        tenant_id: str,
        manifest: McpServerManifest,
        sign_in: Any,
        *,
        conversation_id: str | None,
    ) -> dict[str, Any]:
        """refresh/import result for a server that needs the operator to sign in.

        Raises the server's sign-in alert, but adds no Sign in card: the agent is told to
        call mcp.sign_in ONCE with every pending server, so the cards arrive as one group.

        A per-user server: only the person the conversation belongs to hears about it (no
        conversation → nobody does), and its tools are hidden only while nobody at all is
        signed in (each run hides them for a person without a sign-in anyway)."""
        from automailic.mcp_oauth import WORKSPACE_SUBJECT, is_per_user_manifest  # noqa: PLC0415

        oauth = self.mcp_oauth
        per_user = is_per_user_manifest(manifest)
        person = sign_in.subject if per_user and sign_in.subject != WORKSPACE_SUBJECT else None
        if not per_user or not await self._mcp_anyone_connected(tenant_id, manifest.id):
            await self.set_mcp_tools_available(tenant_id, manifest.id, False)
        if not per_user or (person is not None and conversation_id):
            await oauth.handle_sign_in_required(tenant_id, manifest, sign_in, conversation_id=conversation_id, prompt=False)
        name = await oauth.display_name(tenant_id, manifest)
        # The grouped hint lists everything the conversation's person is waiting on: shared
        # servers needing a sign-in plus their own per-user ones.
        owner = person or (await oauth.conversation_owner(tenant_id, conversation_id) if conversation_id else None)
        pending = await oauth.pending_sign_in_ids(tenant_id, subject=owner)
        if manifest.id not in pending and (not per_user or person is not None):
            pending.append(manifest.id)
        reason = {"expired": "its sign-in expired", "insufficient_scope": "it needs more access"}.get(
            sign_in.reason, "it isn't signed in yet"
        )
        result: dict[str, Any] = {
            "server_id": manifest.id,
            "server_name": name,
            "connected": False,
            "status": "needs_sign_in",
            "tool_ids": [],
            "auth": await oauth.auth_summary(tenant_id, manifest, subject=person),
            "pending_sign_in": pending,
            "message": f"{name} needs the operator to sign in ({reason}).",
            "next_step": (
                f"Call mcp.sign_in ONCE with server_ids={json.dumps(pending)} (every server waiting for a "
                "sign-in) — the operator gets one Sign in button per server, grouped — then stop: you're "
                "woken as each one connects and its tools appear. Don't retry their tools before."
            ),
        }
        if per_user:
            result["connection"] = "per_user"
            result["message"] = (
                f"{name} works with each person's own account and nobody has connected it yet ({reason})."
                if person is None
                else f"{name} works with each person's own account; you haven't connected yours yet ({reason})."
            )
            if person is None:
                result["next_step"] = (
                    "Each person connects their own account — from a conversation of theirs (mcp.sign_in there) "
                    "or the Connections screen. Its tools appear for each person once they have."
                )
        return result

    async def _mcp_anyone_connected(self, tenant_id: str, server_id: str) -> bool:
        oauth = self.mcp_oauth
        for person in await oauth.token_subjects(tenant_id, server_id):
            if await oauth.subject_has_usable_token(tenant_id, server_id, person):
                return True
        return False

    @staticmethod
    def _check_per_user_manifest(server: McpServerManifest) -> None:
        """A per-user server signs each person in with OAuth: a shared credential (an API-key
        header, ``MCP_AUTH_HEADER``) would make everyone act as one account."""
        from automailic.setup.models import McpTransport  # noqa: PLC0415

        if server.transport == McpTransport.STDIO:
            raise ToolValidationError("only hosted (http/sse) MCP servers can have per-person sign-ins")
        shared = [name for name, spec in server.headers.items() if is_sensitive_header(name) or spec.secret_ref or spec.secure_field]
        if shared or any(spec.secret_ref or spec.secure_field for name, spec in server.env.items() if name == "MCP_AUTH_HEADER"):
            raise ToolValidationError(
                "a per-person connection signs each person in with their own account, so it can't also use a "
                f"shared key ({', '.join(shared) or 'MCP_AUTH_HEADER'}); remove the shared credential first"
            )

    async def set_mcp_connection(
        self,
        tenant_id: str,
        server_id: str,
        connection: str,
        *,
        actor: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Make a hosted MCP server shared by everyone (``"workspace"``) or signed in per
        person (``"per_user"``; ``"per-user"`` accepted). Switching never carries a token over
        (see ``McpOAuthManager.switch_connection_mode``): the shared sign-in, or every
        person's, is revoked (best effort) and removed, and sign-ins in progress are cancelled."""
        from automailic.mcp_oauth import CONNECTION_PER_USER, CONNECTION_WORKSPACE  # noqa: PLC0415
        from automailic.setup.models import McpAuthConfig  # noqa: PLC0415

        wanted = str(connection or "").strip().lower().replace("-", "_")
        if wanted not in (CONNECTION_WORKSPACE, CONNECTION_PER_USER):
            raise ToolValidationError("connection must be 'workspace' (shared by everyone) or 'per_user' (each person signs in)")
        raw = await self._persistence.get_config(tenant_id, self._mcp_server_key(server_id))
        if raw is None:
            raise ToolValidationError(f"MCP server {server_id!r} is not registered")
        manifest = McpServerManifest.model_validate(raw)
        previous = manifest.connection
        name = await self.mcp_oauth.display_name(tenant_id, manifest)
        if previous == wanted:
            return {"server_id": server_id, "server_name": name, "connection": wanted, "changed": False}
        update: dict[str, Any] = {"connection": wanted, "updated_at": utc_now()}
        if wanted == CONNECTION_PER_USER:
            self._check_per_user_manifest(manifest)
            if manifest.auth is None:
                update["auth"] = McpAuthConfig()  # each person signs in with OAuth
        updated = McpServerManifest.model_validate(manifest.model_copy(update=update).model_dump(mode="json"))
        await self.close_mcp_sessions(tenant_id, server_id)
        await self._persistence.set_config(tenant_id, self._mcp_server_key(server_id), updated.model_dump(mode="json"))
        hygiene = await self.mcp_oauth.switch_connection_mode(tenant_id, server_id, wanted)
        # Per-user: tools stay listed wherever someone is signed in (each run hides them for
        # a person who isn't). Workspace: hidden until the shared sign-in exists.
        if wanted == CONNECTION_WORKSPACE:
            await self.set_mcp_tools_available(tenant_id, server_id, False)
        # The server's skill tells the agent whose account its tools use: regenerate it from
        # the tools already known (no network).
        from automailic.mcp_runtime import McpToolInfo  # noqa: PLC0415

        known = [d for d in self._tool_registry.list_tools(tenant_id) if f"mcp_server:{server_id}" in d.tags]
        infos = [
            McpToolInfo(
                name=d.name.split(".", 1)[-1],
                description=d.description,
                input_schema=d.parameters or {},
                annotations={k: v for k, v in (d.annotations or {}).items() if k != "title" or isinstance(v, str)},
            )
            for d in known
            if not d.id.startswith("managed_")
        ]
        await self._ensure_mcp_server_skill(
            tenant_id, updated, [d.name for d in known], actor=actor, discovered=infos or None
        )
        logger.info("mcp: %s/%s connection %s -> %s by %s", tenant_id, server_id, previous, wanted, actor)
        if wanted == CONNECTION_PER_USER:
            message = (
                f"{name} is now signed in per person: each person connects their own account, and tools act "
                "with the account of whoever the conversation belongs to."
                + (" The shared sign-in was removed." if hygiene.get("revoked_workspace") else "")
            )
        else:
            removed = int(hygiene.get("removed_user_connections") or 0)
            message = (
                f"{name} is now shared by everyone: one sign-in, by someone who manages connections, is used for "
                "the whole workspace."
                + (f" {removed} personal sign-in(s) were removed." if removed else "")
            )
        return {
            "server_id": server_id,
            "server_name": name,
            "connection": wanted,
            "changed": True,
            "previous": previous,
            **hygiene,
            "message": message,
        }

    # --- per-run availability of per-user servers' tools ------------------------------

    def _install_mcp_availability_filter(self) -> None:
        registry = getattr(self, "_tool_registry", None)
        installer = getattr(registry, "set_conversation_tool_filter", None)
        if installer is not None:
            installer("mcp_per_user_sign_in", self._mcp_availability_filter)

    async def _mcp_availability_filter(self, tenant_id: str, conversation: Any, definitions: list[Any]) -> list[Any]:
        """Hide a per-user server's tools from a run whose person (the conversation's owner)
        has no usable sign-in to it — the per-person version of hiding a workspace server's
        tools until it's connected. Such a run *needed* the server (its tools were about to
        be offered), so that person — only them — gets a "Finish connecting" alert, unless they
        deliberately signed out. Workspace servers are untouched."""
        from automailic.mcp_oauth import is_per_user_manifest  # noqa: PLC0415

        servers: dict[str, list[Any]] = {}
        for definition in definitions:
            if definition.source != ToolSource.MCP_SERVER:
                continue
            server_id = next((tag.split(":", 1)[1] for tag in definition.tags if tag.startswith("mcp_server:")), None)
            if server_id:
                servers.setdefault(server_id, []).append(definition)
        if not servers:
            return definitions
        oauth = self.mcp_oauth
        hidden: set[str] = set()
        for server_id in servers:
            try:
                raw = await self._persistence.get_config(tenant_id, self._mcp_server_key(server_id))
                if not isinstance(raw, dict) or raw.get("connection") != "per_user":
                    continue  # workspace servers: unchanged (hidden only until connected)
                manifest = McpServerManifest.model_validate(raw)
                if not is_per_user_manifest(manifest):
                    continue
                person = await oauth.subject_for_call(tenant_id, manifest, conversation=conversation)
                if person is not None and await oauth.subject_has_usable_token(tenant_id, server_id, person):
                    continue
                hidden.add(server_id)
                if person is not None:
                    await oauth.note_needed(tenant_id, manifest, person, conversation_id=getattr(conversation, "id", None))
            except Exception:  # noqa: BLE001 - unknown state: a per-user server stays hidden
                logger.warning("mcp: availability check for %s/%s failed", tenant_id, server_id, exc_info=True)
                hidden.add(server_id)
        if not hidden:
            return definitions
        return [
            definition
            for definition in definitions
            if not any(f"mcp_server:{server_id}" in definition.tags for server_id in hidden)
        ]

    # --- end mcp oauth ---

    async def _resolve_mcp_secrets(self, tenant_id: str, manifest: McpServerManifest) -> dict[str, str]:
        """Pre-fetch secret-ref env/header values so build_mcp_toolset's sync resolver can read them."""
        secrets: dict[str, str] = {}
        for spec in [*manifest.env.values(), *manifest.headers.values()]:
            ref = getattr(spec, "secret_ref", None)
            if ref:
                value = await self._persistence.get_config(tenant_id, ref)
                if isinstance(value, str):
                    secrets[ref] = value
        return secrets

    async def _discover_mcp_tools(
        self, tenant_id: str, manifest: McpServerManifest
    ) -> list[McpToolInfo] | None:
        """Connect to an MCP server and list its tools; None if unreachable."""
        discovered, _error = await self._discover_mcp_tools_detailed(tenant_id, manifest)
        return discovered

    async def _discover_mcp_tools_detailed(
        self, tenant_id: str, manifest: McpServerManifest
    ) -> tuple[list[McpToolInfo] | None, str | None]:
        """Discovery over a fresh one-shot connection: ``(tools, None)`` or ``(None, error)``."""
        discovered, error, _exc = await self._discover_mcp_tools_with_error(tenant_id, manifest)
        return discovered, error

    async def _discover_mcp_tools_with_error(
        self, tenant_id: str, manifest: McpServerManifest, *, subject: str | None = None
    ) -> tuple[list[McpToolInfo] | None, str | None, BaseException | None]:
        """Like ``_discover_mcp_tools_detailed`` plus the exception (sign-in detection).
        *subject*: whose sign-in lists the tools of a per-user server (schemas only)."""
        from automailic.mcp_runtime import build_mcp_server, list_mcp_tools

        secrets = await self._resolve_mcp_secrets(tenant_id, manifest)
        try:
            server = build_mcp_server(
                manifest,
                secret_resolver=lambda ref: secrets.get(ref),
                **self._mcp_auth_kwargs(tenant_id, manifest, subject),  # --- mcp oauth ---
            )
            return await list_mcp_tools(server), None, None
        except Exception as exc:  # broad: never let a flaky server break registration/boot
            logger.warning("MCP discovery failed for server %s: %s", manifest.id, exc)
            return None, str(exc) or type(exc).__name__, exc

    def _make_mcp_executor(self, server_id: str, mcp_tool_name: str):
        """Executor that calls one tool on an MCP server and maps its raw result.

        Runs through the normal tool-invocation gateway, so approval gating,
        tool.call_* events, and audit all apply uniformly (design D4).

        T03.M1 — with a :class:`~automailic.mcp_runtime.McpConnectionPool` attached
        (``self._mcp_pool``) the server's session is kept warm across calls: the stdio
        child or HTTP connection starts once and is reused until idle-evicted, refreshed,
        or the pool is closed. Without a pool each call is a one-shot connection.

        The raw ``CallToolResult`` is reduced by ``extract_tool_output``: ``isError``
        becomes a tool failure the model sees (``McpToolCallError``), and binary/file blocks
        are written to this conversation's ``/workspace/<server_id>/`` (see
        ``_deliver_mcp_output`` for the result contract).
        """
        service = self

        async def executor(args: dict[str, Any], context: ToolExecutionContext) -> Any:
            from automailic.mcp_runtime import (
                MCPConnectionError,
                McpToolCallError,
                call_session_tool,
                extract_tool_output,
                open_mcp_session,
                read_session_resource,
            )

            raw = await context.persistence.get_config(context.tenant_id, service._mcp_server_key(server_id))
            if raw is None:
                raise ToolUnavailableError(f"MCP server {server_id!r} is not configured")
            manifest = McpServerManifest.model_validate(raw)
            secrets = await service._resolve_mcp_secrets(context.tenant_id, manifest)
            pool = getattr(service, "_mcp_pool", None)
            # --- mcp oauth --- whose sign-in: the workspace's, or (per_user) the person who owns
            # this conversation — decided by the conversation alone (never the approver, the
            # caller or context.actor_user_id); nobody to act for → a clean sign-in failure.
            from automailic.mcp_oauth import McpSignInRequired as _SignInRequired, McpSignInRequiredError as _SignInError

            subject = await service.mcp_oauth.subject_for_call(
                context.tenant_id, manifest, conversation_id=context.conversation_id
            )
            try:
                auth_kwargs = service._mcp_auth_kwargs(context.tenant_id, manifest, subject)
            except _SignInRequired as missing:
                message = await service.mcp_oauth.handle_sign_in_required(
                    context.tenant_id, manifest, missing, conversation_id=context.conversation_id
                )
                raise _SignInError(message) from None
            # --- end mcp oauth ---
            try:
                async with open_mcp_session(manifest, secret_resolver=secrets.get, pool=pool, **auth_kwargs) as session:
                    result = await call_session_tool(session, mcp_tool_name, args)
                    # ResourceLinks are fetched over the same session, before it is released.
                    output = await extract_tool_output(
                        result,
                        tool_name=mcp_tool_name,
                        read_resource=lambda uri: read_session_resource(session, uri),
                    )
            except MCPConnectionError as exc:
                from automailic.mcp_oauth import WORKSPACE_SUBJECT as _WORKSPACE  # noqa: PLC0415

                if pool is not None:
                    # Never hand a broken transport to the next call: reconnect fresh (a
                    # per-user server: only this person's sessions).
                    if subject and subject != _WORKSPACE:
                        await service.close_mcp_sessions(context.tenant_id, server_id, subject=subject)
                    else:
                        await service.close_mcp_sessions(context.tenant_id, server_id)
                # --- mcp oauth --- no usable sign-in: a clean failure for the model, a Sign in
                # card in this conversation (and a Reconnect alert if it expired). A server not
                # yet marked OAuth that now answers 401 + Bearer is marked and handled the same.
                from automailic.mcp_oauth import McpSignInRequired, McpSignInRequiredError, find_sign_in_required

                sign_in = find_sign_in_required(exc) if auth_kwargs else None
                if (
                    sign_in is None
                    and not auth_kwargs
                    and manifest.transport != "stdio"
                    and not any(is_sensitive_header(name) for name in manifest.headers)
                ):
                    challenge = await service.mcp_oauth.detect_challenge(manifest, exc, probe=False)
                    if challenge is not None:
                        manifest = await service.mcp_oauth.mark_oauth(context.tenant_id, manifest, challenge)
                        await service.mcp_oauth.discover_quietly(context.tenant_id, manifest)
                        sign_in = McpSignInRequired(
                            server_id, "not_connected", scopes=(challenge.get("scope") or "").split(),
                            subject=subject or _WORKSPACE,
                        )
                if sign_in is not None:
                    message = await service.mcp_oauth.handle_sign_in_required(
                        context.tenant_id, manifest, sign_in, conversation_id=context.conversation_id
                    )
                    raise McpSignInRequiredError(message) from None
                # --- end mcp oauth ---
                raise ToolFrameworkError(str(exc)) from exc
            if output.is_error:
                raise McpToolCallError(f"{server_id}.{mcp_tool_name} failed: {_clip(output.error_text)}")
            return await service._deliver_mcp_output(context, manifest, mcp_tool_name, args, output)

        return executor

    async def _deliver_mcp_output(
        self,
        context: ToolExecutionContext,
        manifest: McpServerManifest,
        mcp_tool_name: str,
        args: dict[str, Any],
        output: McpToolOutput,
    ) -> Any:
        """Save an MCP result's files and build what the model and timeline see.

        Result contract:

        - no files/links/warnings → the tool's own content (parsed JSON, text, or
          structuredContent) passes through unwrapped;
        - otherwise ``{"content": <content>, "files": [{"file_ref", "filename", "mime_type",
          "size_bytes", "version", "artifact_id", "pages"?, "image"?}], "links"?: [...],
          "warnings"?: [...]}``. Each file is a versioned ``/workspace/<server_id>/<filename>``
          (writing the same path again supersedes it with a new version) captured as an
          artifact with provenance. ``image`` is a data URL the gateway strips out of the
          stored result/events and hands to the model as vision content — results and
          events never carry base64.
        """
        if not output.files and not output.links and not output.warnings:
            return output.content if output.content is not None else {"content": None}
        from automailic.mcp_runtime import safe_filename

        folder = safe_filename(manifest.id) or "mcp"
        warnings = list(output.warnings)
        files: list[dict[str, Any]] = []
        images_sent = 0
        for part in output.files:
            entry = await self._capture_mcp_file(context, manifest, folder, mcp_tool_name, args, part, warnings)
            image_type = part.mime_type.split(";", 1)[0].strip().lower()
            if (
                image_type in _MODEL_IMAGE_TYPES
                and len(part.data) <= _MODEL_IMAGE_MAX_BYTES
                and images_sent < _MODEL_IMAGES_PER_RESULT
            ):
                images_sent += 1
                entry["image"] = f"data:{image_type};base64," + base64.b64encode(part.data).decode("ascii")
            files.append(entry)
        result: dict[str, Any] = {"content": output.content, "files": files}
        if output.links:
            result["links"] = output.links
        if warnings:
            result["warnings"] = warnings
        return await self._fit_mcp_result(context, manifest, folder, mcp_tool_name, args, result)

    async def _capture_mcp_file(
        self,
        context: ToolExecutionContext,
        manifest: McpServerManifest,
        folder: str,
        mcp_tool_name: str,
        args: dict[str, Any],
        part: McpFilePart,
        warnings: list[str],
    ) -> dict[str, Any]:
        from automailic.mcp_runtime import pdf_page_count

        pages = pdf_page_count(part.data) if part.mime_type.split(";", 1)[0].strip().lower() == "application/pdf" else None
        manager = getattr(self, "_mcp_artifact_manager", None)
        if manager is None:
            warnings.append(f"{part.filename}: not saved (no file store is attached to this runtime)")
            entry: dict[str, Any] = {
                "filename": part.filename,
                "mime_type": part.mime_type,
                "size_bytes": len(part.data),
                "saved": False,
            }
            if pages:
                entry["pages"] = pages
            return entry
        provenance: dict[str, Any] = {
            "source": "mcp",
            "server_id": manifest.id,
            "tool": f"{manifest.id}.{mcp_tool_name}",
            "mcp_tool": mcp_tool_name,
            # File inputs are substituted with their bytes before the call; provenance keeps
            # the pinned, bytes-free form the registry recorded (file_refs, not base64).
            "arguments": context.metadata.get("resolved_arguments", args),
            "run_id": context.run_id,
        }
        if part.uri:
            provenance["resource_uri"] = part.uri
        if pages:
            # Read back by the VFS (ResolvedFile.pages) for attachment previews.
            provenance["pages"] = pages
        artifact = await manager.capture(
            context.tenant_id,
            context.conversation_id,
            lineage=f"mcp:{manifest.id}/{part.filename}",
            content={"source": "mcp", "server_id": manifest.id, "tool": mcp_tool_name, "kind": part.kind},
            artifact_type="image" if part.is_image else "document",
            provenance=provenance,
            data=part.data,
            filename=part.filename,
            mime_type=part.mime_type,
            path=f"/workspace/{folder}/{part.filename}",
        )
        stored = artifact.content
        entry = {
            "file_ref": stored["file_ref"],
            "filename": stored["filename"],
            "mime_type": stored["mime_type"],
            "size_bytes": stored["size_bytes"],
            "version": stored.get("file_version", artifact.version),
            "artifact_id": artifact.id,
        }
        if pages:
            entry["pages"] = pages
        return entry

    async def _fit_mcp_result(
        self,
        context: ToolExecutionContext,
        manifest: McpServerManifest,
        folder: str,
        mcp_tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """Keep a file-bearing result inline so its ``files`` survive.

        The gateway replaces results over MAX_INLINE_TOOL_RESULT_BYTES with a truncated
        preview (keys sorted, so a large ``content`` would push ``files`` out). When that
        would happen the full content is saved as ``<tool>-output.json|txt`` next to the
        other files and ``content`` becomes a clipped preview pointing at it.
        """

        def size(value: dict[str, Any]) -> int:
            # Image data URLs are swapped for short markers before the size check.
            sized = {
                **value,
                "files": [{**f, "image": "<image>" * 12} if "image" in f else f for f in value.get("files", [])],
            }
            return len(json.dumps(sized, sort_keys=True, default=str).encode("utf-8"))

        if size(result) <= MAX_INLINE_TOOL_RESULT_BYTES:
            return result
        content = result.get("content")
        text = content if isinstance(content, str) else json.dumps(content, indent=2, default=str)
        is_json = not isinstance(content, str)
        note = ""
        manager = getattr(self, "_mcp_artifact_manager", None)
        if manager is not None:
            from automailic.mcp_runtime import McpFilePart, safe_filename

            name = f"{safe_filename(mcp_tool_name) or 'result'}-output.{'json' if is_json else 'txt'}"
            entry = await self._capture_mcp_file(
                context,
                manifest,
                folder,
                mcp_tool_name,
                args,
                McpFilePart(text.encode("utf-8"), "application/json" if is_json else "text/plain", name, "output"),
                result.setdefault("warnings", []),
            )
            result["files"] = [*result["files"], entry]
            note = f"\n… [truncated — the full output is saved as {entry.get('file_ref', name)}]"
        else:
            note = "\n… [truncated]"
        if not result.get("warnings"):
            result.pop("warnings", None)
        result["content"] = ""
        budget = MAX_INLINE_TOOL_RESULT_BYTES - size(result) - len(note) - 64
        # JSON escaping (quotes, newlines, non-ASCII) inflates the text; shrink until it fits.
        while True:
            result["content"] = text[: max(budget, 0)] + note
            if budget <= 256 or size(result) <= MAX_INLINE_TOOL_RESULT_BYTES:
                return result
            budget = int(budget * 0.8)

    async def _register_discovered_mcp_tool(
        self, tenant_id: str, server_id: str, info: McpToolInfo
    ) -> ToolDefinition:
        annotations = dict(info.annotations)
        if info.title and "title" not in annotations:
            annotations["title"] = info.title
        # Approval follows the server's own annotations: a tool that declares
        # readOnlyHint=true is a lookup and runs without approval; anything else keeps the
        # safe default (we can't assess an external tool's side effects, design §8). A
        # persisted operator override (apply_approval_default / change-set) wins over both.
        read_only = annotations.get("readOnlyHint") is True
        definition = ToolDefinition(
            id=f"mcp_{server_id}_{re.sub(r'[^a-zA-Z0-9_]+', '_', info.name)}",
            tenant_id=tenant_id,
            name=f"{server_id}.{info.name}",
            description=info.description or annotations.get("title") or f"{info.name} (via MCP server {server_id})",
            source=ToolSource.MCP_SERVER,
            parameters=info.input_schema,
            side_effects=not read_only,
            requires_approval=not read_only,
            health=ToolHealth.HEALTHY,
            category=ToolCategory.CUSTOM,
            timeout_seconds=MCP_TOOL_TIMEOUT_S,
            annotations=annotations,
            tags=[f"mcp_server:{server_id}", f"mcp_tool:{info.name}", SKILL_GATED_TAG],
        )
        override = await self._load_approval_override(tenant_id, definition.id)
        if override is not None:
            definition = definition.model_copy(update={"requires_approval": override})
        return await self._tool_registry.register_tool(
            definition,
            executor=self._make_mcp_executor(server_id, info.name),
            persist=True,
        )

    async def refresh_mcp_server(
        self,
        tenant_id: str,
        server_id: str,
        *,
        actor: str = "agent",
        conversation_id: str | None = None,
        subject: str | None = None,
    ) -> dict[str, Any]:
        """Connect to a registered MCP server, discover its live tools, and register
        them as callable, governed tools (replacing any prior tools for that server).

        Call this after the server's secrets are provided. Returns a result with
        ``connected``, the resulting tool ids and a per-tool approval summary (read-only
        tools run without approval); on connection failure it reports ``connected: False``
        with a message and the underlying ``error`` rather than raising, so the agent can
        relay it. Warm pooled sessions for the server are closed first, so the next call
        talks to a freshly started server.
        """
        raw = await self._persistence.get_config(tenant_id, self._mcp_server_key(server_id))
        if raw is None:
            raise ToolValidationError(f"MCP server {server_id!r} is not registered")
        manifest = McpServerManifest.model_validate(raw)
        await self.close_mcp_sessions(tenant_id, server_id)
        # --- mcp oauth --- a server that needs a sign-in reports needs_sign_in (not an error);
        # its tools stay registered but hidden until the operator signs in.
        from automailic.mcp_oauth import McpSignInRequired, find_sign_in_required, is_oauth_manifest
        from automailic.setup.models import McpTransport

        oauth = self.mcp_oauth
        # --- mcp oauth: per-user connections --- discovery of a per-user server lists tool
        # schemas (only) with one person's sign-in: *subject* (who just signed in), else the
        # conversation's owner, else anyone signed in. Nobody signed in → needs_sign_in.
        from automailic.mcp_oauth import WORKSPACE_SUBJECT, is_per_user_manifest

        per_user = is_per_user_manifest(manifest)
        requester: str | None = None
        if per_user:
            requester = (
                await oauth.subject_for_call(tenant_id, manifest, conversation_id=conversation_id) if conversation_id else None
            )
            candidates = [c for c in [subject, requester, *await oauth.token_subjects(tenant_id, server_id)] if c]
            discovered = None
            error = None
            for candidate in dict.fromkeys(candidates):
                if not await oauth.subject_has_usable_token(tenant_id, server_id, candidate):
                    continue
                discovered, error, discovery_exc = await self._discover_mcp_tools_with_error(
                    tenant_id, manifest, subject=candidate
                )
                if discovered is not None:
                    break
                broken = find_sign_in_required(discovery_exc)
                if broken is None:
                    break  # the server itself is unreachable: someone else's sign-in won't help
                # This person's sign-in no longer works: tell them (no conversation of theirs
                # is involved here) and try the next person's.
                await oauth.handle_sign_in_required(tenant_id, manifest, broken, prompt=False)
                error = None
            if discovered is None and error is None:
                who = requester or subject
                reason = await oauth.missing_reason(tenant_id, server_id, subject=who) if who else "not_connected"
                return await self._mcp_sign_in_result(
                    tenant_id, manifest,
                    McpSignInRequired(server_id, reason, subject=who or WORKSPACE_SUBJECT),
                    conversation_id=conversation_id,
                )
        # --- end mcp oauth: per-user connections ---
        elif is_oauth_manifest(manifest) and not await oauth.has_tokens(tenant_id, server_id):
            reason = await oauth.missing_reason(tenant_id, server_id)
            return await self._mcp_sign_in_result(
                tenant_id, manifest, McpSignInRequired(server_id, reason), conversation_id=conversation_id
            )
        else:
            discovered, error, discovery_exc = await self._discover_mcp_tools_with_error(tenant_id, manifest)
        if discovered is None and not per_user:
            sign_in = find_sign_in_required(discovery_exc) if is_oauth_manifest(manifest) else None
            if (
                sign_in is None
                and not is_oauth_manifest(manifest)
                and manifest.transport in (McpTransport.HTTP, McpTransport.SSE, McpTransport.WEBSOCKET)
                and not any(is_sensitive_header(name) for name in manifest.headers)
            ):
                # First contact with a hosted server: 401 + WWW-Authenticate: Bearer means it
                # uses the MCP OAuth sign-in. Mark it (persisted) and ask for a sign-in.
                challenge = await oauth.detect_challenge(manifest, discovery_exc)
                if challenge is not None:
                    manifest = await oauth.mark_oauth(tenant_id, manifest, challenge)
                    await oauth.discover_quietly(tenant_id, manifest)  # names the sign-in provider
                    sign_in = McpSignInRequired(
                        server_id, "not_connected", scopes=[s for s in (challenge.get("scope") or "").split() if s]
                    )
            if sign_in is not None:
                return await self._mcp_sign_in_result(tenant_id, manifest, sign_in, conversation_id=conversation_id)
        # --- end mcp oauth ---
        if discovered is None:
            return {
                "server_id": server_id,
                "connected": False,
                "tool_ids": [],
                "message": (
                    "Could not connect to the MCP server. Check the command/URL and that "
                    "any required secrets have been provided, then try again."
                ),
                "error": error,
            }
        # Replace any prior tools for this server (declared placeholders or stale discovery).
        for definition in self._tool_registry.list_tools(tenant_id):
            if f"mcp_server:{server_id}" in definition.tags:
                await self._tool_registry.unregister_tool(tenant_id, definition.id)
        tool_ids: list[str] = []
        names: list[str] = []
        tools: list[dict[str, Any]] = []
        for info in discovered:
            definition = await self._register_discovered_mcp_tool(tenant_id, server_id, info)
            tool_ids.append(definition.id)
            names.append(definition.name)
            tools.append(
                {
                    "name": definition.name,
                    "tool_id": definition.id,
                    "read_only": info.read_only,
                    "requires_approval": definition.default_requires_approval,
                }
            )
            await self._emit_tool_registered(tenant_id, conversation_id, definition, actor)
        await self._ensure_mcp_server_skill(tenant_id, manifest, names, actor=actor, discovered=discovered)
        result = {
            "server_id": server_id,
            "connected": True,
            "tool_ids": tool_ids,
            "tools": tools,
            "auto_run_count": sum(1 for tool in tools if not tool["requires_approval"]),
            "approval_gated_count": sum(1 for tool in tools if tool["requires_approval"]),
        }
        # --- mcp oauth ---
        result["server_name"] = await oauth.display_name(tenant_id, manifest)
        if is_oauth_manifest(manifest):
            result["status"] = "connected"
            result["auth"] = await oauth.auth_summary(tenant_id, manifest, subject=requester if per_user else None)
        if per_user:
            result["connection"] = "per_user"
            if requester is not None and not await oauth.subject_has_usable_token(tenant_id, server_id, requester):
                result["status"] = "needs_sign_in"
                result["next_step"] = (
                    f"Its tools are listed, but each person signs in with their own account and you haven't yet: "
                    f"call mcp.sign_in with server_ids=[{json.dumps(server_id)}] and stop until you're woken."
                )
        # --- end mcp oauth ---
        return result

    @staticmethod
    def mcp_server_skill_id(server_id: str) -> str:
        return f"mcp.{server_id}"

    async def _ensure_mcp_server_skill(
        self,
        tenant_id: str,
        server: McpServerManifest,
        tool_names: list[str],
        *,
        actor: str,
        discovered: list[McpToolInfo] | None = None,
    ) -> None:
        """Every MCP server gets one skill that unlocks exactly its tools.

        Progressive disclosure hides skill-gated tools until a skill activates them, and
        the generic Integrations skill only matches the *management* tools (tools.*,
        mcp.*) — so without this, discovered MCP tools were registered but unreachable
        by any builtin skill. The skill is regenerated on every refresh so its catalog
        entry and instructions track the live tool list.
        """
        from automailic.setup.models import SkillDefinition

        skill_id = self.mcp_server_skill_id(server.id)
        globs = list(dict.fromkeys([f"{server.id}.*", *tool_names]))
        server_label = await self.mcp_oauth.display_name(tenant_id, server)  # --- mcp oauth --- display name

        def approval_label(name: str) -> str:
            try:
                gated = self._tool_registry.get_tool(tenant_id, name).default_requires_approval
            except PersistenceNotFoundError:
                gated = True
            return "needs approval" if gated else "read-only, runs without approval"

        lines = []
        if discovered:
            for info in discovered:
                name = f"{server.id}.{info.name}"
                desc = (info.description or "").strip().splitlines()[0] if info.description else ""
                lines.append(f"- `{name}` ({approval_label(name)})" + (f" — {desc[:140]}" if desc else ""))
        else:
            lines.extend(f"- `{name}`" for name in tool_names)
        folder = f"/workspace/{server.id}/"
        instructions = (
            f"Tools from the MCP server '{server_label}' ({server.id}) are available while this skill is "
            "active. They run outside this product. Tools the server marks read-only (lookups) run without "
            "approval; every other call waits for a person to approve it unless a rule or an operator "
            "default auto-approves it. Read each tool's schema before calling it and pass exactly the "
            "arguments it declares.\n\n"
            f"Files: documents and images a tool returns (a rendered PDF, a brochure, a page preview) are "
            f"saved to this conversation under {folder} and listed in the result's `files`, each with a "
            "`file_ref` (plus version, size and, for PDFs, pages). Page-preview images are also shown to you "
            "so you can check a document before sending it. To send a file, attach it to the email by "
            'reference — attachments=[{"file_ref": "<file_ref>"}] — never paste file contents. Calling a '
            "tool again for the same file saves a new version. A parameter that takes a file's base64 "
            'bytes also accepts {"file_ref": "<file_ref>"} — pass that instead of encoding the file '
            "yourself. Giving a tool a file waits for a person's approval (even a read-only tool) unless an "
            "admin allowed it — tell the user it's waiting for their approval.\n\n"  # --- file send policy ---
            "If a call fails with a connection error, run mcp.refresh for this server (needs the "
            "Integrations skill) and try again.\n\nTools:\n" + ("\n".join(lines) if lines else "- (none discovered yet)")
        )
        # --- mcp oauth ---
        if server.connection == "per_user":
            instructions += (
                "\n\nSign-in: each person connects their own account (OAuth), and these tools always act "
                "with the account of the person this conversation belongs to — never anyone else's. If the "
                "tools are missing here, or a call fails because sign-in is needed, that person hasn't "
                "connected (or needs to reconnect): tell them to sign in with their own account (a Sign in "
                "button is shown in the conversation, or use the Connections screen), carry on without it, "
                "and never ask anyone for a password or token."
            )
        elif server.auth is not None:
            instructions += (
                "\n\nSign-in: this server uses the operator's own account (OAuth). If a call fails "
                "because sign-in is needed (not connected, expired, or more permission required), the "
                "operator is shown a Sign in button automatically — tell the user, then stop and wait: "
                "you are woken when the connection is back. Never ask anyone for a password or token."
            )
        # --- end mcp oauth ---
        existing_raw = await self._persistence.get_config(tenant_id, self._skill_key(skill_id))
        metadata = {"generated": True, "mcp_server_id": server.id}
        if isinstance(existing_raw, dict) and isinstance(existing_raw.get("metadata"), dict):
            metadata = {**existing_raw["metadata"], **metadata}
        await self.register_skill(
            tenant_id,
            SkillDefinition(
                id=skill_id,
                tenant_id=tenant_id,
                name=f"{server_label} (MCP)",
                description=(
                    f"Use the '{server_label}' MCP server's tools"
                    + (f": {', '.join(n.split('.', 1)[-1] for n in tool_names[:6])}" if tool_names else "")
                    + ("…" if len(tool_names) > 6 else "")
                    + "."
                ),
                instructions=instructions,
                activates=globs,
                enabled=server.enabled,
                metadata=metadata,
            ),
            actor=actor,
        )

    async def reattach_mcp_executors(self, tenant_id: str) -> int:
        """Re-attach executors to persisted MCP tools on boot.

        ToolDefinitions persist, but executors are in-memory only, so after a restart
        a registered MCP tool would have no executor. Re-bind each persisted MCP tool's
        executor from its ``mcp_tool:<name>`` tag. (No network — tools are refreshed by
        re-registering the server.)
        """
        reattached = 0
        for definition in self._tool_registry.list_tools(tenant_id):
            if definition.source != ToolSource.MCP_SERVER:
                continue
            server_id = next(
                (t.split(":", 1)[1] for t in definition.tags if t.startswith("mcp_server:")), None
            )
            mcp_tool_name = next(
                (t.split(":", 1)[1] for t in definition.tags if t.startswith("mcp_tool:")), None
            )
            if not server_id or not mcp_tool_name:
                continue
            await self._tool_registry.register_tool(
                definition,
                executor=self._make_mcp_executor(server_id, mcp_tool_name),
                persist=False,
            )
            reattached += 1
        return reattached

    async def unregister_tooling(
        self,
        tenant_id: str,
        identifier: str,
        *,
        actor: str,
        conversation_id: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        server_raw = await self._persistence.get_config(tenant_id, self._mcp_server_key(identifier))
        if server_raw is not None:
            server = McpServerManifest.model_validate(server_raw)
            await self.close_mcp_sessions(tenant_id, server.id)
            # --- mcp oauth --- revoke (best effort) and delete tokens, clients, status, states
            await self.mcp_oauth.forget_server(tenant_id, server.id)
            # --- end mcp oauth ---
            removed_tools: list[str] = []
            for definition in self._tool_registry.list_tools(tenant_id):
                if f"mcp_server:{server.id}" not in definition.tags:
                    continue
                await self._tool_registry.unregister_tool(tenant_id, definition.id)
                await self._emit_tool_unregistered(tenant_id, conversation_id, definition.id, definition.name, reason)
                # A later server with the same id must not inherit this one's approval
                # relaxations.
                await self._persistence.delete_config(tenant_id, self._approval_override_key(definition.id))
                removed_tools.append(definition.id)
            await self._persistence.delete_config(tenant_id, self._mcp_server_key(identifier))
            # --- file send policy --- nor its "send files without asking" policy.
            from automailic.setup.file_policy import forget_server_file_policy  # noqa: PLC0415

            await forget_server_file_policy(self._persistence, tenant_id, server.id)
            # --- end file send policy ---
            # Drop the server's generated skill too (a hand-authored skill is left alone).
            skill_id = self.mcp_server_skill_id(server.id)
            skill_raw = await self._persistence.get_config(tenant_id, self._skill_key(skill_id))
            if isinstance(skill_raw, dict) and (skill_raw.get("metadata") or {}).get("generated"):
                await self.delete_skill(tenant_id, skill_id, actor=actor, conversation_id=conversation_id)
            return {"server_id": identifier, "removed_tool_ids": removed_tools}

        definition = self._tool_registry.get_tool(tenant_id, identifier)
        await self._tool_registry.unregister_tool(tenant_id, definition.id)
        await self._emit_tool_unregistered(tenant_id, conversation_id, definition.id, definition.name, reason)
        return {"tool_id": definition.id, "removed": True}

    def list_tools(self, tenant_id: str, *, include_health: bool = False) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for definition in self._tool_registry.list_tools(tenant_id):
            summary = self._tool_summary(definition, include_health=include_health)
            # Whether a call waits for a human, and the behavior hints behind that (MCP
            # tools: readOnlyHint etc. as the server declared them).
            summary["requires_approval"] = definition.default_requires_approval
            if definition.annotations:
                summary["annotations"] = dict(definition.annotations)
            # --- mcp oauth --- a hosted server's sign-in state, as last seen by this process
            # (per-user servers keep no shared state here: each person's is their own)
            if definition.source == ToolSource.MCP_SERVER:
                server_id = next((t.split(":", 1)[1] for t in definition.tags if t.startswith("mcp_server:")), None)
                status = self.mcp_oauth.cached_status(tenant_id, server_id) if server_id else None
                if status and status.get("status"):
                    summary["auth_status"] = status["status"]
            # --- end mcp oauth ---
            summaries.append(summary)
        return summaries

    async def enable_tool(
        self,
        tenant_id: str,
        tool_id: str,
        *,
        scope_type: str,
        scope_id: str,
        actor: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        await self._tool_registry.enable_tool(tenant_id, tool_id, scope_type=scope_type, scope_id=scope_id)
        if conversation_id is not None:
            await self._conversation_manager.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.TOOL_ENABLED,
                    EventSource(kind="tool", identity=actor),
                    ToolEnabledPayload(tool_id=tool_id, scope=f"{scope_type}:{scope_id}", enabled_by=actor),
                ),
                dispatch_wake=False,
            )
        return {"tool_id": tool_id, "scope_type": scope_type, "scope_id": scope_id, "enabled": True}

    async def disable_tool(
        self,
        tenant_id: str,
        tool_id: str,
        *,
        scope_type: str,
        scope_id: str,
        actor: str,
        conversation_id: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        await self._tool_registry.disable_tool(tenant_id, tool_id, scope_type=scope_type, scope_id=scope_id)
        if conversation_id is not None:
            await self._conversation_manager.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.TOOL_DISABLED,
                    EventSource(kind="tool", identity=actor),
                    ToolDisabledPayload(
                        tool_id=tool_id,
                        scope=f"{scope_type}:{scope_id}",
                        disabled_by=actor,
                        reason=reason,
                    ),
                ),
                dispatch_wake=False,
            )
        return {"tool_id": tool_id, "scope_type": scope_type, "scope_id": scope_id, "enabled": False}

    async def assess_tool_risk(
        self,
        tenant_id: str,
        *,
        tool_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Assess registered tools for consequential actions (US-SDA-F03)."""
        definitions = self._tool_registry.list_tools(tenant_id)
        if tool_ids is not None:
            wanted = set(tool_ids)
            definitions = [d for d in definitions if d.id in wanted or d.name in wanted]
        return [assessment.model_dump(mode="json") for assessment in assess_tools(definitions)]

    async def apply_approval_default(
        self,
        tenant_id: str,
        tool_id: str,
        *,
        requires_approval: bool,
        rationale: str,
        actor: str,
    ) -> dict[str, Any]:
        """Persist an approval-required default on a tool, with an audit record.

        The decision is also stored as a durable override (``tool.approval_override.<id>``)
        that is re-applied whenever the tool is re-registered — an MCP refresh rediscovers
        and re-registers its tools, and built-in tools are re-registered from code on every
        boot — so an operator's choice is not silently reset.
        """
        definition = self._tool_registry.get_tool(tenant_id, tool_id)
        updated = definition.model_copy(update={"requires_approval": requires_approval})
        await self._tool_registry.register_tool(updated, persist=True)
        audit = {
            "tool_id": updated.id,
            "tool_name": updated.name,
            "requires_approval": requires_approval,
            "rationale": rationale,
            "actor": actor,
            "decided_at": utc_now().isoformat(),
        }
        await self._persistence.set_config(tenant_id, self._tool_approval_audit_key(updated.id), audit)
        await self._persistence.set_config(tenant_id, self._approval_override_key(updated.id), audit)
        return audit

    @staticmethod
    def _approval_override_key(tool_id: str) -> str:
        return f"{APPROVAL_OVERRIDE_PREFIX}{tool_id}"

    async def _load_approval_override(self, tenant_id: str, tool_id: str) -> bool | None:
        raw = await self._persistence.get_config(tenant_id, self._approval_override_key(tool_id))
        if isinstance(raw, dict) and isinstance(raw.get("requires_approval"), bool):
            return raw["requires_approval"]
        return None

    async def reapply_approval_overrides(self, tenant_id: str) -> int:
        """Re-apply persisted operator approval overrides to the live registry (boot).

        Built-in tools are re-registered from code on every start (in memory only), which
        would otherwise drop an operator's ``apply_approval_default`` decision. Returns the
        number of tools whose ``requires_approval`` changed.
        """
        applied = 0
        for key in await self._persistence.list_config_keys(tenant_id, prefix=APPROVAL_OVERRIDE_PREFIX):
            raw = await self._persistence.get_config(tenant_id, key)
            if not isinstance(raw, dict) or not isinstance(raw.get("requires_approval"), bool):
                continue
            try:
                definition = self._tool_registry.get_tool(tenant_id, str(raw.get("tool_id") or key[len(APPROVAL_OVERRIDE_PREFIX):]))
            except PersistenceNotFoundError:
                continue  # not registered (yet): applied when it is (MCP refresh)
            if definition.requires_approval == raw["requires_approval"]:
                continue
            await self._tool_registry.register_tool(
                definition.model_copy(update={"requires_approval": raw["requires_approval"]}), persist=False
            )
            applied += 1
        return applied

    async def restore_approval_override(self, tenant_id: str, tool_id: str, prior: bool | None, *, actor: str) -> None:
        """Change-set rollback: return the durable override to the pre-commit value.

        ``None`` (no explicit value before) clears it, as does a value equal to an MCP
        tool's annotation-derived default — so a later refresh keeps following the server's
        annotations instead of a pinned copy of them.
        """
        key = self._approval_override_key(tool_id)
        natural: bool | None = None
        try:
            definition = self._tool_registry.get_tool(tenant_id, tool_id)
            if definition.source == ToolSource.MCP_SERVER:
                natural = definition.annotations.get("readOnlyHint") is not True
        except PersistenceNotFoundError:
            definition = None
        if prior is None or prior == natural:
            await self._persistence.delete_config(tenant_id, key)
            return
        await self._persistence.set_config(
            tenant_id,
            key,
            {
                "tool_id": tool_id,
                "tool_name": definition.name if definition is not None else tool_id,
                "requires_approval": prior,
                "rationale": "restored by change-set rollback",
                "actor": actor,
                "decided_at": utc_now().isoformat(),
            },
        )

    async def apply_risk_approval_defaults(
        self,
        tenant_id: str,
        *,
        actor: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Gate every tool the risk assessment flags as consequential.

        Safety-biased: only sets ``requires_approval=True`` where recommended and
        not already gated; never auto-removes an approval requirement.
        """
        assessments = assess_tools(self._tool_registry.list_tools(tenant_id))
        applied: list[dict[str, Any]] = []
        for assessment in assessments:
            should_gate = assessment.recommend_requires_approval and not assessment.current_requires_approval
            if not should_gate:
                continue
            if dry_run:
                applied.append(
                    {
                        "tool_id": assessment.tool_id,
                        "tool_name": assessment.tool_name,
                        "requires_approval": True,
                        "rationale": assessment.rationale,
                        "actor": actor,
                        "dry_run": True,
                    }
                )
                continue
            applied.append(
                await self.apply_approval_default(
                    tenant_id,
                    assessment.tool_id,
                    requires_approval=True,
                    rationale=assessment.rationale,
                    actor=actor,
                )
            )
        return {
            "assessed": [assessment.model_dump(mode="json") for assessment in assessments],
            "applied": applied,
            "dry_run": dry_run,
        }

    async def list_mcp_servers(self, tenant_id: str) -> list[McpServerManifest]:
        servers: list[McpServerManifest] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix="mcp.server."):
            raw = await self._persistence.get_config(tenant_id, key)
            if raw is None:
                continue
            servers.append(McpServerManifest.model_validate(raw))
        return sorted(servers, key=lambda item: item.name.lower())

    async def list_mcp_server_summaries(self, tenant_id: str, *, user_id: str | None = None) -> list[dict[str, Any]]:
        """Every MCP server, secret-free. ``auth`` of a per-user server is *user_id*'s own
        connection when given, else a workspace-level roll-up (``connected`` = someone is
        signed in) without anyone's account."""
        summaries: list[dict[str, Any]] = []
        for server in await self.list_mcp_servers(tenant_id):
            summary = self._mcp_summary(server)
            if server.cwd:
                summary["cwd"] = server.cwd
            if server.headers:
                summary["headers"] = {
                    key: {"uses_secret_ref": spec.secret_ref is not None, "has_static_value": spec.value is not None}
                    for key, spec in server.headers.items()
                }
            # --- mcp oauth --- {"type", "status", "account"?, "scopes"?, "expires_at"?, …}
            summary["auth"] = await self.mcp_oauth.auth_summary(
                tenant_id, server, subject=user_id if server.connection == "per_user" else None
            )
            # People see a display name, not the id: explicit label → the server's own name
            # (RFC 9728 resource_name) → the prettified id.
            summary["display_name"] = await self.mcp_oauth.display_name(tenant_id, server)
            summary["name"] = summary["display_name"]
            # --- end mcp oauth ---
            summaries.append(summary)
        return summaries

    async def import_mcp_config(
        self,
        tenant_id: str,
        config: dict[str, Any] | str | None = None,
        *,
        path: str | None = None,
        project_dir: str | None = None,
        only: list[str] | None = None,
        overwrite: bool = False,
        actor: str = "agent",
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Import MCP servers from a Claude Code ``.mcp.json`` / Claude Desktop
        ``claude_desktop_config.json`` document (``config``) or file (``path``).

        Each ``mcpServers`` entry is translated (see ``automailic.mcp_config_import``:
        server id = slug of the name, ``${VAR}`` expansion, secrets → secure-input
        requests), registered, and — unless required secrets are still pending — refreshed
        so its tools are live. Existing servers are skipped unless ``overwrite``. Problems
        are reported per server; the import never fails as a whole for one bad entry.
        """
        from automailic.mcp_config_import import (
            McpConfigImportError,
            load_mcp_config,
            plan_mcp_import,
            resolve_project_dir,
        )

        try:
            document, source_path = load_mcp_config(config, path=path)
            resolved_project_dir = resolve_project_dir(project_dir, source_path)
            # Server ids must not shadow a built-in tool family (e.g. a server named
            # "calendar" would claim calendar.*): those get an "-mcp" suffix.
            reserved = set(_BUILTIN_TOOL_FAMILIES) | {
                definition.name.split(".", 1)[0]
                for definition in self._tool_registry.list_tools(tenant_id)
                if definition.source != ToolSource.MCP_SERVER and "." in definition.name
            }
            plans = plan_mcp_import(document, project_dir=resolved_project_dir, only=only, reserved_ids=reserved)
        except McpConfigImportError as exc:
            raise ToolValidationError(str(exc)) from exc
        existing = {server.id for server in await self.list_mcp_servers(tenant_id)}
        reports: list[dict[str, Any]] = []
        for plan in plans:
            report: dict[str, Any] = {
                "name": plan.name,
                "server_id": plan.server_id,
                "transport": plan.transport,
                "status": "error",
                "tools_discovered": 0,
                "auto_run_tools": [],
                "approval_gated_tools": [],
                "pending_secure_inputs": [],
                "unresolved_variables": list(plan.unresolved_variables),
                "warnings": list(plan.warnings),
                "errors": list(plan.errors),
            }
            reports.append(report)
            if plan.manifest is None:
                continue
            if plan.server_id in existing and not overwrite:
                report["status"] = "skipped"
                report["warnings"].append("already registered — pass overwrite=true to replace it")
                continue
            try:
                registered = await self.register_tool_manifest(
                    tenant_id,
                    ToolRegistrationManifest(type="mcp_server", server=plan.manifest),
                    actor=actor,
                    conversation_id=conversation_id,
                )
            except Exception as exc:  # noqa: BLE001 - reported per server
                report["errors"].append(f"registration failed: {exc}")
                continue
            pending = list(registered.get("pending_secure_inputs") or [])
            report["pending_secure_inputs"] = pending
            if any(item.get("required", True) for item in pending):
                report["status"] = "pending_secrets"
                report["next_step"] = (
                    "Provide the pending secure inputs (the secure form), then run mcp.refresh "
                    f"for server {plan.server_id!r} to connect and discover its tools."
                )
                continue
            refreshed = await self.refresh_mcp_server(
                tenant_id, plan.server_id, actor=actor, conversation_id=conversation_id
            )
            # --- mcp oauth --- a hosted server that needs the operator's sign-in
            if refreshed.get("server_name"):
                report["display_name"] = refreshed["server_name"]
            if refreshed.get("status") == "needs_sign_in":
                report["status"] = "needs_sign_in"
                report["auth"] = refreshed.get("auth")
                report["next_step"] = (
                    f"Sign in to {refreshed.get('server_name') or plan.name} with the operator's own account: "
                    "include it in ONE mcp.sign_in call with every server waiting for a sign-in (see the "
                    "import's sign_in_required). Its tools connect automatically afterwards."
                )
                report["hint"] = "This server uses OAuth sign-in with the operator's own account — no API key needed."
                continue
            # --- end mcp oauth ---
            if not refreshed.get("connected"):
                report["status"] = "registered"
                report["errors"].append(
                    "registered but could not connect: " + str(refreshed.get("error") or refreshed.get("message"))
                )
                continue
            tools = refreshed.get("tools") or []
            report["status"] = "connected"
            report["tools_discovered"] = len(tools)
            report["auto_run_tools"] = [tool["name"] for tool in tools if not tool["requires_approval"]]
            report["approval_gated_tools"] = [tool["name"] for tool in tools if tool["requires_approval"]]
            report["auto_run_count"] = len(report["auto_run_tools"])
            report["approval_gated_count"] = len(report["approval_gated_tools"])
        counts: dict[str, int] = {}
        for report in reports:
            counts[report["status"]] = counts.get(report["status"], 0) + 1
        result: dict[str, Any] = {
            "source": source_path or "inline",
            "project_dir": resolved_project_dir,
            "servers": reports,
            "summary": counts,
        }
        # --- mcp oauth --- one grouped sign-in for everything that needs one
        waiting = [report["server_id"] for report in reports if report["status"] == "needs_sign_in"]
        if waiting:
            owner = await self.mcp_oauth.conversation_owner(tenant_id, conversation_id) if conversation_id else None
            waiting = list(dict.fromkeys([*waiting, *await self.mcp_oauth.pending_sign_in_ids(tenant_id, subject=owner)]))
            result["sign_in_required"] = waiting
            result["next_step"] = (
                f"Call mcp.sign_in ONCE with server_ids={json.dumps(waiting)} — the operator gets one Sign in "
                "button per server, grouped — then stop and tell them; you're woken as each one connects."
            )
        # --- end mcp oauth ---
        return result

    async def _register_managed_tool(
        self,
        tenant_id: str,
        manifest: ManagedToolManifest,
        *,
        source: ToolSource,
        tags: list[str],
    ) -> ToolDefinition:
        definition = ToolDefinition(
            id=f"managed_{manifest.id}",
            tenant_id=tenant_id,
            name=manifest.name,
            description=manifest.description,
            source=source,
            parameters=manifest.parameters,
            side_effects=manifest.side_effects,
            requires_approval=manifest.requires_approval,
            enabled=manifest.enabled,
            health=ToolHealth.UNAVAILABLE if source == ToolSource.MCP_SERVER else ToolHealth.DEGRADED,
            category=manifest.category,
            tags=[*manifest.tags, *tags],
        )
        return await self._tool_registry.register_tool(definition, persist=True)

    async def _create_secure_input_request(
        self,
        tenant_id: str,
        field: SecureFieldSpec,
        *,
        target_config_key: str,
        bundle_key: str | None,
        conversation_id: str | None,
        metadata: dict[str, Any],
        actor: str,
        source_kind: str,
    ) -> SecureInputRequestRecord:
        request = SecureInputRequestRecord(
            id=generate_event_id(),
            tenant_id=tenant_id,
            field_name=field.name,
            description=field.description,
            target_config_key=target_config_key,
            bundle_key=bundle_key,
            conversation_id=conversation_id,
            required=field.required,
            metadata=metadata,
        )
        await self._persistence.set_config(
            tenant_id,
            self._secure_input_request_key(request.id),
            request.model_dump(mode="json"),
        )
        if conversation_id is not None:
            await self._conversation_manager.append_event(
                tenant_id,
                conversation_id,
                create_event(
                    conversation_id,
                    EventType.SECURE_INPUT_REQUESTED,
                    EventSource(kind=source_kind, identity=actor),
                    SecureInputRequestedPayload(
                        request_id=request.id,
                        field_name=request.field_name,
                        description=request.description,
                        required=request.required,
                    ),
                ),
                dispatch_wake=False,
            )
        return request

