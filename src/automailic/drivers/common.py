"""Shared helpers for concrete email driver implementations."""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses, make_msgid, parsedate_to_datetime
from typing import Any

from automailic.snippets import preview_text
from automailic.email import (
    AttachmentDescriptor,
    MessageListItem,
    OutboundMessage,
    RawMessage,
)


def build_mime_message(
    from_address: str,
    message: OutboundMessage,
    *,
    message_id: str | None = None,
    subject: str | None = None,
    references: list[str] | None = None,
    in_reply_to: str | None = None,
) -> EmailMessage:
    email_message = EmailMessage()
    email_message["From"] = from_address
    if message.to:
        email_message["To"] = ", ".join(message.to)
    if message.cc:
        email_message["Cc"] = ", ".join(message.cc)
    if message.bcc:
        email_message["Bcc"] = ", ".join(message.bcc)
    email_message["Subject"] = subject or message.subject
    email_message["Date"] = format_datetime(datetime.now(timezone.utc))
    email_message["Message-ID"] = message_id or make_msgid()

    effective_references = references if references is not None else list(message.references)
    effective_in_reply_to = in_reply_to if in_reply_to is not None else message.in_reply_to
    if effective_in_reply_to:
        email_message["In-Reply-To"] = effective_in_reply_to
    if effective_references:
        email_message["References"] = " ".join(effective_references)

    text_body = message.text_body
    html_body = message.html_body
    if text_body and html_body:
        email_message.set_content(text_body)
        email_message.add_alternative(html_body, subtype="html")
    elif html_body and not text_body:
        email_message.set_content(_html_to_text_fallback(html_body))
        email_message.add_alternative(html_body, subtype="html")
    else:
        email_message.set_content(text_body or "")

    for attachment in message.attachments:
        maintype, subtype = _split_mime_type(attachment.mime_type)
        email_message.add_attachment(
            attachment.content,
            maintype=maintype,
            subtype=subtype,
            filename=attachment.filename,
        )
    return email_message


def serialize_message(email_message: EmailMessage) -> bytes:
    return email_message.as_bytes(policy=policy.default)


def parse_rfc822_message(
    provider_message_id: str,
    raw_bytes: bytes,
    *,
    flags: dict[str, bool] | None = None,
    folders: list[str] | None = None,
    labels: list[str] | None = None,
    provider_metadata: dict[str, Any] | None = None,
) -> RawMessage:
    message = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    text_body, html_body = extract_bodies(message)
    attachments = extract_attachments(message)
    headers = {key: value for key, value in message.items()}
    return RawMessage(
        provider_message_id=provider_message_id,
        message_id=headers.get("Message-ID"),
        raw_headers=headers,
        text_body=text_body,
        html_body=html_body,
        attachments=attachments,
        flags=flags or {},
        folders=folders or [],
        labels=labels or [],
        provider_metadata=provider_metadata or {},
    )


def parse_from_header(header_value: str | None) -> tuple[str, str | None]:
    """Split a raw From header into (clean address, display name).

    `"Jane Doe <jane@x.com>"` → `("jane@x.com", "Jane Doe")`; a bare
    `"jane@x.com"` → `("jane@x.com", None)`. Falls back to the raw value as the
    address when the header can't be parsed.
    """
    raw = (header_value or "").strip()
    if not raw:
        return "", None
    parsed = getaddresses([raw])
    if not parsed:
        return raw, None
    name, address = parsed[0]
    return (address or raw), (name or None)


def build_message_list_item(
    provider_message_id: str,
    raw_bytes: bytes,
    *,
    flags: dict[str, bool] | None = None,
    labels: list[str] | None = None,
) -> MessageListItem:
    message = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    text_body, html_body = extract_bodies(message)
    attachments = extract_attachments(message)
    headers = {key: value for key, value in message.items()}
    from_address, from_name = parse_from_header(headers.get("From"))
    return MessageListItem(
        provider_message_id=provider_message_id,
        from_address=from_address,
        from_name=from_name,
        subject=headers.get("Subject", ""),
        date=parse_message_date(headers.get("Date")),
        snippet=preview_text(text_body, html_body, 160) or None,
        message_id=" ".join(str(headers.get("Message-ID") or "").split()).strip("<>") or None,
        flags=flags or {},
        labels=labels or [],
        has_attachments=bool(attachments),
        attachment_count=len(attachments),
    )


def extract_bodies(message: Message) -> tuple[str | None, str | None]:
    text_body: str | None = None
    html_body: str | None = None
    if message.is_multipart():
        for part in message.walk():
            if part.is_multipart():
                continue
            disposition = (part.get_content_disposition() or "").lower()
            if disposition == "attachment":
                continue
            content_type = part.get_content_type()
            payload = _decode_payload(part)
            if content_type == "text/plain" and text_body is None:
                text_body = payload
            elif content_type == "text/html" and html_body is None:
                html_body = payload
    else:
        payload = _decode_payload(message)
        if message.get_content_type() == "text/html":
            html_body = payload
        else:
            text_body = payload
    return text_body, html_body


def extract_attachments(message: Message) -> list[AttachmentDescriptor]:
    attachments: list[AttachmentDescriptor] = []
    attachment_index = 1
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        if disposition not in {"attachment", "inline"} and not filename:
            continue
        payload_bytes = part.get_payload(decode=True) or b""
        raw_cid = part.get("Content-ID")
        content_id = raw_cid.strip("<>") if raw_cid else None
        attachments.append(
            AttachmentDescriptor(
                id=str(attachment_index),
                filename=filename or f"attachment-{attachment_index}",
                mime_type=part.get_content_type(),
                size_bytes=len(payload_bytes),
                disposition=disposition or "attachment",
                content_id=content_id,
            )
        )
        attachment_index += 1
    return attachments


def get_attachment_bytes(raw_bytes: bytes, attachment_id: str) -> bytes:
    message = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    current_id = 1
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        if disposition not in {"attachment", "inline"} and not filename:
            continue
        if str(current_id) == attachment_id:
            return part.get_payload(decode=True) or b""
        current_id += 1
    raise KeyError(attachment_id)


def collect_recipient_addresses(message: Message) -> list[str]:
    # Parse each header value on its own: Python 3.13's strict getaddresses() rejects the
    # whole batch (returning [('', '')]) when any value is empty, which silently dropped
    # every recipient of a message without Cc/Bcc.
    addresses: list[str] = []
    for header in ("To", "Cc", "Bcc"):
        for value in message.get_all(header) or []:
            if value and str(value).strip():
                addresses.extend(address for _, address in getaddresses([str(value)]) if address)
    return addresses


def parse_message_date(date_header: str | None) -> datetime:
    if not date_header:
        return datetime.now(timezone.utc)
    parsed = parsedate_to_datetime(date_header)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _decode_payload(part: Message) -> str:
    payload_bytes = _payload_bytes(part)
    charset = part.get_content_charset() or "utf-8"
    if payload_bytes is None:
        payload = part.get_payload()
        return payload if isinstance(payload, str) else ""
    return payload_bytes.decode(charset, errors="replace")


def _payload_bytes(part: Message) -> bytes | None:
    """The part's decoded bytes. A base64 body cut short (a preview reads only the first
    bytes of a message) can end mid-group, and Python then hands back the base64 text
    itself; decode the whole groups that did arrive instead."""
    if (part.get("Content-Transfer-Encoding") or "").strip().lower() == "base64":
        encoded = part.get_payload()
        if isinstance(encoded, str):
            compact = "".join(encoded.split())
            compact = compact[: len(compact) - len(compact) % 4]
            try:
                return base64.b64decode(compact)
            except (binascii.Error, ValueError):
                pass
    return part.get_payload(decode=True)


def _split_mime_type(mime_type: str) -> tuple[str, str]:
    if "/" not in mime_type:
        return mime_type, "octet-stream"
    maintype, subtype = mime_type.split("/", 1)
    return maintype, subtype


def _html_to_text_fallback(html: str) -> str:
    return " ".join(html.replace("<", " ").replace(">", " ").split())


# Headers a whole-folder triage scan reads per message (``header_row``): enough to group by
# sender, show what the mail is about and offer unsubscribe, without downloading bodies.
TRIAGE_HEADER_FIELDS = ("FROM", "SUBJECT", "DATE", "MESSAGE-ID", "LIST-UNSUBSCRIBE", "LIST-UNSUBSCRIBE-POST", "LIST-ID")


def header_row(provider_message_id: str, header_bytes: bytes, *, read: bool, flagged: bool = False) -> dict[str, Any]:
    """One triage-scan row from a message's raw header block (see TRIAGE_HEADER_FIELDS)."""
    message = BytesParser(policy=policy.default).parsebytes(header_bytes, headersonly=True)

    def text(name: str) -> str:
        try:
            value = message.get(name)
        except Exception:  # noqa: BLE001 - a malformed header must not sink the scan
            return ""
        return " ".join(str(value or "").split())

    from_address, from_name = parse_from_header(text("From"))
    try:
        date = parse_message_date(text("Date") or None).isoformat()
    except Exception:  # noqa: BLE001 - unparseable Date: sort it last rather than fail
        date = None
    return {
        "provider_message_id": provider_message_id,
        "from_address": from_address.lower(),
        "from_name": from_name,
        "subject": text("Subject"),
        "date": date,
        "read": read,
        "flagged": flagged,
        "message_id": text("Message-ID").strip("<>") or None,
        "list_unsubscribe": text("List-Unsubscribe") or None,
        "list_unsubscribe_post": "one-click" in text("List-Unsubscribe-Post").lower(),
        "list_id": text("List-Id") or None,
    }

