"""Dining Plan Pricing — the agency's dining-plan calculator (mock MCP server).

Run: python demo/travel_agency/servers/dining.py   (stdio)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from agency_tools.common import read_only
from agency_tools.pricing import DEMO_NOTICE, DINING_PLANS, make_party, price_dining

mcp = FastMCP(
    "dining",
    log_level="WARNING",
    instructions=(
        "Disney dining plans, priced per person per night for every night of a package stay (ages 3+). "
        "A dining plan requires a resort + ticket package. All prices are fictional demo data."
    ),
)


@mcp.tool(annotations=read_only("List dining plans"))
def list_dining_plans() -> dict[str, Any]:
    """Available dining plans with what each includes and per-night adult/child prices."""
    return {
        "plans": [
            {"plan": key, "name": plan["name"], "includes": plan["includes"], "adult_per_night": plan["adult"], "child_per_night": plan["child"]}
            for key, plan in DINING_PLANS.items()
        ],
        "notice": DEMO_NOTICE,
    }


@mcp.tool(annotations=read_only("Price a dining plan"))
def price_dining_plan(
    plan: Literal["quick-service", "standard"],
    nights: int,
    adults: int,
    child_ages: list[int] | None = None,
) -> dict[str, Any]:
    """Total cost of a dining plan for the whole party for the stay, including tax."""
    return price_dining(plan, nights, make_party(adults, child_ages))


if __name__ == "__main__":
    mcp.run()
