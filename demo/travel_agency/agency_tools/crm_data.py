"""Seed data + persistence for the mock Client & Vendor Desk (the agency's CRM).

Everything here is FICTIONAL demo data for the Castle & Compass Travel sandbox:
clients (contacts, travelers with birthdates, client-safe preferences, trip
history, quotes, an activity timeline and staff-only internal notes), vendors
(support desks, booking portals, policies, and an ``internal`` block holding
the agency's economics), and staff.

Edits made through the MCP tools persist to ``state_dir("crm")/crm.json``,
seeded from this module on first run. Vendors and staff are read-only and always
come straight from this module. ``reset_state()`` — or
``python servers/crm.py --reset`` — restores the seed; bump ``SEED_VERSION``
when the seed changes and stale state files are re-seeded automatically.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from .common import load_json, save_json, state_dir

SEED_VERSION = 1

AGENCY_NAME = "Castle & Compass Travel"
INTERNAL_CLIENT_LABEL = "INTERNAL — never share with the client"
INTERNAL_VENDOR_LABEL = "INTERNAL — agency economics; never share with clients"

QUOTE_YEAR = 2027
LAST_QUOTE_NUMBER = 47  # CC-2027-0047 was the last 2027 quote issued; the next one is CC-2027-0048

# ----------------------------------------------------------------------- staff

STAFF: list[dict[str, Any]] = [
    {
        "staff_id": "ST-ALEX",
        "name": "Alex Rivera",
        "title": "Owner & Senior Travel Advisor",
        "email": "alex@castleandcompass.example",
        "phone": "(407) 555-0143",
        "handles": "VIP families, Deluxe resorts and Disney Cruise Line; approves comps and exceptions.",
    },
    {
        "staff_id": "ST-PRIYA",
        "name": "Priya Shah",
        "title": "Family Vacation Advisor",
        "email": "priya@castleandcompass.example",
        "phone": "(407) 555-0144",
        "handles": "Returning families.",
    },
    {
        "staff_id": "ST-SAM",
        "name": "Sam Okoro",
        "title": "Travel Advisor",
        "email": "sam@castleandcompass.example",
        "phone": "(407) 555-0145",
        "handles": "New leads and first-time Disney families.",
    },
]

NEW_LEAD_ADVISOR = "ST-SAM"

# --------------------------------------------------------------------- vendors

VENDORS: list[dict[str, Any]] = [
    {
        "vendor_id": "V-WDTC",
        "name": "Walt Disney Travel Company",
        "category": "packages",
        "supplies": "Walt Disney World vacation packages: resort room + theme park tickets, with optional dining plans and add-ons.",
        "support": {
            "desk": "Travel Agent Support",
            "phone": "(407) 555-0170",
            "email": "agent.support@wdtc.example",
            "hours": "Daily 8 AM–10 PM ET",
        },
        "booking_portal": "https://agents.wdtc.example",
        "policies": {
            "deposit": "$200 per package, due at booking.",
            "final_payment": "Due 30 days before arrival; packages still carrying a balance after that are cancelled.",
            "changes": "Dates, resort and tickets can change until final payment, at current rates and availability.",
            "cancellation": (
                "More than 30 days before arrival: full refund. 30–6 days: the $200 deposit is forfeited. "
                "5 days or fewer: 100% of the package price."
            ),
            "dining_plans": "A dining plan must cover every night of the package for everyone in the room ages 3+.",
        },
        "internal": {
            "label": INTERNAL_VENDOR_LABEL,
            "commission_percent": 10.0,
            "notes": ["Commission is paid on the package price (excluding taxes) after the guests travel."],
        },
    },
    {
        "vendor_id": "V-DCL",
        "name": "Disney Cruise Line",
        "category": "cruise",
        "supplies": "Disney Cruise Line sailings: staterooms, onboard dining and entertainment, port fees and taxes.",
        "support": {
            "desk": "Travel Agent Reservations",
            "phone": "(800) 555-0134",
            "email": "ta.reservations@dcl.example",
            "hours": "Mon–Sat 8 AM–8 PM ET",
        },
        "booking_portal": "https://agents.dcl.example",
        "policies": {
            "deposit": "20% of the cruise fare per stateroom, due at booking.",
            "final_payment": "Due 90 days before sailing (120 days for Concierge staterooms).",
            "gratuities": "Not included — suggested crew gratuities are added to the onboard account.",
            "cancellation": "Penalties start at final payment and rise to 100% of the fare inside 14 days of sailing.",
            "documents": "Every guest needs a passport or approved travel documents with names matching the booking exactly.",
        },
        "internal": {
            "label": INTERNAL_VENDOR_LABEL,
            "commission_percent": 10.0,
            "notes": ["Commission is on the cruise fare only — not on port fees, taxes or gratuities."],
        },
    },
    {
        "vendor_id": "V-AIR",
        "name": "Skyway Air Consolidators",
        "category": "air",
        "supplies": "Airfare on major U.S. carriers; we ticket our clients' flights through them.",
        "support": {
            "desk": "Agency Ticketing Desk",
            "phone": "(888) 555-0158",
            "email": "ticketing@skywayair.example",
            "hours": "Mon–Fri 7 AM–9 PM ET; weekend emergency line",
        },
        "booking_portal": "https://book.skywayair.example",
        "policies": {
            "holds": "Fares can be held for 24 hours and are not guaranteed until ticketed.",
            "payment": "Airfare is paid in full when ticketed.",
            "names": "Traveler names must match government ID exactly; names can't be changed after ticketing.",
            "changes": "Changes and cancellations follow each airline's fare rules; basic economy can't be changed.",
        },
        "internal": {
            "label": INTERNAL_VENDOR_LABEL,
            "fare_type": "Net fares — no commission; the agency sets the selling fare.",
            "ticketing_fee_per_ticket": 25.0,
            "notes": ["Skyway charges the agency $25 for every ticket issued — build it into the selling fare."],
        },
    },
    {
        "vendor_id": "V-INS",
        "name": "Harbor Travel Protection",
        "category": "insurance",
        "supplies": "Travel protection plans: trip cancellation and interruption, emergency medical, travel delay and baggage.",
        "support": {
            "desk": "Agent Services",
            "phone": "(866) 555-0187",
            "email": "agents@harborprotect.example",
            "hours": "Mon–Fri 8 AM–8 PM ET",
        },
        "booking_portal": "https://agents.harborprotect.example",
        "policies": {
            "pricing": "Plans typically cost about 6–9% of the insured trip cost, depending on traveler ages and trip cost.",
            "pre_existing_waiver": "Buy within 14 days of the first trip deposit to include the pre-existing-condition waiver.",
            "cancel_for_any_reason": "Optional upgrade (about 40% more premium) that reimburses 75% of non-refundable costs.",
            "free_look": "Full refund within 10 days of purchase if the trip hasn't started.",
        },
        "internal": {
            "label": INTERNAL_VENDOR_LABEL,
            "commission_percent": 25.0,
            "notes": ["Offer protection on every quote because it's right for the client — never because of the commission."],
        },
    },
    {
        "vendor_id": "V-XFER",
        "name": "Sunshine Transfers",
        "category": "transfers",
        "supplies": "Private van transfers between Orlando International Airport (MCO) and Walt Disney World resorts.",
        "support": {
            "desk": "Dispatch",
            "phone": "(407) 555-0191",
            "email": "dispatch@sunshinetransfers.example",
            "hours": "24/7",
        },
        "booking_portal": "https://book.sunshinetransfers.example",
        "policies": {
            "price": "$165 each way for a private van, up to 6 guests with luggage.",
            "car_seats": "Car seats and boosters are free on request.",
            "accessible_vans": "Wheelchair/ECV-accessible vans need at least 7 days' notice ($40 extra each way).",
            "booking": "Book at least 72 hours before arrival; the driver meets guests at baggage claim.",
            "cancellation": "Free cancellation up to 24 hours before pickup.",
        },
        "internal": {
            "label": INTERNAL_VENDOR_LABEL,
            "commission_percent": 0.0,
            "notes": ["Net rate with no commission — we pass the price through at cost."],
        },
    },
]

VENDOR_CATEGORIES = ("packages", "cruise", "air", "insurance", "transfers")

# --------------------------------------------------------------------- clients

CLIENTS: list[dict[str, Any]] = [
    {
        "client_id": "CL-1017",
        "name": "Chen family",
        "status": "past_client",
        "vip": True,
        "client_since": "2023-09-12",
        "source": "web form",
        "advisor_id": "ST-ALEX",
        "referred_by": None,
        "contacts": [
            {
                "name": "David Chen",
                "role": "primary",
                "email": "david.chen@example.org",
                "phone": "(312) 555-0147",
                "preferred_contact": "email",
            }
        ],
        "home_airport": {"code": "ORD", "note": "Fly nonstop from Chicago O'Hare."},
        "travelers": [
            {"name": "David Chen", "relationship": "parent", "birthdate": "1979-06-03"},
            {"name": "Lily Chen", "relationship": "parent", "birthdate": "1981-10-22"},
            {"name": "Ethan Chen", "relationship": "son", "birthdate": "2011-08-14"},
            {"name": "Nora Chen", "relationship": "daughter", "birthdate": "2014-12-05"},
        ],
        "occasional_travelers": [],
        "preferences": [
            "Deluxe resorts on the Magic Kingdom monorail loop.",
            "Rope drop every park day — plan early starts and first-hour rides.",
            "Enjoyed the Disney Dining Plan's table-service meals.",
        ],
        "trip_history": [
            {
                "destination": "Walt Disney World",
                "start": "2024-06-15",
                "end": "2024-06-21",
                "nights": 6,
                "resort": "Disney's Polynesian Village Resort",
                "room": "Standard View Room",
                "tickets": "5-day Park Hopper tickets",
                "dining": "Disney Dining Plan",
                "transport": "Nonstop flights from Chicago O'Hare",
                "party": "2 adults + 2 children (ages 12, 9)",
                "total": 14920.0,
                "quote_ref": "CC-2024-0058",
                "vendor_ids": ["V-WDTC", "V-AIR"],
            }
        ],
        "quotes": [
            {
                "quote_ref": "CC-2024-0058",
                "status": "booked",
                "created": "2024-02-05",
                "sent": "2024-02-06",
                "booked": "2024-02-09",
                "amount": 14920.0,
                "summary": "Polynesian Village Resort, 6 nights, 5-day Park Hopper tickets, Disney Dining Plan, flights from ORD.",
            }
        ],
        "activity": [
            {"date": "2023-09-12", "kind": "note", "by": "Alex Rivera",
             "summary": "Web inquiry: summer 2024, family of four, Deluxe resort on the monorail."},
            {"date": "2024-02-06", "kind": "quote_sent", "by": "Alex Rivera", "quote_ref": "CC-2024-0058", "amount": 15380.0,
             "summary": "Sent Polynesian Theme Park View vs Standard View options with Park Hoppers and the Disney Dining Plan."},
            {"date": "2024-02-09", "kind": "booking", "by": "Alex Rivera", "quote_ref": "CC-2024-0058", "amount": 14920.0,
             "summary": "Booked the Polynesian Standard View option with the Disney Dining Plan and ORD flights."},
            {"date": "2024-06-28", "kind": "call", "by": "Alex Rivera",
             "summary": "Welcome-home call: loved the Poly and rope drop; would like to go back in 2027."},
            {"date": "2026-05-11", "kind": "note", "by": "Alex Rivera",
             "summary": "Referred the Okafor family (CL-1095)."},
        ],
        "internal_notes": [
            {"date": "2024-07-02", "author": "Alex Rivera",
             "note": "VIP — one of our top-spending families (2024 trip: $14,920). Keep them with Alex."},
            {"date": "2026-05-12", "author": "Alex Rivera",
             "note": "Comp a $100 dining credit on their next booking (owner approved) — thank-you for referring the Okafors."},
        ],
    },
    {
        "client_id": "CL-1042",
        "name": "Garcia family",
        "status": "past_client",
        "vip": False,
        "client_since": "2025-01-16",
        "source": "web form",
        "advisor_id": "ST-PRIYA",
        "referred_by": None,
        "contacts": [
            {
                "name": "Maria Garcia",
                "role": "primary",
                "email": "maria.garcia@example.net",
                "phone": "(404) 555-0199",
                "preferred_contact": "email",
            }
        ],
        "home_airport": {"code": "ATL", "note": "They usually drive to Orlando (about 6½ hours) rather than fly."},
        "travelers": [
            {"name": "Maria Garcia", "relationship": "parent", "birthdate": "1985-09-14"},
            {"name": "Luis Garcia", "relationship": "parent", "birthdate": "1983-01-27"},
            {"name": "Sofia Garcia", "relationship": "daughter", "birthdate": "2016-03-02"},
            {"name": "Mateo Garcia", "relationship": "son", "birthdate": "2020-05-19", "note": "Peanut allergy."},
        ],
        "occasional_travelers": [
            {
                "name": "Rosa Hernandez",
                "relationship": "grandmother (Maria's mother)",
                "birthdate": "1956-02-11",
                "note": "Uses a mobility scooter (ECV) when she travels with the family.",
            }
        ],
        "preferences": [
            "Quieter resorts rather than high-energy ones.",
            "Pool time matters — they loved the pool at Coronado Springs.",
            "Big Star Wars fans, especially Sofia and Mateo.",
            "Mateo has a peanut allergy — flag it on ALL dining reservations.",
            "Grandmother Rosa Hernandez uses a mobility scooter (ECV) when she travels with them — "
            "plan an accessible room near the lobby and ECV-friendly transportation.",
        ],
        "trip_history": [
            {
                "destination": "Walt Disney World",
                "start": "2025-04-12",
                "end": "2025-04-17",
                "nights": 5,
                "resort": "Disney's Coronado Springs Resort",
                "room": "Standard Room (2 queens)",
                "tickets": "4-day base tickets",
                "dining": "Disney Quick-Service Dining Plan",
                "transport": "Drove from Atlanta",
                "party": "2 adults + 2 children (ages 9, 4)",
                "total": 6480.0,
                "quote_ref": "CC-2025-0087",
                "vendor_ids": ["V-WDTC"],
            }
        ],
        "quotes": [
            {
                "quote_ref": "CC-2025-0087",
                "status": "booked",
                "created": "2025-01-20",
                "sent": "2025-01-21",
                "booked": "2025-01-24",
                "amount": 6480.0,
                "summary": "Coronado Springs, 5 nights (Apr 12–17, 2025), 4-day base tickets, Quick-Service Dining Plan.",
            }
        ],
        "activity": [
            {"date": "2025-01-16", "kind": "note", "by": "Priya Shah",
             "summary": "Web inquiry: first Disney trip with the kids, spring break 2025, driving from Atlanta."},
            {"date": "2025-01-17", "kind": "call", "by": "Priya Shah",
             "summary": "Discovery call: quieter resort, lots of pool time, Star Wars fans; noted Mateo's peanut allergy."},
            {"date": "2025-01-21", "kind": "quote_sent", "by": "Priya Shah", "quote_ref": "CC-2025-0087", "amount": 6480.0,
             "summary": "Sent three options; recommended Coronado Springs."},
            {"date": "2025-01-24", "kind": "booking", "by": "Priya Shah", "quote_ref": "CC-2025-0087", "amount": 6480.0,
             "summary": "Booked Coronado Springs, 5 nights, 4-day base tickets, Quick-Service Dining Plan."},
            {"date": "2025-04-21", "kind": "call", "by": "Priya Shah",
             "summary": "Welcome-home call: loved the Coronado Springs pool; the kids want more Star Wars next time."},
        ],
        "internal_notes": [
            {"date": "2025-01-24", "author": "Priya Shah",
             "note": "Price-sensitive — asked about payment plans before booking."},
            {"date": "2025-03-22", "author": "Priya Shah",
             "note": "Final payment on CC-2025-0087 arrived 9 days late (due Mar 13, paid Mar 22). "
                     "Start final-payment reminders 45 days before arrival next time."},
        ],
    },
    {
        "client_id": "CL-1088",
        "name": "Anika Patel",
        "status": "lead",
        "vip": False,
        "client_since": "2025-11-28",
        "source": "web form",
        "advisor_id": "ST-SAM",
        "referred_by": None,
        "contacts": [
            {
                "name": "Anika Patel",
                "role": "primary",
                "email": "anika.patel@example.com",
                "phone": "(215) 555-0163",
                "preferred_contact": "email",
            }
        ],
        "home_airport": {"code": "PHL", "note": "Philadelphia."},
        "travelers": [
            {"name": "Anika Patel", "relationship": "parent", "birthdate": "1990-07-08"},
            {"name": "Dev Patel", "relationship": "parent", "birthdate": "1989-03-19"},
            {"name": "Asha Patel", "relationship": "daughter", "birthdate": "2019-10-02"},
        ],
        "occasional_travelers": [],
        "preferences": [],
        "inquiry": {
            "received": "2025-11-28",
            "source": "web form",
            "summary": "Spring break 2026 for a family of three; budget about $6,200.",
            "party_description": "2 adults + 1 child",
            "travel_window": "Spring break, March 2026",
        },
        "trip_history": [],
        "quotes": [
            {
                "quote_ref": "CC-2026-0031",
                "status": "not_booked",
                "created": "2025-12-02",
                "sent": "2025-12-03",
                "amount": 7380.0,
                "summary": "Spring break 2026: Caribbean Beach Resort, 5 nights, 4-day Park Hopper tickets, flights from PHL.",
                "outcome": "Not booked — about $1,200 over her budget of roughly $6,200.",
            }
        ],
        "activity": [
            {"date": "2025-11-28", "kind": "note", "by": "Sam Okoro",
             "summary": "Web inquiry: spring break 2026, family of three, budget about $6,200."},
            {"date": "2025-12-03", "kind": "quote_sent", "by": "Sam Okoro", "quote_ref": "CC-2026-0031", "amount": 7380.0,
             "summary": "Sent Caribbean Beach Resort, 5 nights, Park Hopper tickets and flights from PHL."},
            {"date": "2025-12-15", "kind": "call", "by": "Sam Okoro",
             "summary": "Anika declined — over budget. Open to trying again for a 2027 trip."},
        ],
        "internal_notes": [
            {"date": "2025-12-15", "author": "Sam Okoro",
             "note": "Lost on price — about $1,200 over budget. Lead with value options next time "
                     "(Value resort, base tickets, flexible dates)."},
        ],
    },
    {
        "client_id": "CL-1095",
        "name": "Okafor family",
        "status": "lead",
        "vip": False,
        "client_since": "2026-05-11",
        "source": "referral",
        "advisor_id": "ST-ALEX",
        "referred_by": "CL-1017",
        "contacts": [
            {
                "name": "Grace Okafor",
                "role": "primary",
                "email": "grace.okafor@example.com",
                "phone": None,
                "preferred_contact": "email",
            }
        ],
        "home_airport": None,
        "travelers": [{"name": "Grace Okafor", "relationship": "parent", "birthdate": None}],
        "occasional_travelers": [],
        "preferences": [],
        "inquiry": {
            "received": "2026-05-11",
            "source": "referral",
            "summary": "Referred by David Chen; planning a first Walt Disney World trip in 2027.",
            "party_description": None,
            "travel_window": "2027",
        },
        "trip_history": [],
        "quotes": [],
        "activity": [
            {"date": "2026-05-11", "kind": "note", "by": "Alex Rivera",
             "summary": "Referral from David Chen (CL-1017): the Okafors are planning a first Disney trip."},
            {"date": "2026-05-14", "kind": "call", "by": "Alex Rivera",
             "summary": "Intro call with Grace — first Walt Disney World trip in 2027; she'll email when dates are firm."},
        ],
        "internal_notes": [
            {"date": "2026-05-11", "author": "Alex Rivera",
             "note": "Referral from a VIP family — white-glove service, and thank David Chen if they book."},
        ],
    },
]

# ----------------------------------------------------------------- persistence


def state_path() -> Path:
    return state_dir("crm") / "crm.json"


def seed_state() -> dict[str, Any]:
    return {
        "seed_version": SEED_VERSION,
        "clients": copy.deepcopy(CLIENTS),
        "quote_sequence": {str(QUOTE_YEAR): LAST_QUOTE_NUMBER},
    }


def load_state() -> dict[str, Any]:
    """The live CRM state; seeds ``crm.json`` on first use (or when the seed version changed)."""
    path = state_path()
    state = load_json(path, None)
    if not isinstance(state, dict) or state.get("seed_version") != SEED_VERSION:
        state = seed_state()
        save_json(path, state)
    return state


def save_state(state: dict[str, Any]) -> None:
    save_json(state_path(), state)


def reset_state() -> dict[str, Any]:
    """Discard every edit and restore the seed data (tests and demo resets)."""
    state = seed_state()
    save_state(state)
    return state
