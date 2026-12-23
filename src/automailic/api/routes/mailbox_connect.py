"""HTTP routes for connecting a mailbox by signing in to it (automailic.mailbox_connect).

- ``GET  /api/mailbox-connect`` → what the caller may connect: ``{providers, used, allowance,
  can_set_allowance, suggested}``.
- ``POST /api/mailbox-connect/start`` ``{provider, login_hint?}`` → ``{authorization_url}``.
- ``PUT  /api/mailbox-connect/allowance`` ``{allowance, user_id?}``: a workspace manager (the
  host) decides how many mailboxes a person may connect.
- ``GET  /auth/mailbox/callback``: the provider's redirect. Goes back to ``/ui`` with
  ``mailbox=<id>`` or ``mailbox_error=<message>``.
"""

from __future__ import annotations

import logging
from urllib.parse import urlencode

from fastapi import Header, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from automailic.api._helpers import _public_origin
from automailic.api.visibility import ConversationVisibility
from automailic.mailbox_connect import CALLBACK_PATH, MAX_ALLOWANCE, MailboxAllowanceError, MailboxConnectError
from automailic.visibility import is_workspace_manager

logger = logging.getLogger(__name__)


class ConnectStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    login_hint: str | None = Field(default=None, max_length=320)


class AllowanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowance: int = Field(ge=0, le=MAX_ALLOWANCE)
    user_id: str | None = None


class _CallbackQueryRedactor(logging.Filter):
    """Keep the authorization code and state out of uvicorn's access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and args[2].startswith(CALLBACK_PATH + "?"):
            record.args = (*args[:2], CALLBACK_PATH + "?<redacted>", *args[3:])
        return True


def register(app, deps):
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, _CallbackQueryRedactor) for item in access_log.filters):
        access_log.addFilter(_CallbackQueryRedactor())
    visibility = ConversationVisibility(deps)
    service = deps.mailbox_connect_service

    async def _caller(request: Request, tenant: str) -> str:
        """The signed-in person, or the workspace owner on the trusted host. Never an app token."""
        session = getattr(request.state, "session_record", None)
        if session is None:
            return await deps._acting_user_id(tenant)
        if session.app_id:
            raise HTTPException(status_code=403, detail="an app token can't connect a mailbox")
        return session.user_id

    async def _status(request: Request, tenant: str, user_id: str) -> dict[str, object]:
        session = getattr(request.state, "session_record", None)
        source = session.auth_source if session is not None else None
        return {
            "providers": service.providers,
            "used": await service.allowance.used(tenant, user_id),
            "allowance": await service.allowance.limit(tenant, user_id),
            "can_set_allowance": session is None
            or await is_workspace_manager(deps.async_persistence, tenant, user_id),
            # The login the person just used: the natural first mailbox to connect.
            "suggested": {"provider": source, "login_hint": session.email}
            if session is not None and source in service.providers
            else None,
        }

    @app.get("/api/mailbox-connect")
    async def connect_status(
        request: Request, tenant_id: str = Header(default=None, alias="X-Tenant-Id")
    ) -> dict[str, object]:
        tenant = await deps.get_tenant_id(request, tenant_id)
        return await _status(request, tenant, await _caller(request, tenant))

    @app.post("/api/mailbox-connect/start")
    async def connect_start(
        payload: ConnectStartRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        tenant = await deps.get_tenant_id(request, tenant_id)
        user_id = await _caller(request, tenant)
        try:
            url = await service.start(
                tenant, user_id, payload.provider, origin=_public_origin(request), login_hint=payload.login_hint
            )
        except MailboxAllowanceError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except MailboxConnectError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"authorization_url": url}

    @app.put("/api/mailbox-connect/allowance")
    async def set_allowance(
        payload: AllowanceRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        tenant = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_workspace_manager(request, tenant)
        user_id = payload.user_id or await _caller(request, tenant)
        await service.allowance.set_limit(tenant, user_id, payload.allowance)
        return {
            "user_id": user_id,
            "used": await service.allowance.used(tenant, user_id),
            "allowance": await service.allowance.limit(tenant, user_id),
        }

    @app.get(CALLBACK_PATH)
    async def connect_callback(
        request: Request, state: str = "", code: str | None = None, error: str | None = None
    ) -> RedirectResponse:
        session = getattr(request.state, "session_record", None)
        result: dict[str, str]
        tenant = session.tenant_id if session is not None else state.partition(".")[0]
        if session is None and deps.resolved_settings.require_session or (session is not None and session.app_id):
            result = {"mailbox_error": "your session ended: sign in and connect the mailbox again"}
        else:
            try:
                mailbox = await service.finish(
                    state=state,
                    code=code,
                    error=error,
                    session_user=(session.tenant_id, session.user_id) if session is not None else None,
                )
                result = {"tenantId": mailbox.tenant_id, "mailbox": mailbox.id}
            except MailboxConnectError as exc:
                result = {"tenantId": tenant, "mailbox_error": str(exc)}
            except Exception:  # noqa: BLE001 - the person gets a page, the log gets the cause
                logger.exception("mailbox-connect: callback failed")
                result = {"tenantId": tenant, "mailbox_error": "something went wrong connecting the mailbox: try again"}
        response = RedirectResponse("/ui?" + urlencode({k: v for k, v in result.items() if v}), status_code=303)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
