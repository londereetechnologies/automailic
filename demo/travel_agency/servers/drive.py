"""Shared Drive — the agency's cloud storage (mock MCP server).

Stands in for the team's Google Drive / Dropbox / SharePoint: a marketing library
(resort spotlights, promotion flyers, guides, terms, brand assets) plus client
folders where finished quotes are filed.

Run: python demo/travel_agency/servers/drive.py   (stdio)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import base64
import re
from typing import Annotated, Any
from urllib.parse import quote

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult
from pydantic import Field

from agency_tools.common import file_result, read_only, writes
from agency_tools.library import all_files, read_file, save_user_file

mcp = FastMCP(
    "drive",
    log_level="WARNING",
    instructions=(
        "The agency's shared drive. /Resort Spotlights has a one-page client-ready PDF per resort, "
        "/Promotions has flyers for current offers, /Guides has client guides, /Clients has per-client "
        "folders. Find files with search_files, then get_file returns the actual file so it can be "
        "attached to an email."
    ),
)


def _words(value: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", value.lower()) if len(w) > 1}


@mcp.tool(annotations=read_only("Search the drive"))
def search_files(query: str, folder: str | None = None, limit: int = 10) -> dict[str, Any]:
    """Search file names, folders, descriptions and tags (e.g. 'polynesian spotlight', 'summer offer flyer')."""
    wanted = _words(query)
    scored = []
    for item in all_files():
        if folder and not item.path.lower().startswith("/" + folder.strip("/").lower()):
            continue
        haystack = _words(" ".join([item.path, item.description, " ".join(item.tags)]))
        score = len(wanted & haystack)
        if score:
            scored.append((score, item))
    scored.sort(key=lambda pair: (-pair[0], pair[1].path))
    return {"query": query, "results": [item.listing() for _, item in scored[: max(1, min(limit, 50))]]}


@mcp.tool(annotations=read_only("List a folder"))
def list_folder(path: str = "/") -> dict[str, Any]:
    """List the files and subfolders directly inside a drive folder."""
    prefix = "/" + path.strip("/")
    prefix = "/" if prefix == "/" else prefix + "/"
    folders: set[str] = set()
    files = []
    for item in all_files():
        if not item.path.startswith(prefix):
            continue
        rest = item.path[len(prefix):]
        if "/" in rest:
            folders.add(prefix + rest.split("/", 1)[0])
        else:
            files.append(item.listing())
    return {"path": prefix, "folders": sorted(folders), "files": files}


@mcp.tool(annotations=read_only("Get a file"))
def get_file(file_id: str) -> CallToolResult:
    """Download a file (returned as an attachable file resource) with its metadata."""
    item, data = read_file(file_id)
    summary = {**item.listing(), "note": "File content attached as a resource."}
    uri = "drive://files" + "/".join(quote(part) for part in item.path.split("/"))
    return file_result(summary, files=[(uri, item.mime_type, data)])


@mcp.tool(annotations=writes("Save a file"))
def save_file(
    folder: str,
    filename: str,
    # contentEncoding=base64 marks this as file bytes: automailic then lets the agent pass
    # {"file_ref": "/workspace/…"} and fills in the (pinned) bytes itself.
    content_base64: Annotated[
        str, Field(description="The file's bytes, base64-encoded.", json_schema_extra={"contentEncoding": "base64"})
    ],
) -> dict[str, Any]:
    """Save a file into a drive folder (e.g. folder='Clients/Smith Family')."""
    item = save_user_file(folder, filename, base64.b64decode(content_base64))
    return {"saved": item.listing()}


@mcp.tool(annotations=writes("Create a share link"))
def share_link(file_id: str) -> dict[str, Any]:
    """Create a view-only link anyone can open (for large files or clients who prefer links)."""
    item, _ = read_file(file_id)
    return {"file_id": file_id, "name": item.name, "url": f"https://drive.castleandcompass.example/s/{file_id}", "access": "anyone with the link can view"}


if __name__ == "__main__":
    mcp.run()
