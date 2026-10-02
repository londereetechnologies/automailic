"""Resort Rate Desk — the agency's resort availability & pricing tool (mock MCP server).

Run: python demo/travel_agency/servers/resorts.py   (stdio)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from agency_tools.common import read_only
from agency_tools.pricing import DEMO_NOTICE, RESORTS, make_party, offers_for, parse_date, price_room

mcp = FastMCP(
    "resorts",
    log_level="WARNING",
    instructions=(
        "Walt Disney World resort rates. Rates are per room per night and vary by season and weekday; "
        "limited-time room offers are applied automatically when the stay qualifies. Use compare_resorts "
        "to find the cheapest options for a party and dates, then check_rates for the itemized price of "
        "the room you'll quote. All prices are fictional demo data."
    ),
)

Tier = Literal["value", "moderate", "deluxe"]


@mcp.tool(annotations=read_only("List resorts"))
def list_resorts(tier: Tier | None = None) -> dict[str, Any]:
    """List Walt Disney World resorts with tier, location, transportation, highlights and room types."""
    resorts = []
    for resort_id, resort in RESORTS.items():
        if tier and resort["tier"] != tier:
            continue
        resorts.append(
            {
                "resort_id": resort_id,
                "name": resort["name"],
                "tier": resort["tier"],
                "area": resort["area"],
                "transport": resort["transport"],
                "highlights": resort["highlights"],
                "rooms": [
                    {"room_code": code, "room": label, "sleeps": sleeps, "rates_from": rate}
                    for code, (label, sleeps, rate) in resort["rooms"].items()
                ],
            }
        )
    return {"resorts": resorts, "notice": DEMO_NOTICE}


@mcp.tool(annotations=read_only("Check room rates"))
def check_rates(
    resort_id: str,
    room_code: str,
    check_in: str,
    nights: int,
    adults: int,
    child_ages: list[int] | None = None,
) -> dict[str, Any]:
    """Itemized price for one room type: nightly rates by season, rooms needed for the party,
    any automatically applied room offer, taxes and the total. Dates are YYYY-MM-DD."""
    party = make_party(adults, child_ages)
    return price_room(resort_id, room_code, parse_date(check_in), nights, party)


@mcp.tool(annotations=read_only("Compare resorts"))
def compare_resorts(
    check_in: str,
    nights: int,
    adults: int,
    child_ages: list[int] | None = None,
    tier: Tier | None = None,
) -> dict[str, Any]:
    """Cheapest room at every resort (optionally one tier) for the party and dates, sorted by total,
    with offers applied. Use it to build good/better/best options or to find savings."""
    party = make_party(adults, child_ages)
    start = parse_date(check_in)
    rows = []
    for resort_id, resort in RESORTS.items():
        if tier and resort["tier"] != tier:
            continue
        best = None
        for code, (_label, sleeps, _rate) in resort["rooms"].items():
            quote = price_room(resort_id, code, start, nights, party)
            if best is None or quote["total"] < best["total"]:
                best = quote
        if best is None:
            continue
        rows.append(
            {
                "resort_id": resort_id,
                "resort": best["resort"],
                "tier": best["tier"],
                "room_code": best["room_code"],
                "room": best["room"],
                "rooms_needed": best["rooms_needed"],
                "offer": best["offer"],
                "discount": best["discount"],
                "total": best["total"],
                "avg_per_night": round(best["total"] / nights, 2),
            }
        )
    rows.sort(key=lambda row: row["total"])
    return {"check_in": start.isoformat(), "nights": nights, "party": party.describe(), "results": rows, "notice": DEMO_NOTICE}


@mcp.tool(annotations=read_only("List room offers"))
def list_offers(check_in: str, nights: int) -> dict[str, Any]:
    """Limited-time room offers that overlap the stay (all tiers), with eligible night counts."""
    start = parse_date(check_in)
    offers = []
    for tier in ("value", "moderate", "deluxe"):
        for offer in offers_for(tier, start, nights):
            if all(existing["id"] != offer["id"] for existing in offers):
                offers.append(offer)
    return {
        "check_in": start.isoformat(),
        "nights": nights,
        "offers": offers,
        "tip": "Offers change the math: a Deluxe resort with 25% off can land close to a Moderate at full price.",
        "notice": DEMO_NOTICE,
    }


if __name__ == "__main__":
    mcp.run()
