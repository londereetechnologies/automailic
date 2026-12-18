"""HTTP routes for the auth surface (split out of api/app.py)."""

from __future__ import annotations

import logging

from automailic.api._constants import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, SYSTEM_MAILBOX_ID
from automailic.api._helpers import _read_session_token
from automailic.api.models import OAuthLoginRequest
from automailic.auth import AppAuthError, Principal
from fastapi import Depends, HTTPException, Header, Request
from fastapi.responses import Response

logger = logging.getLogger(__name__)


def register(app, deps):
    @app.get("/api/me")
    async def get_current_user(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """The current operator's identity + permission roles (for approval gating)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        mailbox = await deps.async_persistence.get_mailbox(resolved_tenant_id, SYSTEM_MAILBOX_ID)
        user = await deps.async_persistence.get_user(resolved_tenant_id, mailbox.user_id)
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
        try:
            token, record = await deps.app_auth_service.login_oauth(resolved_tenant_id, provider, payload.access_token)
        except AppAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        deps._set_session_cookie(response, request, token, record)
        return {"session": deps._session_summary(record)}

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
        if settings.entra_sign_in_client_id and settings.entra_sign_in_tenant_id:
            # The operator's own Entra app (AUTOMAILIC_ENTRA_*): a first sign-in path that
            # needs no mailbox, and the one sign-in is pinned to (identity only: User.Read).
            providers["microsoft"] = {
                "client_id": settings.entra_sign_in_client_id,
                "authority": f"https://login.microsoftonline.com/{settings.entra_sign_in_tenant_id}",
                "scopes": ["User.Read"],
            }
            return {"require_session": settings.require_session, "providers": providers}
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
        return {"require_session": deps.resolved_settings.require_session, "providers": providers}
