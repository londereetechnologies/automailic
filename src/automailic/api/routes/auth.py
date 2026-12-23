"""HTTP routes for the auth surface (split out of api/app.py)."""

from __future__ import annotations

import html
import logging
from urllib.parse import parse_qs, urlencode

from automailic.api._constants import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, SYSTEM_MAILBOX_ID
from automailic.api._helpers import _read_session_token
from automailic.api.models import DeviceRenameRequest, OAuthLoginRequest
from automailic.auth import AppAuthError, AppSessionRecord, Principal, is_app_token
from automailic.devices import DeviceError
from fastapi import Depends, HTTPException, Header, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

logger = logging.getLogger(__name__)


def register(app, deps):
    @app.get("/api/me")
    async def get_current_user(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """The current operator's identity + permission roles (for approval gating)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        session = getattr(request.state, "session_record", None)
        if session is not None:
            user_id = session.user_id
        else:  # the trusted local host is the workspace owner
            user_id = (await deps.async_persistence.get_mailbox(resolved_tenant_id, SYSTEM_MAILBOX_ID)).user_id
        user = await deps.async_persistence.get_user(resolved_tenant_id, user_id)
        return {"user_id": user.id, "email": user.email, "roles": list(user.roles or [])}

    @app.post("/api/auth/oauth/{provider}")
    async def auth_oauth_login(
        provider: str,
        payload: OAuthLoginRequest,
        request: Request,
        response: Response,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Exchange a provider-verified sign-in for our own session cookie. The tenant is
        a workspace selector (header / sole tenant); the actual auth is the provider
        verifying the access token and the verified email mapping to a known user."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        if payload.return_token and (request.headers.get("origin") or not payload.remember_device):
            # A token in the body is for a native client's keychain (the desktop shell). A
            # browser page never needs one: its cookie is HttpOnly on purpose.
            raise HTTPException(status_code=400, detail="return_token is only for a native app remembering its device")
        try:
            token, record = await deps.app_auth_service.login_oauth(resolved_tenant_id, provider, payload.access_token)
        except AppAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        if payload.remember_device:
            _, record = await deps.device_service.remember(
                token, record, name=payload.device_name, platform=payload.device_platform
            )
        deps._set_session_cookie(response, request, token, record)
        body: dict[str, object] = {"session": deps._session_summary(record)}
        if payload.return_token:
            body["token"] = token
        return body

    @app.get("/api/auth/me")
    async def auth_me(principal: Principal = Depends(deps.require_principal)) -> dict[str, object]:
        return {
            "tenant_id": principal.tenant_id,
            "user_id": principal.user_id,
            "email": principal.email,
            "mailbox_ids": list(principal.mailbox_ids),
            "roles": list(principal.roles),
        }

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request, response: Response) -> dict[str, object]:
        record = getattr(request.state, "session_record", None)
        if record is not None and record.device_id and not record.app_id:
            # Signing out on a remembered device forgets the device: its other sessions (the
            # desktop shell's token and its window) end too.
            try:
                await deps.device_service.revoke(record.tenant_id, record.user_id, record.device_id)
            except DeviceError:
                pass
        await deps.app_session_service.revoke(_read_session_token(request))
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
        response.delete_cookie(CSRF_COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/auth/descriptor")
    async def auth_descriptor(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Tell the unauthenticated login screen whether sign-in is required and how to
        launch each provider's OAuth — reusing the configured Azure app registration
        (via the primary mailbox's SSO descriptor). Auth-exempt by prefix so it is
        reachable before a session exists."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        providers: dict[str, object] = {}
        settings = deps.resolved_settings
        # The desktop app signs in through the system browser with its own native-app clients
        # (PKCE + loopback redirect), separate from the web UI's. Empty when none are configured.
        desktop = {
            "providers": {name: client.model_dump(exclude_none=True) for name, client in settings.desktop_oauth.items()}
        }
        if settings.google_sign_in_client_id:
            # The operator's own Google OAuth client (AUTOMAILIC_GOOGLE_CLIENT_ID): the UI
            # redirects to Google for an ID token, which the server pins to this client ID.
            providers["google"] = {
                "client_id": settings.google_sign_in_client_id,
                "authority": "https://accounts.google.com",
                "scopes": ["openid", "email", "profile"],
            }
        if settings.entra_sign_in_client_id and settings.entra_sign_in_tenant_id:
            # The operator's own Entra app (AUTOMAILIC_ENTRA_*): a first sign-in path that
            # needs no mailbox, and the one sign-in is pinned to (identity only: User.Read).
            providers["microsoft"] = {
                "client_id": settings.entra_sign_in_client_id,
                "authority": f"https://login.microsoftonline.com/{settings.entra_sign_in_tenant_id}",
                "scopes": ["User.Read"],
            }
            return {"require_session": settings.require_session, "providers": providers, "desktop": desktop}
        try:
            descriptor = await deps.runtime.setup_service.sso_descriptor(resolved_tenant_id, None)
        except Exception:  # noqa: BLE001 — a missing/unconfigured mailbox just means no provider
            descriptor = {}
        if descriptor.get("ready") and descriptor.get("client_id"):
            providers["microsoft"] = {
                "client_id": descriptor["client_id"],
                "authority": descriptor.get("authority"),
                "scopes": descriptor.get("scopes", []),
            }
        return {"require_session": settings.require_session, "providers": providers, "desktop": desktop}

    # ---- Remembered devices (automailic.devices; docs/hosted-deploy-plan.md §4.4) ---------- #

    async def _person(request: Request) -> tuple[Principal, AppSessionRecord]:
        """The signed-in person, never an app: device management is not on any app scope."""
        principal = await deps.require_principal(request)
        record = getattr(request.state, "session_record", None)
        if record is None or record.app_id or is_app_token(_read_session_token(request)):
            raise HTTPException(status_code=403, detail="app tokens can't manage devices")
        return principal, record

    @app.get("/api/auth/devices")
    async def list_devices(request: Request) -> dict[str, object]:
        principal, record = await _person(request)
        devices = await deps.device_service.list_for_user(
            principal.tenant_id, principal.user_id, current_device_id=record.device_id
        )
        return {"devices": [device.model_dump(mode="json") for device in devices]}

    @app.patch("/api/auth/devices/{device_id}")
    async def rename_device(device_id: str, payload: DeviceRenameRequest, request: Request) -> dict[str, object]:
        principal, _ = await _person(request)
        try:
            device = await deps.device_service.rename(principal.tenant_id, principal.user_id, device_id, payload.name)
        except DeviceError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"device": {"id": device.id, "name": device.name, "platform": device.platform}}

    @app.post("/api/auth/devices/{device_id}/revoke")
    async def revoke_device(device_id: str, request: Request, response: Response) -> dict[str, object]:
        principal, record = await _person(request)
        try:
            await deps.device_service.revoke(principal.tenant_id, principal.user_id, device_id)
        except DeviceError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        current = record.device_id == device_id
        if current:
            response.delete_cookie(SESSION_COOKIE_NAME, path="/")
            response.delete_cookie(CSRF_COOKIE_NAME, path="/")
        return {"ok": True, "signed_out": current}

    @app.post("/api/auth/devices/exchange-code")
    async def issue_device_exchange_code(request: Request) -> dict[str, object]:
        """The desktop shell, holding its device token, gets a one-time code to open in its
        window (GET /auth/device-exchange). Bearer only: a page's cookie can't ask."""
        if request.cookies.get(SESSION_COOKIE_NAME) or request.headers.get("origin"):
            raise HTTPException(status_code=403, detail="only the desktop app can request a sign-in code")
        token = _read_session_token(request)
        if not token or is_app_token(token):
            raise HTTPException(status_code=401, detail="a device token is required (Authorization: Bearer …)")
        try:
            record = await deps.app_session_service.validate(token)
            code, expires_at = await deps.device_service.issue_exchange_code(record)
        except AppAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except DeviceError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        path = "/auth/device-exchange?" + urlencode({"code": code})
        return {"code": code, "path": path, "expires_at": expires_at.isoformat()}

    def _signed_in_redirect(request: Request, token: str, record: AppSessionRecord) -> Response:
        target = "/ui?" + urlencode({"tenantId": record.tenant_id})
        redirect = RedirectResponse(target, status_code=303)
        redirect.headers["Cache-Control"] = "no-store"
        redirect.headers["Referrer-Policy"] = "no-referrer"
        deps._set_session_cookie(redirect, request, token, record)
        return redirect

    @app.get("/auth/device-exchange")
    async def redeem_device_exchange_code(request: Request, code: str = "") -> Response:
        """Spend a one-time code: set this window's session cookie and open the workspace.

        Only the desktop app's own window (user-agent ``AutomailicDesktop/``) is signed in
        straight away. Any other browser is shown who it would sign in as and must confirm
        with a same-origin POST: otherwise anyone could mint a code and send the link to
        someone, signing their browser into the sender's account (login CSRF). A cross-site
        page can't make that POST (the host guard refuses a foreign Origin), and the
        victim's browser can't be made to send the desktop user-agent."""
        if _is_desktop_window(request):
            try:
                token, record = await deps.device_service.redeem_exchange_code(code)
            except AppAuthError as exc:
                return _no_store(HTMLResponse(_exchange_failed_page(str(exc)), status_code=400))
            return _signed_in_redirect(request, token, record)
        try:
            email = await deps.device_service.describe_exchange_code(code)
        except AppAuthError as exc:
            return _no_store(HTMLResponse(_exchange_failed_page(str(exc)), status_code=400))
        return _no_store(HTMLResponse(_exchange_confirm_page(code, email)))

    @app.post("/auth/device-exchange")
    async def confirm_device_exchange_code(request: Request) -> Response:
        """The confirm button of the page above (a same-origin form POST)."""
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        code = (form.get("code") or [""])[0]
        try:
            token, record = await deps.device_service.redeem_exchange_code(code)
        except AppAuthError as exc:
            return _no_store(HTMLResponse(_exchange_failed_page(str(exc)), status_code=400))
        return _signed_in_redirect(request, token, record)


DESKTOP_USER_AGENT_MARKER = "AutomailicDesktop/"


def _is_desktop_window(request: Request) -> bool:
    return DESKTOP_USER_AGENT_MARKER in (request.headers.get("user-agent") or "")


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


_PAGE_HEAD = (
    "<!doctype html><html lang=en><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'>"
)
_PAGE_BODY = (
    "<body style='font-family:system-ui;background:#0d1218;color:#e6edf3;"
    "display:grid;place-items:center;min-height:100vh;margin:0;padding:24px'>"
)


def _exchange_confirm_page(code: str, email: str) -> str:
    return (
        _PAGE_HEAD
        + "<title>Sign in to Automailic?</title>"
        + _PAGE_BODY
        + "<main style='max-width:28rem'><h1 style='font-size:1.25rem'>Sign in to Automailic?</h1>"
        + f"<p>This browser will be signed in as <strong>{html.escape(email)}</strong>.</p>"
        + "<p>Only continue if you opened this link yourself from the Automailic desktop app. "
        + "If someone sent it to you, close this page.</p>"
        + "<form method=post action='/auth/device-exchange'>"
        + f"<input type=hidden name=code value='{html.escape(code, quote=True)}'>"
        + "<button type=submit style='font:inherit;padding:8px 14px;border-radius:6px'>"
        + f"Continue as {html.escape(email)}</button></form></main></body></html>"
    )


def _exchange_failed_page(reason: str) -> str:
    message = html.escape(reason[:1].upper() + reason[1:])
    return (
        _PAGE_HEAD
        + "<title>Sign-in link didn't work</title>"
        + _PAGE_BODY
        + "<main style='max-width:28rem'><h1 style='font-size:1.25rem'>Sign-in link didn't work</h1>"
        + f"<p>{message}.</p><p>Go back to the Automailic app and sign in again.</p></main></body></html>"
    )
