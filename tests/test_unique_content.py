from __future__ import annotations

from automailic.unique_content import (
    _apply_signature_policy,
    _find_signature_start,
    extract_unique_body,
    find_quote_boundary,
    normalize_lines,
    render_full_body,
)


# ---------------------------------------------------------------------------
# Boundary detection
# ---------------------------------------------------------------------------


def test_find_quote_boundary_on_wrote() -> None:
    lines = [
        "Thanks, that works for me.",
        "",
        "On Mon, Jun 16, 2026 at 2:00 PM, Dana <dana@acme.example> wrote:",
        "> Can you confirm the pickup time?",
    ]
    assert find_quote_boundary(lines) == 2


def test_find_quote_boundary_original_message() -> None:
    lines = [
        "See below.",
        "-----Original Message-----",
        "From: Dana",
    ]
    assert find_quote_boundary(lines) == 1


def test_find_quote_boundary_outlook_header_block() -> None:
    lines = [
        "Approved.",
        "",
        "From: Dana Ruiz <dana@acme.example>",
        "Sent: Monday, June 16, 2026 2:00 PM",
        "To: ops@us.example",
    ]
    assert find_quote_boundary(lines) == 2


def test_find_quote_boundary_bare_quote_lines() -> None:
    lines = ["Got it.", "> previous content"]
    assert find_quote_boundary(lines) == 1


def test_find_quote_boundary_none_when_no_marker() -> None:
    lines = ["Just a fresh message.", "No quotes here."]
    assert find_quote_boundary(lines) is None


def test_normalize_lines_strips_quote_prefix_and_collapses() -> None:
    text = ">  Hello   World\n>> Nested  quote\n\n  Plain  "
    assert normalize_lines(text) == ["hello world", "nested quote", "plain"]


# ---------------------------------------------------------------------------
# Layer 1 — ancestor diff: strip captured ancestor
# ---------------------------------------------------------------------------


def test_top_reply_strips_quoted_ancestor() -> None:
    ancestor = "Can you confirm the pickup time for pallet 4471?\nWe need it by Friday."
    inbound = (
        "Yes, pickup is confirmed for Friday at 9am.\n"
        "\n"
        "On Mon, Jun 16, 2026 at 2:00 PM, Dana <dana@acme.example> wrote:\n"
        "> Can you confirm the pickup time for pallet 4471?\n"
        "> We need it by Friday."
    )
    result = extract_unique_body(
        html_body=None,
        text_body=inbound,
        ancestor_bodies=[ancestor],
    )
    assert "Yes, pickup is confirmed for Friday at 9am." in result
    assert "confirm the pickup time" not in result


def test_outlook_header_quote_strips_against_ancestor() -> None:
    ancestor = "Please review the attached invoice and approve by EOD."
    inbound = (
        "Approved, thanks.\n"
        "\n"
        "From: Dana Ruiz <dana@acme.example>\n"
        "Sent: Monday, June 16, 2026 2:00 PM\n"
        "Subject: Invoice\n"
        "\n"
        "Please review the attached invoice and approve by EOD."
    )
    result = extract_unique_body(html_body=None, text_body=inbound, ancestor_bodies=[ancestor])
    assert "Approved, thanks." in result
    assert "review the attached invoice" not in result


# ---------------------------------------------------------------------------
# Layer 1 — uncaptured outbound: quoted block matching NO ancestor is kept
# ---------------------------------------------------------------------------


def test_quoted_block_matching_no_ancestor_is_kept() -> None:
    # We hold an unrelated ancestor; the quoted block is something the user sent
    # from their own client (uncaptured outbound) → keep it.
    unrelated_ancestor = "Totally different earlier thread about lunch plans."
    inbound = (
        "Following up on my note from yesterday.\n"
        "\n"
        "On Sun, Jun 15, 2026, You <me@us.example> wrote:\n"
        "> Here is the proposal draft you asked about.\n"
        "> Let me know your thoughts on the pricing section."
    )
    result = extract_unique_body(
        html_body=None,
        text_body=inbound,
        ancestor_bodies=[unrelated_ancestor],
    )
    # Both the new content AND the unmatched quoted history are retained.
    assert "Following up on my note from yesterday." in result
    assert "proposal draft" in result


# ---------------------------------------------------------------------------
# Layer 2 — no ancestor: keep full history (first message / late join / forward)
# ---------------------------------------------------------------------------


def test_first_message_keeps_full_history() -> None:
    inbound = (
        "Picking this thread back up.\n"
        "\n"
        "On Fri, Jun 13, 2026, Dana wrote:\n"
        "> The original request was about pallet 4471.\n"
        "> Please advise."
    )
    result = extract_unique_body(html_body=None, text_body=inbound, ancestor_bodies=[])
    assert "Picking this thread back up." in result
    assert "original request was about pallet 4471" in result


def test_no_quote_marker_returns_full_body() -> None:
    inbound = "A clean standalone message with no quoting whatsoever."
    result = extract_unique_body(html_body=None, text_body=inbound, ancestor_bodies=[])
    assert result.strip() == inbound


# ---------------------------------------------------------------------------
# Layer 0 — provider-native unique part
# ---------------------------------------------------------------------------


def test_provider_unique_body_used_verbatim() -> None:
    result = extract_unique_body(
        html_body="<p>full body with quotes</p>",
        text_body="full body with quotes",
        ancestor_bodies=["something"],
        provider_unique_body="just the new part",
    )
    assert result == "just the new part"


# ---------------------------------------------------------------------------
# Edge cases — degrade safely (under-strip rather than over-strip)
# ---------------------------------------------------------------------------


def test_empty_new_content_falls_back_to_full_body() -> None:
    # The quote marker is the very first line → stripping would leave nothing.
    ancestor = "Original content here that is quoted below."
    inbound = (
        "On Mon, Jun 16, 2026, Dana wrote:\n"
        "> Original content here that is quoted below."
    )
    result = extract_unique_body(html_body=None, text_body=inbound, ancestor_bodies=[ancestor])
    # Must not return an empty unique_body — fall back to the full body.
    assert result.strip() != ""
    assert "Original content here" in result


def test_html_body_rendered_to_markdown() -> None:
    html = "<p>Hello <b>there</b></p><p>second paragraph</p>"
    result = extract_unique_body(html_body=html, text_body=None, ancestor_bodies=[])
    assert "Hello" in result
    assert "second paragraph" in result


def test_render_full_body_not_truncated() -> None:
    long_text = "line\n" * 10_000
    rendered = render_full_body(None, long_text)
    assert rendered.count("line") == 10_000


# ---------------------------------------------------------------------------
# Signature policy — _apply_signature_policy / _find_signature_start
# ---------------------------------------------------------------------------

# --- RFC 3676 "-- " delimiter ---

_RFC_BODY = (
    "Please see the attached report and let me know if you have questions.\n"
    "\n"
    "-- \n"
    "Sam Rivera\n"
    "VP Engineering\n"
    "sam@northwind.example\n"
    "+1 555-123-4567"
)


def test_rfc_delimiter_keep() -> None:
    result = _apply_signature_policy(_RFC_BODY, "keep")
    assert result == _RFC_BODY


def test_rfc_delimiter_strip() -> None:
    result = _apply_signature_policy(_RFC_BODY, "strip")
    assert "Please see the attached report" in result
    assert "Sam Rivera" not in result
    assert "-- " not in result


def test_rfc_delimiter_compress() -> None:
    result = _apply_signature_policy(_RFC_BODY, "compress")
    assert "Please see the attached report" in result
    assert "[signature]" in result
    # Signature block itself should be gone
    assert "VP Engineering" not in result


def test_rfc_find_signature_start() -> None:
    lines = _RFC_BODY.splitlines()
    idx = _find_signature_start(lines)
    # Should point to the "-- " line (index 2)
    assert idx is not None
    assert lines[idx].strip() in ("--", "-- ")


# --- Informal sign-off signature ---

_SIGNOFF_BODY = (
    "Hi team, just a heads-up that the deploy is scheduled for 3pm today.\n"
    "Let me know if anyone has concerns.\n"
    "\n"
    "Best,\n"
    "Alex\n"
    "VP Eng\n"
    "555-1234"
)


def test_signoff_keep() -> None:
    result = _apply_signature_policy(_SIGNOFF_BODY, "keep")
    assert result == _SIGNOFF_BODY


def test_signoff_strip() -> None:
    result = _apply_signature_policy(_SIGNOFF_BODY, "strip")
    assert "deploy is scheduled" in result
    assert "Best," not in result
    assert "VP Eng" not in result


def test_signoff_compress() -> None:
    result = _apply_signature_policy(_SIGNOFF_BODY, "compress")
    assert "deploy is scheduled" in result
    assert "[signature]" in result
    assert "VP Eng" not in result


# --- No signature — no false positives ---

_CLEAN_BODY = (
    "Thanks for reaching out.\n"
    "The project deadline is next Friday.\n"
    "We will sync tomorrow at 10am."
)


def test_no_signature_keep() -> None:
    result = _apply_signature_policy(_CLEAN_BODY, "keep")
    assert result == _CLEAN_BODY


def test_no_signature_strip() -> None:
    # No signature detected → body returned unchanged.
    result = _apply_signature_policy(_CLEAN_BODY, "strip")
    assert result == _CLEAN_BODY


def test_no_signature_compress() -> None:
    result = _apply_signature_policy(_CLEAN_BODY, "compress")
    assert result == _CLEAN_BODY


def test_no_signature_find_start_is_none() -> None:
    lines = _CLEAN_BODY.splitlines()
    assert _find_signature_start(lines) is None


# --- Signature-like words appearing mid-text — must NOT be stripped ---

_MID_TEXT_BODY = (
    "The proposal has three sections.\n"
    "First, we discuss the background.\n"
    "Regards to the methodology: we used a control group.\n"
    "Best practices were followed throughout.\n"
    "The results are attached."
)


def test_mid_text_signoff_words_not_stripped() -> None:
    # "Regards to" and "Best practices" in mid-sentence must not trigger stripping.
    result = _apply_signature_policy(_MID_TEXT_BODY, "strip")
    assert "methodology" in result
    assert "Best practices were followed" in result
    assert "results are attached" in result


def test_mid_text_find_start_is_none() -> None:
    lines = _MID_TEXT_BODY.splitlines()
    assert _find_signature_start(lines) is None


# --- Compress retains a contact line ---

_BODY_WITH_EMAIL_IN_SIG = (
    "Sounds good, I will join the call.\n"
    "\n"
    "Best,\n"
    "Dana\n"
    "dana@acme.example"
)


def test_compress_retains_contact_email() -> None:
    result = _apply_signature_policy(_BODY_WITH_EMAIL_IN_SIG, "compress")
    assert "Sounds good" in result
    assert "[signature]" in result
    assert "dana@acme.example" in result
    assert "Dana\n" not in result  # Name line collapsed


# --- "Sent from my iPhone" device footer ---

_MOBILE_BODY = (
    "Got it, will do.\n"
    "\n"
    "Sent from my iPhone"
)


def test_mobile_footer_strip() -> None:
    result = _apply_signature_policy(_MOBILE_BODY, "strip")
    assert "Got it" in result
    assert "Sent from my iPhone" not in result


def test_mobile_footer_compress() -> None:
    result = _apply_signature_policy(_MOBILE_BODY, "compress")
    assert "Got it" in result
    assert "[signature]" in result
