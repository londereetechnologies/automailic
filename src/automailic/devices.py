"""Remembered devices: long-lived sign-ins for phones, the desktop app and browsers.

An ordinary sign-in lasts 12 hours (``automailic.auth.DEFAULT_SESSION_TTL``). A device the
person chooses to remember gets a **device session** instead: it stays signed in while it's
used (30 days idle, sliding) up to a hard cap of 90 days, then signs in again. Every device
session belongs to a :class:`DeviceRecord`, and revoking the device ends all of its sessions
at once — the "what can reach my mail" list in Settings is built on that.

The desktop app adds one step (docs/hosted-deploy-plan.md §4.4). Its window shows a web page
with its own cookies, so a token the shell keeps in the OS keychain can't reach the page.
The shell trades its device token for a one-time code (:meth:`DeviceService.issue_exchange_code`)
and opens ``/auth/device-exchange?code=…`` in the window; the code mints a page session bound
to the same device (:meth:`DeviceService.redeem_exchange_code`). Codes are single-use, live 60
seconds and die with the device.

Storage is the tenant-scoped config KV, like sessions and bridge apps: ``device.<id>`` for
the record (which lists the hashed keys of its sessions, never a token) and
``device.exchange.<sha256(code)>`` for a pending code.
"""

from __future__ import annotations

import hashlib
import secrets
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from automailic.auth import (
    DEVICE_SESSION_IDLE_TTL,
    DEVICE_SESSION_MAX_TTL,
    AppAuthError,
    AppSessionRecord,
    AppSessionService,
)
from automailic.domain import utc_now
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError

logger = logging.getLogger(__name__)

DevicePlatform = Literal["pwa", "desktop", "browser"]
#: Called with (tenant_id, device_id) after a device is revoked, e.g. to drop its push
#: subscriptions. A failing callback is logged and never undoes or blocks the revoke.
OnDeviceRevoked = Callable[[str, str], Awaitable[None]]

DEVICE_KEY_PREFIX = "device."
_EXCHANGE_KEY_PREFIX = "device.exchange."
EXCHANGE_CODE_TTL = timedelta(seconds=60)
_MAX_NAME = 80


class DeviceError(Exception):
    """A device operation the caller may not perform (unknown, revoked or someone else's)."""


class DeviceRecord(BaseModel):
    id: str
    tenant_id: str
    user_id: str
    name: str
    platform: DevicePlatform
    created_at: datetime = Field(default_factory=utc_now)
    revoked: bool = False
    revoked_at: datetime | None = None
    # Config keys (hashes) of the sessions minted for this device. Never a token.
    session_keys: list[str] = Field(default_factory=list)


class DeviceView(BaseModel):
    """What the device list shows: the record plus when it was last used."""

    id: str
    name: str
    platform: DevicePlatform
    created_at: datetime
    last_seen_at: datetime | None
    current: bool = False


class _ExchangeRecord(BaseModel):
    device_id: str
    tenant_id: str
    user_id: str
    expires_at: datetime


def clean_device_name(name: str | None, platform: DevicePlatform) -> str:
    cleaned = " ".join((name or "").split())[:_MAX_NAME]
    if cleaned:
        return cleaned
    return {"pwa": "Phone app", "desktop": "Desktop app", "browser": "Browser"}[platform]


class DeviceService:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        sessions: AppSessionService,
        *,
        on_revoke: Iterable[OnDeviceRevoked] = (),
    ) -> None:
        self._persistence = persistence
        self._sessions = sessions
        self._on_revoke = list(on_revoke)

    # ------------------------------------------------------------------ records

    @staticmethod
    def _key(device_id: str) -> str:
        return f"{DEVICE_KEY_PREFIX}{device_id}"

    async def _load(self, tenant_id: str, device_id: str) -> DeviceRecord | None:
        try:
            raw = await self._persistence.get_config(tenant_id, self._key(device_id))
        except PersistenceNotFoundError:
            return None
        return DeviceRecord.model_validate(raw) if raw else None

    async def _store(self, record: DeviceRecord) -> None:
        await self._persistence.set_config(record.tenant_id, self._key(record.id), record.model_dump(mode="json"))

    async def get_owned(self, tenant_id: str, user_id: str, device_id: str) -> DeviceRecord:
        record = await self._load(tenant_id, device_id)
        # Someone else's device and a missing one look the same.
        if record is None or record.user_id != user_id or record.revoked:
            raise DeviceError("device not found")
        return record

    # ------------------------------------------------------------------ sign-in

    async def remember(
        self,
        token: str,
        session: AppSessionRecord,
        *,
        name: str | None,
        platform: DevicePlatform,
    ) -> tuple[DeviceRecord, AppSessionRecord]:
        """Turn a just-minted sign-in into a device session on a new device."""
        if session.app_id is not None:
            raise DeviceError("app tokens can't become device sessions")
        device = DeviceRecord(
            id=secrets.token_hex(8),
            tenant_id=session.tenant_id,
            user_id=session.user_id,
            name=clean_device_name(name, platform),
            platform=platform,
        )
        session = await self._bind(token, session, device)
        return device, session

    async def _bind(self, token: str, session: AppSessionRecord, device: DeviceRecord) -> AppSessionRecord:
        now = utc_now()
        bound = session.model_copy(
            update={
                "device_id": device.id,
                "expires_at": now + DEVICE_SESSION_IDLE_TTL,
                "absolute_expires_at": now + DEVICE_SESSION_MAX_TTL,
                "last_validated_at": now,
            }
        )
        await self._sessions.save(token, bound)
        device.session_keys.append(self._sessions.session_key(token))
        await self._store(device)
        return bound

    # ------------------------------------------------------------------ list / rename / revoke

    async def list_for_user(self, tenant_id: str, user_id: str, *, current_device_id: str | None = None) -> list[DeviceView]:
        views: list[DeviceView] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix=DEVICE_KEY_PREFIX):
            if key.startswith(_EXCHANGE_KEY_PREFIX):
                continue
            record = await self._load(tenant_id, key[len(DEVICE_KEY_PREFIX):])
            if record is None or record.user_id != user_id or record.revoked:
                continue
            live_keys, last_seen = await self._live_sessions(record)
            if not live_keys:
                # Every sign-in on it has expired: it can't reach anything any more.
                continue
            if live_keys != record.session_keys:
                record.session_keys = live_keys
                await self._store(record)
            views.append(
                DeviceView(
                    id=record.id,
                    name=record.name,
                    platform=record.platform,
                    created_at=record.created_at,
                    last_seen_at=last_seen,
                    current=record.id == current_device_id,
                )
            )
        views.sort(key=lambda view: view.last_seen_at or view.created_at, reverse=True)
        return views

    async def _live_sessions(self, record: DeviceRecord) -> tuple[list[str], datetime | None]:
        now = utc_now()
        live: list[str] = []
        last_seen: datetime | None = None
        for key in record.session_keys:
            try:
                raw = await self._persistence.get_config(record.tenant_id, key)
            except PersistenceNotFoundError:
                raw = None
            if not raw:
                continue
            session = AppSessionRecord.model_validate(raw)
            if session.expires_at <= now or (session.absolute_expires_at and session.absolute_expires_at <= now):
                continue
            live.append(key)
            seen = session.last_validated_at or session.created_at
            last_seen = seen if last_seen is None or seen > last_seen else last_seen
        return live, last_seen

    async def is_live(self, tenant_id: str, device_id: str) -> bool:
        """Whether the device can still reach anything: it exists, isn't revoked and has at
        least one unexpired session. A device whose sessions all lapsed (30 days idle or the
        90-day cap) is never revoked, so callers that act on its behalf (push) check this."""
        record = await self._load(tenant_id, device_id)
        if record is None or record.revoked:
            return False
        live, _ = await self._live_sessions(record)
        return bool(live)

    async def rename(self, tenant_id: str, user_id: str, device_id: str, name: str) -> DeviceRecord:
        record = await self.get_owned(tenant_id, user_id, device_id)
        record.name = clean_device_name(name, record.platform)
        await self._store(record)
        return record

    async def revoke(self, tenant_id: str, user_id: str, device_id: str) -> None:
        """End every session of the device now; its pending exchange codes die with it."""
        record = await self.get_owned(tenant_id, user_id, device_id)
        for key in record.session_keys:
            try:
                await self._persistence.delete_config(tenant_id, key)
            except PersistenceNotFoundError:
                pass
        record.revoked = True
        record.revoked_at = utc_now()
        record.session_keys = []
        await self._store(record)
        for callback in self._on_revoke:
            try:
                await callback(tenant_id, device_id)
            except Exception:  # noqa: BLE001 - the device is already signed out
                logger.warning(
                    "device revoke hook failed", exc_info=True, extra={"tenant_id": tenant_id, "component": "devices"}
                )

    # ------------------------------------------------------------------ desktop handoff

    @staticmethod
    def _exchange_key(code: str) -> str:
        return _EXCHANGE_KEY_PREFIX + hashlib.sha256(code.encode("utf-8")).hexdigest()

    async def issue_exchange_code(self, session: AppSessionRecord) -> tuple[str, datetime]:
        """A one-time code the desktop shell opens in its window to sign the page in."""
        if session.device_id is None:
            raise DeviceError("only a device session can hand off a sign-in")
        await self.get_owned(session.tenant_id, session.user_id, session.device_id)
        # The tenant rides in the code (like session tokens) so redemption needs no header.
        code = f"{session.tenant_id}.{secrets.token_urlsafe(32)}"
        expires_at = utc_now() + EXCHANGE_CODE_TTL
        pending = _ExchangeRecord(
            device_id=session.device_id,
            tenant_id=session.tenant_id,
            user_id=session.user_id,
            expires_at=expires_at,
        )
        await self._persistence.set_config(session.tenant_id, self._exchange_key(code), pending.model_dump(mode="json"))
        return code, expires_at

    async def _pending_code(self, code: str) -> tuple[str, str, _ExchangeRecord]:
        """The live pending record for ``code`` (tenant, key, record), or AppAuthError."""
        if not code or "." not in code:
            raise AppAuthError("sign-in link is not valid")
        tenant_id = code.split(".", 1)[0]
        key = self._exchange_key(code)
        try:
            raw = await self._persistence.get_config(tenant_id, key)
        except PersistenceNotFoundError:
            raw = None
        if not raw:
            raise AppAuthError("sign-in link is not valid or was already used")
        pending = _ExchangeRecord.model_validate(raw)
        if pending.tenant_id != tenant_id:
            raise AppAuthError("sign-in link is not valid")
        return tenant_id, key, pending

    async def describe_exchange_code(self, code: str) -> str:
        """Who a code would sign in as (for the confirm page), without spending it."""
        tenant_id, _, pending = await self._pending_code(code)
        if pending.expires_at <= utc_now():
            raise AppAuthError("sign-in link has expired")
        device = await self._load(tenant_id, pending.device_id)
        if device is None or device.revoked or device.user_id != pending.user_id:
            raise AppAuthError("this device has been signed out")
        return (await self._persistence.get_user(tenant_id, pending.user_id)).email

    async def redeem_exchange_code(self, code: str) -> tuple[str, AppSessionRecord]:
        """Spend a code: mint a page session on the code's device. Single use, 60 s."""
        tenant_id, key, pending = await self._pending_code(code)
        # Delete first: a second redemption, even a concurrent one, finds nothing.
        await self._persistence.delete_config(tenant_id, key)
        if pending.expires_at <= utc_now():
            raise AppAuthError("sign-in link has expired")
        device = await self._load(tenant_id, pending.device_id)
        if device is None or device.revoked or device.user_id != pending.user_id:
            raise AppAuthError("this device has been signed out")
        user = await self._persistence.get_user(tenant_id, pending.user_id)
        mailboxes = await self._persistence.list_mailboxes(tenant_id, user_id=user.id)
        token, session = await self._sessions.mint(
            tenant_id=tenant_id,
            user_id=user.id,
            email=user.email,
            mailbox_ids=[mailbox.id for mailbox in mailboxes],
            auth_source="device",
        )
        session = await self._bind(token, session, device)
        return token, session
