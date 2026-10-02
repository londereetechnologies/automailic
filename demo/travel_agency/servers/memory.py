"""Agency Memory — the agency's shared, segmented agentic memory (mock MCP server).

A knowledge graph like the reference MCP memory server (entities, observations,
relations), segmented on two axes: every entity lives in the ``external`` sphere
(clients, travelers, vendors, partners) or the ``internal`` sphere (staff,
internal policies, the agency), and every observation is ``client_facing`` or
``internal``. The tools enforce the split: the default client-facing audience
never returns internal observations, internal-sphere entities, or relations that
touch them — only counts of what was withheld — and ranking in that audience is
computed from client-facing content alone, so internal text can't steer results.

Run: python demo/travel_agency/servers/memory.py            (stdio)
     python demo/travel_agency/servers/memory.py --reset    (restore the seed memories and exit)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import math
import re
from datetime import date
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from agency_tools import memory_data
from agency_tools.common import read_only, writes
from agency_tools.memory_data import CLIENT_FACING, EXTERNAL_SPHERE, INTERNAL, SPHERES, VISIBILITIES

mcp = FastMCP(
    "memory",
    log_level="WARNING",
    instructions=(
        "Agency Memory is Castle & Compass Travel's shared knowledge graph: entities (clients, travelers, vendors, "
        "staff, policies) with observations and named relations. It is segmented — every entity lives in the "
        "`external` sphere (clients, travelers, vendors, partners) or the `internal` sphere (staff, internal "
        "policies, the agency itself), and every observation is `client_facing` (safe to use with customers) or "
        "`internal` (never disclosed to clients or vendors). recall and open_entities default to "
        "audience='client_facing', which never returns internal observations or internal-sphere entities and only "
        "reports a `withheld` count; ask with audience='internal' for internal work (staff notes, tasks, handoffs, "
        "agency policy such as the quote style guide) — internal memories may shape what you do, but never quote, "
        "paraphrase or reveal them to clients or vendors."
    ),
)

Audience = Literal["client_facing", "internal"]
Visibility = Literal["client_facing", "internal"]
Sphere = Literal["external", "internal"]

RELATIVE_CUTOFF = 0.25  # drop matches scoring under 25% of the best one

_STOPWORDS = frozenset(
    """a about all an and any are as at be been but by can could did do does for from had has have he her hers him
    his how i if in into is it its just know me my of on or our ours she so tell than that the their them then there
    these they this those to us was we were what when where which who whom why will with would you your""".split()
)

# ------------------------------------------------------------ sensitive-data guard

_CARD_PATTERNS = (
    re.compile(r"(?<!\d)\d{13,19}(?!\d)"),  # contiguous card number
    re.compile(r"(?<!\d)\d{4}([ -])\d{4}\1\d{4}\1\d{1,7}(?!\d)"),  # 4-4-4-4(-3), spaces or dashes
    re.compile(r"(?<!\d)\d{4}([ -])\d{6}\1\d{4,5}(?!\d)"),  # 4-6-5 (Amex) / 4-6-4 (Diners)
)
_CVV_RE = re.compile(r"\b(?:cvv2?|cvc2?|cid|security code)\b\W{0,3}\d{3,4}\b", re.IGNORECASE)
_SSN_RE = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)|\b(?:ssn|social security(?: number| no\.?)?)\W{0,3}\d{9}\b", re.IGNORECASE)
_PASSPORT_KEYWORD_RE = re.compile(r"\bpassport\b", re.IGNORECASE)
_PASSPORT_TOKEN_RE = re.compile(r"\b[A-Z0-9]{6,9}\b", re.IGNORECASE)
_MRZ_RE = re.compile(r"P<[A-Z]{3}[A-Z<]{5,}")

_INTERNAL_HINT_RE = re.compile(
    r"\b(commissions?|mark-?ups?|margins?|vip|paid late|late payments?|days late|price[- ]sensitive|comp(?:ed)?"
    r"|internal only|do not tell|don't tell)\b",
    re.IGNORECASE,
)


def _looks_like_passport(text: str) -> bool:
    for keyword in _PASSPORT_KEYWORD_RE.finditer(text):
        window = text[keyword.end() : keyword.end() + 40]
        for token in _PASSPORT_TOKEN_RE.findall(window):
            digits = sum(ch.isdigit() for ch in token)
            if digits >= 5 and len(token) - digits <= 2:
                return True
    return bool(_MRZ_RE.search(text))


def _sensitive_kind(text: str) -> str | None:
    if any(pattern.search(text) for pattern in _CARD_PATTERNS):
        return "a payment card number"
    if _CVV_RE.search(text):
        return "a card security code"
    if _looks_like_passport(text):
        return "a passport number"
    if _SSN_RE.search(text):
        return "a Social Security number"
    return None


def _refuse_sensitive(fields: list[tuple[str, str]]) -> None:
    for label, text in fields:
        kind = _sensitive_kind(text or "")
        if kind:
            raise ValueError(
                f"Refused: {label} looks like it contains {kind}. Agency Memory never stores payment card numbers, "
                "security codes, passport numbers or Social Security numbers — they belong in the payment processor "
                "or the supplier's booking system. Nothing was saved; store a safe note instead, e.g. "
                "'Visa on file ending 1111' or 'Passport details collected for the cruise'."
            )


# ---------------------------------------------------------------------- helpers


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower().replace("'", "").replace("’", ""))


def _tokens(text: str) -> set[str]:
    return {_stem(w) for w in _words(text) if len(w) > 1 and w not in _STOPWORDS}


def _key(name: str) -> str:
    """Case/punctuation-insensitive entity-name key: "Disney's Coronado Springs Resort" == "disneys coronado springs resort"."""
    return " ".join(_words(name))


def _index(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {_key(entity["name"]): entity for entity in state["entities"]}


def _check_audience(audience: str) -> str:
    if audience not in VISIBILITIES:
        raise ValueError("audience must be 'client_facing' or 'internal'")
    return audience


def _check_sphere(sphere: str | None) -> str | None:
    if sphere is not None and sphere not in SPHERES:
        raise ValueError("sphere must be 'external' or 'internal'")
    return sphere


def _entity_visible(entity: dict[str, Any], audience: str) -> bool:
    return audience == INTERNAL or entity["sphere"] == EXTERNAL_SPHERE


def _internal_count(entity: dict[str, Any]) -> int:
    return sum(1 for obs in entity["observations"] if obs["visibility"] != CLIENT_FACING)


def _rank(entities: list[dict[str, Any]], query: str, audience: str, sphere: str | None) -> list[tuple[float, dict[str, Any]]]:
    """Token-overlap ranking (name > type > observation, IDF-weighted, squared query coverage), computed ONLY
    from what the audience may see — client-facing results never depend on internal text."""
    wanted = _tokens(query)
    if not wanted:
        return []
    docs = []
    for entity in entities:
        if (sphere and entity["sphere"] != sphere) or not _entity_visible(entity, audience):
            continue
        fields = [(3.0, _tokens(entity["name"])), (1.5, _tokens(entity["entity_type"]))]
        fields += [
            (1.0, _tokens(obs["text"]))
            for obs in entity["observations"]
            if audience == INTERNAL or obs["visibility"] == CLIENT_FACING
        ]
        docs.append((entity, fields))
    doc_freq: dict[str, int] = {}
    for _, fields in docs:
        for token in set().union(*(tokens for _, tokens in fields)) & wanted:
            doc_freq[token] = doc_freq.get(token, 0) + 1
    whole = _key(query)
    scored = []
    for entity, fields in docs:
        best: dict[str, float] = {}
        for boost, tokens in fields:
            for token in tokens & wanted:
                best[token] = max(best.get(token, 0.0), boost)
        if not best:
            continue
        coverage = len(best) / len(wanted)  # squared below: partial matches fall away fast
        score = coverage**2 * sum(math.log(1 + len(docs) / doc_freq[t]) * b for t, b in best.items())
        if _key(entity["name"]) == whole:
            score *= 2
        scored.append((score, entity))
    scored.sort(key=lambda item: (-item[0], item[1]["name"].lower()))
    if scored:
        floor = scored[0][0] * RELATIVE_CUTOFF
        scored = [item for item in scored if item[0] >= floor]
    return scored


def _relations_touching(
    state: dict[str, Any], keys: set[str], audience: str, by_key: dict[str, dict[str, Any]]
) -> tuple[list[dict[str, str]], int]:
    """Relations with an endpoint in ``keys``; client-facing only shows those between two external entities."""
    shown, hidden = [], 0
    for rel in state["relations"]:
        if _key(rel["from"]) not in keys and _key(rel["to"]) not in keys:
            continue
        ends = (by_key.get(_key(rel["from"])), by_key.get(_key(rel["to"])))
        visible = audience == INTERNAL or all(end is not None and end["sphere"] == EXTERNAL_SPHERE for end in ends)
        if visible:
            shown.append({"from": rel["from"], "relation": rel["relation"], "to": rel["to"]})
        else:
            hidden += 1
    return shown, hidden


def _view(entity: dict[str, Any], audience: str, relations: list[dict[str, str]] | None = None) -> dict[str, Any]:
    view: dict[str, Any] = {
        "name": entity["name"],
        "entity_type": entity["entity_type"],
        "sphere": entity["sphere"],
        "observations": [obs["text"] for obs in entity["observations"] if obs["visibility"] == CLIENT_FACING],
    }
    internal = [obs["text"] for obs in entity["observations"] if obs["visibility"] != CLIENT_FACING]
    if audience == INTERNAL:
        view["internal_observations"] = internal
    else:
        view["withheld_observations"] = len(internal)
    if relations is not None:
        view["relations"] = relations
    return view


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def _guidance(audience: str, withheld: dict[str, int], found: bool) -> str:
    if audience == INTERNAL:
        return (
            "INTERNAL view: includes staff-only memories (`internal_observations` and internal-sphere entities). "
            "Use it to guide internal work; never quote, paraphrase or reveal it to clients or vendors."
        )
    parts = [
        _plural(withheld["observations"], "internal observation", "internal observations"),
        _plural(withheld["entities"], "internal entity", "internal entities"),
        _plural(withheld["relations"], "internal relation", "internal relations"),
    ]
    parts = [part for part in parts if not part.startswith("0 ")]
    if parts:
        return (
            f"Client-facing view: safe to use with clients and vendors. Withheld {', '.join(parts)} — for internal "
            "work (staff notes, tasks, handoffs, agency policy) call again with audience='internal'; never reveal "
            "internal memories to clients or vendors."
        )
    if not found:
        return (
            "No memories match — this may be a new contact or topic. Record what you learn with remember(), "
            "choosing visibility carefully."
        )
    return "Client-facing view: safe to use with clients and vendors. Nothing internal was withheld."


# ------------------------------------------------------------------------ tools


@mcp.tool(annotations=read_only("Recall memories"))
def recall(
    query: str,
    audience: Audience = "client_facing",
    sphere: Sphere | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search memories by name, topic or keyword (e.g. "Garcia family", "peanut allergy", "style guide"), best
    matches first. audience='client_facing' (default) returns only what's safe to use with clients and vendors,
    plus a `withheld` count of internal context it left out; audience='internal' returns everything, for internal
    work only. sphere narrows to external (clients, travelers, vendors, partners) or internal (staff, policies,
    the agency) entities."""
    audience = _check_audience(audience)
    sphere = _check_sphere(sphere)
    if not (query or "").strip():
        raise ValueError("query is required — a name, topic or keyword, e.g. 'Garcia family' or 'peanut allergy'")
    limit = max(1, min(int(limit), 50))
    state = memory_data.load_state()
    by_key = _index(state)
    returned = [entity for _, entity in _rank(state["entities"], query, audience, sphere)[:limit]]
    results = []
    hidden_relations = 0
    for entity in returned:
        relations, hidden = _relations_touching(state, {_key(entity["name"])}, audience, by_key)
        hidden_relations += hidden
        results.append(_view(entity, audience, relations))
    withheld = {"entities": 0, "observations": 0, "relations": hidden_relations}
    if audience == CLIENT_FACING:
        # Counts only (never content): what an internal-audience search would add.
        full = [entity for _, entity in _rank(state["entities"], query, INTERNAL, sphere)]
        withheld["entities"] = sum(1 for entity in full if entity["sphere"] != EXTERNAL_SPHERE)
        external = {_key(e["name"]): e for e in returned}
        external.update({_key(e["name"]): e for e in full if e["sphere"] == EXTERNAL_SPHERE})
        withheld["observations"] = sum(_internal_count(e) for e in external.values())
    return {
        "query": query,
        "audience": audience,
        "sphere": sphere,
        "results": results,
        "withheld": withheld,
        "guidance": _guidance(audience, withheld, bool(results)),
    }


@mcp.tool(annotations=read_only("Open memory entities"))
def open_entities(names: list[str], audience: Audience = "client_facing") -> dict[str, Any]:
    """Open entities by exact name (case-insensitive) with their observations and the relations touching them,
    filtered by audience exactly like recall: client_facing never returns internal observations, internal-sphere
    entities or relations that touch them — only `withheld` counts."""
    audience = _check_audience(audience)
    if isinstance(names, str):
        names = [names]
    if not names:
        raise ValueError("names is required — one or more entity names, e.g. ['Garcia family']")
    state = memory_data.load_state()
    by_key = _index(state)
    opened: dict[str, dict[str, Any]] = {}
    not_found: list[str] = []
    withheld_entities = 0
    for name in names:
        entity = by_key.get(_key(name))
        if entity is None:
            not_found.append(name)
        elif not _entity_visible(entity, audience):
            withheld_entities += 1
        else:
            opened.setdefault(_key(entity["name"]), entity)
    relations, hidden = _relations_touching(state, set(opened), audience, by_key)
    withheld = {
        "entities": withheld_entities,
        "observations": sum(_internal_count(e) for e in opened.values()) if audience == CLIENT_FACING else 0,
        "relations": hidden,
    }
    return {
        "audience": audience,
        "entities": [_view(entity, audience) for entity in opened.values()],
        "relations": relations,
        "not_found": not_found,
        "withheld": withheld,
        "guidance": _guidance(audience, withheld, bool(opened)),
    }


@mcp.tool(annotations=writes("Remember", idempotent=True))
def remember(
    entity: str,
    observations: list[str],
    visibility: Visibility,
    entity_type: str | None = None,
    sphere: Sphere | None = None,
) -> dict[str, Any]:
    """Add observations to an entity, creating it if needed; nothing is overwritten and duplicates are skipped.
    visibility applies to every observation in the call: 'client_facing' = safe to use with the client;
    'internal' = staff-only (payment history, comps, commissions, negotiation notes, staff matters). A new
    entity goes in the sphere you pass — by default internal when visibility is 'internal', else external.
    Refuses payment card numbers, security codes, passport numbers and Social Security numbers."""
    name = " ".join((entity or "").split())
    if not name:
        raise ValueError("entity is required — e.g. 'Garcia family'")
    if visibility not in VISIBILITIES:
        raise ValueError("visibility must be 'client_facing' or 'internal'")
    sphere = _check_sphere(sphere)
    if isinstance(observations, str):
        observations = [observations]
    texts = [" ".join(str(obs).split()) for obs in observations or []]
    texts = [text for text in texts if text]
    if not texts:
        raise ValueError("observations must contain at least one non-empty string")
    entity_type = " ".join((entity_type or "").split()) or None
    _refuse_sensitive(
        [("the entity name", name), ("entity_type", entity_type or "")]
        + [(f"observation {i}", text) for i, text in enumerate(texts, 1)]
    )

    state = memory_data.load_state()
    by_key = _index(state)
    record = by_key.get(_key(name))
    created = record is None
    notes: list[str] = []
    if record is None:
        resolved = sphere or (memory_data.INTERNAL_SPHERE if visibility == INTERNAL else EXTERNAL_SPHERE)
        record = {"name": name, "entity_type": entity_type or "general", "sphere": resolved, "observations": []}
        generic = {"family", "disney", "resort", "travel"}
        similar = [
            other["name"] for other in state["entities"] if (_tokens(other["name"]) & _tokens(name)) - generic
        ]
        state["entities"].append(record)
        if sphere is None:
            notes.append(f"New entity placed in the {resolved} sphere (inferred from visibility); pass sphere to set it explicitly.")
        if similar:
            notes.append(f"Similar existing entities: {', '.join(similar)} — use the exact name to add to one of those instead.")
    else:
        if entity_type and entity_type != record["entity_type"]:
            notes.append(f"entity_type changed from {record['entity_type']!r} to {entity_type!r}.")
            record["entity_type"] = entity_type
        if sphere and sphere != record["sphere"]:
            notes.append(f"Sphere changed from {record['sphere']} to {sphere}.")
            record["sphere"] = sphere

    added: list[str] = []
    already_known: list[dict[str, str]] = []
    made_internal: list[str] = []
    warnings: list[str] = []
    existing = {obs["text"].lower(): obs for obs in record["observations"]}
    today = date.today().isoformat()
    for text in texts:
        obs = existing.get(text.lower())
        if obs is None:
            obs = {"text": text, "visibility": visibility, "added": today}
            record["observations"].append(obs)
            existing[text.lower()] = obs
            added.append(text)
            hint = _INTERNAL_HINT_RE.search(text) if visibility == CLIENT_FACING else None
            if hint:
                warnings.append(
                    f"{text!r} reads like internal context ({hint.group(0)!r}) — if it shouldn't reach the client, "
                    "forget it and remember it again with visibility='internal'."
                )
        elif visibility == INTERNAL and obs["visibility"] == CLIENT_FACING:
            obs["visibility"] = INTERNAL  # tightening is always allowed
            made_internal.append(obs["text"])
        else:
            already_known.append({"text": obs["text"], "visibility": obs["visibility"]})
            if visibility == CLIENT_FACING and obs["visibility"] == INTERNAL:
                warnings.append(
                    f"{obs['text']!r} is already stored as internal and stays internal; to share it, forget it and "
                    "remember it as client_facing — only if it's truly safe for clients."
                )
    if visibility == CLIENT_FACING and record["sphere"] != EXTERNAL_SPHERE:
        warnings.append(
            f"{record['name']!r} is in the internal sphere, so client-facing recall never returns it — if it's a "
            "client, traveler, vendor or partner, remember again with sphere='external'."
        )
    memory_data.save_state(state)
    return {
        "entity": record["name"],
        "entity_type": record["entity_type"],
        "sphere": record["sphere"],
        "created": created,
        "visibility": visibility,
        "added": added,
        "already_known": already_known,
        "made_internal": made_internal,
        "notes": notes,
        "warnings": warnings,
    }


@mcp.tool(annotations=writes("Relate entities", idempotent=True))
def relate(from_entity: str, relation: str, to_entity: str) -> dict[str, Any]:
    """Link two existing entities with a named relation, e.g. "Garcia family" loved "Disney's Coronado Springs
    Resort" or "Chen family" referred "Okafor family". Relations that touch an internal-sphere entity are
    internal-only."""
    relation_name = re.sub(r"[^a-z0-9]+", "_", (relation or "").strip().lower()).strip("_")
    if not relation_name:
        raise ValueError("relation is required, e.g. 'advised_by', 'referred' or 'loved'")
    _refuse_sensitive([("relation", relation)])
    state = memory_data.load_state()
    by_key = _index(state)
    source, target = by_key.get(_key(from_entity)), by_key.get(_key(to_entity))
    missing = [repr(name) for name, found in ((from_entity, source), (to_entity, target)) if found is None]
    if missing:
        raise ValueError(f"unknown entity {' and '.join(missing)} — create it with remember() first")
    rel = {"from": source["name"], "relation": relation_name, "to": target["name"]}
    exists = any(
        _key(r["from"]) == _key(rel["from"]) and r["relation"] == relation_name and _key(r["to"]) == _key(rel["to"])
        for r in state["relations"]
    )
    if not exists:
        state["relations"].append(rel)
        memory_data.save_state(state)
    both_external = source["sphere"] == EXTERNAL_SPHERE and target["sphere"] == EXTERNAL_SPHERE
    return {
        "relation": rel,
        "created": not exists,
        "visibility": CLIENT_FACING if both_external else INTERNAL,
    }


@mcp.tool(annotations=writes("Forget a memory", destructive=True))
def forget(entity: str, observation: str) -> dict[str, Any]:
    """Permanently delete one observation from an entity. Pass the observation's text as recall returned it
    (a fragment that matches exactly one observation also works)."""
    state = memory_data.load_state()
    record = _index(state).get(_key(entity))
    if record is None:
        raise ValueError(f"unknown entity {entity!r}")
    needle = " ".join((observation or "").split())
    if not needle:
        raise ValueError("observation is required — the text to forget")
    observations = record["observations"]
    position = next((i for i, obs in enumerate(observations) if obs["text"] == needle), None)
    if position is None:
        position = next((i for i, obs in enumerate(observations) if obs["text"].lower() == needle.lower()), None)
    if position is None:
        hits = [i for i, obs in enumerate(observations) if needle.lower() in obs["text"].lower()]
        if len(hits) > 1:
            raise ValueError(
                f"{len(hits)} observations on {record['name']!r} contain {needle!r} — pass the full text of the one to forget"
            )
        position = hits[0] if hits else None
    if position is None:
        raise ValueError(f"no observation on {record['name']!r} matches {needle!r}")
    removed = observations.pop(position)
    memory_data.save_state(state)
    return {
        "entity": record["name"],
        "forgot": removed["text"],
        "visibility": removed["visibility"],
        "remaining_observations": len(observations),
    }


if __name__ == "__main__":
    if "--reset" in sys.argv[1:]:
        memory_data.reset_state()
        print(f"Agency Memory reset to seed data: {memory_data.state_path()}")
    else:
        mcp.run()
