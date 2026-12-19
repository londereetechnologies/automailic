"""HTTP routes for device sign-in (automailic/bridge/device_auth.py).

* ``POST /api/auth/device/start`` and ``POST /api/auth/device/token`` — for the client. Under
  ``/api/auth/``, so they need no session (the client has none yet); the rate limiter gives the
  token poll its own bucket, and the store itself answers ``slow_down`` to a client polling faster
  than its interval.
* ``GET/POST /device`` and ``POST /device/decide`` — for a person. Outside ``/api`` (an app token is
  refused there by the bridge gate), and in server mode they need a signed-in browser session. The
  approval binds the token to *that* session's tenant and user. On the trusted local host, as for
  the rest of the API, the operator needs no session.

Approving is the one step an attacker would most like to forge (approving *their* device with
*your* session), so both form posts carry a double-submit token in a ``SameSite=Strict`` cookie
scoped to ``/device``, and a cross-site ``Origin`` / ``Sec-Fetch-Site`` is refused outright.

Registered from ``api/routes/bridge.py`` (no edit to ``api/app.py``).
"""

from __future__ import annotations

import hmac
import logging
import secrets
from typing import Any
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from automailic.api.host_guard import hostname_of
from automailic.bridge.apps import TASK_AUTH_SOURCE, AppKind
from automailic.bridge.device_auth import (
    PAGE_HEADERS,
    DeviceAuthError,
    DeviceAuthStore,
    code_page,
    confirm_page,
    display_user_code,
    message_page,
)

logger = logging.getLogger(__name__)

CSRF_COOKIE = "ac_device_csrf"
MAX_FORM_BYTES = 8 * 1024


class DeviceStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_name: str = Field(min_length=1, max_length=200)
    client_kind: str = Field(default="cli", max_length=64)
    scopes: list[str] | None = Field(default=None, max_length=32)


class DeviceTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_code: str = Field(min_length=1, max_length=128)


def _oauth_error(code: str, message: str, status_code: int = 400) -> JSONResponse:
    # RFC 8628 §3.5 / RFC 6749 §5.2 shape, plus automailic's usual ``error`` object for humans.
    return JSONResponse(
        status_code=status_code,
        content={"error": code, "error_description": message},
        headers={"Cache-Control": "no-store"},
    )


def _page(body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status_code, headers=PAGE_HEADERS)


def _app_kind(client_kind: str) -> AppKind:
    return AppKind.CLAUDE_CODE if client_kind == "claude_code" else AppKind.GENERIC


def _secure_cookie(request: Request, settings: Any) -> bool:
    """The session cookie's rule (``_set_session_cookie``): HTTPS as uvicorn sees it, which honours
    ``X-Forwarded-Proto`` only from a trusted proxy, or the proxy-mode ``force_secure_cookies``.
    Never the raw forwarded header, which any client can send."""
    return request.url.scheme == "https" or bool(getattr(settings, "force_secure_cookies", False))


def _cross_site(request: Request) -> bool:
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        return True
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        return origin == "null"
    return hostname_of(origin.split("://", 1)[-1]) != hostname_of(request.headers.get("host"))


def register(app: Any, deps: Any, bridge: Any) -> None:
    store = DeviceAuthStore(deps.async_persistence)
    settings = deps.resolved_settings

    def _session(request: Request):
        return getattr(request.state, "session_record", None)

    # ------------------------------------------------------------------ client side (JSON)

    @app.post("/api/auth/device/start")
    async def device_start(payload: DeviceStartRequest, request: Request) -> JSONResponse:
        try:
            started = await store.start(
                client_name=payload.client_name,
                client_kind=payload.client_kind,
                scopes=payload.scopes,
                requester_ip=request.client.host if request.client else None,
            )
        except DeviceAuthError as exc:
            return _oauth_error(exc.code, exc.message, 429 if exc.code == "slow_down" else 400)
        base = str(request.base_url).rstrip("/")
        return JSONResponse(
            {
                "device_code": started.device_code,
                "user_code": display_user_code(started.user_code),
                "verification_uri": f"{base}/device",
                "expires_in": started.expires_in,
                "interval": started.interval,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/auth/device/token")
    async def device_token(payload: DeviceTokenRequest) -> JSONResponse:
        try:
            record = await store.poll(payload.device_code)
        except DeviceAuthError as exc:
            return _oauth_error(exc.code, exc.message)
        try:
            app_reg, token = await bridge.apps.register(
                record["tenant_id"],
                name=record["client_name"],
                created_by=record["user_id"],
                kind=_app_kind(record.get("client_kind") or ""),
                scopes=record["granted_scopes"],
                # A remote client is never something this server launches.
                spawn={"enabled": False},
                client_kind=record.get("client_kind"),
            )
        except ValueError as exc:
            return _oauth_error("invalid_scope", str(exc))
        logger.info(
            "device sign-in: registered app %s for user %s in tenant %s", app_reg.id, record["user_id"], record["tenant_id"]
        )
        return JSONResponse(
            {
                "access_token": token,
                "token_type": "bearer",
                "expires_at": app_reg.token_expires_at.isoformat() if app_reg.token_expires_at else None,
                "scope": " ".join(app_reg.scopes),
                "app": app_reg.public_dict(),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/bridge/whoami/revoke")
    async def bridge_self_revoke(request: Request) -> JSONResponse:
        """Sign this client out: the app token revokes its own registration, so the token (and any
        worker token it spawned) dies at once. ``automailic remote logout`` calls it."""
        record = _session(request)
        if record is None or not record.app_id:
            return JSONResponse(status_code=401, content={"error": {"code": "unauthenticated", "message": "needs an app token"}})
        if record.auth_source == TASK_AUTH_SOURCE:
            return JSONResponse(
                status_code=403,
                content={"error": {"code": "insufficient_scope", "message": "a task token can't sign its app out"}},
            )
        app_reg = await bridge.apps.revoke(record.tenant_id, record.app_id)
        logger.info("device sign-in: app %s signed itself out in tenant %s", app_reg.id, record.tenant_id)
        return JSONResponse({"app": app_reg.public_dict()})

    # ------------------------------------------------------------------ person side (pages)

    def _needs_sign_in(request: Request) -> HTMLResponse | None:
        session = _session(request)
        if session is not None and session.app_id:
            return _page(message_page("Not for apps", "Only a person can approve a device."), 403)
        if settings.require_session and session is None:
            return _page(
                message_page(
                    "Sign in first",
                    "Open automailic in this browser and sign in, then open this page again.",
                ),
                401,
            )
        return None

    def _with_csrf(request: Request, render) -> HTMLResponse:  # type: ignore[no-untyped-def]
        csrf = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(24)
        response = _page(render(csrf))
        response.set_cookie(
            CSRF_COOKIE, csrf, max_age=1800, path="/device", httponly=True, samesite="strict", secure=_secure_cookie(request, settings)
        )
        return response

    async def _form(request: Request) -> dict[str, list[str]] | HTMLResponse:
        if _cross_site(request):
            return _page(message_page("Blocked", "This form can only be sent from automailic itself."), 403)
        body = await request.body()
        if len(body) > MAX_FORM_BYTES:
            return _page(message_page("Too long", "That form is too large."), 413)
        fields = parse_qs(body.decode("utf-8", errors="replace"), max_num_fields=32)
        sent = (fields.get("csrf") or [""])[0]
        cookie = request.cookies.get(CSRF_COOKIE) or ""
        if not sent or not cookie or not hmac.compare_digest(sent, cookie):
            return _page(message_page("Page expired", "Open /device again and retype the code."), 403)
        return fields

    async def _approver(request: Request) -> tuple[str, str, str]:
        """``(tenant_id, user_id, label)`` of the person approving (session-pinned)."""
        tenant_id = await deps.get_tenant_id(request, None)
        session = _session(request)
        if session is not None:
            return tenant_id, session.user_id, session.email or session.user_id
        user_id = await deps._acting_user_id(tenant_id)
        return tenant_id, user_id, "the workspace owner on this computer"

    @app.get("/device", response_model=None)
    async def device_page(request: Request) -> Any:
        return _needs_sign_in(request) or _with_csrf(request, code_page)

    @app.post("/device", response_model=None)
    async def device_code_submit(request: Request) -> Any:
        if (blocked := _needs_sign_in(request)) is not None:
            return blocked
        fields = await _form(request)
        if isinstance(fields, HTMLResponse):
            return fields
        record = await store.find_by_user_code((fields.get("user_code") or [""])[0])
        if record is None:
            response = _with_csrf(
                request, lambda csrf: code_page(csrf, error="That code is wrong, already used or expired. Check it and try again.")
            )
            response.status_code = 404
            return response
        _tenant, _user, label = await _approver(request)
        return _with_csrf(request, lambda csrf: confirm_page(csrf, record, approver=label))

    @app.post("/device/decide", response_model=None)
    async def device_decide(request: Request) -> Any:
        if (blocked := _needs_sign_in(request)) is not None:
            return blocked
        fields = await _form(request)
        if isinstance(fields, HTMLResponse):
            return fields
        code = (fields.get("user_code") or [""])[0]
        if (fields.get("decision") or [""])[0] != "approve":
            decided = await store.decide(code, approve=False)
            if decided is None:
                return _page(message_page("Nothing to deny", "That request already expired or was decided."), 410)
            return _page(message_page("Denied", "The device was not connected. You can close this tab."))
        tenant_id, user_id, _label = await _approver(request)
        try:
            decided = await store.decide(
                code, approve=True, tenant_id=tenant_id, user_id=user_id, scopes=fields.get("scope") or []
            )
        except ValueError as exc:
            record = await store.find_by_user_code(code)
            if record is None:
                return _page(message_page("Expired", "That request already expired or was decided."), 410)
            return _page(message_page("Pick some access", f"{exc}. Go back and tick at least one box."), 422)
        if decided is None:
            return _page(message_page("Expired", "That request already expired or was decided."), 410)
        logger.info("device sign-in: user %s approved %r in tenant %s", user_id, decided["client_name"], tenant_id)
        return _page(
            message_page(
                "Connected",
                f"{decided['client_name']} can now use automailic with the access you picked. You can close this tab. "
                "To disconnect it later, revoke it under connected apps.",
            )
        )
