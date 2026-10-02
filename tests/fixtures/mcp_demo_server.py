"""A tiny stdio MCP server for the MCP end-to-end tests (tests/test_mcp_e2e.py).

Run as ``<python> tests/fixtures/mcp_demo_server.py``. It uses the MCP SDK's bundled
FastMCP (lighter to start than the standalone ``fastmcp`` package) and needs nothing from
this repo, so it runs under the minimal environment an MCP stdio child gets.

Each tool exercises one result shape the automailic MCP executor maps:

- ``quote_price``    read-only (``readOnlyHint``) tool returning JSON *text*
- ``notify``         a plain dict with a ``message`` key (structured content)
- ``render_quote``   text + an EmbeddedResource PDF blob (URL-encoded customer-facing
                     filename) + an ImageContent PNG page preview
- ``brochure_link``  a ResourceLink to a PDF this server serves as a resource
- ``dead_link``      a ResourceLink to a resource that cannot be read
- ``explode``        raises -> the result comes back with ``isError``
- ``whoami``         read-only; returns the server PID (pool-reuse checks)
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any
from urllib.parse import quote

from mcp.server.fastmcp import FastMCP
from mcp.types import (
    BlobResourceContents,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
    ToolAnnotations,
)

server = FastMCP("automailic-demo", log_level="WARNING")

# A valid 1x1 transparent PNG.
PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def _pdf(pages: int, title: str) -> bytes:
    """A minimal but well-formed PDF with ``pages`` blank pages (correct xref offsets)."""
    pages = max(1, pages)
    page_ids = [4 + index for index in range(pages)]
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [" + b" ".join(f"{pid} 0 R".encode() for pid in page_ids)
        + f"] /Count {pages} >>".encode(),
        b"<< /Title (" + title.encode("latin-1", "replace") + b") >>",
    ]
    for _ in page_ids:
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info 3 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    return bytes(out)


@server.tool(
    annotations=ToolAnnotations(title="Quote a package price", readOnlyHint=True, openWorldHint=False),
    structured_output=False,
)
def quote_price(package: str, nights: int = 3) -> str:
    """Price a vacation package (read-only lookup)."""
    return json.dumps({"package": package, "nights": nights, "total": 1250.0 * nights, "currency": "USD"})


@server.tool(structured_output=True)
def notify(text: str) -> dict[str, Any]:
    """Return a plain dict (as structured content) that happens to carry a `message` key."""
    return {"message": f"hi {text}", "count": 2}


@server.tool(structured_output=False)
def render_quote(quote_id: str, family: str = "Smith", pages: int = 2) -> list:
    """Render a branded quote PDF plus a page preview image."""
    filename = f"{family} Family - Walt Disney World Proposal ({quote_id}).pdf"
    return [
        TextContent(type="text", text=f"Rendered quote {quote_id} ({pages} pages)"),
        EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri=f"design://exports/{quote_id}/{quote(filename)}",
                mimeType="application/pdf",
                blob=base64.b64encode(_pdf(pages, quote_id)).decode("ascii"),
            ),
        ),
        ImageContent(type="image", data=PNG_B64, mimeType="image/png"),
    ]


@server.resource("drive://library/{name}", mime_type="application/pdf")
def brochure(name: str) -> bytes:
    """A promo brochure PDF."""
    return _pdf(1, name)


@server.tool(structured_output=False)
def brochure_link(name: str) -> list:
    """Point at a brochure resource instead of embedding it."""
    filename = f"{name} - Resort Spotlight.pdf"
    return [
        TextContent(type="text", text=f"Brochure for {name}"),
        ResourceLink(
            type="resource_link",
            uri=f"drive://library/{quote(filename)}",
            name=filename,
            mimeType="application/pdf",
        ),
    ]


@server.tool(structured_output=False)
def dead_link() -> list:
    """A ResourceLink the server cannot actually serve."""
    return [
        ResourceLink(
            type="resource_link",
            uri="https://files.example.invalid/offline/brochure.pdf",
            name="brochure.pdf",
            mimeType="application/pdf",
        )
    ]


@server.tool()
def explode(reason: str = "boom") -> str:
    """Always fails (server-side exception -> isError result)."""
    raise ValueError(f"pricing engine unavailable: {reason}")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def whoami() -> dict:
    """Report this server process's PID."""
    return {"pid": os.getpid()}


if __name__ == "__main__":
    server.run()
