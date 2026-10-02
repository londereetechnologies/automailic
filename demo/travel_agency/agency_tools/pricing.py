"""Deterministic pricing data for the mock agency tools.

Everything here is FICTIONAL demo data shaped like the real thing: seasonal
resort rates with weekend uplifts and limited-time room offers, date-based
multi-day theme-park tickets with add-ons, per-night dining plans, and airfare
that varies by route, weekday and season. Deterministic so the same inquiry
always prices the same (tests and demos stay reproducible), but with enough
structure that re-planning (shift dates, change resort tier, drop the hopper)
genuinely moves the total — which is the optimization the agents do by hand.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

DEMO_NOTICE = "Demo data — fictional prices for the Castle & Compass Travel sandbox."

# --------------------------------------------------------------------- party


@dataclass(frozen=True)
class Party:
    adults: int
    child_ages: tuple[int, ...] = ()

    @property
    def ticketed_children(self) -> int:  # ages 3–9 pay child price; under 3 free
        return sum(1 for age in self.child_ages if 3 <= age <= 9)

    @property
    def ticketed_adults(self) -> int:  # 10+ pays adult price
        return self.adults + sum(1 for age in self.child_ages if age >= 10)

    @property
    def infants(self) -> int:
        return sum(1 for age in self.child_ages if age < 3)

    @property
    def size(self) -> int:
        return self.adults + len(self.child_ages)

    def describe(self) -> str:
        parts = [f"{self.adults} adult{'s' if self.adults != 1 else ''}"]
        if self.child_ages:
            ages = ", ".join(str(a) for a in self.child_ages)
            parts.append(f"{len(self.child_ages)} child{'ren' if len(self.child_ages) != 1 else ''} (ages {ages})")
        return " + ".join(parts)


def make_party(adults: int, child_ages: list[int] | None) -> Party:
    if adults < 1:
        raise ValueError("at least one adult is required")
    ages = tuple(int(a) for a in (child_ages or []))
    if any(a < 0 or a > 17 for a in ages):
        raise ValueError("child ages must be between 0 and 17")
    return Party(adults=int(adults), child_ages=ages)


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ValueError(f"dates must be YYYY-MM-DD, got {value!r}") from exc


def money(value: float) -> float:
    return round(float(value) + 1e-9, 2)


# -------------------------------------------------------------------- seasons

# (start MM-DD, end MM-DD inclusive, name, factor). First match wins; default "regular".
_SEASONS = [
    ("12-18", "12-31", "holiday", 1.38),
    ("01-01", "01-02", "holiday", 1.38),
    ("03-12", "04-18", "spring break", 1.24),
    ("06-01", "07-31", "summer peak", 1.18),
    ("11-21", "11-29", "thanksgiving", 1.22),
    ("01-03", "02-11", "value", 0.84),
    ("08-10", "09-30", "late-summer value", 0.86),
]


def season_for(day: date) -> tuple[str, float]:
    key = day.strftime("%m-%d")
    for start, end, name, factor in _SEASONS:
        if start <= key <= end:
            return name, factor
    return "regular", 1.0


def _stable_jitter(*parts: object, spread: float = 0.06) -> float:
    """A deterministic ±spread multiplier so prices don't look computed by formula."""
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).digest()
    return 1.0 + ((digest[0] / 255.0) * 2 - 1) * spread


# --------------------------------------------------------------------- resorts

RESORTS: dict[str, dict[str, Any]] = {
    "pop-century": {
        "name": "Disney's Pop Century Resort",
        "tier": "value",
        "area": "ESPN Wide World of Sports area",
        "transport": "Disney Skyliner gondola to EPCOT & Hollywood Studios; buses elsewhere",
        "scene": "retro_pop",
        "highlights": ["Skyliner gondola station", "Retro decade-themed pools", "Great value for families"],
        "rooms": {"standard": ("Standard Room (2 queens)", 4, 164.0), "preferred": ("Preferred Room (near lobby)", 4, 189.0)},
    },
    "art-of-animation": {
        "name": "Disney's Art of Animation Resort",
        "tier": "value",
        "area": "ESPN Wide World of Sports area",
        "transport": "Disney Skyliner gondola to EPCOT & Hollywood Studios; buses elsewhere",
        "scene": "retro_pop",
        "highlights": ["Family suites sleep 6", "Big Blue Pool", "Walkable to the Skyliner"],
        "rooms": {"family-suite": ("Family Suite (sleeps 6)", 6, 428.0)},
    },
    "caribbean-beach": {
        "name": "Disney's Caribbean Beach Resort",
        "tier": "moderate",
        "area": "EPCOT resort area",
        "transport": "Disney Skyliner hub; buses to Magic Kingdom & Animal Kingdom",
        "scene": "pastel_island",
        "highlights": ["Skyliner hub", "Pirate-themed pool with slides", "Sandy beaches on Barefoot Bay"],
        "rooms": {"standard": ("Standard Room (2 queens)", 4, 262.0), "water-view": ("Water View Room", 4, 298.0)},
    },
    "coronado-springs": {
        "name": "Disney's Coronado Springs Resort",
        "tier": "moderate",
        "area": "Animal Kingdom resort area",
        "transport": "Buses to all parks",
        "scene": "hacienda",
        "highlights": ["Lakeside dining & rooftop lounge", "Mayan pyramid pool", "Quieter, grown-up feel"],
        "rooms": {"standard": ("Standard Room (2 queens)", 4, 274.0), "gran-destino": ("Gran Destino Tower Room", 4, 351.0)},
    },
    "port-orleans-riverside": {
        "name": "Disney's Port Orleans Resort – Riverside",
        "tier": "moderate",
        "area": "Disney Springs resort area",
        "transport": "Boat to Disney Springs; buses to parks",
        "scene": "riverside",
        "highlights": ["Royal Guest Rooms", "Boat to Disney Springs", "Sleeps 5 with trundle"],
        "rooms": {"standard": ("Standard Room (sleeps 5)", 5, 256.0), "royal": ("Royal Guest Room", 5, 289.0)},
    },
    "animal-kingdom-lodge": {
        "name": "Disney's Animal Kingdom Lodge",
        "tier": "deluxe",
        "area": "Animal Kingdom resort area",
        "transport": "Buses to all parks",
        "scene": "savanna",
        "highlights": ["Savanna views with giraffes & zebras", "Boma breakfast buffet", "Nightly campfire storytelling"],
        "rooms": {"standard": ("Standard View Room", 4, 468.0), "savanna": ("Savanna View Room", 4, 612.0)},
    },
    "beach-club": {
        "name": "Disney's Beach Club Resort",
        "tier": "deluxe",
        "area": "EPCOT resort area",
        "transport": "Walk to EPCOT; boat to Hollywood Studios",
        "scene": "boardwalk",
        "highlights": ["Stormalong Bay sand-bottom pool", "Walk to EPCOT's International Gateway", "New England seaside charm"],
        "rooms": {"standard": ("Standard View Room", 5, 586.0), "lagoon": ("Lagoon View Room", 5, 702.0)},
    },
    "polynesian": {
        "name": "Disney's Polynesian Village Resort",
        "tier": "deluxe",
        "area": "Magic Kingdom resort area",
        "transport": "Monorail & boat to Magic Kingdom; walk to the monorail for EPCOT",
        "scene": "lagoon_palms",
        "highlights": ["Monorail to Magic Kingdom", "Fireworks views from the beach", "Dole Whip at Pineapple Lanai"],
        "rooms": {"standard": ("Standard View Room", 5, 692.0), "lagoon": ("Theme Park View Room", 5, 945.0)},
    },
    "grand-floridian": {
        "name": "Disney's Grand Floridian Resort & Spa",
        "tier": "deluxe",
        "area": "Magic Kingdom resort area",
        "transport": "Monorail & boat to Magic Kingdom; walkway to Magic Kingdom",
        "scene": "victorian",
        "highlights": ["Flagship Victorian resort", "Walkway to Magic Kingdom", "Afternoon tea & full-service spa"],
        "rooms": {"standard": ("Garden View Room", 5, 798.0), "lagoon": ("Theme Park View Room", 5, 1089.0)},
    },
}

OFFERS = [
    {
        "id": "SUMMER27-DELUXE",
        "title": "Summer Savings — up to 25% off rooms at select Deluxe resorts",
        "tiers": ["deluxe"],
        "stay_from": "2027-07-06",
        "stay_to": "2027-09-28",
        "percent_off": 25,
        "book_by": "2027-05-31",
        "notes": "Most nights; limited rooms. Applies to room only.",
    },
    {
        "id": "SUMMER27-MOD",
        "title": "Summer Savings — up to 20% off rooms at Moderate resorts",
        "tiers": ["moderate"],
        "stay_from": "2027-07-06",
        "stay_to": "2027-09-28",
        "percent_off": 20,
        "book_by": "2027-05-31",
        "notes": "Most nights; limited rooms. Applies to room only.",
    },
    {
        "id": "VALUE27-FALL",
        "title": "Fall Value — 15% off Value resort rooms",
        "tiers": ["value"],
        "stay_from": "2027-08-15",
        "stay_to": "2027-10-02",
        "percent_off": 15,
        "book_by": "2027-07-15",
        "notes": "Room only; Sun–Thu nights.",
    },
    {
        "id": "WINTER27-ALL",
        "title": "Winter Escape — 20% off rooms at all resort tiers",
        "tiers": ["value", "moderate", "deluxe"],
        "stay_from": "2027-01-04",
        "stay_to": "2027-02-10",
        "percent_off": 20,
        "book_by": "2026-11-30",
        "notes": "Most nights; not combinable with other room offers.",
    },
]

_TAX_RATE = 0.125  # Orange County resort + sales tax, demo value


def _nightly_rate(resort_id: str, room_code: str, night: date) -> float:
    resort = RESORTS[resort_id]
    base = resort["rooms"][room_code][2]
    _, factor = season_for(night)
    weekend = 1.12 if night.weekday() in (4, 5) else 1.0  # Fri/Sat nights
    return money(base * factor * weekend * _stable_jitter(resort_id, room_code, night.isoformat(), spread=0.03))


def offers_for(tier: str, check_in: date, nights: int, today: date | None = None) -> list[dict[str, Any]]:
    stay = [check_in + timedelta(days=i) for i in range(nights)]
    matches = []
    for offer in OFFERS:
        if tier not in offer["tiers"]:
            continue
        start, end = date.fromisoformat(offer["stay_from"]), date.fromisoformat(offer["stay_to"])
        eligible = [n for n in stay if start <= n <= end]
        if not eligible:
            continue
        booked_by_ok = today is None or today <= date.fromisoformat(offer["book_by"])
        matches.append({**offer, "eligible_nights": len(eligible), "bookable_now": booked_by_ok})
    return matches


def price_room(
    resort_id: str,
    room_code: str,
    check_in: date,
    nights: int,
    party: Party,
    *,
    apply_offers: bool = True,
) -> dict[str, Any]:
    if resort_id not in RESORTS:
        raise ValueError(f"unknown resort {resort_id!r}; call list_resorts")
    resort = RESORTS[resort_id]
    if room_code not in resort["rooms"]:
        raise ValueError(f"unknown room {room_code!r} for {resort_id}; options: {', '.join(resort['rooms'])}")
    label, max_occupancy, _ = resort["rooms"][room_code]
    if nights < 1 or nights > 21:
        raise ValueError("nights must be between 1 and 21")
    rooms_needed = -(-(party.size - party.infants) // max_occupancy) if party.size else 1
    rooms_needed = max(1, rooms_needed)
    nightly = []
    best_offer: dict[str, Any] | None = None
    if apply_offers:
        candidates = offers_for(resort["tier"], check_in, nights)
        best_offer = max(candidates, key=lambda o: o["percent_off"] * o["eligible_nights"], default=None)
    offer_window = (
        (date.fromisoformat(best_offer["stay_from"]), date.fromisoformat(best_offer["stay_to"])) if best_offer else None
    )
    subtotal = 0.0
    discount = 0.0
    for i in range(nights):
        night = check_in + timedelta(days=i)
        rate = _nightly_rate(resort_id, room_code, night) * rooms_needed
        season, _ = season_for(night)
        off = 0.0
        if offer_window and offer_window[0] <= night <= offer_window[1]:
            off = money(rate * best_offer["percent_off"] / 100)  # type: ignore[index]
        nightly.append({"night": night.isoformat(), "season": season, "rate": money(rate), "discount": off})
        subtotal += rate
        discount += off
    taxable = subtotal - discount
    tax = money(taxable * _TAX_RATE)
    return {
        "resort_id": resort_id,
        "resort": resort["name"],
        "tier": resort["tier"],
        "room_code": room_code,
        "room": label,
        "rooms_needed": rooms_needed,
        "check_in": check_in.isoformat(),
        "check_out": (check_in + timedelta(days=nights)).isoformat(),
        "nights": nights,
        "party": party.describe(),
        "nightly": nightly,
        "room_subtotal": money(subtotal),
        "offer": (
            {"id": best_offer["id"], "title": best_offer["title"], "percent_off": best_offer["percent_off"]}
            if best_offer and discount > 0
            else None
        ),
        "discount": money(discount),
        "taxes": tax,
        "total": money(taxable + tax),
        "notice": DEMO_NOTICE,
    }


# --------------------------------------------------------------------- tickets

_ADULT_TICKET = {1: 159, 2: 309, 3: 428, 4: 529, 5: 569, 6: 598, 7: 624, 8: 648, 9: 671, 10: 692}
_CHILD_FACTOR = 0.955


def price_tickets(
    start: date,
    days: int,
    party: Party,
    *,
    park_hopper: bool = False,
    lightning_lane_multi_pass: bool = False,
    water_parks: bool = False,
) -> dict[str, Any]:
    if days not in _ADULT_TICKET:
        raise ValueError("tickets are sold for 1–10 days")
    season, factor = season_for(start)
    date_factor = 0.9 + (factor - 0.84) * 0.62  # tickets swing less than rooms
    adult = money(_ADULT_TICKET[days] * date_factor * _stable_jitter("ticket", start.isoformat(), days, spread=0.02))
    child = money(adult * _CHILD_FACTOR)
    add_ons: list[dict[str, Any]] = []
    per_ticket_addons = 0.0
    if park_hopper:
        hopper = 65.0 if days <= 3 else 90.0
        add_ons.append({"name": "Park Hopper", "per_ticket": hopper})
        per_ticket_addons += hopper
    if water_parks:
        water = 75.0
        add_ons.append({"name": "Water Park and Sports", "per_ticket": water})
        per_ticket_addons += water
    if lightning_lane_multi_pass:
        per_day = money(24 + 14 * max(0.0, factor - 0.84) / 0.54)
        add_ons.append({"name": "Lightning Lane Multi Pass", "per_ticket": money(per_day * days), "per_day": per_day})
        per_ticket_addons += per_day * days
    adults, children = party.ticketed_adults, party.ticketed_children
    base_total = adult * adults + child * children
    addon_total = per_ticket_addons * (adults + children)
    return {
        "start_date": start.isoformat(),
        "days": days,
        "season": season,
        "party": party.describe(),
        "adult_ticket": adult,
        "child_ticket": child,
        "ticketed_adults": adults,
        "ticketed_children": children,
        "free_under_3": party.infants,
        "add_ons": add_ons,
        "base_total": money(base_total),
        "add_on_total": money(addon_total),
        "total": money(base_total + addon_total),
        "notice": DEMO_NOTICE,
    }


# ---------------------------------------------------------------------- dining

DINING_PLANS = {
    "quick-service": {"name": "Disney Quick-Service Dining Plan", "adult": 59.0, "child": 25.0,
                      "includes": "2 quick-service meals + 2 snacks per person per night, refillable mug"},
    "standard": {"name": "Disney Dining Plan", "adult": 97.0, "child": 31.0,
                 "includes": "1 table-service meal + 1 quick-service meal + 2 snacks per person per night, refillable mug"},
}


def price_dining(plan: str, nights: int, party: Party) -> dict[str, Any]:
    if plan not in DINING_PLANS:
        raise ValueError(f"unknown plan {plan!r}; options: {', '.join(DINING_PLANS)}")
    info = DINING_PLANS[plan]
    adults, children = party.ticketed_adults, party.ticketed_children
    total = (info["adult"] * adults + info["child"] * children) * nights
    tax = money(total * 0.065)
    return {
        "plan": plan,
        "name": info["name"],
        "includes": info["includes"],
        "nights": nights,
        "party": party.describe(),
        "adult_per_night": info["adult"],
        "child_per_night": info["child"],
        "subtotal": money(total),
        "taxes": tax,
        "total": money(total + tax),
        "requires": "A Disney vacation package (room + tickets) for every night of the stay.",
        "notice": DEMO_NOTICE,
    }


# ---------------------------------------------------------------------- flights

_ROUTES = {  # origin -> (base round-trip per person, nonstop carriers)
    "BOS": (318, ["JetBlue", "Delta", "Southwest"]),
    "JFK": (296, ["JetBlue", "Delta"]),
    "EWR": (289, ["United", "Spirit"]),
    "PHL": (268, ["American", "Frontier", "Southwest"]),
    "ORD": (302, ["United", "American", "Southwest"]),
    "ATL": (212, ["Delta", "Southwest", "Frontier"]),
    "DFW": (318, ["American", "Southwest"]),
    "DEN": (356, ["United", "Southwest", "Frontier"]),
    "MSP": (338, ["Delta", "Sun Country"]),
    "DTW": (284, ["Delta", "Spirit"]),
    "CLT": (236, ["American"]),
    "SEA": (512, ["Alaska", "Delta"]),
    "LAX": (478, ["Delta", "Southwest", "Spirit"]),
    "SFO": (498, ["United", "Alaska"]),
}
_AIRPORT_NAMES = {"MCO": "Orlando International"}


def search_flights(
    origin: str,
    depart: date,
    return_date: date,
    adults: int,
    children: int = 0,
    infants: int = 0,
    cabin: str = "economy",
) -> dict[str, Any]:
    origin = origin.strip().upper()
    if origin not in _ROUTES:
        raise ValueError(f"no fares loaded for {origin}; supported origins: {', '.join(sorted(_ROUTES))}")
    if return_date <= depart:
        raise ValueError("return date must be after departure")
    base, carriers = _ROUTES[origin]
    _, factor = season_for(depart)
    weekday = {1: 0.9, 2: 0.88, 5: 1.08, 6: 1.12, 4: 1.06}.get(depart.weekday(), 1.0)
    ret_weekday = {1: 0.95, 2: 0.94, 6: 1.07}.get(return_date.weekday(), 1.0)
    fare_seats = adults + children
    options = []
    for index, carrier in enumerate(carriers):
        nonstop_fare = base * factor * weekday * ret_weekday * _stable_jitter(origin, carrier, depart, return_date, spread=0.09)
        cabin_factor = {"economy": 1.0, "premium": 1.55, "first": 2.6}.get(cabin, 1.0)
        fare = money(nonstop_fare * cabin_factor)
        depart_time = ["06:15", "09:40", "13:05", "17:30"][index % 4]
        options.append(
            {
                "option_id": f"{origin}-{carrier[:2].upper()}-{depart.strftime('%m%d')}",
                "carrier": carrier,
                "stops": 0,
                "outbound": f"{depart.isoformat()} {depart_time} {origin} → MCO",
                "return": f"{return_date.isoformat()} {['11:20', '15:45', '19:10', '08:30'][index % 4]} MCO → {origin}",
                "fare_per_person": fare,
                "bags": "1 carry-on included; checked bags extra" if carrier in {"Spirit", "Frontier"} else "carry-on + personal item",
                "total": money(fare * fare_seats),
            }
        )
    connecting = money(min(o["fare_per_person"] for o in options) * 0.8)
    options.append(
        {
            "option_id": f"{origin}-1STOP-{depart.strftime('%m%d')}",
            "carrier": "American" if origin != "CLT" else "Delta",
            "stops": 1,
            "outbound": f"{depart.isoformat()} 07:05 {origin} → MCO (1 stop)",
            "return": f"{return_date.isoformat()} 12:40 MCO → {origin} (1 stop)",
            "fare_per_person": connecting,
            "bags": "carry-on + personal item",
            "total": money(connecting * fare_seats),
        }
    )
    options.sort(key=lambda o: o["total"])
    return {
        "origin": origin,
        "destination": "MCO",
        "destination_name": _AIRPORT_NAMES["MCO"],
        "depart": depart.isoformat(),
        "return": return_date.isoformat(),
        "passengers": {"adults": adults, "children": children, "lap_infants": infants},
        "cabin": cabin,
        "options": options,
        "notice": DEMO_NOTICE + " Fares are round-trip per person, taxes included.",
    }
