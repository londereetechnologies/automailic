from __future__ import annotations

from urllib.parse import urlencode

from fastapi import Request


def build_frame_urls(tenant_id: str | None) -> dict[str, str]:
    query = urlencode({"tenantId": tenant_id}) if tenant_id else ""
    suffix = f"?{query}" if query else ""
    # The workspace is the only surface. ``config_ui`` is kept as a back-compat alias
    # (it now points at the workspace too) for any payload/consumer still reading it.
    return {
        "workspace": f"/ui{suffix}",
        "config_ui": f"/ui{suffix}",
    }


def current_frame_urls(request: Request) -> dict[str, str]:
    return build_frame_urls(request.query_params.get("tenantId"))