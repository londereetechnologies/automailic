"""HTTP routes for the alerts surface (split out of api/app.py)."""

from __future__ import annotations

import logging
import asyncio
import json

from automailic.alerts import tenant_alert_topic
from automailic.api.visibility import ConversationVisibility  # Domain 14 — alert visibility
from automailic.persistence.base import PersistenceNotFoundError  # personal alerts: caller's email
from automailic.visibility import system_owner_id  # personal alerts: the trusted host is the operator
from automailic.events import get_event_bus
from datetime import datetime
from fastapi import HTTPException, Header, Query, Request
from fastapi.responses import StreamingResponse

logger = logging.getLogger(__name__)


def register(app, deps):
    # --- Domain 14: an alert shows to whoever may see its source conversation
    # (automailic/api/visibility.py); a tenant-wide alert (no conversation) only to an
    # org_admin or the trusted operator host. Badges count what the caller can see.
    # A personal alert (audience kind "user", e.g. a per-user MCP sign-in or a watch) shows to
    # that person only — never to admins (docs/alerts-and-visibility.md §18).
    visibility = ConversationVisibility(deps)

    async def _caller_refs(request: Request, tenant: str) -> set[str]:
        """Who the caller is, for alerts addressed to one person: the session's user (id and
        email); on the trusted host (no session), the operator — the system mailbox's owner.
        Cached on the request, so a stream resolves it once per connection."""
        cached = getattr(request.state, "alert_caller_refs", None)
        if isinstance(cached, set):
            return cached
        session = getattr(request.state, "session_record", None)
        user_id = session.user_id if session is not None else await system_owner_id(deps.async_persistence, tenant)
        refs: set[str] = set()
        if user_id:
            refs.add(user_id)
            email = getattr(session, "email", None) if session is not None else None
            if not email:
                try:
                    email = (await deps.async_persistence.get_user(tenant, user_id)).email
                except PersistenceNotFoundError:
                    email = None
            if email:
                refs.add(email)
        request.state.alert_caller_refs = refs
        return refs

    async def _visible_alerts(request: Request, tenant: str, records):
        records = list(records)
        access = await visibility.access(request, tenant)
        visible_ids: set[str] | None = None
        if not access.unrestricted:
            ids = {
                record.source.conversation_id
                for record in records
                if record.audience.kind != "user" and record.source.conversation_id
            }
            visible_ids = await visibility.visible_conversation_ids(request, tenant, ids)
        refs: set[str] | None = None
        visible = []
        for record in records:
            if record.audience.kind == "user":
                if refs is None:
                    refs = await _caller_refs(request, tenant)
                if record.audience.ref in refs:
                    visible.append(record)
            elif visible_ids is None or record.source.conversation_id in visible_ids:
                visible.append(record)
        return visible

    async def _badge(request: Request, tenant: str) -> int:
        return len(await _visible_alerts(request, tenant, deps.alert_store.list(tenant, needs_you_only=True)))
    # --- end Domain 14

    # --- approval queue (Wave 2): keep approval alerts live for everyone on the stream. New
    # requests (the agent asking) and decisions made anywhere (the thread, another user, the
    # Claude Code bridge, a draft sent by hand) reach every open Attention view within a tick,
    # even while an approve call is still running the resumed agent turn
    # (docs/alerts-and-visibility.md §18). ---
    APPROVAL_TICK_SECONDS = 2.0
    APPROVAL_WINDOW = 50  # the most recently active conversations re-checked each tick
    approval_watch: dict[str, dict] = {}

    async def _refresh_approval_alerts(tenant: str) -> None:
        """Re-project approvals in the conversations whose activity changed since the last look
        — once per tick per tenant, however many streams are open. Reads the newest
        APPROVAL_WINDOW conversations; when every one of them changed, falls back to the full
        reconcile (more may have changed than were read)."""
        state = approval_watch.setdefault(tenant, {"at": 0.0, "seen": None, "lock": asyncio.Lock()})
        now = asyncio.get_running_loop().time()
        if state["lock"].locked() or now - state["at"] < APPROVAL_TICK_SECONDS:
            return
        async with state["lock"]:
            state["at"] = now
            recent = await deps.async_persistence.list_conversations(tenant, limit=APPROVAL_WINDOW)
            seen, state["seen"] = state["seen"], {row.id: row.last_activity_at for row in recent}
            if seen is None:
                return  # first look: the stream's cold load has just run the full reconcile
            changed = [row.id for row in recent if seen.get(row.id) != row.last_activity_at]
            if not changed:
                return
            if len(recent) == APPROVAL_WINDOW and len(changed) == len(recent):
                await deps._reconcile_approval_alerts(tenant)
            else:
                await deps._reconcile_approval_alerts(tenant, conversation_ids=changed)

    async def _tick_approvals(tenant: str) -> None:
        try:
            await _refresh_approval_alerts(tenant)
        except Exception:  # noqa: BLE001 — a failed refresh must never end the stream
            logger.warning("approval queue: live approval refresh failed", exc_info=True)
    # --- end approval queue

    @app.get("/api/alerts")
    async def list_alerts(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        needs_you: bool = Query(default=False),
        include_resolved: bool = Query(default=False),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await deps._reconcile_approval_alerts(resolved_tenant_id)
        alerts = deps.alert_store.list(
            resolved_tenant_id,
            include_terminal=include_resolved,
            needs_you_only=needs_you,
        )
        alerts = await _visible_alerts(request, resolved_tenant_id, alerts)
        return {
            "alerts": [a.model_dump(mode="json") for a in alerts],
            "badge": await _badge(request, resolved_tenant_id),
        }

    @app.get("/api/alerts/badge")
    async def alerts_badge(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await deps._reconcile_approval_alerts(resolved_tenant_id)
        return {"count": await _badge(request, resolved_tenant_id)}

    @app.post("/api/alerts/{alert_id}/{action}")
    async def alert_transition(
        alert_id: str,
        action: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        if action not in {"ack", "seen", "claim", "snooze", "resolve"}:
            raise HTTPException(status_code=400, detail=f"unknown alert action {action!r}")
        existing = deps.alert_store.get(resolved_tenant_id, alert_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="alert not found")
        if not await _visible_alerts(request, resolved_tenant_id, [existing]):  # Domain 14
            raise HTTPException(status_code=403, detail="alert is not accessible to this session")
        body: dict[str, object] = {}
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 — empty body is fine for most actions
            body = {}
        if action in {"ack", "seen"}:
            record = deps.alert_store.mark_seen(resolved_tenant_id, alert_id)
        elif action == "claim":
            # Domain 14: the claimer is the signed-in user; a body ``user_id`` is honoured
            # only on the trusted host (no session), as before.
            session = getattr(request.state, "session_record", None)
            claimer = session.user_id if session is not None else str(body.get("user_id", "operator"))
            record = deps.alert_store.claim(resolved_tenant_id, alert_id, claimer)
        elif action == "snooze":
            until_raw = str(body.get("until", "")) if body else ""
            try:
                until = datetime.fromisoformat(until_raw)
            except ValueError:
                raise HTTPException(status_code=400, detail="snooze requires ISO 'until'")
            record = deps.alert_store.snooze(resolved_tenant_id, alert_id, until)
        else:  # resolve
            record = deps.alert_store.resolve(resolved_tenant_id, alert_id)
        assert record is not None
        return {"alert": record.model_dump(mode="json")}

    @app.get("/api/alerts/stream")
    async def stream_alerts(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> StreamingResponse:
        """SSE stream of alerts for the caller (P0: the tenant-wide operator view).

        Cold-loads the current open alerts, then live-tails the tenant alert topic on the
        shared EventBus. Per-audience subscription (user + their roles) lands with the
        AudienceResolver (Domain 13 P4).
        """
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        event_bus = get_event_bus()
        topic = tenant_alert_topic(resolved_tenant_id)

        async def generate():  # type: ignore[return]
            queue = event_bus.subscribe_topic(topic)
            try:
                await deps._reconcile_approval_alerts(resolved_tenant_id)
                for record in await _visible_alerts(request, resolved_tenant_id, deps.alert_store.list(resolved_tenant_id)):
                    yield f"event: alert\ndata: {json.dumps(record.model_dump(mode='json'))}\n\n"
                clock = asyncio.get_running_loop()  # approval queue: tick + 15 s keep-alive cadence
                last_sent = clock.time()
                while True:
                    if await request.is_disconnected():
                        break
                    await _tick_approvals(resolved_tenant_id)  # approval queue: throttled per tenant
                    try:
                        record = await asyncio.wait_for(queue.get(), timeout=APPROVAL_TICK_SECONDS)
                    except asyncio.TimeoutError:
                        if clock.time() - last_sent >= 15.0:
                            last_sent = clock.time()
                            yield ": keep-alive\n\n"
                        continue
                    if not await _visible_alerts(request, resolved_tenant_id, [record]):  # Domain 14
                        continue
                    last_sent = clock.time()
                    yield f"event: alert\ndata: {json.dumps(record.model_dump(mode='json'))}\n\n"
            finally:
                event_bus.unsubscribe_topic(topic, queue)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
