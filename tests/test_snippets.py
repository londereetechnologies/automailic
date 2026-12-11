"""Inbox previews are human-readable text, never raw HTML."""

from __future__ import annotations

from datetime import datetime, timezone

from automailic.domain import MessageRecord
from automailic.drivers.common import build_message_list_item
from automailic.email import MessageListItem
from automailic.events import EmailReceivedPayload
from automailic.snippets import clean_snippet, looks_like_html, preview_text

APPLE_MAIL_HTML = (
    '<html><head><meta http-equiv="content-type" content="text/html; charset=utf-8">'
    "<style>p { color: red }</style><title>ignored</title></head>"
    '<body dir="auto">We will need to come out and take a look&nbsp;at the site.'
    "<div><br></div><!-- tracking --><div>Thanks,<br>Keith</div></body></html>"
)
EXPECTED = "We will need to come out and take a look at the site. Thanks, Keith"


def _mime(content_type: str, body: str) -> bytes:
    return (
        "From: Keith <keith@example.com>\r\nTo: me@example.com\r\nSubject: Re: Business Lead\r\n"
        "Date: Tue, 01 Dec 2026 10:00:00 +0000\r\nMessage-ID: <k1@example.com>\r\n"
        f"MIME-Version: 1.0\r\nContent-Type: {content_type}; charset=utf-8\r\n\r\n{body}\r\n"
    ).encode()


def test_html_only_message_previews_as_text() -> None:
    item = build_message_list_item("1", _mime("text/html", APPLE_MAIL_HTML))
    assert item.snippet == EXPECTED


def test_plain_part_holding_an_html_document_previews_as_text() -> None:
    item = build_message_list_item("1", _mime("text/plain", APPLE_MAIL_HTML))
    assert item.snippet == EXPECTED


def test_prose_with_angle_brackets_is_left_alone() -> None:
    for text in ("if a < b and c > d", "see <https://example.com/x>", "Reply <3"):
        assert not looks_like_html(text)
        assert preview_text(text, None, 200) == text
    assert preview_text("plain wins", "<p>html</p>", 200) == "plain wins"


def test_snippets_already_stored_with_markup_are_repaired_on_read() -> None:
    truncated = APPLE_MAIL_HTML[:200]  # cut mid-markup, as the old 200-char snippet was
    repaired = clean_snippet(truncated)
    assert repaired is not None and "<" not in repaired and "http-equiv" not in repaired
    assert repaired.startswith("We will need to come out")
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    record = MessageRecord(
        tenant_id="t", message_id="m", conversation_id="c", mailbox_id="mb",
        subject="s", from_address="a@example.com", snippet=APPLE_MAIL_HTML,
    )
    assert record.snippet == EXPECTED
    payload = EmailReceivedPayload(
        message_id="m", from_address="a@example.com", subject="s", date=when, snippet=APPLE_MAIL_HTML
    )
    assert payload.snippet == EXPECTED
    item = MessageListItem(provider_message_id="1", from_address="a", subject="s", date=when, snippet=APPLE_MAIL_HTML)
    assert item.snippet == EXPECTED
    assert clean_snippet(None) is None and clean_snippet("plain") == "plain"
