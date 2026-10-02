"""Ingest-time unique-content extraction (WS-ER-G).

Splits an inbound message body into the *new* content the agent has never seen
and the *quoted history* it can recover on demand.  Computed once at ingest and
stored on :class:`~automailic.domain.MessageRecord` (``unique_body`` /
``full_body_ref``); the UI and the model both read the stored split so they
always agree (design §4).

The rule (design §4.1)
----------------------
    Strip quoted text ONLY when it duplicates a message already in context
    (a stored ancestor).  Otherwise keep it.

This makes captured-vs-uncaptured outbound fall out for free: a quoted block
that matches a stored ancestor (e.g. an ``email.sent`` we captured) is stripped;
a quoted block matching nothing we hold (the user sent it from their own client)
is KEPT as new information.

Algorithm (design §4.2)
-----------------------
0. **Provider-native** — if a driver can return just the new part, use it.  A
   clean hook is left via :func:`extract_unique_body`'s ``provider_unique_body``
   argument; the capability gate lives at the call site (conversation_manager).
1. **Ancestor diff (general case)** — for inbound ``M`` with
   ``in_reply_to``/``references`` that resolve to ancestors we hold:
   - Normalize ``M`` and each ancestor (strip ``>`` quote prefixes, render to
     markdown via :mod:`automailic.email_rendering`, collapse whitespace, keep
     signatures per ``signature_policy``).
   - Line-shingle each into ordered normalized-line hashes.
   - Find the attribution boundary (``On … wrote:`` / ``-----Original
     Message-----`` / a ``From:/Sent:`` header block) and CONFIRM it with a
     Jaccard overlap of the lines below the boundary against an ancestor above a
     threshold.  Confirmed → strip the tail (quoted history we already hold).
     Not confirmed against any ancestor → keep it (uncaptured outbound).
2. **Heuristic fallback (no ancestor)** — first message, late join, or forward.
   Use the quote-marker boundary but KEEP the history (we have it nowhere else);
   it becomes the first message's expandable history.

A bad split is always recoverable: the full rendered body is preserved via
``full_body_ref`` (see ``full_body_ref`` decision in conversation_manager).

Signatures
----------
``signature_policy`` (``keep`` / ``strip`` / ``compress``, default ``keep``)
lives on ``RuleEffects``.  v1 keeps signatures; the hook is marked with
``# TODO(signatures)`` below.  We do NOT strip signatures by default.
"""

from __future__ import annotations

import re
from typing import Literal

from automailic.email_rendering import render_body

# ---------------------------------------------------------------------------
# Tuning knobs.  The diff is intentionally conservative: when in doubt we KEEP
# (under-strip) rather than risk dropping genuinely-new content, because a kept
# block costs only tokens whereas an over-stripped block loses information the
# model can never recover from ``unique_body`` alone.
# ---------------------------------------------------------------------------

#: Minimum Jaccard overlap between a quoted tail and an ancestor body required
#: to CONFIRM the tail is that ancestor's quoted history (and therefore strip).
JACCARD_CONFIRM_THRESHOLD: float = 0.6

#: A quoted tail with fewer than this many comparable lines is too short to
#: confirm reliably by overlap; if it has an attribution line we still treat a
#: high single-line / few-line match as confirmation, but below this we lean on
#: exact-line containment rather than Jaccard.
MIN_TAIL_LINES_FOR_JACCARD: int = 2


# ---------------------------------------------------------------------------
# Attribution / quote-marker detection
# ---------------------------------------------------------------------------

# "On <date>, <person> wrote:" (Gmail/Apple Mail style); may span the next line.
_ON_WROTE_RE = re.compile(r"^\s*On .+wrote:\s*$", re.IGNORECASE)
# A bare "... wrote:" continuation (when "On ..." wrapped onto the prior line).
_WROTE_RE = re.compile(r".*\bwrote:\s*$", re.IGNORECASE)
# Outlook / classic "-----Original Message-----".
_ORIGINAL_MESSAGE_RE = re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}\s*$", re.IGNORECASE)
# Forwarded banner.
_FORWARDED_RE = re.compile(r"^\s*-{2,}\s*Forwarded message\s*-{2,}\s*$", re.IGNORECASE)
# Outlook header block lead-in: a "From:" line is the strongest signal; a
# following Sent:/To:/Subject: line corroborates it.
_FROM_HEADER_RE = re.compile(r"^\s*(?:\*?)From:\s?.+", re.IGNORECASE)
_SENT_HEADER_RE = re.compile(r"^\s*(?:\*?)(?:Sent|Date):\s?.+", re.IGNORECASE)


def _is_attribution_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    return bool(
        _ON_WROTE_RE.match(stripped)
        or _ORIGINAL_MESSAGE_RE.match(stripped)
        or _FORWARDED_RE.match(stripped)
        or _WROTE_RE.match(stripped)
    )


_QUOTED_HEADER_RE = re.compile(
    r"^\s*(?:\*?)(?:From|Sent|Date|To|Cc|Bcc|Subject|Reply-To):\s?.+",
    re.IGNORECASE,
)


def _is_header_line(line: str) -> bool:
    """True for an Outlook-style quoted header line (From:/Sent:/To:/Subject:…)."""
    return bool(_QUOTED_HEADER_RE.match(line.strip()))


def find_quote_boundary(lines: list[str]) -> int | None:
    """Return the index of the first line that begins quoted history, or None.

    Detection signals, in priority order:
    - An explicit attribution line (``On … wrote:`` / ``-----Original
      Message-----`` / ``-----Forwarded message-----``).
    - An Outlook-style ``From:`` header line immediately followed (within two
      lines) by a ``Sent:``/``Date:`` line.
    - A run of ``>``-prefixed quote lines (the boundary is the first such line,
      or the blank/attribution line directly above it when present).

    The returned index is the boundary: ``lines[:index]`` is the new content,
    ``lines[index:]`` is the quoted history.  Returns None when no quote marker
    is found (the whole body is new content).
    """
    n = len(lines)
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if _is_attribution_line(raw):
            return i
        # Outlook header block: From: followed shortly by Sent:/Date:.
        if _FROM_HEADER_RE.match(stripped):
            for j in range(i + 1, min(i + 3, n)):
                if _SENT_HEADER_RE.match(lines[j].strip()):
                    return i
        # Run of '>' quote lines.
        if stripped.startswith(">"):
            return i
    return None


# ---------------------------------------------------------------------------
# Normalization + shingling
# ---------------------------------------------------------------------------

_QUOTE_PREFIX_RE = re.compile(r"^(?:\s*>)+\s?")


def _strip_quote_prefix(line: str) -> str:
    return _QUOTE_PREFIX_RE.sub("", line)


def normalize_lines(text: str) -> list[str]:
    """Normalize *text* into a list of comparable lines.

    Strips leading ``>`` quote prefixes, collapses internal whitespace, lower-
    cases, and drops blank lines.  The result is the unit of comparison for the
    ancestor diff — two messages that quote the same paragraph produce identical
    normalized lines regardless of quote depth or whitespace reflow.
    """
    out: list[str] = []
    for raw in text.splitlines():
        unquoted = _strip_quote_prefix(raw)
        collapsed = " ".join(unquoted.split()).lower()
        if collapsed:
            out.append(collapsed)
    return out


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def render_full_body(html_body: str | None, text_body: str | None) -> str:
    """Render the complete message body to markdown (no truncation).

    Reuses :func:`automailic.email_rendering.render_body` so normalization and
    HTML→text handling are not reimplemented here.  A large ``char_budget`` is
    passed so the full body is returned intact (the stored ``full_body_ref``
    relationship is documented in ``conversation_manager``).
    """
    rendered = render_body(
        html_body,
        text_body,
        format="markdown",
        char_budget=10_000_000,
        offset=0,
    )
    return rendered.content


def extract_unique_body(
    *,
    html_body: str | None,
    text_body: str | None,
    ancestor_bodies: list[str],
    provider_unique_body: str | None = None,
    signature_policy: Literal["keep", "strip", "compress"] = "keep",
) -> str:
    """Extract the new-content-only body for an inbound message.

    Parameters
    ----------
    html_body, text_body:
        The raw message bodies (one or both may be present).
    ancestor_bodies:
        Rendered full bodies of the stored ancestors this message could be
        quoting (resolved by the caller from ``in_reply_to``/``references``).
        Empty when we hold no ancestor (first message / late join / forward).
    provider_unique_body:
        Layer-0 hook: when a driver can return just the new part (gated behind a
        capability check at the call site), pass it here and it is used verbatim.
    signature_policy:
        ``keep`` (default) / ``strip`` / ``compress``.  v1 keeps signatures; the
        ``# TODO(signatures)`` hook below is where compression/stripping plugs in.

    Returns
    -------
    The rendered markdown of the *new* content only.  When there is no quoted
    history (or no confirmed ancestor match) this equals the full rendered body.
    """
    # Layer 0 — provider-native unique part.
    if provider_unique_body is not None:
        return _apply_signature_policy(provider_unique_body, signature_policy)

    full = render_full_body(html_body, text_body)
    full_lines = full.splitlines()

    boundary = find_quote_boundary(full_lines)
    if boundary is None:
        # No quote marker at all → entire body is new content.
        return _apply_signature_policy(full, signature_policy)

    # Layer 2 — no ancestor we hold → KEEP the history (we have it nowhere else).
    if not ancestor_bodies:
        return _apply_signature_policy(full, signature_policy)

    # Layer 1 — ancestor diff.  Confirm the tail below the boundary really is a
    # quote of an ancestor we hold before stripping it.  Drop the attribution /
    # header lines themselves (they are quote *markers*, not quoted content, and
    # never appear in the ancestor's own body) so they don't dilute the overlap.
    tail_lines = [
        line
        for line in normalize_lines("\n".join(full_lines[boundary:]))
        if not _is_attribution_line(line) and not _is_header_line(line)
    ]
    if _tail_matches_any_ancestor(tail_lines, ancestor_bodies):
        new_content = "\n".join(full_lines[:boundary]).strip()
        # Degrade safely: never return an empty unique_body when there *was*
        # content above the boundary that collapsed to nothing — fall back to
        # the full body rather than a blank turn.
        if new_content:
            return _apply_signature_policy(new_content, signature_policy)
        return _apply_signature_policy(full, signature_policy)

    # Tail overlaps nothing we hold (uncaptured outbound) → keep it.
    return _apply_signature_policy(full, signature_policy)


def _tail_matches_any_ancestor(tail_lines: list[str], ancestor_bodies: list[str]) -> bool:
    """Confirm that *tail_lines* duplicate content of some stored ancestor."""
    if not tail_lines:
        return False
    tail_set = set(tail_lines)
    for ancestor in ancestor_bodies:
        ancestor_lines = normalize_lines(ancestor)
        if not ancestor_lines:
            continue
        ancestor_set = set(ancestor_lines)

        # Short tails are confirmed by exact-line containment: every quoted line
        # appears in the ancestor.  (Jaccard is unreliable with few lines.)
        if len(tail_lines) < MIN_TAIL_LINES_FOR_JACCARD:
            if tail_set <= ancestor_set:
                return True
            continue

        if _jaccard(tail_set, ancestor_set) >= JACCARD_CONFIRM_THRESHOLD:
            return True
        # Containment is also sufficient: a reply often quotes only part of the
        # ancestor, so the tail's lines being a subset of the ancestor confirms
        # it even when Jaccard (penalized by the ancestor's extra lines) is low.
        if tail_set <= ancestor_set:
            return True
    return False


# ---------------------------------------------------------------------------
# Signature detection
# ---------------------------------------------------------------------------

# RFC 3676 signature delimiter: a line that is exactly "-- " or "--".
_SIG_DELIMITER_RE = re.compile(r"^--\s?$")

# Hard sign-off keywords that strongly indicate the start of a signature block
# when appearing near the end of a message.  The keyword must constitute the
# WHOLE line (optionally followed by a trailing comma/period) — otherwise a
# sentence that merely begins with "Regards to..." or "Best practices..." would
# be misread as a sign-off.  A closing name on the same line is allowed after a
# comma (e.g. "Best, Alex").
_SIGN_OFF_RE = re.compile(
    r"^(?:regards|best regards|kind regards|warm regards|sincerely|"
    r"thanks|thank you|cheers|yours(?: truly| sincerely| faithfully)?|"
    r"best|all the best|warmly|cordially|respectfully|"
    r"take care|talk soon|looking forward)"
    r"\s*(?:[,.!]\s*[A-Z][A-Za-z .'-]{0,40})?\s*[,.!]?\s*$",
    re.IGNORECASE,
)

# Self-contained device / app footers — these carry their own trailing text
# ("Sent from my iPhone", "Get Outlook for Android") so a prefix match is safe.
_FOOTER_RE = re.compile(
    r"^(?:sent from my (?:iphone|ipad|android|samsung|pixel|blackberry|mobile)|"
    r"get (?:outlook|teams) for)",
    re.IGNORECASE,
)

# Phone / fax number pattern (common in signatures).
_PHONE_RE = re.compile(
    r"(?:\+?\d[\d\s\-\.\(\)]{6,}\d)"
)

# Email address pattern.
_EMAIL_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z]{2,}")

# URL / web pattern often found in signatures.
_URL_RE = re.compile(r"https?://\S+|www\.\S+")

# A line that looks like a job title or company (short, title-cased or
# all-caps, no sentence-ending punctuation).  Conservative heuristic.
_TITLE_LINE_RE = re.compile(
    r"^[A-Z][A-Za-z ,\-&|/]{2,60}$"
)


def _is_contact_line(line: str) -> bool:
    """True when *line* looks like a contact/address detail."""
    stripped = line.strip()
    return bool(
        _PHONE_RE.search(stripped)
        or _EMAIL_RE.search(stripped)
        or _URL_RE.search(stripped)
    )


def _line_is_sig_cue(line: str) -> bool:
    """True when *line* is a recognisable signature cue."""
    stripped = line.strip()
    if not stripped:
        return False
    if _SIG_DELIMITER_RE.match(stripped):
        return True
    if _SIGN_OFF_RE.match(stripped) or _FOOTER_RE.match(stripped):
        return True
    if _is_contact_line(stripped):
        return True
    return False


def _find_signature_start(lines: list[str]) -> int | None:
    """Return the index of the first line of the trailing signature block, or None.

    Strategy (conservative — only strip what is clearly at the END):
    1. Walk backwards from the bottom, skipping blank lines, collecting a
       candidate trailing block.
    2. The block is accepted as a signature when it begins at or is triggered
       by a recognised sig cue, AND the block is short (≤ 10 lines of actual
       content) so we do not accidentally eat prose paragraphs.
    3. An explicit RFC 3676 ``--`` / ``-- `` delimiter always anchors the
       block regardless of length.

    Returns None when no signature is detected (safe default — under-strip).
    """
    n = len(lines)
    if n == 0:
        return None

    # Pass 1: explicit delimiter — highest confidence.
    for i in range(n - 1, -1, -1):
        if _SIG_DELIMITER_RE.match(lines[i].strip()):
            return i

    # Pass 2: scan the last ≤ 15 lines for a sign-off cue; if found,
    # expand upward to include the contiguous trailing block (contact lines,
    # name lines, blank lines) that follows it.
    window_start = max(0, n - 15)
    sig_anchor: int | None = None
    for i in range(window_start, n):
        stripped = lines[i].strip()
        if _SIGN_OFF_RE.match(stripped) or _FOOTER_RE.match(stripped):
            sig_anchor = i
            break  # Take the FIRST (topmost) sign-off in the window.

    if sig_anchor is None:
        return None

    # Validate: the block from sig_anchor to end must be short in terms of
    # non-blank content (≤ 8 lines) to avoid eating real paragraphs.
    block_lines = lines[sig_anchor:]
    non_blank = [l for l in block_lines if l.strip()]
    if len(non_blank) > 8:
        return None

    # Walk sig_anchor backwards over blank lines and contact/title lines that
    # are part of the same signature block (e.g. name on the line above).
    start = sig_anchor
    while start > 0:
        prev = lines[start - 1].strip()
        if not prev:
            # Allow one blank line separator above the sign-off.
            if start >= 2 and not lines[start - 2].strip():
                break  # Two consecutive blanks → stop.
            start -= 1
            continue
        if _is_contact_line(prev) or _TITLE_LINE_RE.match(prev):
            start -= 1
            continue
        break

    # Safety: never return 0 — that would strip the entire body.
    if start == 0:
        return None

    return start


def _apply_signature_policy(
    body: str,
    signature_policy: Literal["keep", "strip", "compress"],
) -> str:
    """Apply the configured signature policy to *body*.

    ``keep``     — return *body* unchanged.
    ``strip``    — remove detected trailing signature block(s).
    ``compress`` — collapse the detected block to a ``[signature]`` placeholder,
                   retaining up to one contact detail line when present.

    Detection is intentionally conservative (talon-style heuristics, pure Python):
    only clearly trailing blocks anchored by a recognised cue are touched.
    When no signature is detected all three policies return *body* unchanged.
    """
    if signature_policy == "keep":
        return body

    lines = body.splitlines()
    sig_start = _find_signature_start(lines)

    if sig_start is None:
        return body

    new_content_lines = lines[:sig_start]
    sig_lines = lines[sig_start:]

    if signature_policy == "strip":
        return "\n".join(new_content_lines).rstrip()

    # compress: replace the block with a compact placeholder, optionally
    # retaining the first contact detail line (phone / email / URL) found.
    assert signature_policy == "compress"
    contact_line: str | None = None
    for ln in sig_lines:
        if _is_contact_line(ln.strip()):
            contact_line = ln.strip()
            break

    placeholder_parts = ["[signature]"]
    if contact_line:
        placeholder_parts = [contact_line, "[signature]"]

    compressed = "\n".join(new_content_lines).rstrip() + "\n" + "\n".join(placeholder_parts)
    return compressed.strip()
