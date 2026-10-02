"""Design Studio — the agency's brand-template design tool (mock MCP server).

Stands in for "Figma/Canva brand templates + export": the agency designs its quote
templates once; this tool fills a template with content and exports a PDF. The
template owns presentation (layout, brand, pricing-table arithmetic); the caller
owns content (options, line items, prose).

Run: python demo/travel_agency/servers/design.py   (stdio)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hashlib
import re
from datetime import date
from typing import Any
from urllib.parse import quote

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult
from pydantic import BaseModel, Field

from agency_tools.common import file_result, read_only, state_dir, writes
from agency_tools.documents import TEMPLATES, render_quote_document
from agency_tools.illustrations import _SCENES
from agency_tools.pricing import OFFERS, RESORTS

mcp = FastMCP(
    "design",
    log_level="WARNING",
    instructions=(
        "Castle & Compass brand templates. Pick a template with list_templates, then call render_quote with "
        "the client, trip, 1–3 priced options (itemized line items) and the planning fee. The template "
        "computes subtotals, the fee, totals and per-person prices — use the totals it returns in your email "
        "so the document and the message always agree. The result includes the PDF and page previews."
    ),
)


class LineItem(BaseModel):
    category: str = Field(description="Resort, Tickets, Dining, Flights, Transfers, Protection, ...")
    description: str = Field(description="What the customer is buying, e.g. '4-day Park Hopper tickets, 2 adults + 2 children'")
    amount: float = Field(description="Price in USD for this line, taxes included where applicable")


class QuoteOption(BaseModel):
    name: str = Field(description="Customer-facing option name, e.g. 'Option A — Monorail Magic'")
    resort_id: str | None = Field(default=None, description="Resort id from the resorts tool (adds the resort artwork + highlights)")
    resort: str | None = None
    room: str | None = None
    tickets: str | None = Field(default=None, description="e.g. '4-day Park Hopper'")
    dining: str | None = Field(default=None, description="Dining plan name, or omit for pay-as-you-go")
    flights: str | None = Field(default=None, description="e.g. 'JetBlue nonstop BOS–MCO'")
    summary: str | None = Field(default=None, description="One or two sentences describing the option")
    why: str | None = Field(default=None, description="Why this option suits this family (advisor voice)")
    highlights: list[str] = Field(default_factory=list, description="Up to 4 short highlights (defaults to the resort's)")
    notes: list[str] = Field(default_factory=list, description="'Good to know' bullets (offers applied, date tips, ...)")
    line_items: list[LineItem]
    deposit_due: float | None = Field(default=None, description="Deposit needed to reserve, if known")


class Trip(BaseModel):
    title: str | None = Field(default=None, description="Cover title, e.g. 'Your Walt Disney World Vacation'")
    start_date: str = Field(description="Arrival date YYYY-MM-DD")
    end_date: str = Field(description="Departure date YYYY-MM-DD")
    party: str = Field(description="e.g. '2 adults + 2 children (ages 6, 9)'")
    party_size: int = Field(description="Number of travelers, for per-person pricing")


class ServiceFee(BaseModel):
    label: str = "Planning fee"
    percent: float = Field(default=0, description="Percent of each option's subtotal")
    minimum: float | None = None
    maximum: float | None = None
    flat: float = Field(default=0, description="Flat amount added after percent/min/max")
    note: str | None = Field(default=None, description="Shown under the comparison table")
    terms: str | None = Field(default=None, description="Fee terms sentence for the fine print")


class Advisor(BaseModel):
    name: str
    email: str | None = None
    phone: str | None = None


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-") or "client"


@mcp.tool(annotations=read_only("List brand templates"))
def list_templates() -> dict[str, Any]:
    """The agency's brand templates with what each is for."""
    return {
        "templates": [
            {"template_id": key, "name": t["name"], "description": t["description"], "best_for": t["best_for"], "max_options": t["max_options"]}
            for key, t in TEMPLATES.items()
        ],
        "hero_scenes": sorted(_SCENES),
        "resort_artwork": sorted(RESORTS),
        "offer_ids": [offer["id"] for offer in OFFERS],
    }


@mcp.tool(annotations=writes("Render a quote document", idempotent=True))
def render_quote(
    template_id: str,
    client_name: str,
    trip: Trip,
    options: list[QuoteOption],
    service_fee: ServiceFee | None = None,
    quote_ref: str | None = None,
    intro: str | None = None,
    recommendation: str | None = None,
    closing: str | None = None,
    next_steps: list[str] | None = None,
    offer_ids: list[str] | None = None,
    valid_until: str | None = None,
    advisor: Advisor | None = None,
    hero_scene: str | None = None,
    save_to_drive_folder: str | None = None,
) -> CallToolResult:
    """Fill a brand template and export it as a PDF (plus page previews).

    The template computes each option's subtotal, planning fee (percent of subtotal, clamped to
    minimum/maximum, plus any flat amount), total and per-person price; those numbers come back in
    `options` — quote them verbatim. `save_to_drive_folder` (e.g. 'Clients/Smith Family') also files
    the PDF in the shared drive.
    """
    if template_id not in TEMPLATES:
        raise ValueError(f"unknown template {template_id!r}; call list_templates")
    template = TEMPLATES[template_id]
    if not options:
        raise ValueError("at least one option is required")
    if len(options) > template["max_options"]:
        raise ValueError(f"{template['name']} fits at most {template['max_options']} options")
    for option in options:
        if not option.line_items:
            raise ValueError(f"option {option.name!r} has no line items")
    start, end = date.fromisoformat(trip.start_date[:10]), date.fromisoformat(trip.end_date[:10])
    if end <= start:
        raise ValueError("trip end_date must be after start_date")
    ref = quote_ref or "CC-" + hashlib.sha1(f"{client_name}{trip.start_date}".encode()).hexdigest()[:8].upper()
    data = {
        "client": {"name": client_name},
        "trip": {"title": trip.title, "start": start, "end": end, "party": trip.party, "party_size": trip.party_size},
        "options": [option.model_dump() for option in options],
        "service_fee": service_fee.model_dump() if service_fee else None,
        "quote_ref": ref,
        "intro": intro,
        "recommendation": recommendation,
        "closing": closing,
        "next_steps": next_steps,
        "offer_ids": offer_ids or [],
        "valid_until": valid_until,
        "advisor": advisor.model_dump() if advisor else None,
        "hero_scene": hero_scene if hero_scene in _SCENES else None,
        "prepared_on": date.today().isoformat(),
    }
    doc, computed = render_quote_document(template_id, data)
    pdf = doc.to_pdf()
    display_client = client_name.removeprefix("the ").strip()
    kind = "Walt Disney World Proposal" if template_id.startswith("wdw") else "Disney Cruise Line Proposal"
    filename = f"{display_client} - {kind} ({ref}).pdf"
    exports = state_dir("design", "exports", ref)
    (exports / filename).write_bytes(pdf)
    drive_path = None
    if save_to_drive_folder:
        folder = state_dir("drive", "files", *[part for part in save_to_drive_folder.strip("/").split("/") if part not in ("", ".", "..")])
        (folder / filename).write_bytes(pdf)
        drive_path = f"/{save_to_drive_folder.strip('/')}/{filename}"
    previews = [doc.render_png(0, scale=0.9), doc.render_png(1, scale=0.9)] if len(doc.pages) > 1 else [doc.render_png(0, scale=0.9)]
    summary = {
        "design_id": f"dsn_{ref}",
        "template_id": template_id,
        "template": template["name"],
        "quote_ref": ref,
        "filename": filename,
        "pages": len(doc.pages),
        "size_bytes": len(pdf),
        "options": [
            {"name": c.name, "subtotal": c.subtotal, "planning_fee": c.fee, "total": c.total, "per_person": c.per_person, "deposit_due": c.deposit}
            for c in computed
        ],
        "share_url": f"https://design.castleandcompass.example/view/{ref}",
        "saved_to_drive": drive_path,
        "previews": "page 1 (cover) and page 2 (options at a glance) attached as images",
    }
    uri = f"design://exports/{ref}/{quote(filename)}"
    return file_result(summary, files=[(uri, "application/pdf", pdf)], images=previews)


if __name__ == "__main__":
    mcp.run()
