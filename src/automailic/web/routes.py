from __future__ import annotations

import re
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from automailic.branding import DEFAULT_BRANDING
from automailic.web.context import current_frame_urls
from automailic.web.ui import STATIC_ROOT, render_ui_page


router = APIRouter(prefix="/ui", tags=["ui"])

#: The installable-app files (icons, service worker, offline page). They live outside
#: ``static/ui`` because the frontend build empties that folder.
APP_STATIC_ROOT = STATIC_ROOT / "app"
#: Pages the installed app covers. ``/ui`` (no slash) is the workspace's own URL.
APP_SCOPE = "/ui"
_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@router.get("")
@router.get("/")
def workspace_page(request: Request):
    """The unified Automailic workspace — the single user-facing surface.

    Replaces the retired Mail Shell (``/ui/mail``) and Thread Panel / plugin frames
    (``/ui/thread-panel``, ``/ui/plugin``); their conversation timeline lives here.
    """
    return render_ui_page(
        request,
        "pages/workspace.html",
        page_id="workspace",
        page_title="Automailic",
        ui_context={
            "surface": "workspace",
            "frame_urls": current_frame_urls(request),
        },
    )


@router.get("/config")
def config_redirect(request: Request):
    """Back-compat: the workspace used to live at ``/ui/config``."""
    query = request.url.query
    return RedirectResponse(url="/ui" + (f"?{query}" if query else ""), status_code=307)


@router.get("/manifest.webmanifest")
def web_app_manifest(request: Request):
    """The web app manifest that makes the workspace installable on a phone or desktop.

    The app opens on the workspace for the same tenant the page was loaded with, so an
    installed icon lands in the right workspace. Each tenant installs as its own app.
    """
    tenant_id = request.query_params.get("tenantId") or ""
    query = f"?{urlencode({'tenantId': tenant_id})}" if _TENANT_ID_RE.match(tenant_id) else ""
    start_url = f"{APP_SCOPE}{query}"
    background = DEFAULT_BRANDING["accent_contrast"]
    manifest = {
        "id": start_url,
        "name": DEFAULT_BRANDING["app_name"],
        "short_name": DEFAULT_BRANDING["app_name"],
        "description": "Your email agent: approvals, alerts and mail on the go.",
        "start_url": start_url,
        "scope": APP_SCOPE,
        "display": "standalone",
        "orientation": "any",
        "background_color": background,
        "theme_color": background,
        "icons": [
            {"src": "/static/app/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/app/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {
                "src": "/static/app/icon-maskable-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
            {"src": "/static/app/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        ],
    }
    return JSONResponse(
        manifest,
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/sw.js")
def service_worker():
    """The service worker, served under ``/ui`` so it can control the workspace pages.

    ``Service-Worker-Allowed`` lets it claim ``/ui`` itself, not only ``/ui/…``, and
    ``no-cache`` makes browsers pick up a new version on the next visit.
    """
    return FileResponse(
        APP_STATIC_ROOT / "sw.js",
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": APP_SCOPE},
    )
