"""App registrations: external apps (a local Claude Code) allowed to talk to automailic.

An :class:`AppRegistration` is a named, revocable grant. Registering one mints a long-lived
**app token** through the existing :class:`~automailic.auth.AppSessionService` — so it is an
ordinary session (hashed at rest, tenant-pinned, validated by the API's session gate) that
also carries ``app_id`` + ``scopes``. The bridge gate (``api/routes/bridge.py``) confines such
a session to the scope-mapped route allowlist in :mod:`automailic.bridge.scopes`.

The plaintext token exists exactly once: in the return value of ``register`` / ``rotate``.
When the registration happens through the *agent* (``apps.register``), the token must not land
in the event log or the model context, so it is parked encrypted-at-rest (``*.secret.*`` config
keys are vault-enveloped) behind a single-use, short-lived reveal nonce instead.

Spawned headless workers get their own short-lived, conversation- and task-qualified token
(:meth:`AppRegistry.mint_task_token`), revoked when the worker exits.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from automailic.auth import AppAuthError, AppSessionRecord, AppSessionService, is_app_token
from automailic.bridge.scopes import (
    SCOPE_CONVERSATIONS_READ,
    SCOPE_FILES_READ,
    SCOPE_FILES_WRITE,
    SCOPE_TASKS_WORK,
    normalize_scopes,
    qualified,
)
from automailic.domain import utc_now
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError

APP_KEY_PREFIX = "bridge.app."
# ``.secret.`` in the key ⇒ the secret vault envelopes the value at rest (security.classification).
_REVEAL_KEY_PREFIX = "bridge.secret.reveal."
DEFAULT_APP_TOKEN_TTL = timedelta(days=365)
REVEAL_TTL = timedelta(minutes=15)
_LAST_SEEN_THROTTLE = timedelta(seconds=60)

APP_AUTH_SOURCE = "app"
TASK_AUTH_SOURCE = "app_task"
SPAWN_WORKER_APP_ID = "claude-code-worker"

# Claude Code permission modes accepted for spawned workers. ``bypassPermissions`` is refused:
# a worker fed by email-derived instructions must never run with every check switched off.
PERMISSION_MODES = ("default", "manual", "acceptEdits", "auto", "dontAsk", "plan")
DEFAULT_ALLOWED_TOOLS: tuple[str, ...] = ("Read", "Write", "Edit", "Glob", "Grep", "Skill", "mcp__automailic__*")


class AppKind(StrEnum):
    CLAUDE_CODE = "claude_code"
    GENERIC = "generic"


class SpawnConfig(BaseModel):
    """How automailic launches a headless Claude Code worker for ``mode="spawn"`` tasks."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Explicit path to the ``claude`` executable; otherwise CLAUDE_CODE_BIN → PATH → the
    # Claude desktop app's bundled copy (see automailic.bridge.spawn.discover_claude_binary).
    binary_path: str | None = None
    model: str | None = None
    permission_mode: str = "acceptEdits"
    # Pre-approved tools (``--allowedTools``). No Bash by default: document skills that run
    # scripts need e.g. ``Bash(python3:*)`` added deliberately by the operator.
    allowed_tools: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_TOOLS))
    disallowed_tools: list[str] = Field(default_factory=list)
    max_turns: int = Field(default=30, ge=1, le=500)
    timeout_s: int = Field(default=900, ge=1, le=4 * 3600)
    # ``--permission-prompts none``: anything that would prompt is denied (headless-safe).
    permission_prompts: str | None = "none"
    # ``--restricted``: no code-running tools and file tools confined to the task dir. Strongest
    # sandbox, but also ignores user settings (so user-enabled plugins/skills may not load).
    restricted: bool = False
    # Only the automailic MCP server is loaded into the worker (``--strict-mcp-config``).
    strict_mcp_config: bool = True
    add_dirs: list[str] = Field(default_factory=list)
    append_system_prompt: str | None = None
    # None = use the Python Agent SDK when it is importable, else the CLI; False = always CLI.
    use_agent_sdk: bool | None = None

    @field_validator("permission_mode")
    @classmethod
    def _check_permission_mode(cls, value: str) -> str:
        if value not in PERMISSION_MODES:
            raise ValueError(
                f"permission_mode must be one of {', '.join(PERMISSION_MODES)} "
                "(bypassPermissions is not allowed for spawned workers)"
            )
        return value


class AppRegistration(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    tenant_id: str
    name: str
    kind: AppKind = AppKind.CLAUDE_CODE
    # What the client said it is when it signed in by device code ("cli", "claude_code",
    # "mobile"…): a display label only, never an authority. None for apps registered directly.
    client_kind: str | None = None
    scopes: list[str] = Field(default_factory=list)
    # The user the app acts as (its token inherits this user's tenant + mailboxes).
    created_by: str
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    last_seen_at: datetime | None = None
    revoked: bool = False
    revoked_at: datetime | None = None
    # Hash key of the live token's session row (``appsession.<sha256>``) — never the token.
    token_key: str | None = None
    token_hint: str | None = None
    token_expires_at: datetime | None = None
    spawn: SpawnConfig = Field(default_factory=SpawnConfig)

    def public_dict(self) -> dict[str, Any]:
        """Listing-safe view (no token material beyond the 4-char hint)."""
        data = self.model_dump(mode="json", exclude={"token_key"})
        data["status"] = "revoked" if self.revoked else "active"
        return data


def _app_key(app_id: str) -> str:
    return f"{APP_KEY_PREFIX}{app_id}"


def _reveal_key(app_id: str) -> str:
    return f"{_REVEAL_KEY_PREFIX}{app_id}"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class AppRegistry:
    """CRUD for app registrations + their tokens, in the tenant config KV."""

    def __init__(self, persistence: AsyncPersistenceDriver, sessions: AppSessionService | None = None) -> None:
        self._persistence = persistence
        self._sessions = sessions or AppSessionService(persistence)

    # ------------------------------------------------------------------ registrations

    async def register(
        self,
        tenant_id: str,
        *,
        name: str,
        created_by: str,
        kind: AppKind | str = AppKind.CLAUDE_CODE,
        scopes: list[str] | None = None,
        spawn: SpawnConfig | dict[str, Any] | None = None,
        token_ttl: timedelta = DEFAULT_APP_TOKEN_TTL,
        client_kind: str | None = None,
    ) -> tuple[AppRegistration, str]:
        """Create a registration and mint its token. Returns ``(app, plaintext_token)``."""
        clean_name = " ".join(str(name or "").split())[:80]
        if not clean_name:
            raise ValueError("an app needs a name")
        resolved_kind = AppKind(kind)
        resolved_scopes = self._app_scopes(scopes)
        if spawn is None:
            spawn_config = SpawnConfig(enabled=resolved_kind == AppKind.CLAUDE_CODE)
        elif isinstance(spawn, SpawnConfig):
            spawn_config = spawn
        else:
            spawn_config = SpawnConfig.model_validate(spawn)
        app = AppRegistration(
            id=f"app_{secrets.token_hex(6)}",
            tenant_id=tenant_id,
            name=clean_name,
            kind=resolved_kind,
            scopes=resolved_scopes,
            created_by=created_by,
            spawn=spawn_config,
            client_kind=(" ".join(str(client_kind).split())[:32] or None) if client_kind else None,
        )
        token = await self._mint_app_token(app, ttl=token_ttl)
        await self._save(app)
        return app, token

    async def get(self, tenant_id: str, app_id: str) -> AppRegistration:
        raw = await self._persistence.get_config(tenant_id, _app_key(app_id))
        if raw is None:
            raise PersistenceNotFoundError(f"AppRegistration {app_id}")
        return AppRegistration.model_validate(raw)

    async def find(self, tenant_id: str, app_id: str | None) -> AppRegistration | None:
        if not app_id:
            return None
        try:
            return await self.get(tenant_id, app_id)
        except PersistenceNotFoundError:
            return None

    async def list(self, tenant_id: str, *, include_revoked: bool = True) -> list[AppRegistration]:
        apps: list[AppRegistration] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix=APP_KEY_PREFIX):
            raw = await self._persistence.get_config(tenant_id, key)
            if raw is None:
                continue
            app = AppRegistration.model_validate(raw)
            if app.revoked and not include_revoked:
                continue
            apps.append(app)
        return sorted(apps, key=lambda item: item.created_at)

    async def update(
        self,
        tenant_id: str,
        app_id: str,
        *,
        name: str | None = None,
        scopes: list[str] | None = None,
        spawn: SpawnConfig | dict[str, Any] | None = None,
    ) -> AppRegistration:
        app = await self.get(tenant_id, app_id)
        if app.revoked:
            raise ValueError("a revoked app can't be updated; register a new one")
        updates: dict[str, Any] = {"updated_at": utc_now()}
        if name is not None:
            clean_name = " ".join(name.split())[:80]
            if not clean_name:
                raise ValueError("an app needs a name")
            updates["name"] = clean_name
        if spawn is not None:
            if isinstance(spawn, SpawnConfig):
                updates["spawn"] = spawn
            else:
                merged = {**app.spawn.model_dump(), **spawn}
                updates["spawn"] = SpawnConfig.model_validate(merged)
        if scopes is not None:
            updates["scopes"] = self._app_scopes(scopes)
        app = app.model_copy(update=updates)
        if scopes is not None and app.token_key:
            # Apply the new scopes to the live token immediately (no rotation needed).
            raw = await self._persistence.get_config(tenant_id, app.token_key)
            if raw is not None:
                record = AppSessionRecord.model_validate(raw)
                await self._persistence.set_config(
                    tenant_id,
                    app.token_key,
                    record.model_copy(update={"scopes": list(app.scopes)}).model_dump(mode="json"),
                )
        await self._save(app)
        return app

    async def revoke(self, tenant_id: str, app_id: str) -> AppRegistration:
        app = await self.get(tenant_id, app_id)
        if app.token_key:
            await self.revoke_session_key(tenant_id, app.token_key)
        await self._persistence.delete_config(tenant_id, _reveal_key(app_id))
        app = app.model_copy(
            update={"revoked": True, "revoked_at": utc_now(), "updated_at": utc_now(), "token_key": None}
        )
        await self._save(app)
        return app

    async def rotate(
        self, tenant_id: str, app_id: str, *, token_ttl: timedelta = DEFAULT_APP_TOKEN_TTL
    ) -> tuple[AppRegistration, str]:
        """Invalidate the current token and mint a fresh one (same app, same scopes)."""
        app = await self.get(tenant_id, app_id)
        if app.revoked:
            raise ValueError("a revoked app can't be rotated; register a new one")
        if app.token_key:
            await self.revoke_session_key(tenant_id, app.token_key)
        token = await self._mint_app_token(app, ttl=token_ttl)
        app.updated_at = utc_now()
        await self._save(app)
        return app, token

    async def touch(self, tenant_id: str, app_id: str) -> None:
        """Record that the app just used its token (throttled; best-effort)."""
        app = await self.find(tenant_id, app_id)
        if app is None or app.revoked:
            return
        now = utc_now()
        if app.last_seen_at is not None and now - app.last_seen_at < _LAST_SEEN_THROTTLE:
            return
        await self._save(app.model_copy(update={"last_seen_at": now}))

    # ------------------------------------------------------------------ tokens

    async def authenticate(self, token: str | None) -> tuple[AppSessionRecord, AppRegistration | None]:
        """Validate an app token → its session record (+ registration for app tokens).

        Raises :class:`AppAuthError` for anything that is not a live app token (malformed,
        unknown, expired, revoked, or an ordinary user session).
        """
        if not is_app_token(token):
            raise AppAuthError("not an app token")
        record = await self._sessions.validate(token)
        if not record.app_id:
            raise AppAuthError("not an app token")
        app = await self.find(record.tenant_id, record.app_id)
        if record.auth_source == TASK_AUTH_SOURCE:
            # A worker token outlives nothing: revoking the app that spawned it kills it too.
            if app is not None and app.revoked:
                raise AppAuthError("app registration revoked")
            return record, app
        if app is None or app.revoked:
            # Defense in depth: revocation deletes the session row, but never trust a
            # stale row whose registration is gone or revoked.
            raise AppAuthError("app registration revoked")
        return record, app

    async def refresh_session_mailboxes(self, token: str, record: AppSessionRecord) -> AppSessionRecord:
        """Keep an app token's mailbox binding in step with its owner's mailboxes.

        An app acts as the user who registered it; a mailbox that user connects *after*
        registering the app should be reachable without rotating the token. Task tokens keep
        their single-conversation binding.
        """
        if record.auth_source != APP_AUTH_SOURCE:
            return record
        mailbox_ids = await self._owner_mailbox_ids(record.tenant_id, record.user_id)
        if sorted(mailbox_ids) == sorted(record.mailbox_ids):
            return record
        updated = record.model_copy(update={"mailbox_ids": mailbox_ids})
        await self._persistence.set_config(
            record.tenant_id, AppSessionService._session_key(token), updated.model_dump(mode="json")
        )
        return updated

    async def mint_task_token(
        self,
        tenant_id: str,
        *,
        conversation_id: str,
        task_id: str,
        user_id: str,
        mailbox_id: str | None,
        app_id: str | None,
        ttl: timedelta,
    ) -> tuple[str, str]:
        """A short-lived token for one spawned worker: its conversation's files + its task.

        Returns ``(token, session_key)``; revoke with :meth:`revoke_session_key` on exit.
        """
        scopes = [
            qualified(SCOPE_CONVERSATIONS_READ, conversation_id=conversation_id),
            qualified(SCOPE_FILES_READ, conversation_id=conversation_id),
            qualified(SCOPE_FILES_WRITE, conversation_id=conversation_id),
            qualified(SCOPE_TASKS_WORK, task_id=task_id),
        ]
        email = await self._user_email(tenant_id, user_id)
        token, _record = await self._sessions.mint(
            tenant_id=tenant_id,
            user_id=user_id,
            email=email,
            mailbox_ids=[mailbox_id] if mailbox_id else [],
            auth_source=TASK_AUTH_SOURCE,
            ttl=ttl,
            app_id=app_id or SPAWN_WORKER_APP_ID,
            scopes=scopes,
        )
        return token, AppSessionService._session_key(token)

    async def revoke_session_key(self, tenant_id: str, session_key: str) -> None:
        try:
            await self._persistence.delete_config(tenant_id, session_key)
        except PersistenceNotFoundError:
            pass

    # ------------------------------------------------------------------ one-time reveal

    async def create_reveal(self, tenant_id: str, app_id: str, token: str, *, ttl: timedelta = REVEAL_TTL) -> str:
        """Park ``token`` (encrypted at rest) behind a single-use nonce; returns the nonce."""
        nonce = secrets.token_urlsafe(18)
        await self._persistence.set_config(
            tenant_id,
            _reveal_key(app_id),
            {
                "nonce_sha256": _digest(nonce),
                "token": token,
                "expires_at": (utc_now() + ttl).isoformat(),
            },
        )
        return nonce

    async def consume_reveal(self, tenant_id: str, app_id: str, nonce: str) -> str | None:
        """Return the parked token once for the right nonce (then forget it); else ``None``."""
        key = _reveal_key(app_id)
        raw = await self._persistence.get_config(tenant_id, key)
        if not isinstance(raw, dict):
            return None
        if not hmac.compare_digest(str(raw.get("nonce_sha256", "")), _digest(nonce or "")):
            return None
        await self._persistence.delete_config(tenant_id, key)
        try:
            expires_at = datetime.fromisoformat(str(raw.get("expires_at")))
        except ValueError:
            return None
        if expires_at <= utc_now():
            return None
        token = raw.get("token")
        return token if isinstance(token, str) else None

    # ------------------------------------------------------------------ internals

    @staticmethod
    def _app_scopes(scopes: list[str] | None) -> list[str]:
        resolved = normalize_scopes(scopes)
        if any("@" in scope for scope in resolved):
            raise ValueError("app registrations take plain scopes; qualified scopes are for task tokens")
        return resolved

    async def _mint_app_token(self, app: AppRegistration, *, ttl: timedelta) -> str:
        email = await self._user_email(app.tenant_id, app.created_by)
        mailbox_ids = await self._owner_mailbox_ids(app.tenant_id, app.created_by)
        token, record = await self._sessions.mint(
            tenant_id=app.tenant_id,
            user_id=app.created_by,
            email=email,
            mailbox_ids=mailbox_ids,
            auth_source=APP_AUTH_SOURCE,
            ttl=ttl,
            app_id=app.id,
            scopes=list(app.scopes),
        )
        app.token_key = AppSessionService._session_key(token)
        app.token_hint = token[-4:]
        app.token_expires_at = record.expires_at
        return token

    async def _save(self, app: AppRegistration) -> None:
        await self._persistence.set_config(app.tenant_id, _app_key(app.id), app.model_dump(mode="json"))

    async def _user_email(self, tenant_id: str, user_id: str) -> str:
        try:
            user = await self._persistence.get_user(tenant_id, user_id)
        except PersistenceNotFoundError:
            return ""
        return user.email or ""

    async def _owner_mailbox_ids(self, tenant_id: str, user_id: str) -> list[str]:
        try:
            mailboxes = await self._persistence.list_mailboxes(tenant_id, user_id=user_id)
        except PersistenceNotFoundError:
            return []
        return sorted(mailbox.id for mailbox in mailboxes)
