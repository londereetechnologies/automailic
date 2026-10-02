"""Client & Vendor Desk — the agency's customer & vendor management system (mock MCP server).

Run: python demo/travel_agency/servers/crm.py            (stdio)
     python demo/travel_agency/servers/crm.py --reset    (restore the seed data and exit)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import copy
import re
from datetime import date
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from agency_tools import crm_data
from agency_tools.common import read_only, writes
from agency_tools.pricing import make_party, parse_date

mcp = FastMCP(
    "crm",
    log_level="WARNING",
    instructions=(
        "Castle & Compass Travel's customer & vendor management system: client records (contacts, travelers "
        "with birthdates, preferences, trip history, quotes and an activity timeline), vendor support contacts "
        "and policies, and the staff directory. Look up a sender with find_client before replying, and pass the "
        "trip's first day as get_client's as_of_date so traveler ages match what suppliers charge. Anything "
        "inside an `internal_notes` or `internal` block (payment history, comps, commissions, fees) is staff-only "
        "and must never appear in client or vendor communications. All records are fictional demo data."
    ),
)

VendorCategory = Literal["packages", "cruise", "air", "insurance", "transfers"]
ActivityKind = Literal["quote_sent", "note", "call", "booking"]

_ACTIVITY_KINDS = ("quote_sent", "note", "call", "booking")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_CLIENT_ID_RE = re.compile(r"\bCL-?(\d{3,})\b", re.IGNORECASE)
_QUOTE_REF_RE = re.compile(r"\bCC-\d{4}-\d{3,}\b", re.IGNORECASE)
_PHONE_RE = re.compile(r"\+?\(?\d[\d\s().-]*\d")
_NAME_FILLER = {"the", "and", "of", "mr", "mrs", "ms", "dr", "family", "families"}

# --------------------------------------------------------------------- helpers


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def _staff(staff_id: str) -> dict[str, Any]:
    for member in crm_data.STAFF:
        if member["staff_id"] == staff_id:
            return member
    raise ValueError(f"unknown staff member {staff_id!r}")


def _signature(member: dict[str, Any]) -> str:
    return f"{member['name']}\n{member['title']} | {crm_data.AGENCY_NAME}\n{member['phone']} | {member['email']}"


def _advisor_card(staff_id: str) -> dict[str, Any]:
    member = _staff(staff_id)
    return {
        "name": member["name"],
        "title": member["title"],
        "email": member["email"],
        "phone": member["phone"],
        "signature": _signature(member),
    }


def _primary_contact(client: dict[str, Any]) -> dict[str, Any]:
    contacts = client.get("contacts") or [{}]
    return next((c for c in contacts if c.get("role") == "primary"), contacts[0])


def _resolve_client(state: dict[str, Any], ref: str) -> dict[str, Any]:
    """A client by id (``CL-1042``, case/hyphen-insensitive) or by a contact's exact email."""
    key = (ref or "").strip()
    wanted = re.sub(r"[^a-z0-9]", "", key.lower())
    for client in state["clients"]:
        if re.sub(r"[^a-z0-9]", "", client["client_id"].lower()) == wanted:
            return client
    if "@" in key:
        for client in state["clients"]:
            if any((c.get("email") or "").lower() == key.lower() for c in client.get("contacts", [])):
                return client
    raise ValueError(f"unknown client {ref!r} — look the client up with find_client first")


def _trip_line(trip: dict[str, Any]) -> str:
    start = date.fromisoformat(trip["start"])
    return (
        f"{start:%b %Y} · {trip['destination']} · {trip['resort']} · {trip['nights']} nights · "
        f"${trip['total']:,.0f} ({trip['quote_ref']})"
    )


def _client_summary(client: dict[str, Any]) -> dict[str, Any]:
    primary = _primary_contact(client)
    trips = client.get("trip_history") or []
    quotes = client.get("quotes") or []
    last_quote = quotes[-1] if quotes else None
    return {
        "client_id": client["client_id"],
        "name": client["name"],
        "status": client["status"],
        "vip": bool(client.get("vip")),
        "primary_contact": primary.get("name"),
        "primary_email": primary.get("email"),
        "phone": primary.get("phone"),
        "advisor": _staff(client["advisor_id"])["name"],
        "last_trip": _trip_line(max(trips, key=lambda t: t["start"])) if trips else None,
        "last_quote": f"{last_quote['quote_ref']} ({last_quote['status'].replace('_', ' ')})" if last_quote else None,
    }


def _age_on(birthdate: date, on: date) -> int:
    return on.year - birthdate.year - ((on.month, on.day) < (birthdate.month, birthdate.day))


def _ticket_category(age: int) -> str:  # same bands the ticket and dining tools use
    if age < 3:
        return "free (under 3)"
    if age <= 9:
        return "child price (ages 3–9)"
    return "adult price (ages 10+)"


def _traveler_view(traveler: dict[str, Any], on: date) -> dict[str, Any]:
    view: dict[str, Any] = {
        "name": traveler["name"],
        "relationship": traveler.get("relationship"),
        "birthdate": traveler.get("birthdate"),
    }
    age = _age_on(date.fromisoformat(traveler["birthdate"]), on) if traveler.get("birthdate") else None
    if age is not None and age >= 0:
        view["age"] = age
        view["ticket_category"] = _ticket_category(age)
    elif age is not None:
        view["age"] = None
        view["ticket_category"] = "not yet born on this date"
    else:
        view["age"] = None
        view["ticket_category"] = "unknown — ask for a birthdate"
    if traveler.get("note"):
        view["note"] = traveler["note"]
    return view


def _pricing_party(travelers: list[dict[str, Any]]) -> dict[str, Any]:
    known = [t for t in travelers if t["age"] is not None]
    adults = sum(1 for t in known if t["age"] >= 18)
    child_ages = sorted((t["age"] for t in known if t["age"] < 18), reverse=True)
    party: dict[str, Any] = {"adults": adults, "child_ages": child_ages}
    party["describe"] = make_party(adults, child_ages).describe() if adults else "unknown — collect the party's birthdates"
    missing = [t["name"] for t in travelers if t["age"] is None]
    if missing:
        party["missing_birthdates"] = missing
    party["note"] = (
        "Pass adults and child_ages straight to the resort, ticket, dining and flight tools. "
        "Occasional travelers are not included — add them if they're joining."
    )
    return party


def _client_ref(state: dict[str, Any], client_id: str | None) -> dict[str, Any] | None:
    if not client_id:
        return None
    other = next((c for c in state["clients"] if c["client_id"] == client_id), None)
    return {"client_id": client_id, "name": other["name"] if other else None}


def _clean(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in entry.items() if value is not None}


# ----------------------------------------------------------------------- tools


@mcp.tool(annotations=read_only("Find client"))
def find_client(query: str) -> dict[str, Any]:
    """Find clients by email address, name, phone number (or fragment), client id or quote reference.
    Matches primary contacts and every traveler on the record. Returns summaries (id, status, advisor,
    last trip); call get_client for the full record. No matches usually means a new inquiry → create_lead."""
    text = (query or "").strip()
    if not text:
        raise ValueError("query is required — an email address, name, phone number or client id")
    state = crm_data.load_state()

    client_ids = {f"CL-{number}" for number in _CLIENT_ID_RE.findall(text)}
    quote_refs = {ref.upper() for ref in _QUOTE_REF_RE.findall(text)}
    emails = {email.lower() for email in _EMAIL_RE.findall(text)}
    rest = _QUOTE_REF_RE.sub(" ", _CLIENT_ID_RE.sub(" ", _EMAIL_RE.sub(" ", text)))
    phones = [_digits(m) for m in _PHONE_RE.findall(rest) if len(_digits(m)) >= 7]
    if not phones and re.fullmatch(r"[\d\s().+-]+", rest.strip() or "x") and len(_digits(rest)) >= 4:
        phones = [_digits(rest)]  # a bare fragment such as "0199"
    words = [w for w in re.findall(r"[a-z]+", rest.lower()) if len(w) >= 2 and w not in _NAME_FILLER]

    matches = []
    for client in state["clients"]:
        matched_on: list[str] = []
        score = 0
        if client["client_id"] in client_ids:
            matched_on.append("client id")
            score += 100
        if quote_refs & {q["quote_ref"] for q in client.get("quotes", [])}:
            matched_on.append("quote ref")
            score += 90
        contacts = client.get("contacts", [])
        if emails & {(c.get("email") or "").lower() for c in contacts}:
            matched_on.append("email")
            score += 100
        client_phones = [_digits(c["phone"]) for c in contacts if c.get("phone")]
        if any(p in cp or (len(p) >= 7 and cp in p) for p in phones for cp in client_phones):
            matched_on.append("phone")
            score += 80
        if words:
            index: list[tuple[str, str]] = [(w, "name") for w in re.findall(r"[a-z]+", client["name"].lower())]
            for contact in contacts:
                index += [(w, "contact") for w in re.findall(r"[a-z]+", (contact.get("name") or "").lower())]
                index += [(w, "email") for w in re.findall(r"[a-z]+", (contact.get("email") or "").split("@")[0].lower())]
            for traveler in client.get("travelers", []) + client.get("occasional_travelers", []):
                index += [(w, "traveler") for w in re.findall(r"[a-z]+", traveler["name"].lower())]
            traveler_only = False
            for word in words:
                stems = {word, word[:-1]} if word.endswith("s") and len(word) > 3 else {word}
                hits = {label for indexed, label in index if any(indexed.startswith(s) for s in stems)}
                if not hits:
                    break
                traveler_only = traveler_only or hits == {"traveler"}
            else:
                matched_on.append("traveler name" if traveler_only else "name")
                score += 10 * len(words)
        if matched_on:
            matches.append((score, client["client_id"], {**_client_summary(client), "matched_on": matched_on}))

    matches.sort(key=lambda item: (-item[0], item[1]))
    result: dict[str, Any] = {"query": text, "matches": [summary for _, _, summary in matches]}
    if not matches:
        result["hint"] = (
            "No client matches. If this is a new inquiry, record it with create_lead "
            "(assigned to Sam Okoro unless referred by an existing client)."
        )
    return result


@mcp.tool(annotations=read_only("Get client record"))
def get_client(client_id: str, as_of_date: str | None = None) -> dict[str, Any]:
    """Full client record: contacts, travelers with their age ON as_of_date (YYYY-MM-DD; default today —
    pass the trip's first day so ticket and dining age bands are right), a ready-to-use pricing party,
    home airport, client-safe preferences, trip history, quotes and recent activity, and the assigned
    advisor (with email signature). Staff-only notes come back separately in `internal_notes`."""
    state = crm_data.load_state()
    client = _resolve_client(state, client_id)
    on = parse_date(as_of_date) if as_of_date else date.today()
    travelers = [_traveler_view(t, on) for t in client.get("travelers", [])]
    occasional = [_traveler_view(t, on) for t in client.get("occasional_travelers", [])]
    quotes = [_clean(dict(q)) for q in client.get("quotes", [])]
    activity = [_clean(dict(a)) for a in sorted(client.get("activity", []), key=lambda a: a["date"])]
    record: dict[str, Any] = {
        "client_id": client["client_id"],
        "name": client["name"],
        "status": client["status"],
        "vip": bool(client.get("vip")),
        "client_since": client.get("client_since"),
        "source": client.get("source"),
        "advisor": _advisor_card(client["advisor_id"]),
        "referred_by": _client_ref(state, client.get("referred_by")),
        "referrals": [
            {"client_id": other["client_id"], "name": other["name"]}
            for other in state["clients"]
            if other.get("referred_by") == client["client_id"]
        ],
        "contacts": client.get("contacts", []),
        "home_airport": client.get("home_airport"),
        "ages_as_of": on.isoformat(),
        "travelers": travelers,
        "pricing_party": _pricing_party(travelers),
        "occasional_travelers": occasional,
        "preferences": client.get("preferences", []),
    }
    if client.get("inquiry"):
        record["inquiry"] = client["inquiry"]
    record.update(
        {
            "trip_history": client.get("trip_history", []),
            "quotes": quotes,
            "open_quotes": [q for q in quotes if q["status"] in ("draft", "sent")],
            "recent_activity": list(reversed(activity))[:10],
            "internal_notes": {
                "label": crm_data.INTERNAL_CLIENT_LABEL,
                "notes": client.get("internal_notes", []),
            },
        }
    )
    return record


@mcp.tool(annotations=writes("Create lead", idempotent=True))
def create_lead(
    name: str,
    email: str,
    summary: str,
    party_description: str | None = None,
    travel_window: str | None = None,
    source: str = "email",
    referred_by: str | None = None,
) -> dict[str, Any]:
    """Record a new inquiry as a lead (status "lead"). Leads go to Sam Okoro unless referred_by names an
    existing client (id, name or email), in which case the referring client's advisor takes it. If the
    email is already on file, the existing record is returned instead of creating a duplicate."""
    name = " ".join((name or "").split())
    email = (email or "").strip()
    summary = " ".join((summary or "").split())
    if not name:
        raise ValueError("name is required")
    if not _EMAIL_RE.fullmatch(email):
        raise ValueError(f"a valid email address is required, got {email!r}")
    if not summary:
        raise ValueError("summary is required — one or two sentences describing the inquiry")
    state = crm_data.load_state()
    for client in state["clients"]:
        if any((c.get("email") or "").lower() == email.lower() for c in client.get("contacts", [])):
            return {
                "created": False,
                "client": _client_summary(client),
                "hint": f"{email} is already on file as {client['client_id']} — use get_client instead of a new lead.",
            }

    referrer = None
    if referred_by and referred_by.strip():
        candidates = find_client(referred_by)["matches"]
        if not candidates:
            raise ValueError(f"referred_by {referred_by!r} doesn't match an existing client — check it with find_client")
        referrer = next(c for c in state["clients"] if c["client_id"] == candidates[0]["client_id"])
    advisor_id = referrer["advisor_id"] if referrer else crm_data.NEW_LEAD_ADVISOR
    today = date.today().isoformat()
    next_number = max(int(_digits(c["client_id"])) for c in state["clients"]) + 1
    client_id = f"CL-{next_number}"
    source = (source or "email").strip() or "email"
    lead = {
        "client_id": client_id,
        "name": name,
        "status": "lead",
        "vip": False,
        "client_since": today,
        "source": "referral" if referrer else source,
        "advisor_id": advisor_id,
        "referred_by": referrer["client_id"] if referrer else None,
        "contacts": [{"name": name, "role": "primary", "email": email, "phone": None, "preferred_contact": "email"}],
        "home_airport": None,
        "travelers": [],
        "occasional_travelers": [],
        "preferences": [],
        "inquiry": {
            "received": today,
            "source": source,
            "summary": summary,
            "party_description": party_description,
            "travel_window": travel_window,
        },
        "trip_history": [],
        "quotes": [],
        "activity": [{"date": today, "kind": "note", "by": "assistant", "summary": f"New {source} inquiry: {summary}"}],
        "internal_notes": [],
    }
    if referrer:
        lead["activity"].append(
            {"date": today, "kind": "note", "by": "assistant", "summary": f"Referred by {referrer['name']} ({referrer['client_id']})."}
        )
        referrer.setdefault("activity", []).append(
            {"date": today, "kind": "note", "by": "assistant", "summary": f"Referred {name} ({client_id})."}
        )
    state["clients"].append(lead)
    crm_data.save_state(state)
    return {
        "created": True,
        "client": _client_summary(lead),
        "assigned_advisor": _advisor_card(advisor_id),
        "next_step": "Collect traveler names and birthdates; call allocate_quote_ref when you start a quote.",
    }


@mcp.tool(annotations=writes("Allocate quote reference"))
def allocate_quote_ref(client_id: str) -> dict[str, Any]:
    """Reserve the next sequential quote reference (CC-2027-NNNN) for a client and record it on the client
    as a draft quote. Put it on the proposal and pass it to log_activity when the quote is sent."""
    state = crm_data.load_state()
    client = _resolve_client(state, client_id)
    sequence = state.setdefault("quote_sequence", {})
    year = str(crm_data.QUOTE_YEAR)
    number = int(sequence.get(year, 0)) + 1
    sequence[year] = number
    quote_ref = f"CC-{year}-{number:04d}"
    today = date.today().isoformat()
    client.setdefault("quotes", []).append({"quote_ref": quote_ref, "status": "draft", "created": today, "amount": None})
    crm_data.save_state(state)
    return {
        "quote_ref": quote_ref,
        "client_id": client["client_id"],
        "client": client["name"],
        "status": "draft",
        "allocated_on": today,
        "advisor": _staff(client["advisor_id"])["name"],
    }


@mcp.tool(annotations=writes("Log activity"))
def log_activity(
    client_id: str,
    kind: ActivityKind,
    summary: str,
    quote_ref: str | None = None,
    amount: float | None = None,
) -> dict[str, Any]:
    """Add an entry to the client's activity timeline: quote_sent, note, call or booking. With a quote_ref,
    quote_sent marks that quote "sent" and booking marks it "booked" (amount = quote/booking total in USD);
    a booking also moves the client to status "booked"."""
    if kind not in _ACTIVITY_KINDS:
        raise ValueError(f"kind must be one of {', '.join(_ACTIVITY_KINDS)}")
    summary = " ".join((summary or "").split())
    if not summary:
        raise ValueError("summary is required")
    if amount is not None:
        amount = round(float(amount), 2)
        if amount < 0:
            raise ValueError("amount can't be negative")
    state = crm_data.load_state()
    client = _resolve_client(state, client_id)
    today = date.today().isoformat()
    quote = None
    if quote_ref:
        quote_ref = quote_ref.strip().upper()
        if not _QUOTE_REF_RE.fullmatch(quote_ref):
            raise ValueError(f"quote_ref should look like CC-2027-0048, got {quote_ref!r}")
        owner = next(
            (c for c in state["clients"] if any(q["quote_ref"] == quote_ref for q in c.get("quotes", []))), None
        )
        if owner is not None and owner["client_id"] != client["client_id"]:
            raise ValueError(f"{quote_ref} belongs to {owner['client_id']} ({owner['name']}), not {client['client_id']}")
        quote = next((q for q in client.get("quotes", []) if q["quote_ref"] == quote_ref), None)
        if quote is None and kind in ("quote_sent", "booking"):
            quote = {"quote_ref": quote_ref, "status": "draft", "created": today, "amount": None}
            client.setdefault("quotes", []).append(quote)
        if quote is not None:
            if kind == "quote_sent" and quote["status"] != "booked":
                quote.update(status="sent", sent=today)
            elif kind == "booking":
                quote.update(status="booked", booked=today)
            if amount is not None and kind in ("quote_sent", "booking"):
                quote["amount"] = amount
            if kind == "quote_sent" and not quote.get("summary"):
                quote["summary"] = summary
    if kind == "booking":
        client["status"] = "booked"
    entry = _clean(
        {"date": today, "kind": kind, "by": "assistant", "summary": summary, "quote_ref": quote_ref, "amount": amount}
    )
    client.setdefault("activity", []).append(entry)
    crm_data.save_state(state)
    return {
        "logged": entry,
        "client_id": client["client_id"],
        "client_status": client["status"],
        "quote": _clean(dict(quote)) if quote else None,
    }


@mcp.tool(annotations=read_only("List vendors"))
def list_vendors(category: VendorCategory | None = None) -> dict[str, Any]:
    """The agency's suppliers (packages, cruise, air, insurance, transfers) with support desks, booking
    portals and client-shareable policies. Commissions and fees sit in each vendor's `internal` block."""
    if category is not None and category not in crm_data.VENDOR_CATEGORIES:
        raise ValueError(f"category must be one of {', '.join(crm_data.VENDOR_CATEGORIES)}")
    vendors = [copy.deepcopy(v) for v in crm_data.VENDORS if category is None or v["category"] == category]
    return {"category": category, "vendors": vendors, "categories": list(crm_data.VENDOR_CATEGORIES)}


@mcp.tool(annotations=read_only("Get vendor"))
def get_vendor(vendor_id: str) -> dict[str, Any]:
    """One vendor's support contact, booking portal and policies. The `internal` block (commission,
    ticketing fees, account notes) is staff-only — never quote it to clients."""
    wanted = (vendor_id or "").strip().upper()
    for vendor in crm_data.VENDORS:
        if vendor["vendor_id"] == wanted or vendor["name"].lower() == (vendor_id or "").strip().lower():
            return copy.deepcopy(vendor)
    ids = ", ".join(v["vendor_id"] for v in crm_data.VENDORS)
    raise ValueError(f"unknown vendor {vendor_id!r}; vendors: {ids}")


@mcp.tool(annotations=read_only("List staff"))
def list_staff() -> dict[str, Any]:
    """Internal staff directory: who handles what, contact details, email signature and assigned clients.
    Advisor names and contact details can go to clients; assignments and workload are internal."""
    state = crm_data.load_state()
    staff = []
    for member in crm_data.STAFF:
        assigned = [
            {"client_id": c["client_id"], "name": c["name"], "status": c["status"]}
            for c in state["clients"]
            if c["advisor_id"] == member["staff_id"]
        ]
        staff.append({**member, "signature": _signature(member), "assigned_clients": assigned})
    return {
        "label": "INTERNAL staff directory — share advisor names and contact details only",
        "agency": crm_data.AGENCY_NAME,
        "staff": staff,
    }


if __name__ == "__main__":
    if "--reset" in sys.argv[1:]:
        crm_data.reset_state()
        print(f"Client & Vendor Desk reset to seed data: {crm_data.state_path()}")
    else:
        mcp.run()
