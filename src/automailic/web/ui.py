from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates
from starlette.staticfiles import StaticFiles


WEB_ROOT = Path(__file__).resolve().parent
TEMPLATE_ROOT = WEB_ROOT / "templates"
STATIC_ROOT = WEB_ROOT / "static"
FRONTEND_MANIFEST_ROOT = STATIC_ROOT / "ui"
FRONTEND_MANIFEST_PATH = FRONTEND_MANIFEST_ROOT / "manifest.json"


@lru_cache(maxsize=1)
def templates() -> Jinja2Templates:
    return Jinja2Templates(directory=str(TEMPLATE_ROOT))


def mount_ui_assets(app: FastAPI) -> None:
    app.mount("/static", StaticFiles(directory=str(STATIC_ROOT)), name="static")


@lru_cache(maxsize=1)
def frontend_manifest() -> dict[str, dict[str, Any]]:
    if not FRONTEND_MANIFEST_PATH.exists():
        raise RuntimeError(
            "frontend asset manifest is missing; build the frontend with 'npm --prefix frontend run build'"
        )
    payload = json.loads(FRONTEND_MANIFEST_PATH.read_text())
    return payload


def _collect_manifest_css(
    manifest: dict[str, dict[str, Any]],
    chunk_name: str,
    seen_chunks: set[str],
    seen_css: set[str],
) -> list[str]:
    if chunk_name in seen_chunks:
        return []
    seen_chunks.add(chunk_name)
    chunk = manifest.get(chunk_name)
    if chunk is None:
        return []
    stylesheets: list[str] = []
    for css_path in chunk.get("css", []):
        if css_path not in seen_css:
            seen_css.add(css_path)
            stylesheets.append(f"ui/{css_path}")
    for import_name in chunk.get("imports", []):
        stylesheets.extend(_collect_manifest_css(manifest, import_name, seen_chunks, seen_css))
    return stylesheets


def frontend_entry_assets(entrypoint: str) -> tuple[list[str], list[str]]:
    manifest = frontend_manifest()
    chunk = manifest.get(entrypoint)
    if chunk is None:
        raise RuntimeError(f"frontend manifest does not contain entrypoint {entrypoint!r}")
    scripts = [f"ui/{chunk['file']}"]
    stylesheets = _collect_manifest_css(manifest, entrypoint, set(), set())
    return stylesheets, scripts


def render_ui_page(
    request: Request,
    template_name: str,
    *,
    page_id: str,
    page_title: str,
    frontend_entry: str = "src/main.tsx",
    stylesheets: Sequence[str] = (),
    scripts: Sequence[str] = (),
    ui_context: Mapping[str, object] | None = None,
    template_context: Mapping[str, object] | None = None,
):
    frontend_stylesheets, frontend_scripts = frontend_entry_assets(frontend_entry)
    resolved_ui_context = {"page_id": page_id, "page_title": page_title, **(ui_context or {})}
    context = {
        "request": request,
        "page_id": page_id,
        "page_title": page_title,
        "stylesheets": list(stylesheets),
        "scripts": list(scripts),
        "frontend_stylesheets": frontend_stylesheets,
        "frontend_scripts": frontend_scripts,
        "ui_context": resolved_ui_context,
    }
    if template_context:
        context.update(template_context)
    return templates().TemplateResponse(request=request, name=template_name, context=context)