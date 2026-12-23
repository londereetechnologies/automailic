"""HTTP routes for signing in to hosted MCP servers (docs/mcp-oauth.md).

- ``POST /api/mcp/servers/{server_id}/oauth/start`` → ``{"authorization_url", "expires_at",
  "attempt_id"}`` (the UI opens it in a popup; ``{"opened_outside": true}``: in the system
  browser, as the desktop app does).
- ``GET /api/mcp/oauth/attempts/{attempt_id}`` → ``{"status": "pending"|"connected"|"failed",
  "server_id", "error"?}``: how a started sign-in stands, for a client the callback page can't
  message (the system browser, or a popup whose provider severed ``window.opener``).
- ``GET /api/mcp/oauth/callback`` — the provider's redirect target. Renders a tiny page
  (strict CSP, one nonce'd inline script, no external assets) that posts
  ``{"type": "automailic:mcp-oauth", "server_id", "status", "error"?}`` to the opener at the
  app origin recorded with the state (and on a same-origin ``BroadcastChannel`` of the same
  name, for providers whose pages sever ``window.opener``), then closes itself.
- ``POST /api/mcp/servers/{server_id}/oauth/disconnect`` → ``{"status": "needs_sign_in"}``
  (per-user servers: the caller's own sign-in; ``?all_users=true`` — admins — every person's,
  ``→ {"status", "disconnected_users"}``; ``?user_id=`` — admins — one person's).

Who may do what (docs/mcp-oauth.md "Per-user connections"): a tool shared by the workspace is
connected / disconnected only by an org_admin or the workspace owner (the system mailbox's
owner); a per-user tool's sign-in is always the caller's own — the state binds it to them and
the callback stores the tokens under them. Without a session (trusted single-user localhost)
the caller is the workspace owner, as before. Bridge app tokens never start or end sign-ins.

The per-server ``auth`` status block rides on ``GET /api/mcp/servers`` (routes/config.py).
The callback carries no tenant header: the tenant (and, with sessions, the user) is bound by
the stored state. Nothing here ever returns a token, code or client secret.
"""

from __future__ import annotations

import html
import json
import logging
import secrets
from typing import Any
from urllib.parse import urlsplit

from fastapi import Body, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

from automailic.api._helpers import _public_origin
from automailic.api.visibility import ConversationVisibility  # Domain 14 — who may act on which conversation
from automailic.mcp_oauth import (
    CALLBACK_PATH,
    CallbackOutcome,
    McpOAuthConfigError,
    McpOAuthError,
    McpOAuthNotFoundError,
    McpOAuthTransientError,
    is_per_user_manifest,
    url_is_loopback,
    valid_user_subject,
)

logger = logging.getLogger(__name__)

OWN_SIGN_IN_ONLY = "Each person connects their own account: this sign-in is for the person the conversation belongs to."
APP_TOKEN_FORBIDDEN = "Sign-ins to connected tools are managed from the Automailic app, not with an app token."
NO_PERSON_TO_CONNECT = "Sign in to Automailic first: each person connects their own account to this tool."

POST_MESSAGE_TYPE = "automailic:mcp-oauth"
BROADCAST_CHANNEL = "automailic:mcp-oauth"
# The UI stashes {server, conversation, tenant, returnUrl, ts} here before sending the tab
# (or a popup whose opener gets severed) to the provider; the callback returns to returnUrl.
PENDING_STORAGE_KEY = "automailic.mcp_oauth.pending"
APP_HOME_PATH = "/ui"


class McpOAuthStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The chat the operator is signing in from: woken (mcp.oauth_connected) when it completes.
    conversation_id: str | None = None
    # The UI opens the sign-in in the system browser (the desktop app), not a popup.
    opened_outside: bool = False


def _clean_origin(value: str | None) -> str | None:
    """A browser ``Origin`` header as ``scheme://host[:port]`` — or None if it isn't one."""
    if not value or value == "null" or len(value) > 255:
        return None
    try:
        parts = urlsplit(value.strip())
        parts.port  # noqa: B018 - validates the port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    return f"{parts.scheme}://{parts.netloc.lower()}"


def callback_origin(request: Request) -> str:
    """Where the provider sends the browser back to — and the app origin we post to.

    The request's ``Origin`` when it is a loopback origin (the Vite dev proxy on
    localhost:5173) or the public origin itself; otherwise the public origin."""
    public = _public_origin(request)
    origin = _clean_origin(request.headers.get("origin"))
    if origin and (url_is_loopback(origin) or origin == (_clean_origin(public) or public)):
        return origin
    return public


def _js(value: Any) -> str:
    """JSON for embedding inside a <script>: no '<', '>', '&' or line separators survive."""
    text = json.dumps(value)
    for raw, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), (" ", "\\u2028"), (" ", "\\u2029")):
        text = text.replace(raw, escaped)
    return text


def render_callback_page(outcome: CallbackOutcome) -> HTMLResponse:
    nonce = secrets.token_urlsafe(18)
    connected = outcome.status == "connected"
    message: dict[str, Any] = {"type": POST_MESSAGE_TYPE, "server_id": outcome.server_id, "status": outcome.status}
    if not connected:
        message["error"] = outcome.error or "sign_in_failed"
    target = outcome.app_origin
    name = outcome.server_name or "the server"
    session = outcome.session_problem  # the Automailic session is missing/expired/someone else's
    if session:
        title = "Your session expired" if outcome.error == "session_expired" else "Signed in as someone else"
    else:
        title = f"Signed in to {name}" if connected else "Sign-in didn't complete"
    detail = outcome.message or ("You can close this window." if connected else "Please try again from Automailic.")
    # Opened in the system browser by the desktop app: the app learns the result by itself
    # (GET /api/mcp/oauth/attempts/…), so send the user back to it rather than loading the
    # app here, in a browser that may not even be signed in to it.
    outside = outcome.opened_outside and not session
    back = html.escape(APP_HOME_PATH, quote=True)
    # 1. drop ?code&state from the address bar/history; 2. tell same-origin app tabs
    # (BroadcastChannel); 3. a popup posts to its opener at the recorded app origin and
    # closes; 4. no opener (same-tab flow, or a provider page that severed it): go back to
    # the returnUrl the UI stashed (same origin only), else the app home. A session problem
    # only reports (1-3 without closing): the operator has to read the page and sign in.
    if outside:
        script = (
            "(function(){"
            'try{history.replaceState(null,"",location.pathname)}catch(e){}'
            "setTimeout(function(){try{window.close()}catch(e){}},1500)"
            "})();"
        )
    elif session:
        script = (
            "(function(){"
            f"var m={_js(message)};var t={_js(target)};"
            'try{history.replaceState(null,"",location.pathname)}catch(e){}'
            'try{if("BroadcastChannel" in window){'
            f"var c=new BroadcastChannel({_js(BROADCAST_CHANNEL)});c.postMessage(m);c.close()}}}}catch(e){{}}"
            "var o=null;try{o=window.opener}catch(e){}"
            "if(o&&t){try{o.postMessage(m,t)}catch(e){}}"
            "})();"
        )
    else:
        script = (
            "(function(){"
            f"var m={_js(message)};var t={_js(target)};"
            'try{history.replaceState(null,"",location.pathname)}catch(e){}'
            'try{if("BroadcastChannel" in window){'
            f"var c=new BroadcastChannel({_js(BROADCAST_CHANNEL)});c.postMessage(m);c.close()}}}}catch(e){{}}"
            "var o=null;try{o=window.opener}catch(e){}"
            "if(o){if(t){try{o.postMessage(m,t)}catch(e){}}"
            "setTimeout(function(){window.close()},150);return}"
            f"var d={_js(APP_HOME_PATH)};"
            f"try{{var r=sessionStorage.getItem({_js(PENDING_STORAGE_KEY)});if(r){{var p=JSON.parse(r);"
            'if(p&&typeof p.returnUrl==="string"){var u=new URL(p.returnUrl,location.origin);'
            "if(u.origin===location.origin){d=u.pathname+u.search+u.hash}}}}catch(e){}"
            "setTimeout(function(){location.replace(d)},400)"
            "})();"
        )
    style = (
        ":root{color-scheme:light dark;--bg:#f4f5f7;--fg:#1d2330;--muted:#5b6475;--card:#fff;--line:#d9dde5;"
        "--ok:#0e8a7a;--bad:#b4532a}"
        "@media (prefers-color-scheme:dark){:root{--bg:#15181e;--fg:#e7eaf0;--muted:#98a1b3;--card:#1e222a;"
        "--line:#2d333d;--ok:#3cc7b5;--bad:#e59a6b}}"
        "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:var(--bg);"
        "color:var(--fg);font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}"
        "main{max-width:420px;margin:16px;padding:24px 28px;background:var(--card);border:1px solid var(--line);"
        "border-radius:12px}"
        "h1{font-size:18px;margin:0 0 8px}"
        f"h1 span{{color:var({'--ok' if connected else '--bad'})}}"
        "p{margin:0 0 16px;color:var(--muted)}a{color:inherit}"
    )
    body = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta name=\"referrer\" content=\"no-referrer\">"
        f"<title>{html.escape(title)}</title>"
        f"<style nonce=\"{nonce}\">{style}</style></head><body><main>"
        f"<h1><span>{'&#10003;' if connected else '&#9888;'}</span> {html.escape(title)}</h1>"
        f"<p>{html.escape(detail)}</p>"
        + (
            "<p>Return to the Automailic app to carry on. You can close this tab.</p>"
            if outside
            else f"<p><a href=\"{back}\" rel=\"noreferrer\">Sign in to Automailic</a></p>"
            if session
            else f"<p>Taking you back to Automailic&hellip; If nothing happens, <a href=\"{back}\" rel=\"noreferrer\">continue to Automailic</a>.</p>"
        )
        + f"</main><script nonce=\"{nonce}\">{script}</script></body></html>"
    )
    csp = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'none'; "
        "connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return HTMLResponse(
        body,
        status_code=200 if connected else (401 if session else 400),
        headers={
            "Content-Security-Policy": csp,
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


class _CallbackQueryRedactor(logging.Filter):
    """Keep the authorization code/state out of uvicorn's access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and args[2].startswith(CALLBACK_PATH + "?"):
            record.args = (*args[:2], CALLBACK_PATH + "?<redacted>", *args[3:])
        return True


def _install_access_log_redaction() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, _CallbackQueryRedactor) for item in access.filters):
        access.addFilter(_CallbackQueryRedactor())


def register(app, deps):
    _install_access_log_redaction()
    visibility = ConversationVisibility(deps)

    def manager_for(request: Request) -> Any:
        return deps.get_runtime(request).setup_service.mcp_oauth

    async def _caller(request: Request, manager: Any, tenant: str) -> tuple[Any, str | None]:
        """(session or None, the acting user): the session's user, else — the trusted local
        host — the workspace owner. App tokens are refused outright."""
        session = getattr(request.state, "session_record", None)
        if session is not None and getattr(session, "app_id", None):
            raise HTTPException(status_code=403, detail=APP_TOKEN_FORBIDDEN)
        if session is not None:
            return session, session.user_id
        return None, await manager.workspace_owner_id(tenant)

    async def _require_shared_manager(request: Request, tenant: str) -> None:
        # The one workspace-manager gate (org_admin or the workspace owner; trusted host OK;
        # never an app token): automailic/api/visibility.py.
        await visibility.require_workspace_manager(request, tenant)

    async def _manifest(manager: Any, tenant: str, server_id: str) -> Any:
        try:
            return await manager.load_manifest(tenant, server_id)
        except McpOAuthNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/mcp/servers/{server_id}/oauth/start")
    async def start_mcp_oauth(
        server_id: str,
        request: Request,
        payload: McpOAuthStartRequest | None = Body(default=None),
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> Any:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        manager = manager_for(request)
        manifest = await _manifest(manager, resolved_tenant_id, server_id)
        session, caller = await _caller(request, manager, resolved_tenant_id)
        per_user = is_per_user_manifest(manifest)
        person = valid_user_subject(caller) if per_user else None
        if per_user and person is None:
            return JSONResponse(status_code=409, content={"error": {"code": "mcp_oauth_no_user", "message": NO_PERSON_TO_CONNECT}})
        if not per_user:
            await _require_shared_manager(request, resolved_tenant_id)
        conversation_id = payload.conversation_id if payload is not None else None
        if conversation_id:
            # The sign-in's events and wake-up go there: 404 unless it exists in this tenant,
            # 403 unless the caller may see and act on it (Domain 14 visibility rule).
            conversation = await visibility.require_actionable(request, resolved_tenant_id, conversation_id)
            if per_user and await manager.conversation_owner(resolved_tenant_id, conversation=conversation) != person:
                # An org_admin reading someone's thread can't connect their account for them,
                # nor wake their conversation with the admin's own sign-in.
                raise HTTPException(status_code=403, detail=OWN_SIGN_IN_ONLY)
        origin = callback_origin(request)
        try:
            return await manager.start_authorization(
                resolved_tenant_id,
                server_id,
                redirect_uri=origin + CALLBACK_PATH,
                app_origin=origin,
                actor_user_id=person if per_user else (session.user_id if session is not None else None),
                conversation_id=conversation_id,
                opened_outside=bool(payload is not None and payload.opened_outside),
            )
        except McpOAuthNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except McpOAuthConfigError as exc:
            return JSONResponse(status_code=422, content={"error": {"code": "mcp_oauth_config", "message": str(exc)}})
        except McpOAuthTransientError as exc:
            return JSONResponse(status_code=502, content={"error": {"code": "mcp_oauth_unavailable", "message": str(exc)}})
        except McpOAuthError as exc:
            return JSONResponse(status_code=409, content={"error": {"code": "mcp_oauth_no_user", "message": str(exc)}})

    @app.get("/api/mcp/oauth/attempts/{attempt_id}")
    async def mcp_oauth_attempt(
        attempt_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> Any:
        """How a sign-in this caller started stands. 404 for an unknown or expired attempt,
        and for one someone else started (attempt ids are unguessable, but never shared)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        manager = manager_for(request)
        session, _ = await _caller(request, manager, resolved_tenant_id)  # refuses app tokens
        result = await manager.attempt_result(
            resolved_tenant_id, attempt_id, caller=session.user_id if session is not None else None
        )
        if result is None:
            raise HTTPException(status_code=404, detail="No such sign-in.")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/mcp/oauth/callback", include_in_schema=False)
    async def mcp_oauth_callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        iss: str | None = None,
        error: str | None = None,
        error_description: str | None = None,
    ) -> HTMLResponse:
        session = getattr(request.state, "session_record", None)
        try:
            outcome = await manager_for(request).complete_authorization(
                state=state,
                code=code,
                iss=iss,
                error=error,
                error_description=error_description,
                session_user_id=session.user_id if session is not None else None,
                session_tenant_id=session.tenant_id if session is not None else None,
                require_session=bool(getattr(deps.resolved_settings, "require_session", False)),
            )
        except Exception:  # noqa: BLE001 - always answer the popup with a page
            logger.exception("mcp oauth: the sign-in callback failed")
            outcome = CallbackOutcome(
                status="failed", error="server_error", message="Something went wrong finishing the sign-in. Please try again."
            )
        return render_callback_page(outcome)

    @app.post("/api/mcp/servers/{server_id}/oauth/disconnect")
    async def disconnect_mcp_oauth(
        server_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        all_users: bool = False,
        user_id: str | None = None,
    ) -> Any:
        """Sign out. A shared (workspace) tool: its one sign-in (admins / the workspace owner).
        A per-user tool: the caller's own sign-in; ``all_users=true`` (admins / the workspace
        owner) removes every person's, e.g. when an advisor leaves; ``user_id`` (the same
        people, or the user themself) removes one person's."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        manager = manager_for(request)
        manifest = await _manifest(manager, resolved_tenant_id, server_id)
        session, caller = await _caller(request, manager, resolved_tenant_id)
        if not is_per_user_manifest(manifest):
            if user_id is not None:
                raise HTTPException(status_code=400, detail="This tool is shared by everyone; it has no per-person sign-ins.")
            await _require_shared_manager(request, resolved_tenant_id)
            return await manager.disconnect(resolved_tenant_id, server_id)
        if all_users:
            await _require_shared_manager(request, resolved_tenant_id)
            removed = await manager.disconnect_all_users(resolved_tenant_id, server_id)
            return {"status": "needs_sign_in", "disconnected_users": removed}
        target = valid_user_subject(user_id if user_id is not None else caller)
        if target is None:
            return JSONResponse(status_code=409, content={"error": {"code": "mcp_oauth_no_user", "message": NO_PERSON_TO_CONNECT}})
        if target != caller:
            # Someone else's sign-in: only whoever may manage the workspace's connections.
            await _require_shared_manager(request, resolved_tenant_id)
        return await manager.disconnect(resolved_tenant_id, server_id, subject=target, deliberate=target == caller)
