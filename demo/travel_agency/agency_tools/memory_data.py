"""Seed memories + persistence for the mock Agency Memory server.

A knowledge graph in the shape of the reference MCP memory server — entities
with observations, plus named relations — SEGMENTED on two axes:

* each entity's ``sphere``: ``external`` (clients, travelers, vendors, partners)
  or ``internal`` (agency staff, internal policies, the agency itself);
* each observation's ``visibility``: ``client_facing`` (safe to use in customer
  communications) or ``internal`` (never disclosed to customers or vendors).

Everything is FICTIONAL demo data, consistent with the Client & Vendor Desk
seed (``crm_data``). Edits persist to ``state_dir("memory")/memory.json``,
seeded from this module on first run; ``reset_state()`` — or
``python servers/memory.py --reset`` — restores the seed.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from .common import load_json, save_json, state_dir

SEED_VERSION = 1

CLIENT_FACING = "client_facing"
INTERNAL = "internal"
VISIBILITIES = (CLIENT_FACING, INTERNAL)

EXTERNAL_SPHERE = "external"
INTERNAL_SPHERE = "internal"
SPHERES = (EXTERNAL_SPHERE, INTERNAL_SPHERE)

CF, IN = CLIENT_FACING, INTERNAL


def _entity(name: str, entity_type: str, sphere: str, observations: list[tuple[str, str, str]]) -> dict[str, Any]:
    """``observations`` are (visibility, date learned, text)."""
    return {
        "name": name,
        "entity_type": entity_type,
        "sphere": sphere,
        "observations": [{"text": text, "visibility": vis, "added": added} for vis, added, text in observations],
    }


ENTITIES: list[dict[str, Any]] = [
    # ------------------------------------------------------------ external: clients & travelers
    _entity("Garcia family", "client", EXTERNAL_SPHERE, [
        (CF, "2025-01-17", "CRM client CL-1042; primary contact Maria Garcia (maria.garcia@example.net)."),
        (CF, "2025-04-21", "Loved the pool at Disney's Coronado Springs Resort on their April 2025 trip — pool time is a must."),
        (CF, "2025-01-17", "Prefer quieter resorts to high-energy ones."),
        (CF, "2025-04-21", "The kids are big Star Wars fans — Galaxy's Edge was the highlight of 2025."),
        (CF, "2025-01-17", "Mateo has a peanut allergy — flag it on every dining reservation."),
        (CF, "2025-01-17", "Grandmother Rosa Hernandez uses a mobility scooter (ECV) when she travels with them."),
        (CF, "2025-01-17", "Usually drive down from Atlanta instead of flying."),
        (IN, "2025-03-22", "Final payment on the 2025 trip arrived 9 days late — start final-payment reminders 45 days before arrival."),
        (IN, "2025-01-24", "Price-sensitive: asked about payment plans in 2025 — show the payment schedule and a value option."),
    ]),
    _entity("Mateo Garcia", "traveler", EXTERNAL_SPHERE, [
        (CF, "2025-01-17", "Peanut allergy — must be noted on every dining reservation."),
    ]),
    _entity("Rosa Hernandez", "traveler", EXTERNAL_SPHERE, [
        (CF, "2025-01-17", "Maria Garcia's mother; joins the Garcias on some trips."),
        (CF, "2025-01-17", "Uses a mobility scooter (ECV) — needs ECV-accessible transfers and a room near the lobby or elevators."),
    ]),
    _entity("Chen family", "client", EXTERNAL_SPHERE, [
        (CF, "2023-09-14", "CRM client CL-1017; primary contact David Chen (david.chen@example.org)."),
        (CF, "2024-06-28", "Prefer Deluxe resorts on the Magic Kingdom monorail loop — stayed at Disney's Polynesian Village Resort in 2024."),
        (CF, "2024-06-28", "Rope drop every park day — plan early starts and first-hour rides."),
        (CF, "2024-06-28", "Enjoyed the Disney Dining Plan's table-service meals in 2024."),
        (IN, "2024-07-02", "VIP — one of our highest-spending families ($14,920 in 2024) and they refer friends."),
        (IN, "2026-05-12", "Owner-approved $100 dining credit comp on their next booking — a thank-you for referring the Okafors."),
    ]),
    _entity("Okafor family", "client", EXTERNAL_SPHERE, [
        (CF, "2026-05-11", "CRM client CL-1095; primary contact Grace Okafor (grace.okafor@example.com)."),
        (CF, "2026-05-14", "Referred to us by the Chen family; planning a first Walt Disney World trip, nothing booked yet."),
        (IN, "2026-05-11", "Referral from a VIP family — white-glove service, and thank the Chens if they book."),
    ]),
    _entity("Anika Patel", "client", EXTERNAL_SPHERE, [
        (CF, "2025-11-28", "CRM client CL-1088; asked for a spring-break 2026 quote (CC-2026-0031) but didn't book."),
        (IN, "2025-12-15", "Lost CC-2026-0031 on price — about $1,200 over her budget. Lead with value options next time."),
    ]),
    # ------------------------------------------------------------ external: resorts & vendors
    _entity("Disney's Coronado Springs Resort", "resort", EXTERNAL_SPHERE, [
        (CF, "2025-04-21", "Moderate resort in the Animal Kingdom area with buses to every park."),
        (CF, "2025-04-21", "Lakeside and relatively quiet, with a Mayan-pyramid feature pool and waterslide."),
    ]),
    _entity("Disney's Polynesian Village Resort", "resort", EXTERNAL_SPHERE, [
        (CF, "2024-06-28", "Deluxe resort on the Magic Kingdom monorail loop, with fireworks views from the beach."),
    ]),
    _entity("Walt Disney Travel Company", "vendor", EXTERNAL_SPHERE, [
        (CF, "2026-01-05", "Packages need a $200 deposit; final payment is due 30 days before arrival."),
    ]),
    _entity("Sunshine Transfers", "vendor", EXTERNAL_SPHERE, [
        (CF, "2026-01-05", "Private van between MCO and any Walt Disney World resort: $165 each way for up to 6 guests; car seats free on request."),
        (CF, "2026-01-05", "ECV/wheelchair-accessible vans need at least 7 days' notice."),
        (IN, "2026-02-18", "Dispatch handles accessibility requests faster by phone than by email."),
    ]),
    _entity("Harbor Travel Protection", "vendor", EXTERNAL_SPHERE, [
        (CF, "2026-01-05", "Plans typically run about 6–9% of the insured trip cost."),
        (CF, "2026-01-05", "Buy within 14 days of the first deposit to include the pre-existing-condition waiver."),
    ]),
    # ------------------------------------------------------------ internal: staff, policy, the agency
    _entity("Priya Shah", "staff", INTERNAL_SPHERE, [
        (IN, "2026-01-05", "Family vacation advisor — handles our returning families."),
        (IN, "2026-08-30", "Out of office Oct 12–16, 2027 — Alex Rivera covers urgent requests for her clients."),
    ]),
    _entity("Alex Rivera", "staff", INTERNAL_SPHERE, [
        (IN, "2026-01-05", "Owner and senior advisor; handles VIP families and approves comps and exceptions."),
    ]),
    _entity("Sam Okoro", "staff", INTERNAL_SPHERE, [
        (IN, "2026-01-05", "Advisor for new leads and first-time Disney families."),
    ]),
    _entity("Quote style guide", "policy", INTERNAL_SPHERE, [
        (IN, "2026-01-05", "Always present 2–3 options, including one value-conscious option."),
        (IN, "2026-01-05", "Always mention travel protection."),
        (IN, "2026-01-05", "Never promise availability until it's booked — rates and rooms can change."),
        (IN, "2026-01-05", "Sign every quote as the client's assigned advisor."),
    ]),
    _entity("Castle & Compass Travel", "agency", INTERNAL_SPHERE, [
        (IN, "2026-01-05", "Disney-specialist travel agency of about 10 people: Walt Disney World packages and Disney Cruise Line."),
    ]),
]

RELATIONS: list[dict[str, str]] = [
    {"from": "Garcia family", "relation": "advised_by", "to": "Priya Shah"},
    {"from": "Chen family", "relation": "advised_by", "to": "Alex Rivera"},
    {"from": "Okafor family", "relation": "advised_by", "to": "Alex Rivera"},
    {"from": "Anika Patel", "relation": "advised_by", "to": "Sam Okoro"},
    {"from": "Chen family", "relation": "referred", "to": "Okafor family"},
    {"from": "Garcia family", "relation": "loved", "to": "Disney's Coronado Springs Resort"},
    {"from": "Chen family", "relation": "stayed_at", "to": "Disney's Polynesian Village Resort"},
    {"from": "Mateo Garcia", "relation": "member_of", "to": "Garcia family"},
    {"from": "Rosa Hernandez", "relation": "travels_with", "to": "Garcia family"},
    {"from": "Priya Shah", "relation": "backed_up_by", "to": "Alex Rivera"},
]

# ----------------------------------------------------------------- persistence


def state_path() -> Path:
    return state_dir("memory") / "memory.json"


def seed_state() -> dict[str, Any]:
    return {"seed_version": SEED_VERSION, "entities": copy.deepcopy(ENTITIES), "relations": copy.deepcopy(RELATIONS)}


def load_state() -> dict[str, Any]:
    """The live memory graph; seeds ``memory.json`` on first use (or when the seed version changed)."""
    path = state_path()
    state = load_json(path, None)
    if not isinstance(state, dict) or state.get("seed_version") != SEED_VERSION:
        state = seed_state()
        save_json(path, state)
    return state


def save_state(state: dict[str, Any]) -> None:
    save_json(state_path(), state)


def reset_state() -> dict[str, Any]:
    """Discard every edit and restore the seed memories (tests and demo resets)."""
    state = seed_state()
    save_state(state)
    return state
