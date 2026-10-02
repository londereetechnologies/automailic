from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from automailic.web.context import current_frame_urls
from automailic.web.ui import render_ui_page


router = APIRouter(prefix="/ui", tags=["ui"])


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
