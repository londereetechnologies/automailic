"""Park Ticket Pricing — the agency's theme-park ticket calculator (mock MCP server).

Run: python demo/travel_agency/servers/tickets.py   (stdio)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from datetime import timedelta
from typing import Any

from mcp.server.fastmcp import FastMCP

from agency_tools.common import read_only
from agency_tools.pricing import DEMO_NOTICE, make_party, parse_date, price_tickets

mcp = FastMCP(
    "tickets",
    log_level="WARNING",
    instructions=(
        "Date-based Walt Disney World theme park tickets. Price depends on the first park day and the number "
        "of days; children 3–9 pay the child price, under 3 are free. Add-ons: Park Hopper, Lightning Lane "
        "Multi Pass (priced per day), Water Park and Sports. Use ticket_calendar to find a cheaper start date. "
        "All prices are fictional demo data."
    ),
)


@mcp.tool(annotations=read_only("Price park tickets"))
def price_park_tickets(
    start_date: str,
    days: int,
    adults: int,
    child_ages: list[int] | None = None,
    park_hopper: bool = False,
    lightning_lane_multi_pass: bool = False,
    water_parks: bool = False,
) -> dict[str, Any]:
    """Price multi-day park tickets for the whole party (1–10 days, dates YYYY-MM-DD), with optional add-ons.
    Returns per-ticket adult/child prices, add-on costs and the party total."""
    party = make_party(adults, child_ages)
    return price_tickets(
        parse_date(start_date),
        days,
        party,
        park_hopper=park_hopper,
        lightning_lane_multi_pass=lightning_lane_multi_pass,
        water_parks=water_parks,
    )


@mcp.tool(annotations=read_only("Ticket price calendar"))
def ticket_calendar(
    start_date: str,
    days: int,
    adults: int,
    child_ages: list[int] | None = None,
    window_days: int = 7,
    park_hopper: bool = False,
) -> dict[str, Any]:
    """Party ticket totals for each possible first park day in a window around start_date,
    cheapest first — useful when the family's dates are flexible."""
    party = make_party(adults, child_ages)
    center = parse_date(start_date)
    window_days = max(1, min(int(window_days), 21))
    rows = []
    for offset in range(-window_days, window_days + 1):
        day = center + timedelta(days=offset)
        priced = price_tickets(day, days, party, park_hopper=park_hopper)
        rows.append({"start_date": day.isoformat(), "weekday": day.strftime("%A"), "season": priced["season"], "total": priced["total"]})
    rows.sort(key=lambda row: row["total"])
    return {"days": days, "party": party.describe(), "park_hopper": park_hopper, "calendar": rows, "notice": DEMO_NOTICE}


if __name__ == "__main__":
    mcp.run()
