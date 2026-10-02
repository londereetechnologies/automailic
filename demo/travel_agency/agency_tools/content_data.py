"""Seed content for the hosted Content Hub — Castle & Compass Travel's CMS.

The client-ready copy the agency's advisors paste into proposals and emails: a blurb
per resort in ``pricing.RESORTS``, first-timer tips, when-to-go guidance built from the
pricing seasons, and copy for every offer in ``pricing.OFFERS``. Each article carries
one or two images from the media library — flat illustrations from
``illustrations.scene`` (JPEG) and the agency logo (PNG) — rendered on first use.

All copy is original demo text in the agency's voice. It deliberately quotes no prices:
the pricing tools own prices, the CMS owns words and pictures.
"""

from __future__ import annotations

import calendar
import io
import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

from PIL import ImageOps

from .documents import AGENCY
from .illustrations import logo, scene
from .pricing import _SEASONS, OFFERS, RESORTS

UPDATED = "2026-09-01"

# ----------------------------------------------------------------------- assets


@dataclass(frozen=True)
class Asset:
    asset_id: str
    title: str
    alt: str
    source: str  # an illustrations scene name, or "logo"
    mirrored: bool = False

    @property
    def mime_type(self) -> str:
        return "image/png" if self.source == "logo" else "image/jpeg"

    @property
    def extension(self) -> str:
        return "png" if self.source == "logo" else "jpg"

    @property
    def filename(self) -> str:
        return f"{self.asset_id}.{self.extension}"

    @property
    def size(self) -> tuple[int, int]:
        return (512, 512) if self.source == "logo" else (1200, 700)


ASSETS: dict[str, Asset] = {
    asset.asset_id: asset
    for asset in [
        Asset("castle-sunset", "Castle at sunset", "Illustrated fairytale castle silhouetted against a purple-to-orange sunset, fireworks overhead and a lake in front", "castle_sunset"),
        Asset("fireworks-night", "Fireworks over the castle", "Illustrated night sky filled with colorful fireworks above a dark castle silhouette", "fireworks_night"),
        Asset("lagoon-palms", "Lagoon and palms", "Illustrated lagoon at golden hour with palm trees and a peaked longhouse roof", "lagoon_palms"),
        Asset("pastel-island", "Island village", "Illustrated row of pastel island-village buildings with red roofs beside turquoise water and palms", "pastel_island"),
        Asset("retro-pop", "Retro pop art", "Illustrated retro pop-art circles in teal, pink and blue against a sunny yellow-to-coral sky", "retro_pop"),
        Asset("retro-pop-suites", "Pop-art courtyard", "Mirror-image retro pop-art circles in bright colors above a striped purple courtyard", "retro_pop", mirrored=True),
        Asset("victorian-verandas", "Victorian verandas", "Illustrated white Victorian hotel with red gabled roofs above a calm blue lagoon", "victorian"),
        Asset("savanna-sunset", "Savanna sunset", "Illustrated savanna at sunset with an acacia tree and two giraffe silhouettes", "savanna"),
        Asset("hacienda-lakeside", "Hacienda by the lake", "Illustrated terracotta hacienda with a bell tower and arched arcades beside a lake at dusk", "hacienda"),
        Asset("seaside-boardwalk", "Seaside boardwalk", "Illustrated New England seaside with pale blue buildings and a striped lighthouse over the water", "boardwalk"),
        Asset("riverside-manor", "Riverside manor", "Illustrated white columned manor with a green roof beside a slow river and a palm tree", "riverside"),
        Asset("brand-logo", "Castle & Compass logo", "Castle & Compass Travel logo: a gold compass rose inside a navy roundel", "logo"),
    ]
}


@lru_cache(maxsize=None)
def asset_bytes(asset_id: str) -> bytes:
    """The encoded image (JPEG scenes, PNG logo). Raises KeyError for unknown ids."""
    asset = ASSETS[asset_id]
    buffer = io.BytesIO()
    if asset.source == "logo":
        logo(asset.size[0]).save(buffer, format="PNG", optimize=True)
    else:
        image = scene(asset.source)
        if asset.mirrored:
            image = ImageOps.mirror(image)
        image.save(buffer, format="JPEG", quality=85, optimize=True)
    return buffer.getvalue()


# --------------------------------------------------------------------- articles


@dataclass(frozen=True)
class Article:
    article_id: str
    title: str
    kind: str  # "resort" | "guide" | "offer"
    summary: str
    tags: tuple[str, ...]
    asset_ids: tuple[str, ...]
    body_markdown: str
    resort_id: str | None = None
    offer_id: str | None = None
    updated: str = UPDATED


_SIGNOFF = f"*{AGENCY['name']} · {AGENCY['web']} · {AGENCY['phone']}*"

# Per-resort copy: (client-ready blurb, best for, advisor tip, images).
_RESORT_COPY: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "pop-century": (
        "Pop Century is our favorite answer to \"we'd rather spend it in the parks.\" The resort is a cheerful "
        "tribute to the fads, songs and toys of past decades, and the Skyliner gondola floats you over to EPCOT "
        "and Hollywood Studios without waiting on a bus. Rooms are simple, comfortable and easy on the budget, "
        "so more of your vacation goes to the magic.",
        "Budget-minded families who plan full days in the parks",
        "A Preferred room near the lobby is a small upgrade that saves a lot of walking at the end of a long park day.",
        ("retro-pop",),
    ),
    "art-of-animation": (
        "Art of Animation solves the big-family puzzle. A Family Suite sleeps up to six, so the whole crew shares "
        "one booking instead of juggling two rooms, and the larger-than-life animated-film theming makes every "
        "walk back from the Skyliner feel like part of the story. Kids head straight for the Big Blue Pool.",
        "Families of five or six who would otherwise need two rooms",
        "Compare one Family Suite with two rooms at a Value resort — for five or six travelers the suite often wins once both rooms are added up.",
        ("retro-pop-suites",),
    ),
    "caribbean-beach": (
        "Caribbean Beach feels like an island escape with a theme park next door. Pastel villages ring a sparkling "
        "lake with sandy beaches, the pirate-themed pool has slides for the kids, and the resort sits at the hub of "
        "the Skyliner — EPCOT and Hollywood Studios are a scenic gondola ride away.",
        "Families who want more resort than a Value stay, without the Deluxe price tag",
        "Water View rooms are worth it on longer stays: coffee by the lake sets the tone for the whole day.",
        ("pastel-island",),
    ),
    "coronado-springs": (
        "Coronado Springs is a Moderate resort with a grown-up streak. Lakeside dining, a rooftop lounge with big "
        "views and a pool built around a stepped pyramid make it a favorite with couples and families with older "
        "kids, and the Gran Destino Tower adds a sleek, upscale option when the trip is a celebration.",
        "Couples, friend groups and families with teens",
        "Book the Gran Destino Tower for anniversaries and milestone birthdays — it feels Deluxe at a Moderate price.",
        ("hacienda-lakeside",),
    ),
    "port-orleans-riverside": (
        "Port Orleans Riverside follows a lazy river past magnolia-lined paths and stately manor-style buildings. "
        "Standard rooms sleep five with a trundle bed, which is rare at this price, and a riverboat carries guests to "
        "Disney Springs for dinner and shopping. It's charming, relaxed and very easy to love.",
        "Families of five on a Moderate budget",
        "Royal Guest Rooms are a hit with young royalty — they are limited, so request them early.",
        ("riverside-manor",),
    ),
    "animal-kingdom-lodge": (
        "At Animal Kingdom Lodge, the view from your balcony might include a giraffe. The lodge wraps around its own "
        "savanna, evenings bring campfire storytelling, and breakfast at Boma is a highlight all by itself. It's a "
        "Deluxe stay that feels like a safari, and it gives the whole family something to talk about at dinner.",
        "Animal lovers, and families who want a wow moment back at the resort",
        "Savanna View rooms carry a premium, but for families who plan resort evenings they are the most memorable upgrade we book.",
        ("savanna-sunset",),
    ),
    "beach-club": (
        "Beach Club brings a breezy New England seaside to Walt Disney World, just a short stroll from EPCOT's "
        "International Gateway. Stormalong Bay, the resort's sand-bottom pool, earns its own afternoon, and boats "
        "run to Hollywood Studios. It's the natural home base for families who plan more than one EPCOT evening.",
        "EPCOT fans and families who want a standout pool",
        "Block out one resort afternoon for the pool — then walk to EPCOT for dinner and fireworks.",
        ("seaside-boardwalk",),
    ),
    "polynesian": (
        "The Polynesian Village puts you on the monorail loop with a South Pacific backdrop of palms, lagoon breezes "
        "and torch-lit paths. Magic Kingdom is a monorail or boat ride away, and the resort's beach is one of our "
        "favorite spots to watch the evening fireworks — ideally with a Dole Whip from Pineapple Lanai in hand.",
        "First-timers focused on Magic Kingdom, and anyone who wants monorail convenience",
        "Standard View rooms keep every location perk; save the Theme Park View upgrade for special occasions.",
        ("lagoon-palms", "fireworks-night"),
    ),
    "grand-floridian": (
        "The Grand Floridian is Walt Disney World at its most elegant: white Victorian verandas, red gabled roofs, "
        "afternoon tea and a full-service spa. Magic Kingdom is a monorail ride, a short boat trip or a pleasant "
        "walk along the lakeside walkway away — the flagship address for a trip you'll talk about for years.",
        "Milestone celebrations and guests who want the flagship experience",
        "Garden View rooms keep the price in check; pair one with a character breakfast and the stay still feels extra special.",
        ("victorian-verandas", "castle-sunset"),
    ),
}

_TIER_LABEL = {"value": "Value", "moderate": "Moderate", "deluxe": "Deluxe"}


def _resort_article(resort_id: str) -> Article:
    resort = RESORTS[resort_id]
    blurb, best_for, tip, images = _RESORT_COPY.get(
        resort_id,
        (
            f"{resort['name']} is a {resort['tier']} resort in the {resort['area']}, and one of the stays our advisors book "
            "for families who want great value close to the magic.",
            "Families looking for a comfortable home base",
            "Ask us which room type fits your party best.",
            ("castle-sunset",),
        ),
    )
    tier = _TIER_LABEL.get(resort["tier"], resort["tier"].title())
    rooms = "\n".join(f"| {label} | {sleeps} |" for label, sleeps, _rate in resort["rooms"].values())
    highlights = "\n".join(f"- {item}" for item in resort["highlights"])
    body = f"""*{tier} resort · {resort['area']}*

## Client-ready blurb

{blurb}

## Why families love it

{highlights}

## Getting around

{resort['transport']}.

## Rooms we book most

| Room | Sleeps up to |
|---|---|
{rooms}

## Advisor notes

- **Best for:** {best_for}.
- **Tip:** {tip}

{_SIGNOFF}
"""
    short = resort["name"].replace("Disney's ", "")
    words = tuple(w for w in re.split(r"[^a-z0-9]+", short.lower()) if len(w) > 2)
    transport = tuple(w for w in ("skyliner", "monorail", "boat", "walk") if w in resort["transport"].lower())
    return Article(
        article_id=f"resort-{resort_id}",
        title=f"{short} — resort blurb",
        kind="resort",
        summary=f"Client-ready blurb for {resort['name']} ({resort['tier']} resort). Best for: {best_for}.",
        tags=("resort", "blurb", resort["tier"], resort_id, *words, *transport),
        asset_ids=images,
        body_markdown=body,
        resort_id=resort_id,
    )


def _month_day(value: str) -> str:
    month, day = (int(part) for part in value.split("-"))
    return f"{calendar.month_name[month]} {day}"


def _long_date(value: str) -> str:
    day = date.fromisoformat(value)
    return f"{calendar.month_name[day.month]} {day.day}, {day.year}"


def _stay_window(offer: dict) -> str:
    start, end = date.fromisoformat(offer["stay_from"]), date.fromisoformat(offer["stay_to"])
    if start.year == end.year:
        return f"{calendar.month_name[start.month]} {start.day} – {calendar.month_name[end.month]} {end.day}, {end.year}"
    return f"{_long_date(offer['stay_from'])} – {_long_date(offer['stay_to'])}"


# Per-offer copy: (client-ready copy, advisor note, season tag). Placeholders come from pricing.OFFERS.
_OFFER_COPY: dict[str, tuple[str, str, str]] = {
    "SUMMER27-DELUXE": (
        "This is the summer to upgrade. For stays {window}, rooms at select Deluxe resorts are up to {percent}% off — "
        "which can put a monorail or walk-to-the-park resort surprisingly close to Moderate pricing. Rooms under "
        "the offer are limited, so we recommend booking well before the {book_by} deadline.",
        "Price the discounted Deluxe room next to the Moderate you would otherwise quote. When the gap is small, show both options side by side and let the family choose.",
        "summer",
    ),
    "SUMMER27-MOD": (
        "Summer travelers, this one's for you: rooms at Moderate resorts are up to {percent}% off for stays {window}. "
        "That means bigger pools, themed grounds and table-service dining nearby, for close to Value pricing. "
        "Book by {book_by} to lock it in.",
        "Pair it with Caribbean Beach for Skyliner access, or Port Orleans Riverside when the party is five.",
        "summer",
    ),
    "VALUE27-FALL": (
        "Fall is one of our favorite times to visit, and this makes it even better: {percent}% off rooms at Value "
        "resorts for stays {window}. Think cooler evenings, seasonal touches arriving in the parks, and more of "
        "the budget left for treats. Book by {book_by}.",
        "The discount applies to Sunday–Thursday nights, so shape the stay around them; weekend nights price at the regular rate.",
        "fall",
    ),
    "WINTER27-ALL": (
        "Beat the winter blues with {percent}% off rooms at every resort tier for stays {window}. Early in the year "
        "brings some of the calmest park days on the calendar and comfortable weather for walking. Book by "
        "{book_by} — this one goes fast.",
        "Winter Escape lands in value season for tickets too, which makes it the best overall value window of the year. It cannot be combined with other room offers.",
        "winter",
    ),
}


def _offer_article(offer: dict) -> Article:
    template, note, season = _OFFER_COPY.get(
        offer["id"],
        (
            "Save up to {percent}% on rooms for stays {window}. Book by {book_by} and ask your advisor to apply it to your quote.",
            "Check which nights of the stay are eligible before quoting the discount.",
            "offer",
        ),
    )
    copy = template.format(window=_stay_window(offer), percent=offer["percent_off"], book_by=_long_date(offer["book_by"]))
    tiers = ", ".join(_TIER_LABEL.get(t, t.title()) for t in offer["tiers"])
    resorts = "\n".join(
        f"- {resort['name']} ({resort['tier']})" for resort in RESORTS.values() if resort["tier"] in offer["tiers"]
    )
    body = f"""## Client-ready copy

{copy}

## The details

- **Eligible stays:** {_stay_window(offer)}
- **Book by:** {_long_date(offer['book_by'])}
- **Resort tiers:** {tiers}
- **Savings:** up to {offer['percent_off']}% off rooms
- **Fine print:** {offer['notes']}

## Resorts it applies to

{resorts}

## Advisor notes

{note}

{_SIGNOFF}
"""
    return Article(
        article_id=f"offer-{offer['id'].lower()}",
        title=offer["title"],
        kind="offer",
        summary=f"Client-ready copy for the {offer['title'].split(' — ')[0]} offer: stays {_stay_window(offer)}, book by {_long_date(offer['book_by'])}.",
        tags=("offer", "promotion", "discount", season, offer["id"].lower(), *offer["tiers"]),
        asset_ids=("fireworks-night", "brand-logo"),
        body_markdown=body,
        offer_id=offer["id"],
    )


def _first_timer_article() -> Article:
    body = f"""## Client-ready intro

Your first Walt Disney World vacation should feel exciting, not overwhelming. These are the tips our advisors share with every first-time family — and the parts we happily take off your plate.

## 1. Choose four or five park days

There are four theme parks: Magic Kingdom for the classic castle and fireworks, EPCOT for world pavilions and big rides, Hollywood Studios for movie worlds, and Animal Kingdom for safaris and wildlife. Most first-time families are happiest with four or five park days and at least one day off in between.

## 2. Base ticket or Park Hopper?

A base ticket covers one park per day, which suits families with young children who nap. Park Hopper lets you visit more than one park in a day — perfect for an EPCOT dinner after a Hollywood Studios morning. We'll price both so you can see the difference.

## 3. Lightning Lane, in plain English

Lightning Lane Multi Pass lets you book return times for many popular attractions so you spend less time in line. It earns its keep on busy dates; on quiet value-season weekdays you can often skip it.

## 4. Dining plan or pay as you go?

The dining plan suits families who love character meals and sit-down dinners. Families who mostly grab quick-service meals usually save by paying as they go. Tell us how you like to eat and we'll do the math.

## 5. Plan a pool afternoon

The parks open early and close late. A midday break at the resort pool keeps everyone smiling for the evening fireworks.

## 6. Stay close to the park you'll visit most

Monorail resorts such as the Polynesian and the Grand Floridian make Magic Kingdom easy. Skyliner resorts such as Pop Century, Art of Animation and Caribbean Beach glide to EPCOT and Hollywood Studios, and Beach Club is a short walk from EPCOT.

## 7. Let us handle the deadlines

We book dining the moment reservations open, set up your park plans, and send a day-by-day strategy a week before you leave.

{_SIGNOFF}
"""
    return Article(
        article_id="guide-first-timers",
        title="First-timer tips for Walt Disney World",
        kind="guide",
        summary="Seven client-ready tips for first-time families: park days, tickets, Lightning Lane, dining, pool breaks, where to stay, and what we handle.",
        tags=("guide", "first-time", "first-timer", "tips", "family", "tickets", "park hopper", "lightning lane", "dining"),
        asset_ids=("castle-sunset", "brand-logo"),
        body_markdown=body,
    )


_SEASON_LABELS = {
    "value": "Value season",
    "spring break": "Spring break",
    "summer peak": "Summer peak",
    "late-summer value": "Late-summer value",
    "thanksgiving": "Thanksgiving week",
    "holiday": "Holidays",
}
_SEASON_NOTES = {
    "value": "Our favorite window: cooler days, shorter lines and the lowest room rates of the year.",
    "spring break": "Warm and lively. Book early, expect crowds, and plan a midday break.",
    "summer peak": "Hot, busy and popular with school-age families. Start early and enjoy the pools.",
    "late-summer value": "Still warm, but crowds thin once school starts and rates drop.",
    "thanksgiving": "Festive and busy around the holiday itself; the weeks before are calmer.",
    "holiday": "Dazzling decorations — and the highest rates and crowds of the year.",
}


def _season_rows() -> list[tuple[str, str, float]]:
    """(season, dates, rate factor) from pricing's season table, merging a range that wraps the new year."""
    groups: dict[str, list[tuple[str, str, float]]] = {}
    for start, end, name, factor in _SEASONS:
        groups.setdefault(name, []).append((start, end, factor))
    rows: list[tuple[str, str, str, float]] = []
    for name, ranges in groups.items():
        ranges.sort()
        if len(ranges) == 2 and ranges[0][0] == "01-01" and ranges[1][1] == "12-31":
            start, end = ranges[1][0], ranges[0][1]  # e.g. Dec 18 – Jan 2
        else:
            start, end = ranges[0][0], ranges[-1][1]
        rows.append((start, name, f"{_month_day(start)} – {_month_day(end)}", ranges[0][2]))
    rows.sort()
    return [(name, dates, factor) for _start, name, dates, factor in rows]


def _when_to_go_article() -> Article:
    lines = []
    for name, dates, factor in _season_rows():
        delta = round(abs(factor - 1) * 100)
        level = f"about {delta}% {'below' if factor < 1 else 'above'} a regular week"
        lines.append(f"| {_SEASON_LABELS.get(name, name.title())} | {dates} | {level} | {_SEASON_NOTES.get(name, '')} |")
    table = "\n".join(lines)
    body = f"""## Client-ready intro

The best time to visit depends on what matters most to you: the lowest price, the shortest lines, the best weather, or the magic of the holidays. Here is how the year shapes up, so we can find the week that fits your family.

## The year at a glance

| Season | Dates | Room rates | What to expect |
|---|---|---|---|
{table}

Any week not listed prices at our regular rates. Weekend nights (Friday and Saturday) run a little higher than weeknights all year.

## Our advice

- **Lowest price and shortest lines:** early January through mid-February, or late August through September.
- **School holidays:** book spring break, summer and the holidays as early as you can — the best rooms go first.
- **Shift by a few days:** moving a trip out of a peak week, or starting it on a Sunday, can save more than any discount.
- **Watch for offers:** room offers often land in the value windows. Ask us which ones apply to your dates.

{_SIGNOFF}
"""
    return Article(
        article_id="guide-when-to-go",
        title="When to go: seasons, crowds and rates",
        kind="guide",
        summary="Season-by-season guide to Walt Disney World crowds and room rates, with advice for picking the best week.",
        tags=("guide", "when to go", "seasons", "crowds", "weather", "value season", "holidays", "timing"),
        asset_ids=("castle-sunset",),
        body_markdown=body,
    )


def _catalog() -> list[Article]:
    articles = [_resort_article(resort_id) for resort_id in RESORTS]
    articles += [_first_timer_article(), _when_to_go_article()]
    articles += [_offer_article(offer) for offer in OFFERS]
    return articles


ARTICLES: dict[str, Article] = {article.article_id: article for article in _catalog()}


def articles_using(asset_id: str) -> list[str]:
    return [article.article_id for article in ARTICLES.values() if asset_id in article.asset_ids]


# ----------------------------------------------------------------------- search

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {
    "the", "and", "for", "to", "of", "in", "at", "is", "with", "on", "an", "or", "by", "it", "its", "our", "your",
    "my", "me", "we", "us", "you", "be", "are", "this", "that", "about", "from", "any", "some", "into", "can",
}


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _terms(text: str) -> set[str]:
    return {_stem(word) for word in _WORD.findall(text.lower()) if len(word) > 1 and word not in _STOP}


def plain_text(markdown: str) -> str:
    """Markdown flattened to one line of prose (for search and snippets)."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", markdown)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s*[-+]\s+", " ", text, flags=re.MULTILINE)
    text = re.sub(r"\|?-{3,}\|?", " ", text)
    text = re.sub(r"[#*_`>|]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _snippet(article: Article, wanted: set[str], width: int = 200) -> str:
    text = plain_text(article.body_markdown)
    lower = text.lower()
    hit = next((m.start() for m in _WORD.finditer(lower) if _stem(m.group()) in wanted), None)
    if hit is None:
        return article.summary
    start = max(0, hit - 60)
    if start > 0:
        space = text.find(" ", start)
        start = space + 1 if 0 <= space < hit else start
    end = min(len(text), start + width)
    if end < len(text):
        space = text.rfind(" ", start, end)
        end = space if space > hit else end
    return ("…" if start > 0 else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def search(query: str, limit: int = 5) -> list[tuple[Article, int, str]]:
    """Rank articles for a free-text query: (article, score, snippet). An empty query lists everything."""
    limit = max(1, min(int(limit), 50))
    wanted = _terms(query or "")
    if not wanted:
        return [(article, 0, article.summary) for article in list(ARTICLES.values())[:limit]]
    scored: list[tuple[int, Article]] = []
    for article in ARTICLES.values():
        score = (
            3 * len(wanted & _terms(article.title))
            + 2 * len(wanted & _terms(" ".join(article.tags)))
            + 2 * len(wanted & _terms(article.summary))
            + len(wanted & _terms(plain_text(article.body_markdown)))
        )
        if score:
            scored.append((score, article))
    scored.sort(key=lambda pair: (-pair[0], pair[1].title))
    return [(article, score, _snippet(article, wanted)) for score, article in scored[:limit]]
