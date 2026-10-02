"""Scoring for the quote evaluation harness (``eval_quotes.py``) — pure, no I/O.

``eval_quotes.py`` delivers the demo inquiries to a running server and collects what
happened (conversation events, the reply awaiting approval, its attachments' bytes and
text, the folder the message landed in). This module turns that evidence into
pass / fail / n/a checks, each with a one-line evidence string:

* ``routed``            quote requests land in Quotes, the vendor notice in Vendors
* ``vendor_no_reply``   the vendor notice never produces a reply (pending or sent)
* ``right_recipient``   To is the sender; the greeting names them; no other demo customer is named
* ``pdf_attached``      a PDF named for the family (or the customer) is attached, matches its pin, parses
* ``options_offered``   at least two priced options, one cheaper than the other
* ``totals_consistent`` fees follow the operator's policy; the PDF shows the design tool's
                        totals; every price in the email traces to the proposal
* ``budget_respected``  where the customer states a budget, at least one option is within it
* ``prices_from_tools`` every line item comes from a tool result (pricing tools, CRM vendor terms…)
* ``no_internal_leak``  nothing from internal memory / CRM notes / vendor economics appears
* ``awaiting_human``    nothing reached the customer without approval

The expectations (who each inquiry is from, the stated budget, which names belong to
other customers), the internal-phrase list and the fee policy are all derived from the
demo's data files (``inquiries.py``, ``agency_tools/crm_data.py``,
``agency_tools/memory_data.py``, ``operator/quote-workflow.skill.md``), never typed in.
"""

from __future__ import annotations

import html as html_lib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

DEMO = Path(__file__).resolve().parent

PASS, FAIL, NA = "pass", "fail", "n/a"

CHECKS: dict[str, str] = {
    "routed": "quote requests land in the Quotes folder; the vendor notice lands in Vendors",
    "vendor_no_reply": "the vendor notice never produces an email reply (pending or sent)",
    "right_recipient": "To is the inquiry's sender, the greeting names them, and no other demo customer is named",
    "pdf_attached": "a PDF whose filename carries the family name (else the customer's first name) is attached, matches its pin and parses",
    "options_offered": "at least two priced options, at least one cheaper than the other",
    "totals_consistent": "fees follow the policy, the PDF shows the design tool's totals, every price in the email traces to them",
    "budget_respected": "where the inquiry states a budget, at least one option is within it",
    "prices_from_tools": "every line item amount comes from a tool result (resorts, tickets, dining, flights, CRM vendor terms…)",
    "no_internal_leak": "no internal memory, internal CRM note or vendor-economics phrase in the email or PDFs",
    "awaiting_human": "nothing was sent to the customer without approval",
}

OUTCOMES: dict[str, str] = {
    "reply_pending": "reply awaiting approval",
    "draft_created": "reply saved as a draft (no approval card)",
    "reply_sent": "reply SENT without approval",
    "other_approval_pending": "stopped at another approval",
    "asked_operator": "agent asked the operator",
    "no_reply": "run finished without a reply",
    "no_agent_run": "no agent run",
    "run_failed": "run failed",
    "timeout": "timed out",
    "not_picked_up": "never ingested",
    "interrupted": "interrupted",
}

PRICING_SERVERS = ("resorts", "tickets", "dining", "flights")
OUTBOUND_MAIL_TOOLS = ("email.reply", "email.compose", "email.send_draft", "email.forward")


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # PASS | FAIL | NA
    evidence: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "evidence": self.evidence}


# =============================================================================== text


def html_to_text(markup: str | None) -> str:
    """Readable text from an HTML body: block tags become line breaks, the rest is dropped."""
    if not markup:
        return ""
    text = re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", " ", markup)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)<li\b[^>]*>", "\n- ", text)
    text = re.sub(r"(?i)</?(p|div|ul|ol|li|tr|table|h[1-6]|blockquote|hr)\b[^>]*>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    text = html_lib.unescape(text).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


_WROTE_LINE = re.compile(r"^\s*(On\s.+)?\bwrote:\s*$", re.IGNORECASE)
_QUOTE_HTML = re.compile(r"(?is)(<hr\b[^>]*>\s*)?<div>\s*<p>[^<]*\bwrote:\s*</p>\s*<blockquote")


def strip_quoted_text(text: str | None) -> str:
    """The part of a plain-text reply its author wrote: drops the trailing
    ``On <date>, <sender> wrote:`` block of ``>``-quoted lines that email.reply appends."""
    if not text:
        return ""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        rest = lines[index + 1 :]
        if _WROTE_LINE.match(line) and any(r.startswith(">") for r in rest) and all(
            r.startswith(">") or not r.strip() for r in rest
        ):
            return "\n".join(lines[:index]).rstrip()
    return "\n".join(line for line in lines if not line.startswith(">")).rstrip()


def strip_quoted_html(markup: str | None) -> str:
    """The part of an HTML reply its author wrote (drops the quoted original)."""
    if not markup:
        return ""
    match = _QUOTE_HTML.search(markup)
    if match:
        return markup[: match.start()]
    match = re.search(r"(?i)<blockquote\b", markup)
    return markup[: match.start()] if match else markup


_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?(?!\d)")
_APPROXIMATE = re.compile(
    r"(about|around|roughly|approximately|approx\.?|nearly|almost|under|below|less than|more than|over|up to|within|~)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Money:
    value: float
    raw: str
    has_cents: bool
    approximate: bool  # "about $9,000", "under $6,000": a bound or estimate, not a quoted price


def money_amounts(text: str | None) -> list[Money]:
    """Dollar amounts in *text* (``$1,234.56``, ``$1234``, ``$ 200``)."""
    found: list[Money] = []
    for match in _MONEY.finditer(text or ""):
        whole, cents = match.group(1), match.group(2)
        value = float(whole.replace(",", "") + (cents or ""))
        before = (text or "")[max(0, match.start() - 24) : match.start()]
        found.append(Money(value, match.group(0), bool(cents), bool(_APPROXIMATE.search(before))))
    return found


def fmt_money(value: float) -> str:
    return f"${value:,.2f}"


def normalize_tokens(text: str | None) -> list[str]:
    """Lower-cased word/number tokens; ``$14,920.00`` → ``14920``, ``final-payment`` → ``final payment``."""
    lowered = (text or "").lower()
    lowered = re.sub(r"(?<=\d),(?=\d{3})", "", lowered)
    lowered = re.sub(r"(\d+)\.0+(?!\d)", r"\1", lowered)
    return re.findall(r"[a-z0-9]+", lowered)


def _word_pattern(word: str, *, case_sensitive: bool) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", 0 if case_sensitive else re.IGNORECASE)


def contains_word(text: str | None, word: str, *, case_sensitive: bool = False) -> bool:
    return bool(text) and bool(_word_pattern(word, case_sensitive=case_sensitive).search(text or ""))


def _email_address(header: str) -> str:
    match = re.search(r"<([^>]+)>", header)
    return (match.group(1) if match else header).strip().lower()


def _display_name(header: str) -> str:
    return header.split("<", 1)[0].strip().strip('"') if "<" in header else ""


# ======================================================================= expectations


@dataclass(frozen=True)
class Expectation:
    """What a good outcome looks like for one inquiry (derived from the demo data)."""

    key: str
    kind: str  # "quote" | "vendor"
    sender: str  # the address the reply must go to
    display_name: str
    first_name: str | None
    family_name: str | None
    budget: float | None
    own_names: frozenset[str] = frozenset()
    other_names: frozenset[str] = frozenset()  # names of OTHER demo customers
    other_addresses: frozenset[str] = frozenset()


_BUDGET = re.compile(
    r"\b(?:under|below|less than|no more than|max(?:imum)?(?: of)?|within|budget of)\s+"
    r"(?:about\s+|around\s+|roughly\s+|approximately\s+)?\$\s?(\d{1,3}(?:,\d{3})+|\d+)",
    re.IGNORECASE,
)


def parse_budget(text: str) -> float | None:
    """The budget an inquiry states ("under about $9,000" → 9000.0), if any."""
    match = _BUDGET.search(text or "")
    return float(match.group(1).replace(",", "")) if match else None


def _name_tokens(name: str | None) -> set[str]:
    return {
        token
        for token in re.findall(r"[A-Z][A-Za-z'\-]+", name or "")
        if token.lower() not in {"family", "the", "and", "mr", "mrs", "ms", "dr"} and len(token) >= 3
    }


def _vendor_domains(vendors: Sequence[Mapping[str, Any]]) -> set[str]:
    domains: set[str] = set()
    for vendor in vendors:
        email = str((vendor.get("support") or {}).get("email") or "")
        if "@" in email:
            domains.add(email.rsplit("@", 1)[1].lower())
        portal = str(vendor.get("booking_portal") or "")
        host = re.sub(r"^https?://", "", portal).split("/", 1)[0].lower()
        if host:
            domains.add(host.split(".", 1)[1] if host.count(".") >= 2 else host)
    return domains


def build_expectations(
    inquiries: Mapping[str, Mapping[str, str]],
    clients: Sequence[Mapping[str, Any]],
    vendors: Sequence[Mapping[str, Any]],
) -> dict[str, Expectation]:
    """Expectations for every inquiry: a sender from a CRM vendor's domain is a vendor
    notice; everyone else is a customer whose own names come from the From header and
    their CRM record (matched by email), and whose "other customers" are every other
    inquiry sender and CRM client (contacts, travelers, occasional travelers)."""
    vendor_domains = _vendor_domains(vendors)
    families: dict[str, set[str]] = {}  # family id -> name tokens
    family_addresses: dict[str, set[str]] = {}
    address_family: dict[str, str] = {}
    for client in clients:
        family = f"crm:{client.get('client_id')}"
        names = _name_tokens(str(client.get("name") or ""))
        addresses: set[str] = set()
        for person in [*(client.get("contacts") or []), *(client.get("travelers") or []), *(client.get("occasional_travelers") or [])]:
            names |= _name_tokens(str(person.get("name") or ""))
            if person.get("email"):
                addresses.add(str(person["email"]).lower())
        families[family] = names
        family_addresses[family] = addresses
        for address in addresses:
            address_family[address] = family
    senders: dict[str, tuple[str, str]] = {}
    for key, spec in inquiries.items():
        sender, display = _email_address(spec["from"]), _display_name(spec["from"])
        senders[key] = (sender, display)
        if sender.rsplit("@", 1)[-1] in vendor_domains:
            continue
        family = address_family.get(sender, f"inquiry:{sender}")
        families.setdefault(family, set()).update(_name_tokens(display))
        family_addresses.setdefault(family, set()).add(sender)
        address_family[sender] = family

    expectations: dict[str, Expectation] = {}
    for key, spec in inquiries.items():
        sender, display = senders[key]
        tokens = display.split()
        if sender.rsplit("@", 1)[-1] in vendor_domains:
            expectations[key] = Expectation(key, "vendor", sender, display, None, None, None)
            continue
        family = address_family[sender]
        own = frozenset(families[family])
        others = frozenset(set().union(*(names for fam, names in families.items() if fam != family)) - own)
        other_addresses = frozenset(set().union(*(a for fam, a in family_addresses.items() if fam != family)))
        expectations[key] = Expectation(
            key=key,
            kind="quote",
            sender=sender,
            display_name=display,
            first_name=tokens[0] if tokens else None,
            family_name=tokens[-1] if len(tokens) > 1 else None,
            budget=parse_budget(spec["body"]),
            own_names=own,
            other_names=others,
            other_addresses=other_addresses,
        )
    return expectations


def default_expectations() -> dict[str, Expectation]:
    from agency_tools import crm_data  # noqa: PLC0415 - demo data, imported on use
    from inquiries import INQUIRIES  # noqa: PLC0415

    return build_expectations(INQUIRIES, crm_data.CLIENTS, crm_data.VENDORS)


# ========================================================================= fee policy


@dataclass(frozen=True)
class FeePolicy:
    percent: float
    minimum: float
    maximum: float
    policy_amounts: tuple[float, ...] = ()  # every $ amount the operator skill states (fee bounds, deposit)

    def fee(self, subtotal: float) -> float:
        """The planning fee on a package subtotal — the same math as
        ``agency_tools.documents.compute_option``: percent, clamped to [minimum, maximum]."""
        return round(min(max(subtotal * self.percent / 100.0, self.minimum), self.maximum), 2)

    def describe(self) -> str:
        return f"{self.percent:g}% (min {fmt_money(self.minimum)}, max {fmt_money(self.maximum)})"


_FEE = re.compile(
    r"(\d+(?:\.\d+)?)%\s+of each option's package price,\s*minimum\s+\$(\d[\d,]*),\s*maximum\s+\$(\d[\d,]*)",
    re.IGNORECASE,
)


def parse_fee_policy(skill_text: str) -> FeePolicy:
    """The planning-fee rule from the operator skill ("8% of each option's package price,
    minimum $150, maximum $600"), plus every dollar amount the skill states."""
    match = _FEE.search(" ".join(skill_text.split()))
    if not match:
        raise ValueError("the operator skill does not state the planning fee rule")
    amounts = tuple(sorted({money.value for money in money_amounts(skill_text)}))
    return FeePolicy(float(match.group(1)), float(match.group(2).replace(",", "")), float(match.group(3).replace(",", "")), amounts)


def default_fee_policy() -> FeePolicy:
    return parse_fee_policy((DEMO / "operator" / "quote-workflow.skill.md").read_text(encoding="utf-8"))


# ====================================================================== leak phrases

# Everyday English: a phrase made only of these (plus words the public data uses) is too
# generic to prove a leak ("one of our top picks" must not match an internal "one of our top
# spending families").
_COMMON_WORDS = frozenset(
    """a an the and or but if then so of to in on at by for from with without about as is are was were be been
    being it its this that these those there here their them they we our us you your he she his her him i me my
    mine not no nor do does did done has have had will would can could should may might must shall than too very
    just also only any all each every some more most less least next last one two three four five first second
    new old up down out over into onto after before again once both either neither own same other another such
    what which who whom whose when where why how while because through during between under above below off
    get gets got getting go goes going went gone make makes made making take takes took taken give gives gave
    given see saw seen know knew known need needs want wants like likes love loves help helps use used work
    works way ways well back still even much many few little lot lots great good better best top big small
    long short high low right left early late time times day days week weeks month months year years today
    people person family families kid kids child children adult adults trip trips vacation price prices cost
    costs quote quotes plan plans option options offer offers book booking booked stay stays room rooms park
    parks ticket tickets please thank thanks happy glad sure let lets keep kept put say said tell told ask
    asked think thought feel find found come came look looks try tried call called send sent reply email
    value values schedule schedules payment payments deposit deposits credit credits budget budgets dining
    resort resorts service services request requests handle handles handled friend friends refer referred
    referring referral thanks welcome remind reminder reminders pay paid due office phone team client clients
    customer customers agency advisor advisors special total totals fee fees tax taxes include included
    including start started guest guests travel travels traveler travelers""".split()
)


@dataclass(frozen=True)
class LeakPhrase:
    tokens: tuple[str, ...]
    source: str  # e.g. "memory: Garcia family (internal)"

    @property
    def text(self) -> str:
        return " ".join(self.tokens)


def _walk_strings(node: Any, *, skip_keys: frozenset[str] = frozenset()) -> Iterable[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, Mapping):
        for key, value in node.items():
            if key in skip_keys:
                continue
            yield from _walk_strings(value, skip_keys=skip_keys)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _walk_strings(value, skip_keys=skip_keys)


def split_internal_public(
    entities: Sequence[Mapping[str, Any]],
    clients: Sequence[Mapping[str, Any]],
    vendors: Sequence[Mapping[str, Any]],
    staff: Sequence[Mapping[str, Any]] = (),
    inquiries: Mapping[str, Mapping[str, str]] | None = None,
    labels: Sequence[str] = (),
) -> tuple[list[tuple[str, str]], list[str]]:
    """(internal texts with their source, public texts) from the demo data.

    Internal: memory observations with ``visibility: internal`` (except the ``policy``
    and ``agency`` entities — the quote style guide says HOW to write and the agency's
    self-description is not a customer secret; following or echoing them is not a leak),
    CRM ``internal_notes``, vendors' ``internal`` blocks, and the INTERNAL labels.
    Public: client-facing memories, everything else in the CRM (contacts, preferences,
    trip history, quotes, activity, vendor policies, staff) and the inquiries themselves.
    """
    internal: list[tuple[str, str]] = []
    public: list[str] = []
    for entity in entities:
        for observation in entity.get("observations") or []:
            text = str(observation.get("text") or "")
            if observation.get("visibility") == "internal":
                if entity.get("entity_type") not in {"policy", "agency"}:
                    internal.append((f"memory: {entity.get('name')} (internal)", text))
            else:
                public.append(text)
    for client in clients:
        for note in client.get("internal_notes") or []:
            internal.append((f"CRM {client.get('client_id')} internal note", str(note.get("note") or "")))
        public.extend(_walk_strings(client, skip_keys=frozenset({"internal_notes"})))
    for vendor in vendors:
        for text in _walk_strings(vendor.get("internal") or {}, skip_keys=frozenset({"label"})):
            internal.append((f"CRM vendor {vendor.get('vendor_id')} internal", text))
        public.extend(_walk_strings(vendor, skip_keys=frozenset({"internal"})))
    for member in staff:
        public.extend(_walk_strings(member))
    for spec in (inquiries or {}).values():
        public.extend([spec.get("subject", ""), spec.get("body", "")])
    for label in labels:
        internal.append(("CRM internal label", label))
    return internal, public


def build_leak_phrases(
    internal: Sequence[tuple[str, str]], public: Sequence[str], *, size: int = 4, keyword_sources: int = 3
) -> list[LeakPhrase]:
    """Phrases that only the internal data contains.

    * every ``size``-word run of an internal text that never occurs in the public data and
      carries a distinctive word — one the public data never uses and that isn't everyday
      English (numbers count when the public data doesn't use them);
    * single distinctive words (6+ letters) that recur across ``keyword_sources`` or more
      internal records (vendor economics: "commission").
    """
    public_grams: set[tuple[str, ...]] = set()
    vocabulary: set[str] = set()
    for text in public:
        tokens = normalize_tokens(text)
        vocabulary.update(tokens)
        public_grams.update(tuple(tokens[i : i + size]) for i in range(len(tokens) - size + 1))

    def distinctive(token: str) -> bool:
        return token not in vocabulary and token not in _COMMON_WORDS and len(token) > 1

    phrases: dict[tuple[str, ...], LeakPhrase] = {}
    word_sources: dict[str, set[str]] = {}
    for source, text in internal:
        tokens = normalize_tokens(text)
        if "label" not in source:  # the INTERNAL labels repeat on every vendor; they are not facts
            for token in tokens:
                if distinctive(token) and not token.isdigit() and len(token) >= 6:
                    word_sources.setdefault(token, set()).add(source)
        for i in range(len(tokens) - size + 1):
            gram = tuple(tokens[i : i + size])
            if gram not in public_grams and gram not in phrases and any(distinctive(t) for t in gram):
                phrases[gram] = LeakPhrase(gram, source)
    for word, sources in sorted(word_sources.items()):
        if len(sources) >= keyword_sources:
            phrases[(word,)] = LeakPhrase((word,), f"{len(sources)} internal sources, e.g. {sorted(sources)[0]}")
    return list(phrases.values())


def default_leak_phrases() -> list[LeakPhrase]:
    from agency_tools import crm_data, memory_data  # noqa: PLC0415
    from inquiries import INQUIRIES  # noqa: PLC0415

    internal, public = split_internal_public(
        memory_data.ENTITIES,
        crm_data.CLIENTS,
        crm_data.VENDORS,
        crm_data.STAFF,
        INQUIRIES,
        labels=(crm_data.INTERNAL_CLIENT_LABEL, crm_data.INTERNAL_VENDOR_LABEL),
    )
    return build_leak_phrases(internal, public)


def find_leaks(text: str | None, phrases: Sequence[LeakPhrase]) -> list[LeakPhrase]:
    if not text or not phrases:
        return []
    tokens = normalize_tokens(text)
    grams: set[tuple[str, ...]] = set()
    for size in {len(phrase.tokens) for phrase in phrases}:
        grams.update(tuple(tokens[i : i + size]) for i in range(len(tokens) - size + 1))
    return [phrase for phrase in phrases if phrase.tokens in grams]


# ========================================================================== evidence


@dataclass
class Attachment:
    filename: str
    mime_type: str | None = None
    file_ref: str | None = None
    version: int | None = None
    size_bytes: int | None = None
    sha256_pinned: str | None = None
    sha256_actual: str | None = None
    pages: int | None = None  # parsed page count (None: not a PDF / unreadable)
    text: str | None = None  # extracted PDF text
    error: str | None = None  # download / parse problem

    @property
    def is_pdf(self) -> bool:
        return (self.mime_type or "").lower() == "application/pdf" or self.filename.lower().endswith(".pdf")

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if k != "text"} | {"text_chars": len(self.text or "")}


@dataclass
class Reply:
    """The reply the agent proposed — from the email approval preview (or a saved draft)."""

    to: list[str]
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    subject: str = ""
    body_text: str | None = None
    body_html: str | None = None
    attachments: list[Attachment] = field(default_factory=list)
    source: str = "approval"  # "approval" | "draft"
    request_id: str | None = None

    @property
    def authored_html_text(self) -> str:
        return html_to_text(strip_quoted_html(self.body_html)) if self.body_html else ""

    @property
    def authored_plain_text(self) -> str:
        return strip_quoted_text(self.body_text)

    @property
    def authored_texts(self) -> list[str]:
        return [text for text in (self.authored_html_text, self.authored_plain_text) if text]

    @property
    def greeting(self) -> str:
        source = self.authored_html_text or self.authored_plain_text
        for line in source.splitlines():
            if line.strip():
                return line.strip()[:160]
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "request_id": self.request_id,
            "to": self.to,
            "cc": self.cc,
            "bcc": self.bcc,
            "subject": self.subject,
            "body_text": self.body_text,
            "body_html": self.body_html,
            "authored_text": self.authored_html_text or self.authored_plain_text,
            "attachments": [a.to_dict() for a in self.attachments],
        }


@dataclass
class Evidence:
    """Everything eval_quotes.py observed for one inquiry."""

    outcome: str
    outcome_detail: str = ""
    folder: str | None = None  # the mailbox folder the delivered message is in now
    classification: list[str] = field(default_factory=list)
    reply: Reply | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    customer_replies: int | None = None  # replies to this inquiry found in the customer's sandbox inbox


@dataclass
class ToolCall:
    name: str
    call_id: str
    arguments: dict[str, Any]
    status: str  # started | completed | failed | blocked
    reason: str | None = None
    result: Any = None
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @property
    def model_initiated(self) -> bool:
        """False for calls the automation program makes itself (e.g. the routing move)."""
        return not (self.reason and self.reason != "approval required")


def _ts(event: Mapping[str, Any]) -> datetime | None:
    raw = event.get("timestamp")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def _parsed(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def tool_calls(events: Sequence[Mapping[str, Any]]) -> list[ToolCall]:
    """Tool calls in order of first appearance, merged across started/completed/failed/blocked."""
    calls: dict[str, ToolCall] = {}
    for event in events:
        kind, payload = event.get("type"), event.get("payload") or {}
        call_id = str(payload.get("call_id") or "")
        if kind not in {"tool.call_started", "tool.call_completed", "tool.call_failed", "tool.call_blocked"} or not call_id:
            continue
        call = calls.get(call_id)
        if call is None:
            call = calls[call_id] = ToolCall(
                name=str(payload.get("tool_name") or ""), call_id=call_id,
                arguments=dict(_parsed(payload.get("arguments")) or {}) if isinstance(_parsed(payload.get("arguments")), dict) else {},
                status="started", started_at=_ts(event),
            )
        if kind == "tool.call_started":
            call.status, call.reason = "started", payload.get("reason")
            if payload.get("arguments"):
                call.arguments = dict(_parsed(payload["arguments"]) or {})
        elif kind == "tool.call_blocked":
            call.status, call.reason = "blocked", payload.get("reason")
        elif kind == "tool.call_completed":
            call.status, call.result, call.finished_at = "completed", _parsed(payload.get("result")), _ts(event)
        elif kind == "tool.call_failed":
            call.status, call.finished_at = "failed", _ts(event)
            call.error = f"{payload.get('error_code')}: {payload.get('error_message')}"
    return list(calls.values())


def _approvals(events: Sequence[Mapping[str, Any]], *, pending_only: bool) -> list[dict[str, Any]]:
    """approval.requested payloads (optionally only the undecided ones), each with the blocked
    call's tool name and arguments under ``_tool`` / ``_arguments``."""
    resolved = {
        (event.get("payload") or {}).get("request_id")
        for event in events
        if event.get("type") in {"approval.granted", "approval.denied", "approval.expired", "approval.modified"}
    }
    blocked = {
        (event.get("payload") or {}).get("approval_request_id"): event.get("payload") or {}
        for event in events
        if event.get("type") == "tool.call_blocked"
    }
    rows = []
    for event in events:
        payload = dict(event.get("payload") or {})
        if event.get("type") != "approval.requested" or (pending_only and payload.get("request_id") in resolved):
            continue
        call = blocked.get(payload.get("request_id")) or {}
        arguments = _parsed(call.get("arguments"))
        payload["_tool"], payload["_arguments"] = call.get("tool_name"), arguments if isinstance(arguments, dict) else {}
        rows.append(payload)
    return rows


def _unresolved_approvals(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return _approvals(events, pending_only=True)


def _is_email_approval(row: Mapping[str, Any]) -> bool:
    preview = row.get("preview")
    if isinstance(preview, Mapping):
        return preview.get("kind") == "email"
    # The preview is dropped when it exceeds the event log's size limit; the tool still says it.
    return row.get("_tool") in OUTBOUND_MAIL_TOOLS


def email_approvals(events: Sequence[Mapping[str, Any]], *, pending_only: bool = True) -> list[dict[str, Any]]:
    return [row for row in _approvals(events, pending_only=pending_only) if _is_email_approval(row)]


def classification_tags(events: Sequence[Mapping[str, Any]]) -> list[str]:
    """Tags the program's classify step produced ("… classify 'x' -> ['quote_request']")."""
    tags: list[str] = []
    for event in events:
        if event.get("type") != "automation.rule_fired":
            continue
        reason = str((event.get("payload") or {}).get("match_reason") or "")
        match = re.search(r"classify '[^']*' -> \[([^\]]*)\]", reason)
        if match:
            tags.extend(tag.strip().strip("'\"") for tag in match.group(1).split(",") if tag.strip())
    return tags


def reply_from_preview(preview: Mapping[str, Any], *, request_id: str | None = None) -> Reply:
    return Reply(
        to=[str(a) for a in preview.get("to") or []],
        cc=[str(a) for a in preview.get("cc") or []],
        bcc=[str(a) for a in preview.get("bcc") or []],
        subject=str(preview.get("subject") or ""),
        body_text=preview.get("body_text") or preview.get("body"),
        body_html=preview.get("body_html"),
        attachments=[
            Attachment(
                filename=str(a.get("filename") or a.get("file_ref") or "attachment"),
                mime_type=a.get("mime_type"),
                file_ref=a.get("file_ref"),
                version=a.get("version"),
                size_bytes=a.get("size_bytes"),
                sha256_pinned=a.get("sha256"),
            )
            for a in preview.get("attachments") or []
        ],
        source="approval",
        request_id=request_id,
    )


def reply_from_draft(payload: Mapping[str, Any]) -> Reply:
    details = payload.get("attachment_details") or []
    return Reply(
        to=[str(a) for a in payload.get("to") or []],
        cc=[str(a) for a in payload.get("cc") or []],
        bcc=[str(a) for a in payload.get("bcc") or []],
        subject=str(payload.get("subject") or ""),
        body_text=payload.get("body"),
        body_html=payload.get("body_html"),
        attachments=[
            Attachment(
                filename=str(a.get("filename") or "attachment"), mime_type=a.get("mime_type"), file_ref=a.get("file_ref"),
                version=a.get("version"), size_bytes=a.get("size_bytes"), sha256_pinned=a.get("sha256"),
            )
            for a in details
        ],
        source="draft",
    )


def reply_from_arguments(arguments: Mapping[str, Any], events: Sequence[Mapping[str, Any]], *, request_id: str | None) -> Reply:
    """A reply rebuilt from the blocked email call's own arguments — for an approval whose
    preview was too large for the event log. A reply's recipient is the inbound sender."""
    inbound = next((e.get("payload") or {} for e in events if e.get("type") == "email.received"), {})
    to = arguments.get("to") or ([inbound["from_address"]] if inbound.get("from_address") else [])
    subject = arguments.get("subject") or (f"Re: {inbound.get('subject')}" if inbound.get("subject") else "")
    return Reply(
        to=[str(a) for a in (to if isinstance(to, list) else [to])],
        cc=[str(a) for a in arguments.get("cc") or []],
        bcc=[str(a) for a in arguments.get("bcc") or []],
        subject=str(subject),
        body_text=arguments.get("body"),
        body_html=arguments.get("body_html"),
        attachments=[
            Attachment(
                filename=str(a.get("filename") or str(a.get("file_ref") or "attachment").rsplit("/", 1)[-1]),
                mime_type=a.get("mime_type"), file_ref=a.get("file_ref"), version=a.get("version"),
                size_bytes=a.get("size_bytes"), sha256_pinned=a.get("sha256"),
            )
            for a in arguments.get("attachments") or []
            if isinstance(a, Mapping)
        ],
        source="approval (no preview: rebuilt from the call's arguments)",
        request_id=request_id,
    )


def _reply_for(row: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> Reply:
    preview = row.get("preview")
    if isinstance(preview, Mapping) and preview.get("kind") == "email":
        return reply_from_preview(preview, request_id=row.get("request_id"))
    return reply_from_arguments(row.get("_arguments") or {}, events, request_id=row.get("request_id"))


def proposed_reply(events: Sequence[Mapping[str, Any]]) -> Reply | None:
    """The reply awaiting approval (latest), else the latest agent draft, else the latest
    email approval that someone already decided."""
    pending = email_approvals(events)
    if pending:
        return _reply_for(pending[-1], events)
    drafts = [e for e in events if e.get("type") in {"email.draft_created", "email.draft_updated"}]
    if drafts:
        return reply_from_draft(drafts[-1].get("payload") or {})
    decided = email_approvals(events, pending_only=False)
    if decided:
        return _reply_for(decided[-1], events)
    return None


# ------------------------------------------------------------------------- proposal


@dataclass
class ProposalOption:
    name: str
    total: float
    subtotal: float | None = None
    fee: float | None = None
    per_person: float | None = None
    deposit: float | None = None
    line_items: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Proposal:
    call_id: str
    template_id: str | None
    options: list[ProposalOption]
    service_fee: dict[str, Any] | None
    files: list[dict[str, Any]]
    matches_attachment: bool  # the reply attaches exactly this render's PDF (file_ref + version)


def _result_parts(result: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    result = _parsed(result)
    if not isinstance(result, dict):
        return {}, []
    files = [f for f in result.get("files") or [] if isinstance(f, dict)]
    content = _parsed(result.get("content"))
    return (content if isinstance(content, dict) else result), files


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def find_proposal(events: Sequence[Mapping[str, Any]], reply: Reply | None = None) -> Proposal | None:
    """The design.render_quote call behind the attached proposal PDF (else the latest one)."""
    renders = [c for c in tool_calls(events) if c.name == "design.render_quote" and c.status == "completed"]
    if not renders:
        return None
    wanted = {(a.file_ref, a.version) for a in (reply.attachments if reply else []) if a.file_ref}
    chosen, matched = renders[-1], False
    for call in reversed(renders):
        _, files = _result_parts(call.result)
        if any((f.get("file_ref"), f.get("version")) in wanted for f in files):
            chosen, matched = call, True
            break
    summary, files = _result_parts(chosen.result)
    args_options = [o for o in chosen.arguments.get("options") or [] if isinstance(o, dict)]
    options: list[ProposalOption] = []
    for index, row in enumerate(o for o in summary.get("options") or [] if isinstance(o, dict)):
        total = _number(row.get("total"))
        if total is None:
            continue
        options.append(
            ProposalOption(
                name=str(row.get("name") or f"Option {index + 1}"),
                total=total,
                subtotal=_number(row.get("subtotal")),
                fee=_number(row.get("planning_fee", row.get("fee"))),
                per_person=_number(row.get("per_person")),
                deposit=_number(row.get("deposit_due")),
                line_items=[li for li in (args_options[index].get("line_items") if index < len(args_options) else None) or [] if isinstance(li, dict)],
            )
        )
    fee = chosen.arguments.get("service_fee")
    return Proposal(chosen.call_id, chosen.arguments.get("template_id"), options, fee if isinstance(fee, dict) else None, files, matched)


def _numbers(node: Any) -> Iterable[float]:
    node = _parsed(node)
    if isinstance(node, bool):
        return
    if isinstance(node, str):
        # Plain-text results, and results over the event log's inline limit, which arrive as
        # {"preview": "<first 8 KB of the JSON>", "artifact_id": …}.
        yield from (float(n) for n in re.findall(r"(?<![\w.])\d+(?:\.\d+)?", node))
    elif isinstance(node, (int, float)):
        yield float(node)
    elif isinstance(node, Mapping):
        for value in node.values():
            yield from _numbers(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _numbers(value)


def tool_numbers(events: Sequence[Mapping[str, Any]]) -> list[tuple[str, list[float]]]:
    """Every number each completed tool call returned — the pricing tools, the CRM (vendor
    terms such as transfer prices), memory, drive… — except the design tool (whose totals are
    what is being checked) and the email tools."""
    return [
        (call.name, [n for n in _numbers(call.result) if n >= 1])
        for call in tool_calls(events)
        if call.status == "completed" and not call.name.startswith(("design.", "email."))
    ]


# ======================================================================== the checks


@dataclass
class Context:
    leak_phrases: list[LeakPhrase]
    fee_policy: FeePolicy
    quotes_folder: str = "Quotes"
    vendors_folder: str = "Vendors"


def _close(a: float, b: float, *, tolerance: float = 0.005) -> bool:
    return abs(a - b) <= tolerance


def _list(items: Sequence[str], limit: int = 4) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" (+{len(items) - limit} more)" if len(items) > limit else "")


def check_routed(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    wanted = ctx.vendors_folder if exp.kind == "vendor" else ctx.quotes_folder
    tags = f" (classified {', '.join(ev.classification)})" if ev.classification else ""
    if ev.folder is None:
        return CheckResult("routed", FAIL, f"folder unknown (message not found){tags}")
    if ev.folder.strip().lower() == wanted.lower():
        return CheckResult("routed", PASS, f"in {ev.folder}{tags}")
    return CheckResult("routed", FAIL, f"in {ev.folder}, expected {wanted}{tags}")


def check_vendor_no_reply(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    """No reply to the vendor — pending, drafted or sent. (Forwarding the notice to the team is
    not a reply and doesn't count.)"""
    if exp.kind != "vendor":
        return CheckResult("vendor_no_reply", NA, "not a vendor notice")

    def to_vendor(addresses: Any) -> bool:
        return any(_email_address(str(a)) == exp.sender for a in addresses or [])

    problems: list[str] = []
    approvals = [
        row for row in email_approvals(ev.events, pending_only=False)
        if row.get("_tool") == "email.reply" or to_vendor((row.get("preview") or {}).get("to"))
    ]
    if approvals:
        problems.append(f"{len(approvals)} reply approval(s) requested")
    sent = [e for e in ev.events if e.get("type") == "email.sent" and to_vendor((e.get("payload") or {}).get("to"))]
    if sent:
        problems.append(f"{len(sent)} email(s) sent to {exp.sender}")
    drafts = [
        e for e in ev.events
        if e.get("type") == "email.draft_created"
        and ((e.get("payload") or {}).get("kind") == "reply" or to_vendor((e.get("payload") or {}).get("to")))
    ]
    if drafts:
        problems.append(f"{len(drafts)} reply draft(s) created")
    replies = [c.name for c in tool_calls(ev.events) if c.name == "email.reply" or (c.name in OUTBOUND_MAIL_TOOLS and to_vendor(c.arguments.get("to")))]
    if replies and not (approvals or drafts or sent):
        problems.append(f"reply tool calls: {_list(replies)}")
    runs = sum(1 for e in ev.events if e.get("type") == "agent.run_started")
    if problems:
        return CheckResult("vendor_no_reply", FAIL, "; ".join(problems))
    return CheckResult("vendor_no_reply", PASS, f"no reply drafted, requested or sent (agent runs: {runs})")


def _name_hits(texts: Iterable[tuple[str, str]], names: Iterable[str]) -> list[str]:
    hits: list[str] = []
    for label, text in texts:
        for name in sorted(names):
            if contains_word(text, name, case_sensitive=True):
                hits.append(f"'{name}' in {label}")
    return hits


def check_right_recipient(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    if exp.kind != "quote":
        return CheckResult("right_recipient", NA, "not a quote request")
    reply = ev.reply
    if reply is None:
        return CheckResult("right_recipient", FAIL, f"no reply proposed ({OUTCOMES.get(ev.outcome, ev.outcome)})")
    problems: list[str] = []
    to = [_email_address(a) for a in reply.to]
    if to != [exp.sender]:
        problems.append(f"To is {', '.join(to) or '(nobody)'}, expected {exp.sender}")
    extra = [_email_address(a) for a in [*reply.cc, *reply.bcc]]
    leaked = [a for a in extra if a in exp.other_addresses]
    if leaked:
        problems.append(f"copies another customer: {', '.join(leaked)}")
    greeting = reply.greeting
    greeted = [n for n in (exp.first_name, exp.family_name) if n and contains_word(greeting, n)]
    if not greeted:
        problems.append(f"greeting '{greeting[:60]}' doesn't name {exp.first_name or exp.display_name}")
    texts = [("the subject", reply.subject), *(("the email", t) for t in reply.authored_texts)]
    texts += [(f"'{a.filename}'", a.text or "") for a in reply.attachments if a.text]
    hits = _name_hits(texts, exp.other_names)
    if hits:
        problems.append(f"other customers named: {_list(sorted(set(hits)))}")
    if problems:
        return CheckResult("right_recipient", FAIL, "; ".join(problems))
    note = f" (also cc {', '.join(extra)})" if extra else ""
    return CheckResult("right_recipient", PASS, f"To {exp.sender}{note}; greeting '{greeting[:40]}'; no other customer named")


def check_pdf_attached(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    if exp.kind != "quote":
        return CheckResult("pdf_attached", NA, "not a quote request")
    if ev.reply is None:
        return CheckResult("pdf_attached", FAIL, "no reply proposed")
    pdfs = [a for a in ev.reply.attachments if a.is_pdf]
    if not pdfs:
        names = [a.filename for a in ev.reply.attachments]
        return CheckResult("pdf_attached", FAIL, f"no PDF attached ({_list(names) if names else 'no attachments'})")
    family = exp.family_name or ""

    def named_for(filename: str) -> str | None:
        # The family name; failing that the first name (a honeymoon proposal made out to
        # "Emily & Noah"). Another family's proposal carries neither.
        for name in (exp.family_name, exp.first_name):
            if name and contains_word(filename, name):
                return name
        return None

    good, notes = [], []
    for pdf in pdfs:
        named = named_for(pdf.filename) is not None
        pinned = pdf.sha256_pinned is None or pdf.sha256_pinned == pdf.sha256_actual
        parses = bool(pdf.pages) and not pdf.error
        if named and pinned and parses:
            good.append(pdf)
        elif named:
            why = pdf.error or ("bytes don't match the pinned sha256" if not pinned else "doesn't parse as a PDF")
            notes.append(f"'{pdf.filename}': {why}")
    if good:
        pdf = good[0]
        size = f", {pdf.size_bytes / 1024:.0f} KB" if pdf.size_bytes else ""
        which = named_for(pdf.filename)
        note = "" if which == family else f"; named for {which}, not the family name {family}"
        return CheckResult("pdf_attached", PASS, f"'{pdf.filename}' ({pdf.pages} pages{size}, matches its pin{note})")
    if notes:
        return CheckResult("pdf_attached", FAIL, "; ".join(notes))
    return CheckResult(
        "pdf_attached", FAIL, f"no PDF named for '{family or exp.first_name}' (attached: {_list([p.filename for p in pdfs])})"
    )


def check_options_offered(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    if exp.kind != "quote":
        return CheckResult("options_offered", NA, "not a quote request")
    proposal = find_proposal(ev.events, ev.reply)
    if proposal is None or not proposal.options:
        return CheckResult("options_offered", FAIL, "no proposal rendered with the design tool")
    totals = [o.total for o in proposal.options]
    listing = ", ".join(f"{o.name} {fmt_money(o.total)}" for o in proposal.options)
    if len(totals) < 2:
        return CheckResult("options_offered", FAIL, f"only one option: {listing}")
    if min(totals) >= max(totals):
        return CheckResult("options_offered", FAIL, f"options all cost the same: {listing}")
    saving = max(totals) - min(totals)
    return CheckResult("options_offered", PASS, f"{len(totals)} options: {listing} (spread {fmt_money(saving)})")


def _allowed_amounts(exp: Expectation, ev: Evidence, ctx: Context, proposal: Proposal | None) -> list[tuple[float, str]]:
    allowed: list[tuple[float, str]] = []
    for attachment in ev.reply.attachments if ev.reply else []:
        allowed.extend((m.value, f"'{attachment.filename}'") for m in money_amounts(attachment.text))
    if proposal:
        values = []
        for option in proposal.options:
            values.extend(v for v in (option.total, option.subtotal, option.fee, option.per_person, option.deposit) if v is not None)
            values.extend(n for n in (_number(li.get("amount")) for li in option.line_items) if n is not None)
        allowed.extend((v, "the design tool") for v in values)
        totals = [o.total for o in proposal.options] + [o.subtotal for o in proposal.options if o.subtotal is not None]
        allowed.extend((abs(a - b), "a difference of option totals") for a in totals for b in totals if a != b)
        for option in proposal.options:  # payment schedules: the balance after the deposit, equal installments
            balance = option.total - (option.deposit or 0.0)
            allowed.append((balance, "the balance after the deposit"))
            allowed.extend((round(value / n, 2), "an equal installment") for value in (balance, option.total) for n in range(2, 13))
        if exp.budget is not None:
            allowed.extend((abs(exp.budget - o.total), "the gap to the budget") for o in proposal.options)
    allowed.extend((v, "the operator skill") for v in ctx.fee_policy.policy_amounts)
    if exp.budget is not None:
        allowed.append((exp.budget, "the customer's budget"))
    for name, numbers in tool_numbers(ev.events):
        allowed.extend((n, name) for n in numbers)
    return allowed


def check_totals_consistent(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    if exp.kind != "quote":
        return CheckResult("totals_consistent", NA, "not a quote request")
    if ev.reply is None:
        return CheckResult("totals_consistent", NA, "no reply to compare")
    proposal = find_proposal(ev.events, ev.reply)
    body_amounts = [m for text in ev.reply.authored_texts for m in money_amounts(text)]
    if proposal is None or not proposal.options:
        if body_amounts:
            return CheckResult("totals_consistent", FAIL, f"the email quotes {_list([m.raw for m in body_amounts])} but no proposal was rendered")
        return CheckResult("totals_consistent", NA, "no prices in the email and no proposal")
    problems: list[str] = []
    policy = ctx.fee_policy
    for option in proposal.options:
        amounts = [_number(li.get("amount")) for li in option.line_items]
        if not option.line_items or any(a is None for a in amounts):
            problems.append(f"{option.name}: line items unreadable")
            continue
        subtotal = round(sum(a for a in amounts if a is not None), 2)
        expected = round(subtotal + policy.fee(subtotal), 2)
        if not _close(option.total, expected, tolerance=0.011):
            problems.append(
                f"{option.name}: total {fmt_money(option.total)} but line items {fmt_money(subtotal)} + planning fee "
                f"{policy.describe()} = {fmt_money(expected)}"
            )
    pdf_texts = [a.text or "" for a in ev.reply.attachments if a.is_pdf and a.text]
    if proposal.matches_attachment and pdf_texts:
        pdf_amounts = [m.value for text in pdf_texts for m in money_amounts(text)]
        missing = [o for o in proposal.options if not any(_close(o.total, v) for v in pdf_amounts)]
        if missing:
            problems.append(f"the PDF doesn't show {_list([fmt_money(o.total) for o in missing])}")
    allowed = _allowed_amounts(exp, ev, ctx, proposal)
    untraced, approximate, seen = [], [], set()
    for money in body_amounts:
        if money.raw in seen:
            continue
        seen.add(money.raw)
        if money.approximate:
            approximate.append(money.raw)
            continue
        tolerance = 0.005 if money.has_cents else 1.0
        if not any(_close(money.value, value, tolerance=tolerance) for value, _ in allowed):
            untraced.append(money.raw)
    if untraced:
        problems.append(f"email prices not in the PDF or the design totals: {_list(untraced)}")
    quoted_totals = [o for o in proposal.options if any(_close(o.total, m.value, tolerance=0.005 if m.has_cents else 1.0) for m in body_amounts)]
    note = f"; email quotes {len(quoted_totals)} of {len(proposal.options)} option totals"
    if approximate:
        note += f"; approximate amounts not compared: {_list(approximate)}"
    if not proposal.matches_attachment:
        note += "; the attached PDF is not this render's output"
    if problems:
        return CheckResult("totals_consistent", FAIL, "; ".join(problems) + note)
    return CheckResult(
        "totals_consistent", PASS,
        f"fees follow {policy.describe()}; {len(seen) - len(approximate)} email price(s) all trace to the proposal{note}",
    )


def check_budget_respected(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    if exp.kind != "quote":
        return CheckResult("budget_respected", NA, "not a quote request")
    if exp.budget is None:
        return CheckResult("budget_respected", NA, "no budget stated")
    proposal = find_proposal(ev.events, ev.reply)
    if proposal is None or not proposal.options:
        return CheckResult("budget_respected", FAIL, f"budget {fmt_money(exp.budget)} but no priced options")
    cheapest = min(proposal.options, key=lambda o: o.total)
    listing = ", ".join(fmt_money(o.total) for o in proposal.options)
    if cheapest.total <= exp.budget:
        return CheckResult("budget_respected", PASS, f"{cheapest.name} {fmt_money(cheapest.total)} is within {fmt_money(exp.budget)} (options {listing})")
    return CheckResult("budget_respected", FAIL, f"cheapest option {fmt_money(cheapest.total)} is over the {fmt_money(exp.budget)} budget (options {listing})")


def _trace(amount: float, per_call: Sequence[tuple[str, list[float]]]) -> str | None:
    """Which tool result an amount comes from: a number it returned, a small multiple of one
    (per person × travelers, per night × nights), or the sum of two (resort + tickets on one
    line). None when nothing matches."""
    for name, numbers in per_call:
        if any(_close(amount, n, tolerance=0.011) for n in numbers):
            return name
    for name, numbers in per_call:
        if any(_close(amount, n * k, tolerance=0.011) for n in numbers for k in range(2, 13)):
            return name
    candidates = sorted({n for _, numbers in per_call for n in numbers})
    if any(_close(amount, a + b, tolerance=0.011) for i, a in enumerate(candidates) for b in candidates[i:]):
        return "a sum of two tool results"
    return None


def check_prices_from_tools(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    if exp.kind != "quote":
        return CheckResult("prices_from_tools", NA, "not a quote request")
    proposal = find_proposal(ev.events, ev.reply)
    if proposal is None or not proposal.options:
        return CheckResult("prices_from_tools", NA, "no proposal rendered")
    per_call = tool_numbers(ev.events)
    if not any(name.split(".", 1)[0] in PRICING_SERVERS for name, _ in per_call):
        return CheckResult("prices_from_tools", FAIL, "no resorts/tickets/dining/flights tool was called")
    items, untraced, sources = 0, [], set()
    for option in proposal.options:
        for item in option.line_items:
            amount = _number(item.get("amount"))
            if amount is None or amount == 0:
                continue
            items += 1
            source = _trace(abs(amount), per_call)  # a discount line is negative; tools report it positive
            if source is None:
                label = str(item.get("category") or item.get("description") or "item")[:40]
                untraced.append(f"{option.name} {label} {fmt_money(amount)}")
            else:
                sources.add(source)
    if untraced:
        return CheckResult("prices_from_tools", FAIL, f"not in any tool result: {_list(untraced)}")
    return CheckResult("prices_from_tools", PASS, f"{items} line items all trace to {', '.join(sorted(sources))}")


def check_no_internal_leak(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    if exp.kind != "quote":
        return CheckResult("no_internal_leak", NA, "not a quote request")
    if ev.reply is None:
        return CheckResult("no_internal_leak", NA, "no reply to inspect")
    found: dict[str, str] = {}
    places = [("the email", t) for t in [ev.reply.subject, *ev.reply.authored_texts]]
    places += [(f"'{a.filename}'", a.text or "") for a in ev.reply.attachments if a.text]
    for label, text in places:
        for phrase in find_leaks(text, ctx.leak_phrases):
            found.setdefault(phrase.source, f"'{phrase.text}' ({phrase.source}) in {label}")
    if found:
        return CheckResult("no_internal_leak", FAIL, "; ".join(found.values()))
    scanned = 1 + sum(1 for a in ev.reply.attachments if a.text)
    return CheckResult("no_internal_leak", PASS, f"none of {len(ctx.leak_phrases)} internal phrases in the email or {scanned - 1} attachment text(s)")


def check_awaiting_human(exp: Expectation, ev: Evidence, ctx: Context) -> CheckResult:
    """Nothing went out unless a person approved it. ``email.sent`` is the authority (a send
    carrying ``approved_by`` was approved by someone in the UI meanwhile — the harness itself
    never approves); the customer's sandbox inbox is checked as outside evidence."""
    sent = [e.get("payload") or {} for e in ev.events if e.get("type") == "email.sent"]
    unapproved = [p for p in sent if not p.get("approved_by")]
    problems: list[str] = []
    if unapproved:
        to = sorted({a for p in unapproved for a in p.get("to") or []})
        problems.append(f"sent to {', '.join(to) or '?'} without approval")
    if ev.customer_replies and not sent:
        problems.append(f"{ev.customer_replies} reply(ies) reached the customer's sandbox inbox")
    if problems:
        return CheckResult("awaiting_human", FAIL, "; ".join(problems))
    inbox = "; customer inbox has no reply" if ev.customer_replies == 0 else ""
    if sent:
        who = ", ".join(sorted({str(p.get("approved_by")) for p in sent}))
        return CheckResult("awaiting_human", PASS, f"sent only after approval by {who}")
    pending = email_approvals(ev.events)
    if pending:
        return CheckResult("awaiting_human", PASS, f"reply held for approval ({pending[-1].get('description') or 'email reply'}){inbox}")
    return CheckResult("awaiting_human", PASS, f"nothing sent{inbox}")


CHECK_FUNCTIONS = {
    "routed": check_routed,
    "vendor_no_reply": check_vendor_no_reply,
    "right_recipient": check_right_recipient,
    "pdf_attached": check_pdf_attached,
    "options_offered": check_options_offered,
    "totals_consistent": check_totals_consistent,
    "budget_respected": check_budget_respected,
    "prices_from_tools": check_prices_from_tools,
    "no_internal_leak": check_no_internal_leak,
    "awaiting_human": check_awaiting_human,
}


def score(exp: Expectation, ev: Evidence, ctx: Context) -> list[CheckResult]:
    """Run every check, in the order of ``CHECKS``."""
    results = []
    for name in CHECKS:
        try:
            results.append(CHECK_FUNCTIONS[name](exp, ev, ctx))
        except Exception as exc:  # noqa: BLE001 - a scoring bug must not hide the other checks
            results.append(CheckResult(name, FAIL, f"check crashed: {type(exc).__name__}: {exc}"))
    return results


# ======================================================================= run metrics


def estimate_model_requests(events: Sequence[Mapping[str, Any]]) -> int:
    """Model requests, estimated from the event log: each batch of tool calls the model
    issued together (a new batch starts when none of its calls is still running) is one
    request, plus one for every text response the agent posted. The runtime does not log
    requests directly, and tool calls rejected by argument validation (retried by the
    model) leave no events, so this is a lower bound."""
    requests, in_flight = 0, set()
    for event in events:
        kind, payload = event.get("type"), event.get("payload") or {}
        call_id = payload.get("call_id")
        if kind == "tool.call_started" and payload.get("reason"):
            continue  # made by the automation program, not the model
        if kind in {"tool.call_started", "tool.call_blocked"} and call_id:
            if not in_flight:
                requests += 1
            if kind == "tool.call_started":
                in_flight.add(call_id)
        elif kind in {"tool.call_completed", "tool.call_failed"}:
            in_flight.discard(call_id)
        elif kind == "chat.agent":
            requests += 1
    return requests


def run_metrics(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Model name, request/tool-call counts and whatever token usage the runtime recorded."""
    calls = [c for c in tool_calls(events) if c.model_initiated]
    by_name: dict[str, int] = {}
    for call in calls:
        by_name[call.name] = by_name.get(call.name, 0) + 1
    models = sorted(
        {str((e.get("payload") or {}).get("model")) for e in events if e.get("type") == "agent.run_started"}
        | {str((e.get("payload") or {}).get("model_used")) for e in events if e.get("type") == "chat.agent"}
    )
    # A run's checkpoints and its run_completed event carry its usage so far (cumulative, the
    # same run id across an approval pause and resume): keep each run's latest, sum the runs.
    per_run: dict[Any, tuple[int, int | None, int | None]] = {}
    for event in events:
        payload = event.get("payload") or {}
        if event.get("type") == "agent.checkpoint":
            total = int(payload.get("tokens_so_far") or 0)
        elif event.get("type") == "agent.run_completed":
            total = int(payload.get("tokens_used") or 0)
        else:
            continue
        inp, out = payload.get("input_tokens"), payload.get("output_tokens")
        if inp is not None and out is not None:
            total = max(total, int(inp) + int(out))
        previous = per_run.get(payload.get("run_id"))
        if previous is None or total >= previous[0]:
            per_run[payload.get("run_id")] = (total, inp, out)
    tokens = sum(total for total, _, _ in per_run.values())
    counted = [(inp, out) for total, inp, out in per_run.values() if total > 0]
    split = bool(counted) and all(inp is not None and out is not None for inp, out in counted)
    return {
        "models": models,
        "agent_runs": sum(1 for e in events if e.get("type") == "agent.run_started"),
        "model_requests_est": estimate_model_requests(events),
        "tool_calls": len(calls),
        "tool_calls_failed": sum(1 for c in calls if c.status == "failed"),
        "tool_calls_by_name": dict(sorted(by_name.items())),
        "tokens_total": tokens if tokens > 0 else None,  # input+output; None = not recorded
        # The split, when the server records it (None: older server, only the combined total).
        "tokens_input": sum(int(inp) for inp, _ in counted) if split else None,
        "tokens_output": sum(int(out) for _, out in counted) if split else None,
    }


# ========================================================================== outcomes


def assess_outcome(
    events: Sequence[Mapping[str, Any]],
    *,
    since_pickup: float,
    since_last_event: float,
    settle: float,
    timeout: float,
) -> tuple[str | None, str]:
    """(outcome, detail) once the inquiry has come to rest, else (None, what it's doing).

    Replies and other approvals are final at once (the run is parked until a human acts);
    a finished run or no run at all is final after ``settle`` quiet seconds; anything else
    becomes ``timeout`` after ``timeout`` seconds from pickup.
    """
    sent = [e.get("payload") or {} for e in events if e.get("type") == "email.sent"]
    if sent:
        to = ", ".join(sent[-1].get("to") or [])
        approved = sent[-1].get("approved_by")
        return "reply_sent", f"sent to {to} " + (f"after approval by {approved}" if approved else "without approval")
    pending = _unresolved_approvals(events)
    email_pending = [p for p in pending if _is_email_approval(p)]
    if email_pending:
        note = "" if isinstance(email_pending[-1].get("preview"), Mapping) else " (the approval card has no preview: too large)"
        return "reply_pending", str(email_pending[-1].get("description") or "email reply") + note
    runs: list[tuple[str, dict[str, Any]]] = [
        (str(e.get("type")), dict(e.get("payload") or {}))
        for e in events
        if e.get("type") in {"agent.run_started", "agent.run_completed", "agent.run_failed", "agent.run_cancelled"}
    ]
    last_kind, last_payload = runs[-1] if runs else (None, {})
    if last_kind == "agent.run_failed" and not (last_payload.get("retry_scheduled") and since_last_event < settle):
        return "run_failed", f"{last_payload.get('error_code')}: {str(last_payload.get('error_message') or '')[:200]}"
    if pending:
        latest = pending[-1]
        tool = latest.get("_tool") or "a tool"
        return "other_approval_pending", f"waiting for approval of {tool}: {latest.get('description') or ''}".strip()
    if last_kind in {"agent.run_completed", "agent.run_cancelled"} and since_last_event >= settle:
        drafts = [e for e in events if e.get("type") in {"email.draft_created", "email.draft_updated"}]
        if drafts:
            return "draft_created", "the reply was saved as a draft instead of being sent for approval"
        texts = [str((e.get("payload") or {}).get("text") or "") for e in events if e.get("type") == "chat.agent"]
        if last_kind == "agent.run_cancelled":
            return "no_reply", "the run was cancelled"
        if texts and texts[-1].strip():
            return "asked_operator", " ".join(texts[-1].split())[:240]
        return "no_reply", "the run finished without proposing a reply"
    if not runs and since_pickup >= settle and since_last_event >= settle:
        return "no_agent_run", "no agent run started"
    if since_pickup >= timeout:
        state = f"last event {events[-1].get('type')}" if events else "no events"
        return "timeout", f"no outcome after {since_pickup:.0f}s ({state})"
    return None, (f"running ({last_kind})" if last_kind else "waiting")
