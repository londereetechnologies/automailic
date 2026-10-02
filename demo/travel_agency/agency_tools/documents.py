"""Brand templates for the mock design tool and cloud drive.

Every template is a layout function over :class:`canvas.Document`. The template
owns presentation (brand colours, typography, page structure, the arithmetic of
the pricing table); the caller supplies content (client, options, line items,
prose). That split is the point of the demo: the agent fills slots, the agency's
design system decides how it looks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from .canvas import Document, text_width, wrap
from .illustrations import GOLD, NAVY, logo, scene
from .pricing import DINING_PLANS, OFFERS, RESORTS

AGENCY = {
    "name": "Castle & Compass Travel",
    "tagline": "Magical vacations, expertly planned",
    "email": "hello@castleandcompass.example",
    "phone": "(407) 555-0142",
    "web": "castleandcompass.example",
}

INK = (31, 36, 45)
MUTED = (106, 114, 128)
RULE = (226, 221, 210)
CREAM = (250, 246, 238)
WHITE = (255, 255, 255)
OPTION_COLORS = [(32, 118, 140), (176, 96, 64), (92, 84, 160)]

M = 48.0  # page margin
PAGE_W, PAGE_H = 612.0, 792.0


def fmt_money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def fmt_range(start: date, end: date) -> str:
    if start.year == end.year and start.month == end.month:
        return f"{start.strftime('%B')} {start.day}–{end.day}, {start.year}"
    if start.year == end.year:
        return f"{start.strftime('%B')} {start.day} – {end.strftime('%B')} {end.day}, {start.year}"
    return f"{start.strftime('%B %d, %Y')} – {end.strftime('%B %d, %Y')}"


# ----------------------------------------------------------------- templates

TEMPLATES: dict[str, dict[str, Any]] = {
    "wdw-proposal": {
        "name": "Walt Disney World — Vacation Proposal",
        "description": (
            "Multi-page branded proposal: cover, options-at-a-glance comparison, one page per option "
            "(resort spotlight + itemized pricing), and next steps. Best for families comparing 2–3 "
            "packaged options."
        ),
        "best_for": "Walt Disney World packages (resort + tickets, optional dining/air)",
        "max_options": 3,
        "hero": "castle_sunset",
        "accent": GOLD,
    },
    "wdw-quick-quote": {
        "name": "Walt Disney World — Quick Quote",
        "description": "One-page summary quote. Best for tickets-only, room-only, or single-option requests.",
        "best_for": "Simple Walt Disney World requests with one option",
        "max_options": 2,
        "hero": "fireworks_night",
        "accent": GOLD,
    },
    "dcl-cruise-proposal": {
        "name": "Disney Cruise Line — Sailing Proposal",
        "description": "Ocean-themed proposal for Disney Cruise Line sailings (stateroom categories, port fees, gratuities).",
        "best_for": "Disney Cruise Line sailings only — not for Walt Disney World land packages",
        "max_options": 3,
        "hero": "boardwalk",
        "accent": (70, 150, 200),
    },
}


@dataclass
class ComputedOption:
    name: str
    subtotal: float
    fee: float
    total: float
    per_person: float
    deposit: float | None


def compute_option(option: dict[str, Any], fee: dict[str, Any] | None, party_size: int) -> ComputedOption:
    subtotal = round(sum(float(item.get("amount") or 0) for item in option.get("line_items") or []), 2)
    fee_amount = 0.0
    if fee:
        percent = float(fee.get("percent") or 0)
        fee_amount = subtotal * percent / 100.0
        if fee.get("minimum") is not None:
            fee_amount = max(fee_amount, float(fee["minimum"]))
        if fee.get("maximum") is not None:
            fee_amount = min(fee_amount, float(fee["maximum"]))
        fee_amount += float(fee.get("flat") or 0)
    fee_amount = round(fee_amount, 2)
    total = round(subtotal + fee_amount, 2)
    deposit = option.get("deposit_due")
    return ComputedOption(
        name=str(option.get("name") or "Option"),
        subtotal=subtotal,
        fee=fee_amount,
        total=total,
        per_person=round(total / max(1, party_size), 2),
        deposit=float(deposit) if deposit is not None else None,
    )


# ------------------------------------------------------------------ helpers


def _header_band(doc: Document, title: str, subtitle: str | None = None, *, color=NAVY) -> float:
    doc.rect(0, 0, PAGE_W, 74, fill=color)
    doc.image(M, 17, 40, 40, logo(160), key="logo")
    doc.text(M + 52, 36, AGENCY["name"].upper(), font="bold", size=9, color=GOLD)
    doc.text(M + 52, 54, title, font="bold", size=17, color=WHITE)
    if subtitle:
        doc.text(PAGE_W - M, 54, subtitle, size=9.5, color=(214, 220, 232), align="right")
    return 110.0


def _footer(doc: Document, page_no: int, quote_ref: str) -> None:
    doc.line(M, PAGE_H - 44, PAGE_W - M, PAGE_H - 44, color=RULE, width=0.8)
    doc.text(M, PAGE_H - 28, f"{AGENCY['name']} · {AGENCY['phone']} · {AGENCY['email']}", size=8, color=MUTED)
    doc.text(PAGE_W - M, PAGE_H - 28, f"{quote_ref} · page {page_no}", size=8, color=MUTED, align="right")


def _section_title(doc: Document, y: float, text: str, *, accent=GOLD) -> float:
    doc.rect(M, y - 11, 4, 15, fill=accent)
    doc.text(M + 12, y, text, font="bold", size=13, color=NAVY)
    return y + 20


def _bullets(doc: Document, x: float, y: float, items: list[str], *, width: float, size: float = 9.5, color=INK) -> float:
    for item in items:
        doc.circle(x + 3, y - size * 0.32, 1.8, fill=GOLD)
        y = doc.paragraph(x + 12, y, item, width=width - 12, size=size, color=color)
        y += 3
    return y


def _cover_image(name: str, w: int, h: int):
    img = scene(name)
    target = w / h
    src_w, src_h = img.size
    if src_w / src_h > target:
        new_w = int(src_h * target)
        left = (src_w - new_w) // 2
        return img.crop((left, 0, left + new_w, src_h))
    new_h = int(src_w / target)
    top = (src_h - new_h) // 2
    return img.crop((0, top, src_w, top + new_h))


# -------------------------------------------------------------- quote layout


def render_quote_document(template_id: str, data: dict[str, Any]) -> tuple[Document, list[ComputedOption]]:
    template = TEMPLATES[template_id]
    client = data["client"]
    trip = data["trip"]
    options: list[dict[str, Any]] = data["options"]
    fee = data.get("service_fee")
    advisor = data.get("advisor") or {"name": "Your Castle & Compass advisor", "email": AGENCY["email"], "phone": AGENCY["phone"]}
    quote_ref = data.get("quote_ref") or "CC-QUOTE"
    start, end = trip["start"], trip["end"]
    party_size = int(trip.get("party_size") or 1)
    computed = [compute_option(option, fee, party_size) for option in options]
    title = template["name"].split("—")[-1].strip()

    doc = Document(title=f"{AGENCY['name']} — {title} for {client['name']}", author=advisor.get("name", AGENCY["name"]))

    # ---- cover
    hero_name = data.get("hero_scene") or template["hero"]
    doc.image(0, 0, PAGE_W, 430, _cover_image(hero_name, 1224, 860), key=f"hero-{hero_name}")
    doc.rect(0, 430, PAGE_W, 362, fill=NAVY)
    doc.image(M, 462, 54, 54, logo(200), key="logo-lg")
    doc.text(M + 68, 484, AGENCY["name"].upper(), font="bold", size=11, color=GOLD)
    doc.text(M + 68, 502, AGENCY["tagline"], font="italic", size=10, color=(214, 220, 232))
    doc.text(M, 570, trip.get("title") or "Your Walt Disney World Vacation", font="bold", size=26, color=WHITE)
    doc.text(M, 598, f"Prepared for {client['name']}", size=14, color=(235, 226, 204))
    doc.line(M, 620, M + 120, 620, color=GOLD, width=2)
    nights = (end - start).days
    summary = f"{fmt_range(start, end)}  ·  {nights} night{'s' if nights != 1 else ''}  ·  {trip.get('party', '')}".strip(" ·")
    doc.text(M, 646, summary, size=11, color=WHITE)
    prepared = f"Prepared by {advisor.get('name')}  ·  {data.get('prepared_on') or date.today().isoformat()}  ·  Quote {quote_ref}"
    doc.text(M, 668, prepared, size=9, color=(190, 198, 214))
    if data.get("valid_until"):
        doc.text(M, 684, f"Pricing held until {data['valid_until']} — rates and availability can change until booked.", size=9, color=(190, 198, 214))
    doc.text(M, 752, f"{AGENCY['web']}  ·  {AGENCY['phone']}", size=9, color=GOLD)

    # ---- options at a glance
    doc.new_page()
    y = _header_band(doc, "Your options at a glance", f"{client['name']} · {fmt_range(start, end)}")
    if data.get("intro"):
        y = doc.paragraph(M, y, data["intro"], width=PAGE_W - 2 * M, size=10.5, color=INK, leading=15) + 10
    y = _section_title(doc, y + 6, "Compare your options")
    col_w = (PAGE_W - 2 * M - 120) / max(1, len(options))
    label_x = M
    rows = [
        ("Resort", lambda o, c: o.get("resort") or "—"),
        ("Room", lambda o, c: o.get("room") or "—"),
        ("Park tickets", lambda o, c: o.get("tickets") or "—"),
        ("Dining", lambda o, c: o.get("dining") or "Pay as you go"),
        ("Flights", lambda o, c: o.get("flights") or "Not included"),
        ("Subtotal", lambda o, c: fmt_money(c.subtotal)),
        ((fee or {}).get("label") or "Planning fee", lambda o, c: fmt_money(c.fee)),
    ]
    # option header chips
    for index, (option, comp) in enumerate(zip(options, computed)):
        x = label_x + 120 + index * col_w
        color = OPTION_COLORS[index % len(OPTION_COLORS)]
        doc.rect(x + 4, y - 4, col_w - 8, 44, fill=color, radius=5)
        name_lines = wrap(comp.name, col_w - 20, font="bold", size=9.5)[:2]
        for li, line in enumerate(name_lines):
            doc.text(x + 12, y + 12 + li * 12, line, font="bold", size=9.5, color=WHITE)
    y += 56
    for label, getter in rows:
        doc.line(M, y - 12, PAGE_W - M, y - 12, color=RULE, width=0.6)
        doc.text(label_x, y, label, font="bold", size=9, color=MUTED)
        row_height = 14.0
        for index, (option, comp) in enumerate(zip(options, computed)):
            x = label_x + 120 + index * col_w
            lines = wrap(str(getter(option, comp)), col_w - 16, size=9)[:3]
            for li, line in enumerate(lines):
                doc.text(x + 8, y + li * 11.5, line, size=9, color=INK)
            row_height = max(row_height, 11.5 * len(lines) + 4)
        y += row_height + 10
    doc.line(M, y - 12, PAGE_W - M, y - 12, color=NAVY, width=1.2)
    doc.text(label_x, y + 4, "Total", font="bold", size=11, color=NAVY)
    doc.text(label_x, y + 18, "per person", size=8.5, color=MUTED)
    for index, comp in enumerate(computed):
        x = label_x + 120 + index * col_w
        doc.text(x + 8, y + 4, fmt_money(comp.total), font="bold", size=12.5, color=NAVY)
        doc.text(x + 8, y + 18, f"{fmt_money(comp.per_person)} pp", size=8.5, color=MUTED)
    y += 44
    if data.get("recommendation"):
        lines = wrap(data["recommendation"], PAGE_W - 2 * M - 32, font="italic", size=10)[:6]
        box_h = 34 + 14 * len(lines)
        doc.rect(M, y, PAGE_W - 2 * M, box_h, fill=CREAM, radius=6)
        doc.rect(M, y, 3, box_h, fill=GOLD)
        doc.text(M + 16, y + 18, "OUR RECOMMENDATION", font="bold", size=8, color=GOLD)
        for index, line in enumerate(lines):
            doc.text(M + 16, y + 34 + index * 14, line, font="italic", size=10, color=INK)
        y += box_h + 14
    if fee and fee.get("note"):
        doc.paragraph(M, min(y + 6, PAGE_H - 70), fee["note"], width=PAGE_W - 2 * M, size=8.5, color=MUTED)
    _footer(doc, 2, quote_ref)

    # ---- one page per option
    for index, (option, comp) in enumerate(zip(options, computed)):
        doc.new_page()
        color = OPTION_COLORS[index % len(OPTION_COLORS)]
        y = _header_band(doc, comp.name, fmt_money(comp.total) + " total")
        resort = RESORTS.get(str(option.get("resort_id") or ""))
        img_w, img_h = 250.0, 150.0
        if resort:
            doc.image(PAGE_W - M - img_w, y - 8, img_w, img_h, _cover_image(resort["scene"], 750, 450), key=f"scene-{resort['scene']}")
        text_w = PAGE_W - 2 * M - (img_w + 20 if resort else 0)
        doc.text(M, y + 6, option.get("resort") or (resort or {}).get("name", ""), font="bold", size=14, color=NAVY)
        sub = " · ".join(filter(None, [option.get("room"), (resort or {}).get("tier", "").title() + (" resort" if resort else "")]))
        ty = doc.paragraph(M, y + 24, sub, width=text_w, size=9.5, color=MUTED) + 4
        if option.get("summary"):
            ty = doc.paragraph(M, ty, option["summary"], width=text_w, size=10, color=INK, leading=14) + 4
        highlights = list(option.get("highlights") or (resort or {}).get("highlights", []))[:4]
        if highlights:
            ty = _bullets(doc, M, ty + 4, highlights, width=text_w, size=9.5)
        y = max(ty, y + img_h) + 16
        y = _section_title(doc, y, "What's included & what it costs", accent=color)
        doc.rect(M, y - 4, PAGE_W - 2 * M, 20, fill=CREAM, radius=3)
        doc.text(M + 10, y + 10, "ITEM", font="bold", size=8, color=MUTED)
        doc.text(PAGE_W - M - 10, y + 10, "AMOUNT", font="bold", size=8, color=MUTED, align="right")
        y += 32
        for item in option.get("line_items") or []:
            label = str(item.get("description") or item.get("label") or "")
            category = str(item.get("category") or "").upper()
            if category:
                doc.text(M + 10, y, category, font="bold", size=7.5, color=color)
                y += 11
            lines = wrap(label, PAGE_W - 2 * M - 130, size=9.5)[:3]
            for li, line in enumerate(lines):
                doc.text(M + 10, y + li * 12, line, size=9.5, color=INK)
            doc.text(PAGE_W - M - 10, y, fmt_money(float(item.get("amount") or 0)), size=9.5, color=INK, align="right")
            y += 12 * len(lines) + 6
            doc.line(M, y - 8, PAGE_W - M, y - 8, color=RULE, width=0.5)
        y += 6
        totals = [("Subtotal", comp.subtotal, False), ((fee or {}).get("label") or "Planning fee", comp.fee, False), ("Total", comp.total, True)]
        for label, amount, strong in totals:
            doc.text(PAGE_W - M - 150, y, label, font="bold" if strong else "regular", size=11 if strong else 9.5, color=NAVY if strong else MUTED, align="right")
            doc.text(PAGE_W - M - 10, y, fmt_money(amount), font="bold" if strong else "regular", size=11 if strong else 9.5, color=NAVY if strong else INK, align="right")
            y += 18 if strong else 15
        doc.text(PAGE_W - M - 10, y, f"{fmt_money(comp.per_person)} per person", size=8.5, color=MUTED, align="right")
        y += 16
        if comp.deposit:
            doc.text(PAGE_W - M - 10, y, f"Deposit to reserve: {fmt_money(comp.deposit)}", font="bold", size=9, color=color, align="right")
            y += 16
        if option.get("why"):
            y = _section_title(doc, y + 10, "Why we like it", accent=color)
            y = doc.paragraph(M, y, option["why"], width=PAGE_W - 2 * M, size=10, color=INK, leading=14, max_lines=7)
        if option.get("notes"):
            y = _section_title(doc, y + 12, "Good to know", accent=color)
            _bullets(doc, M, y, [str(n) for n in option["notes"]][:5], width=PAGE_W - 2 * M, size=9)
        _footer(doc, 3 + index, quote_ref)

    # ---- next steps
    doc.new_page()
    y = _header_band(doc, "Next steps", quote_ref)
    steps = data.get("next_steps") or [
        "Reply to this email with the option you love (or what you'd like changed).",
        "We'll confirm availability and send a secure deposit link to hold your booking.",
        "Final payment is due 30 days before arrival — we'll remind you well ahead of time.",
        "60 days out we'll book dining; 7 days out we'll plan Lightning Lane strategy together.",
    ]
    y = _section_title(doc, y, "How to book")
    for number, step in enumerate(steps, start=1):
        doc.circle(M + 9, y - 3.5, 9, fill=NAVY)
        doc.text(M + 9, y, str(number), font="bold", size=9, color=WHITE, align="center")
        y = doc.paragraph(M + 26, y, step, width=PAGE_W - 2 * M - 26, size=10, color=INK, leading=14) + 8
    offers = [o for o in OFFERS if o["id"] in set(data.get("offer_ids") or [])]
    if offers:
        y = _section_title(doc, y + 8, "Special offers applied")
        for offer in offers:
            doc.rect(M, y - 6, PAGE_W - 2 * M, 40, fill=CREAM, radius=5)
            doc.text(M + 12, y + 9, offer["title"], font="bold", size=10, color=NAVY)
            doc.text(M + 12, y + 24, f"Stays {offer['stay_from']} to {offer['stay_to']} · book by {offer['book_by']} · {offer['notes']}", size=8.5, color=MUTED)
            y += 50
    if data.get("closing"):
        y = _section_title(doc, y + 8, "A note from your advisor")
        y = doc.paragraph(M, y, data["closing"], width=PAGE_W - 2 * M, size=10, color=INK, leading=14, max_lines=8) + 6
    # advisor card
    card_y = max(y + 16, PAGE_H - 210)
    doc.rect(M, card_y, PAGE_W - 2 * M, 96, fill=NAVY, radius=8)
    doc.image(M + 18, card_y + 20, 56, 56, logo(200), key="logo-lg")
    doc.text(M + 92, card_y + 36, advisor.get("name", ""), font="bold", size=13, color=WHITE)
    doc.text(M + 92, card_y + 54, f"{advisor.get('email', AGENCY['email'])}  ·  {advisor.get('phone', AGENCY['phone'])}", size=9.5, color=(214, 220, 232))
    doc.text(M + 92, card_y + 72, "Reply to this email any time — we answer within one business day.", font="italic", size=9, color=GOLD)
    terms = (
        "Prices are quoted in USD for the dates, party and room types shown and include taxes where noted. "
        "Rates, offers and availability are not guaranteed until booked and may change. Park reservation "
        "requirements and cancellation terms follow the supplier's current policies. "
        + ((fee or {}).get("terms") or "Our planning fee is non-refundable once your booking is confirmed.")
    )
    doc.paragraph(M, PAGE_H - 96, terms, width=PAGE_W - 2 * M, size=7.5, color=MUTED, leading=10)
    _footer(doc, 3 + len(options), quote_ref)
    return doc, computed


# --------------------------------------------------------- library documents


def render_spotlight(resort_id: str) -> Document:
    resort = RESORTS[resort_id]
    doc = Document(title=f"Resort Spotlight — {resort['name']}", author=AGENCY["name"])
    doc.image(0, 0, PAGE_W, 360, _cover_image(resort["scene"], 1224, 720), key=f"hero-{resort['scene']}")
    doc.rect(0, 300, 260, 60, fill=NAVY)
    doc.text(M, 336, "RESORT SPOTLIGHT", font="bold", size=12, color=GOLD)
    y = 400.0
    doc.text(M, y, resort["name"], font="bold", size=22, color=NAVY)
    doc.text(M, y + 20, f"{resort['tier'].title()} resort · {resort['area']}", size=10.5, color=MUTED)
    y = _section_title(doc, y + 56, "Why our advisors love it")
    y = _bullets(doc, M, y, resort["highlights"], width=PAGE_W - 2 * M, size=10.5)
    y = _section_title(doc, y + 10, "Getting around")
    y = doc.paragraph(M, y, resort["transport"], width=PAGE_W - 2 * M, size=10.5, color=INK)
    y = _section_title(doc, y + 14, "Room types we book most")
    for code, (label, sleeps, _rate) in resort["rooms"].items():
        doc.text(M + 12, y, f"{label}", font="bold", size=10, color=INK)
        doc.text(PAGE_W - M, y, f"sleeps up to {sleeps}", size=9.5, color=MUTED, align="right")
        y += 17
    doc.rect(M, PAGE_H - 132, PAGE_W - 2 * M, 60, fill=CREAM, radius=6)
    doc.text(M + 16, PAGE_H - 108, "Advisor tip", font="bold", size=10, color=NAVY)
    tip = {
        "value": "Ask us about Skyliner-view rooms — a short gondola ride to EPCOT and Hollywood Studios saves hours of bus time.",
        "moderate": "Moderates hit the sweet spot for families: bigger pools and theming than Value, without Deluxe pricing.",
        "deluxe": "Deluxe resorts shine for first-timers: walk or monorail to the parks, and the room offers can make them surprisingly close to Moderate.",
    }[resort["tier"]]
    doc.paragraph(M + 16, PAGE_H - 92, tip, width=PAGE_W - 2 * M - 32, size=9.5, color=INK)
    _footer(doc, 1, "Resort Spotlight")
    return doc


def render_offer_flyer(offer_id: str) -> Document:
    offer = next(o for o in OFFERS if o["id"] == offer_id)
    doc = Document(title=offer["title"], author=AGENCY["name"])
    doc.image(0, 0, PAGE_W, 420, _cover_image("fireworks_night", 1224, 840), key="hero-fireworks")
    doc.rect(0, 420, PAGE_W, 372, fill=NAVY)
    doc.text(M, 470, "LIMITED-TIME OFFER", font="bold", size=11, color=GOLD)
    y = 500.0
    for line in wrap(offer["title"], PAGE_W - 2 * M, font="bold", size=22):
        doc.text(M, y, line, font="bold", size=22, color=WHITE)
        y += 28
    y += 10
    rows = [
        ("Eligible stays", f"{offer['stay_from']} to {offer['stay_to']}"),
        ("Book by", offer["book_by"]),
        ("Resort tiers", ", ".join(t.title() for t in offer["tiers"])),
        ("Savings", f"up to {offer['percent_off']}% off rooms"),
    ]
    for label, value in rows:
        doc.text(M, y, label.upper(), font="bold", size=8.5, color=GOLD)
        doc.text(M + 130, y, value, size=11, color=WHITE)
        y += 22
    doc.paragraph(M, y + 10, offer["notes"] + " Ask your Castle & Compass advisor to apply it to your quote.", width=PAGE_W - 2 * M, size=10, color=(214, 220, 232))
    doc.text(M, PAGE_H - 40, f"{AGENCY['name']} · {AGENCY['phone']} · {AGENCY['web']}", size=9, color=GOLD)
    return doc


def render_first_timer_guide() -> Document:
    doc = Document(title="First-Timer's Guide to Walt Disney World", author=AGENCY["name"])
    y = _header_band(doc, "First-Timer's Guide to Walt Disney World")
    doc.image(M, y - 10, PAGE_W - 2 * M, 200, _cover_image("castle_sunset", 1032, 400), key="hero-castle")
    y += 210
    sections = [
        ("Pick your parks", "Four theme parks: Magic Kingdom (classic castle & fireworks), EPCOT (world showcase & big rides), Hollywood Studios (Star Wars & Toy Story lands) and Animal Kingdom (safari & Pandora). Most first-time families do 4–5 park days."),
        ("Base or hopper?", "Base tickets allow one park per day. Park Hopper lets you switch parks after 2 pm — great for EPCOT dinners, less useful with young kids who nap."),
        ("Lightning Lane", "Lightning Lane Multi Pass books shorter-wait return times for many attractions. Worth it on busy dates; skip it for value-season weekdays."),
        ("Dining plan math", "The Disney Dining Plan suits families who want character meals and sit-down dinners. Quick-service eaters usually save by paying as they go."),
        ("When to go", "Value season (early January–mid February, late August–September) brings the lowest room rates and the shortest lines. Spring break, summer and holidays cost the most."),
    ]
    for title, body in sections:
        y = _section_title(doc, y, title)
        y = doc.paragraph(M, y, body, width=PAGE_W - 2 * M, size=9.5, color=INK, leading=13) + 8
    _footer(doc, 1, "Guide")
    return doc


def render_terms() -> Document:
    doc = Document(title="Booking Terms & Planning Fee", author=AGENCY["name"])
    y = _header_band(doc, "Booking Terms & Planning Fee")
    paragraphs = [
        ("Planning fee", "Castle & Compass charges a planning fee on custom vacation packages according to our current fee schedule. The fee is shown as its own line on every quote and is non-refundable once your booking is confirmed."),
        ("Deposits & payments", "Walt Disney World packages require a deposit to reserve (typically $200 per package). Final payment is due 30 days before arrival. Airfare is paid in full at booking."),
        ("Changes & cancellations", "Changes are subject to availability and supplier rules. Cancellations more than 30 days out forfeit only the planning fee; inside 30 days supplier penalties apply."),
        ("Travel protection", "We strongly recommend travel protection. Ask us for a quote — it covers cancellations for covered reasons, medical emergencies and travel delays."),
    ]
    for title, body in paragraphs:
        y = _section_title(doc, y, title)
        y = doc.paragraph(M, y, body, width=PAGE_W - 2 * M, size=10, color=INK, leading=14) + 10
    _footer(doc, 1, "Terms")
    return doc


def dining_label(plan: str | None) -> str:
    return DINING_PLANS[plan]["name"] if plan in DINING_PLANS else "Pay as you go"


def text_fits(text: str, width: float, size: float = 10) -> bool:  # used by tests
    return text_width(text, "regular", size) <= width
