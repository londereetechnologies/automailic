"""Air Desk — the agency's airfare search (mock MCP server).

Run: python demo/travel_agency/servers/flights.py   (stdio)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from datetime import timedelta
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from agency_tools.common import read_only
from agency_tools.pricing import DEMO_NOTICE, make_party, parse_date, search_flights

mcp = FastMCP(
    "flights",
    log_level="WARNING",
    instructions=(
        "Round-trip airfare to Orlando (MCO). Fares are per person, taxes included; children 2+ need a seat, "
        "under 2 fly as lap infants for free. Tuesday/Wednesday departures are usually cheapest. "
        "All fares are fictional demo data."
    ),
)


@mcp.tool(annotations=read_only("Search flights"))
def search_round_trips(
    origin: str,
    depart_date: str,
    return_date: str,
    adults: int,
    child_ages: list[int] | None = None,
    cabin: Literal["economy", "premium", "first"] = "economy",
) -> dict[str, Any]:
    """Round-trip options from an origin airport code (e.g. BOS, ORD, ATL, SEA) to MCO, cheapest first."""
    party = make_party(adults, child_ages)
    seated_children = sum(1 for age in party.child_ages if age >= 2)
    return search_flights(
        origin,
        parse_date(depart_date),
        parse_date(return_date),
        adults=party.adults,
        children=seated_children,
        infants=party.infants,
        cabin=cabin,
    )


@mcp.tool(annotations=read_only("Flexible-date fares"))
def flexible_dates(
    origin: str,
    depart_date: str,
    return_date: str,
    adults: int,
    child_ages: list[int] | None = None,
    flex_days: int = 2,
) -> dict[str, Any]:
    """Cheapest fare for each departure shift of ±flex_days (same trip length), cheapest first."""
    party = make_party(adults, child_ages)
    seated_children = sum(1 for age in party.child_ages if age >= 2)
    depart, ret = parse_date(depart_date), parse_date(return_date)
    flex_days = max(0, min(int(flex_days), 5))
    rows = []
    for shift in range(-flex_days, flex_days + 1):
        result = search_flights(
            origin, depart + timedelta(days=shift), ret + timedelta(days=shift), party.adults, seated_children, party.infants
        )
        cheapest = result["options"][0]
        rows.append(
            {
                "depart": result["depart"],
                "return": result["return"],
                "weekday": (depart + timedelta(days=shift)).strftime("%A"),
                "cheapest_carrier": cheapest["carrier"],
                "fare_per_person": cheapest["fare_per_person"],
                "total": cheapest["total"],
            }
        )
    rows.sort(key=lambda row: row["total"])
    return {"origin": origin.upper(), "party": party.describe(), "dates": rows, "notice": DEMO_NOTICE}


if __name__ == "__main__":
    mcp.run()
