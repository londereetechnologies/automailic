"""Shared plumbing for the mock agency MCP servers.

Each server is a standalone stdio process (``python servers/<name>.py``) so it can
be registered in Claude Code, Claude Desktop, Cowork, or automailic exactly the
way the agency's real tools would be. State that must persist between calls
(rendered exports, uploaded files, CRM edits, memories) lives under
``AGENCY_STATE_DIR`` (default: ``demo/travel_agency/.state``).
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
    ToolAnnotations,
)

DEMO_ROOT = Path(__file__).resolve().parents[1]


def state_dir(*parts: str) -> Path:
    root = Path(os.environ.get("AGENCY_STATE_DIR") or (DEMO_ROOT / ".state")).expanduser()
    path = root.joinpath(*parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_only(title: str) -> ToolAnnotations:
    """Annotation for lookups: safe to run without asking a human."""
    return ToolAnnotations(title=title, readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def writes(title: str, *, destructive: bool = False, idempotent: bool = False) -> ToolAnnotations:
    """Annotation for tools that change state in the agency's systems."""
    return ToolAnnotations(
        title=title, readOnlyHint=False, destructiveHint=destructive, idempotentHint=idempotent, openWorldHint=False
    )


def file_result(
    summary: dict[str, Any],
    files: list[tuple[str, str, bytes]] = (),  # (uri, mime_type, bytes)
    images: list[bytes] = (),  # PNG previews shown to the model
) -> CallToolResult:
    """A tool result carrying real files as MCP embedded resources.

    ``summary`` is the JSON the model reads; ``files`` travel as base64 blobs the
    MCP client can save (automailic captures them into the conversation's
    workspace, Claude Code shows them as resources); ``images`` are page previews.
    """
    content: list[Any] = [TextContent(type="text", text=json.dumps(summary, indent=2, default=str))]
    for uri, mime_type, data in files:
        content.append(
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(uri=uri, mimeType=mime_type, blob=base64.b64encode(data).decode("ascii")),
            )
        )
    for png in images:
        content.append(ImageContent(type="image", mimeType="image/png", data=base64.b64encode(png).decode("ascii")))
    return CallToolResult(content=content, structuredContent=summary)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)
