"""Shared outbound-composition text helpers (used by the email tools and the mail REST endpoints)."""

from __future__ import annotations

import logging
import html
import re

from automailic.email import AsyncEmailDriver, OutboundAttachment, RawMessage
from automailic.html_email import sanitize_html

logger = logging.getLogger(__name__)

HTML_TAG_RE = re.compile(r"<[^>]+>")
QUOTE_MARKER_RE = re.compile(r"(^>.*$|^On .+ wrote:$|^-----Original Message-----$)", re.IGNORECASE | re.MULTILINE)
# RFC 2369: each List-Unsubscribe entry is wrapped in angle brackets, e.g.
# "<https://list.example/u/abc>, <mailto:unsub@example.com?subject=unsub>".
LIST_UNSUB_ENTRY_RE = re.compile(r"<([^>]+)>")


# ---------------------------------------------------------------------------
# Shared outbound-composition helpers (used by both the agent email tools and
# the manual mail REST endpoints, so a forward quotes the original identically).
# ---------------------------------------------------------------------------


def html_to_text(html_body: str) -> str:
    return " ".join(HTML_TAG_RE.sub(" ", html_body).split())


def text_to_html(text_body: str) -> str:
    escaped = html.escape(text_body)
    paragraphs = [paragraph for paragraph in escaped.split("\n\n") if paragraph.strip()]
    if not paragraphs:
        return "<p></p>"
    return "".join(f"<p>{paragraph.replace(chr(10), '<br/>')}</p>" for paragraph in paragraphs)


def _forward_header_line(name: str, value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    return f"{name}: {value}"


def join_text_sections(first: str, second: str) -> str:
    first_text = first.strip()
    second_text = second.strip()
    if first_text and second_text:
        return f"{first_text}\n\n{second_text}"
    return first_text or second_text


def merge_html_sections(primary_html: str, secondary_html: str) -> str:
    primary = primary_html.strip()
    secondary = secondary_html.strip()
    if primary and secondary:
        return f"{primary}<hr/>{secondary}"
    return primary or secondary


def build_forward_text(raw_message: RawMessage) -> str:
    original_body = raw_message.text_body or html_to_text(raw_message.html_body or "")
    header_lines = [
        "---------- Forwarded message ----------",
        _forward_header_line("From", raw_message.raw_headers.get("From")),
        _forward_header_line("Date", raw_message.raw_headers.get("Date")),
        _forward_header_line("Subject", raw_message.raw_headers.get("Subject")),
        _forward_header_line("To", raw_message.raw_headers.get("To")),
        _forward_header_line("Cc", raw_message.raw_headers.get("Cc")),
        "",
        original_body,
    ]
    return "\n".join(line for line in header_lines if line is not None)


def build_forward_html(raw_message: RawMessage) -> str:
    original_html = sanitize_html(raw_message.html_body or text_to_html(raw_message.text_body or ""))
    header_lines = [
        _forward_header_line("From", raw_message.raw_headers.get("From")),
        _forward_header_line("Date", raw_message.raw_headers.get("Date")),
        _forward_header_line("Subject", raw_message.raw_headers.get("Subject")),
        _forward_header_line("To", raw_message.raw_headers.get("To")),
        _forward_header_line("Cc", raw_message.raw_headers.get("Cc")),
    ]
    rendered_headers = "".join(
        f"<div>{html.escape(line)}</div>" for line in header_lines if line is not None
    )
    return f"<div><hr/><p><strong>Forwarded message</strong></p>{rendered_headers}<div>{original_html}</div></div>"


async def resolve_forwarded_attachments(
    driver: AsyncEmailDriver,
    mailbox_id: str,
    provider_message_id: str,
    raw_message: RawMessage,
) -> list[OutboundAttachment]:
    attachments: list[OutboundAttachment] = []
    for descriptor in raw_message.attachments:
        attachments.append(
            OutboundAttachment(
                filename=descriptor.filename,
                mime_type=descriptor.mime_type,
                content=await driver.get_attachment(mailbox_id, provider_message_id, descriptor.id),
            )
        )
    return attachments
