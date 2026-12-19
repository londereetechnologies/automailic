"""Web Push routes: a device subscribes so alerts reach it while the app is closed.

The service worker (web/static/app/sw.js) shows what arrives; the frontend subscribes from the
Attention view's notification switch (frontend/src/features/attention/DeviceNotifyToggle.tsx).
All routes need the caller's own session (an app token can't use them); a subscription records
who made it, and pushes follow that person's visibility (automailic/push/service.py).
"""

from __future__ import annotations

import os

from fastapi import Header, HTTPException, Request

from automailic.events import get_event_bus
from automailic.push.service import PushDispatcher, PushService, subscription_id
from automailic.push.webpush import WebPushError

PUSH_CONTACT_ENV = "AUTOMAILIC_PUSH_CONTACT"


def register(app, deps):
    service = PushService(
        deps.async_persistence,
        contact=os.environ.get(PUSH_CONTACT_ENV) or None,
        # Skip (and forget) subscriptions whose device has signed out or whose sessions expired.
        device_is_live=deps.device_service.is_live,
    )

    async def tenant_ids() -> list[str]:
        return [tenant.id for tenant in await deps.async_persistence.list_tenants()]

    dispatcher = PushDispatcher(service, get_event_bus, tenant_ids)
    # Started and stopped by the app lifespan (api/app.py).
    app.state.push_service = service
    app.state.push_dispatcher = dispatcher

    def _caller(request: Request) -> str | None:
        """The signed-in user, or None on the trusted local host (no session)."""
        session = getattr(request.state, "session_record", None)
        return None if session is None else session.user_id

    def _device_id(request: Request) -> str | None:
        """The remembered device this request comes from (device sessions); None for a plain
        12 h web session, which leaves the subscription unlinked."""
        session = getattr(request.state, "session_record", None)
        return getattr(session, "device_id", None) if session is not None else None

    def _origin(request: Request) -> str:
        origin = request.headers.get("origin")
        if origin:
            return origin
        return str(request.base_url).rstrip("/")

    async def _body(request: Request) -> dict:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="expected a JSON object")
        return body

    async def _own(request: Request, tenant: str, endpoint: object):
        if not isinstance(endpoint, str) or not endpoint:
            raise HTTPException(status_code=400, detail="endpoint is required")
        subscription = await service.get(tenant, subscription_id(endpoint))
        user_id = _caller(request)
        if subscription is None or (user_id is not None and subscription.user_id != user_id):
            raise HTTPException(status_code=404, detail="no such subscription for this session")
        return subscription

    @app.get("/api/push/key")
    async def push_key(request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")) -> dict[str, str]:
        tenant = await deps.get_tenant_id(request, tenant_id)
        return {"public_key": (await service.vapid_key(tenant)).public_key()}

    @app.get("/api/push/subscriptions")
    async def list_push_subscriptions(
        request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")
    ) -> dict[str, list]:
        tenant = await deps.get_tenant_id(request, tenant_id)
        user_id = _caller(request)
        mine = [s.public() for s in await service.list(tenant) if user_id is None or s.user_id == user_id]
        return {"subscriptions": mine}

    @app.post("/api/push/subscriptions")
    async def add_push_subscription(
        request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")
    ) -> dict[str, object]:
        tenant = await deps.get_tenant_id(request, tenant_id)
        body = await _body(request)
        keys = body.get("keys") if isinstance(body.get("keys"), dict) else {}
        endpoint, p256dh, auth = body.get("endpoint"), keys.get("p256dh"), keys.get("auth")
        if not all(isinstance(v, str) and v for v in (endpoint, p256dh, auth)):
            raise HTTPException(status_code=400, detail="endpoint, keys.p256dh and keys.auth are required")
        label = body.get("label") if isinstance(body.get("label"), str) else ""
        user_id = _caller(request)
        try:
            subscription = await service.subscribe(
                tenant,
                endpoint=endpoint,
                p256dh=p256dh,
                auth=auth,
                user_id=user_id,
                label=label,
                origin=_origin(request),
                device_id=_device_id(request),
            )
        except WebPushError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        dispatcher.watch(tenant)
        return {"subscription": subscription.public()}

    @app.post("/api/push/subscriptions/remove")
    async def remove_push_subscription(
        request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")
    ) -> dict[str, bool]:
        tenant = await deps.get_tenant_id(request, tenant_id)
        body = await _body(request)
        subscription = await _own(request, tenant, body.get("endpoint"))
        return {"removed": await service.remove(tenant, subscription.id)}

    @app.post("/api/push/test")
    async def test_push(request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")) -> dict[str, str]:
        """Send a test notification to the caller's own device."""
        tenant = await deps.get_tenant_id(request, tenant_id)
        body = await _body(request)
        subscription = await _own(request, tenant, body.get("endpoint"))
        result = await service.send(
            subscription,
            {
                "title": "Notifications work",
                "body": "You'll get a notification here when something needs you.",
                "tag": "automailic-test",
                "url": f"/ui?tenantId={tenant}",
            },
        )
        return {"result": result}
