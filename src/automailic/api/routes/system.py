"""HTTP routes for the system surface (split out of api/app.py)."""

from __future__ import annotations

import asyncio
import logging

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from automailic.tls import ensure_local_ca, managed_tls_summary, trust_local_ca
from automailic.visibility import is_workspace_manager

logger = logging.getLogger(__name__)


def register(app, deps):
    @app.get("/health")
    async def health() -> dict[str, object]:
        return deps.diagnostics_payload(
            status="ok",
            ready=True,
            checks={
                "api": {"status": "ok"},
            },
        )

    @app.get("/ready")
    async def ready() -> JSONResponse:
        status_code, payload = await deps.readiness_payload()
        return JSONResponse(status_code=status_code, content=payload)

    # --- Local HTTPS (automailic.tls): does this computer trust the certificate automailic manages,
    # and the "Trust automailic on this computer" button. Only a person at this computer can press
    # it (the trusted local host, or a workspace manager's session; an app token never reaches it:
    # it isn't on the bridge allowlist), and the operating system asks for the actual approval.
    @app.get("/api/system/tls")
    async def system_tls() -> dict[str, object]:
        return await asyncio.to_thread(managed_tls_summary, deps.resolved_settings.managed_tls_cert)

    @app.post("/api/system/tls/trust")
    async def system_tls_trust(request: Request) -> dict[str, object]:
        if not deps.resolved_settings.managed_tls_cert:
            raise HTTPException(status_code=409, detail="this server uses its own certificate: there's nothing to trust here")
        session = getattr(request.state, "session_record", None)
        if session is not None and not await is_workspace_manager(deps.async_persistence, session.tenant_id, session.user_id):
            raise HTTPException(status_code=403, detail="only a workspace admin can change this computer's certificate trust")
        outcome = await asyncio.to_thread(trust_local_ca, ensure_local_ca())
        return {"done": outcome.done, "state": outcome.state, "trusted": outcome.state == "trusted", "message": outcome.message}

    @app.get("/outlook/taskpane.html")
    async def outlook_taskpane() -> Response:
        """Serve the Outlook add-in taskpane shell.

        The file at web/static/outlook/taskpane.html is a placeholder until
        Lane C (frontend) replaces it with the built plugin-panel bundle.
        Returns the file with an HTML content-type and no-cache headers so the
        browser always fetches the latest build.
        """
        if deps._TASKPANE_HTML.exists():
            return FileResponse(
                str(deps._TASKPANE_HTML),
                media_type="text/html",
                headers={"Cache-Control": "no-cache"},
            )
        # Fallback: minimal inline placeholder if the file is missing.
        return Response(
            content="<!DOCTYPE html><html><body><div id='root'></div></body></html>",
            media_type="text/html",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/static/outlook/icon-{size}.png")
    async def outlook_icon(size: int) -> Response:
        """Serve Outlook add-in icons.

        The manifest references icon-16, icon-32, icon-64, icon-80, and icon-128.
        Physical PNG files under web/static/outlook/ take precedence (Lane C will
        place the real branded icons there); when absent a generated placeholder
        is returned so sideloading works without a full frontend build.
        Sizes outside the allowed set are rejected with 404.
        """
        allowed_sizes = {16, 32, 64, 80, 128}
        if size not in allowed_sizes:
            raise HTTPException(status_code=404, detail=f"icon size {size} is not supported")
        physical = deps._OUTLOOK_STATIC / f"icon-{size}.png"
        if physical.exists():
            return FileResponse(str(physical), media_type="image/png")
        return Response(content=deps._make_placeholder_png(size), media_type="image/png")
