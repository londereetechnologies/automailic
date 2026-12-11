"""HTTP routes for the watches surface (split out of api/app.py)."""

from __future__ import annotations

import logging

from automailic.api.models import WatchCreateRequest
from automailic.domain import RuleScope, RuleScopeKind
from automailic.events import generate_event_id
from automailic.rules import RuleDefinition, RuleEffects, RuleMatchConditions
from datetime import datetime
from fastapi import HTTPException, Header, Request

logger = logging.getLogger(__name__)


def register(app, deps):
    @app.post("/api/watches")
    async def create_watch(
        payload: WatchCreateRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        if deps.runtime.rules_engine is None:
            raise HTTPException(status_code=503, detail="rules engine not configured")
        user_id = await deps._acting_user_id(resolved_tenant_id)

        subject = payload.subject or payload.about
        match_kwargs: dict[str, object] = {}
        if payload.sender:
            match_kwargs["sender"] = payload.sender
        if payload.sender_domain:
            match_kwargs["sender_domain"] = payload.sender_domain
        if subject:
            match_kwargs["subject"] = subject
        if not match_kwargs:
            raise HTTPException(status_code=400, detail="a watch needs a sender, domain, or subject")

        target = (
            payload.label
            or payload.sender
            or payload.sender_domain
            or subject
            or "your watch"
        )
        title = f"Watch matched: {target}"
        # The notify/escalate spec carries the user audience so the alert is personal.
        spec = {"message": title, "user": user_id}
        if payload.mode == "every":
            effects = RuleEffects(escalate={"severity": "warning", **spec})
            one_shot = False
        else:
            effects = RuleEffects(notify=[spec])
            one_shot = True

        expires_at = None
        if payload.until:
            try:
                expires_at = datetime.fromisoformat(payload.until)
            except ValueError:
                raise HTTPException(status_code=400, detail="'until' must be ISO-8601")

        rule = RuleDefinition(
            id=f"watch_{generate_event_id()}",
            tenant_id=resolved_tenant_id,
            name=payload.label or title,
            scope=RuleScope.user(user_id),
            match=RuleMatchConditions(**match_kwargs),
            effects=effects,
            one_shot=one_shot,
            expires_at=expires_at,
            created_by=user_id,
            # Ownership travels in the step's meta: the program file carries no author field.
            tags=["watch", f"user:{user_id}"],
        )
        try:
            created = await deps.runtime.rules_engine.create_rule(rule, unique_name=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"watch": deps._watch_summary(created)}

    @app.get("/api/watches")
    async def list_watches(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        if deps.runtime.rules_engine is None:
            return {"watches": []}
        user_id = await deps._acting_user_id(resolved_tenant_id)
        rules = await deps.runtime.rules_engine.list_rules_in_scope(
            resolved_tenant_id, user_id=user_id, enabled_only=True
        )
        watches = [
            deps._watch_summary(rule)
            for rule in rules
            if rule.scope.kind == RuleScopeKind.MAILBOX
            and "watch" in rule.tags
            and f"user:{user_id}" in rule.tags
            and rule.in_force()
        ]
        return {"watches": watches}

    @app.delete("/api/watches/{watch_id}")
    async def delete_watch(
        watch_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        if deps.runtime.rules_engine is None:
            raise HTTPException(status_code=503, detail="rules engine not configured")
        # Only a watch, and only the caller's own: this route must not become a back door
        # for deleting arbitrary rules (org-wide steps, other users' watches), which the
        # /api/rules route guards with visibility + program-writer checks.
        session = getattr(request.state, "session_record", None)
        user_id = session.user_id if session is not None else await deps._acting_user_id(resolved_tenant_id)
        try:
            rule = await deps.runtime.rules_engine.get_rule(resolved_tenant_id, watch_id)
        except Exception:  # noqa: BLE001 - unknown id (backend-specific not-found)
            rule = None
        if rule is None or "watch" not in rule.tags or f"user:{user_id}" not in rule.tags:
            raise HTTPException(status_code=404, detail="watch not found")
        deleted = await deps.runtime.rules_engine.delete_rule(resolved_tenant_id, watch_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="watch not found")
        return {"deleted": True}
