"""Web Push delivery: this server's VAPID key, device subscriptions, and the dispatcher that
turns alerts into pushes.

* **Keys.** One VAPID key pair per tenant, made on first use. The private half lives under a
  ``.secret.`` config key, so the vault encrypts it at rest (security.classification).
* **Subscriptions.** One per device and browser, stored under ``push.secret.subscription.<id>``
  (the endpoint and auth secret are credentials for that device's notifications). Each records
  who subscribed, so a push only goes where that person could see the alert in the app.
* **Dispatch.** The dispatcher listens on each tenant's alert topic. An alert that needs someone,
  and is new or seen again since its last push, goes to every subscription whose user may see
  it. A push service answering 404/410 means the device unsubscribed: its record is removed.

The payload is encrypted to the device (RFC 8291), so the push service relays only ciphertext.
What the notification says is the alert's title and reason, the same text the in-app list shows.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from automailic.alerts import tenant_alert_topic
from automailic.alerts.models import AlertRecord, AlertState
from automailic.domain import utc_now
from automailic.persistence.base import PersistenceNotFoundError
from automailic.push.webpush import VapidKey, WebPushError, check_endpoint, encrypt, topic_for
from automailic.visibility import access_for_user, system_owner_id

logger = logging.getLogger(__name__)

VAPID_KEY = "push.secret.vapid"
# Device sessions (automailic/devices.py) keep each remembered device at ``device.<id>``.
DEVICE_KEY_PREFIX = "device."
SUBSCRIPTION_PREFIX = "push.secret.subscription."
PUSH_TTL_SECONDS = 24 * 3600
SEND_TIMEOUT_SECONDS = 10.0
MAX_SUBSCRIPTIONS_PER_USER = 20


@dataclass
class Subscription:
    id: str
    tenant_id: str
    endpoint: str
    p256dh: str
    auth: str
    # None: subscribed from the trusted local host with no session (the operator).
    user_id: str | None
    label: str
    # The page's origin when it subscribed: the VAPID contact (``sub``) unless one is configured.
    origin: str
    created_at: str
    # Set by device sessions when they land, so revoking a device also stops its pushes.
    device_id: str | None = None

    def to_config(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "endpoint": self.endpoint,
            "keys": {"p256dh": self.p256dh, "auth": self.auth},
            "user_id": self.user_id,
            "label": self.label,
            "origin": self.origin,
            "created_at": self.created_at,
            "device_id": self.device_id,
        }

    @classmethod
    def from_config(cls, tenant_id: str, value: dict[str, Any]) -> Subscription:
        keys = value.get("keys") or {}
        return cls(
            id=str(value["id"]),
            tenant_id=tenant_id,
            endpoint=str(value["endpoint"]),
            p256dh=str(keys["p256dh"]),
            auth=str(keys["auth"]),
            user_id=value.get("user_id"),
            label=str(value.get("label") or ""),
            origin=str(value.get("origin") or ""),
            created_at=str(value.get("created_at") or ""),
            device_id=value.get("device_id"),
        )

    def public(self) -> dict[str, Any]:
        """What the API returns: never the keys or the full endpoint."""
        return {"id": self.id, "label": self.label, "created_at": self.created_at, "device_id": self.device_id}


def subscription_id(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:24]


def alert_url(record: AlertRecord) -> str:
    """The page a tap opens (the same shape as the frontend's ``alertUrl``)."""
    params = {"tenantId": record.tenant_id}
    if record.source.conversation_id:
        params["conversation"] = record.source.conversation_id
    return f"/ui?{urlencode(params)}"


def alert_payload(record: AlertRecord) -> dict[str, str]:
    repeats = f" ({record.count})" if record.count > 1 else ""
    return {
        "title": f"{record.title}{repeats}",
        "body": record.reason or "",
        "tag": record.dedup_key or record.id,
        "url": alert_url(record),
    }


def is_pushable(record: AlertRecord, now: datetime | None = None) -> bool:
    """An alert worth waking a device for: it needs someone, is open and unclaimed, and isn't
    snoozed."""
    if not record.needs_you() or record.state is not AlertState.RAISED:
        return False
    if record.snoozed_until is not None and record.snoozed_until > (now or utc_now()):
        return False
    return True


class PushService:
    def __init__(
        self,
        persistence,
        *,
        contact: str | None = None,
        client: httpx.AsyncClient | None = None,
        device_is_live=None,
    ) -> None:
        self._persistence = persistence
        # ``async (tenant_id, device_id) -> bool``. With device sessions merged, pass
        # ``DeviceService.is_live``, which also catches devices whose sessions merely expired.
        # Until then: the device record exists and isn't revoked.
        self._device_is_live = device_is_live or self._device_record_live
        self._contact = contact
        self._client = client
        self._keys: dict[str, VapidKey] = {}
        self._key_lock = asyncio.Lock()

    # --- keys ------------------------------------------------------------------------------

    async def vapid_key(self, tenant_id: str) -> VapidKey:
        if tenant_id in self._keys:
            return self._keys[tenant_id]
        async with self._key_lock:
            if tenant_id in self._keys:
                return self._keys[tenant_id]
            stored = await self._persistence.get_config(tenant_id, VAPID_KEY)
            if isinstance(stored, dict) and stored.get("private"):
                key = VapidKey.from_private_value(str(stored["private"]))
            else:
                key = VapidKey.generate()
                await self._persistence.set_config(
                    tenant_id, VAPID_KEY, {"private": key.private_value(), "created_at": utc_now().isoformat()}
                )
            self._keys[tenant_id] = key
            return key

    # --- subscriptions ---------------------------------------------------------------------

    async def subscribe(
        self,
        tenant_id: str,
        *,
        endpoint: str,
        p256dh: str,
        auth: str,
        user_id: str | None,
        label: str,
        origin: str,
        device_id: str | None = None,
    ) -> Subscription:
        check_endpoint(endpoint)
        # Validate the keys now: a bad subscription fails here, not on every later alert.
        encrypt(b"check", p256dh, auth)
        existing = [s for s in await self.list(tenant_id) if s.user_id == user_id]
        sub_id = subscription_id(endpoint)
        if sub_id not in {s.id for s in existing} and len(existing) >= MAX_SUBSCRIPTIONS_PER_USER:
            raise WebPushError("too many devices subscribed for this user; remove one first")
        subscription = Subscription(
            id=sub_id,
            tenant_id=tenant_id,
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
            user_id=user_id,
            label=label[:80],
            origin=origin,
            created_at=utc_now().isoformat(),
            device_id=device_id,
        )
        await self._persistence.set_config(tenant_id, SUBSCRIPTION_PREFIX + sub_id, subscription.to_config())
        return subscription

    async def get(self, tenant_id: str, sub_id: str) -> Subscription | None:
        value = await self._persistence.get_config(tenant_id, SUBSCRIPTION_PREFIX + sub_id)
        return Subscription.from_config(tenant_id, value) if isinstance(value, dict) else None

    async def list(self, tenant_id: str) -> list[Subscription]:
        subscriptions: list[Subscription] = []
        for key in await self._persistence.list_config_keys(tenant_id, prefix=SUBSCRIPTION_PREFIX):
            value = await self._persistence.get_config(tenant_id, key)
            if isinstance(value, dict):
                try:
                    subscriptions.append(Subscription.from_config(tenant_id, value))
                except (KeyError, TypeError):
                    logger.warning("push: skipping an unreadable subscription", extra={"component": "push"})
        return subscriptions

    async def remove(self, tenant_id: str, sub_id: str) -> bool:
        return await self._persistence.delete_config(tenant_id, SUBSCRIPTION_PREFIX + sub_id)

    async def remove_for_device(self, tenant_id: str, device_id: str) -> int:
        """Forget every subscription made from one device: called when the device signs out or
        is revoked (DeviceService.revoke). Returns how many were removed."""
        removed = 0
        for subscription in await self.list(tenant_id):
            if subscription.device_id == device_id and await self.remove(tenant_id, subscription.id):
                removed += 1
        return removed

    async def _device_record_live(self, tenant_id: str, device_id: str) -> bool:
        record = await self._persistence.get_config(tenant_id, DEVICE_KEY_PREFIX + device_id)
        return isinstance(record, dict) and not record.get("revoked")

    async def _device_signed_out(self, subscription: Subscription, cache: dict[str, bool]) -> bool:
        """True when the subscription's device is no longer signed in. That catches a sign-out
        the revoke hook missed, and a device whose sessions expired. ``cache`` holds one answer
        per device for the length of one send."""
        if not subscription.device_id:
            return False  # a plain browser tab (12 h web session): not linked to a device
        if subscription.device_id not in cache:
            cache[subscription.device_id] = await self._device_is_live(subscription.tenant_id, subscription.device_id)
        return not cache[subscription.device_id]

    # --- sending ---------------------------------------------------------------------------

    def _subject(self, subscription: Subscription) -> str:
        if self._contact:
            return self._contact
        if subscription.origin.startswith("https://"):
            return subscription.origin
        # Local development over plain http: Apple's push service takes only mailto: or https:,
        # and FCM answers a contact at a reserved name (".invalid") with a misleading 410, which
        # would delete a good subscription. Hosted cells set AUTOMAILIC_PUSH_CONTACT or serve https.
        return "mailto:push@localhost"

    async def send(
        self, subscription: Subscription, payload: dict[str, str], *, urgency: str = "normal", topic: str | None = None
    ) -> str:
        """Send one push. Returns "sent", "gone" (the subscription was removed) or "failed"."""
        key = await self.vapid_key(subscription.tenant_id)
        body = encrypt(json.dumps(payload).encode("utf-8"), subscription.p256dh, subscription.auth)
        headers = {
            "Authorization": key.authorization(subscription.endpoint, self._subject(subscription)),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(PUSH_TTL_SECONDS),
            "Urgency": urgency,
        }
        if topic:
            headers["Topic"] = topic
        client = self._client or httpx.AsyncClient(timeout=SEND_TIMEOUT_SECONDS, follow_redirects=False)
        try:
            response = await client.post(check_endpoint(subscription.endpoint), content=body, headers=headers)
        except (httpx.HTTPError, WebPushError) as exc:
            logger.warning(
                "push: send failed",
                extra={"component": "push", "outcome": "failed", "error_type": type(exc).__name__},
            )
            return "failed"
        finally:
            if self._client is None:
                await client.aclose()
        if response.status_code in (404, 410):
            await self.remove(subscription.tenant_id, subscription.id)
            logger.info("push: subscription gone", extra={"component": "push", "outcome": "gone", "status_code": response.status_code})
            return "gone"
        if response.status_code >= 400:
            logger.warning("push: rejected", extra={"component": "push", "outcome": "failed", "status_code": response.status_code})
            return "failed"
        return "sent"

    # --- who may see an alert --------------------------------------------------------------

    async def _can_see(self, subscription: Subscription, record: AlertRecord) -> bool:
        """Mirror of the alert list's visibility (api/routes/alerts.py ``_visible_alerts``), from
        live data only: a user who has been removed, or lost a role, stops getting pushes."""
        tenant = subscription.tenant_id
        user_id = subscription.user_id
        if user_id is not None:
            try:
                await self._persistence.get_user(tenant, user_id)
            except PersistenceNotFoundError:
                return False
        if record.audience.kind == "user":
            owner = user_id or await system_owner_id(self._persistence, tenant)
            refs: set[str] = {owner} if owner else set()
            if owner:
                try:
                    email = (await self._persistence.get_user(tenant, owner)).email
                except PersistenceNotFoundError:
                    email = None
                if email:
                    refs.add(email)
            return record.audience.ref in refs
        if user_id is None:
            return True  # the trusted local host sees everything, as in the app
        access = await access_for_user(self._persistence, tenant, user_id)
        if access.unrestricted:
            return True
        if not record.source.conversation_id:
            return False  # a tenant-wide alert is for admins and the operator only
        try:
            conversation = await self._persistence.get_conversation(tenant, record.source.conversation_id)
        except PersistenceNotFoundError:
            return False
        return await access.can_see(conversation)

    async def deliver(self, record: AlertRecord) -> int:
        """Push one alert to every subscription that may see it. Returns how many were sent."""
        payload = alert_payload(record)
        urgency = "high" if record.severity.value == "critical" else "normal"
        topic = topic_for(f"{record.tenant_id}:{payload['tag']}")
        sent = 0
        live: dict[str, bool] = {}
        for subscription in await self.list(record.tenant_id):
            try:
                if await self._device_signed_out(subscription, live):
                    await self.remove(subscription.tenant_id, subscription.id)
                    continue
                if not await self._can_see(subscription, record):
                    continue
            except Exception:  # noqa: BLE001 — one bad subscription must not stop the rest
                logger.exception("push: visibility check failed", extra={"component": "push"})
                continue
            if await self.send(subscription, payload, urgency=urgency, topic=topic) == "sent":
                sent += 1
        return sent


class PushDispatcher:
    """Listens on each tenant's alert topic and pushes alerts worth a notification."""

    def __init__(self, service: PushService, bus_provider, list_tenant_ids) -> None:
        self._service = service
        self._bus_provider = bus_provider
        self._list_tenant_ids = list_tenant_ids
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # Last count pushed per alert, so a re-publish of the same occurrence (seen, claimed,
        # an edit) never pushes twice; a re-fire (count up) does.
        self._pushed: dict[tuple[str, str], int] = {}

    async def start(self) -> None:
        for tenant_id in await self._list_tenant_ids():
            self.watch(tenant_id)

    def watch(self, tenant_id: str) -> None:
        task = self._tasks.get(tenant_id)
        if task is None or task.done():
            self._tasks[tenant_id] = asyncio.create_task(self._run(tenant_id), name=f"push-dispatch-{tenant_id}")

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def should_push(self, record: AlertRecord) -> bool:
        key = (record.tenant_id, record.id)
        if record.is_terminal:
            self._pushed.pop(key, None)
            return False
        if not is_pushable(record):
            return False
        if record.count <= self._pushed.get(key, 0):
            return False
        self._pushed[key] = record.count
        return True

    async def _run(self, tenant_id: str) -> None:
        bus = self._bus_provider()
        topic = tenant_alert_topic(tenant_id)
        queue = bus.subscribe_topic(topic)
        try:
            while True:
                record = await queue.get()
                if not isinstance(record, AlertRecord) or not self.should_push(record):
                    continue
                try:
                    sent = await self._service.deliver(record)
                except Exception:  # noqa: BLE001 — the loop must outlive one bad alert
                    logger.exception("push: delivery failed", extra={"component": "push"})
                    continue
                if sent:
                    logger.info("push: delivered", extra={"component": "push", "count": sent})
        finally:
            bus.unsubscribe_topic(topic, queue)
