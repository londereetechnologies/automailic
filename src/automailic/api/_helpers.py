"""Pure module-level helpers for the HTTP API (split out of app.py)."""

from __future__ import annotations

import logging
import base64
import urllib.parse

from automailic.api._constants import SESSION_COOKIE_NAME
from automailic.api.models import DraftAttachmentInput, OutboundAttachmentInput
from automailic.email import OutboundAttachment, OutboundMessage
from automailic.email_tools.attachments import (
    keep_draft_attachment,
    normalize_mime,
    outbound_attachments_from_draft,
    serialize_draft_attachment,
)
from automailic.tool_framework import ToolValidationError
from collections.abc import Mapping
from fastapi import Request
from fastapi.responses import Response
from typing import Any

logger = logging.getLogger(__name__)

def _make_attachment_fetcher(driver: Any, mailbox_id: str, provider_message_id: str):
    """Bind a driver to an attachment-bytes fetcher for inline-image resolution."""

    async def fetch(attachment_id: str) -> bytes:
        return await driver.get_attachment(mailbox_id, provider_message_id, attachment_id)

    return fetch


def build_folder_tree(folders: list[str], *, delimiter: str = "/") -> list[dict[str, object]]:
    """Derive a hierarchical folder tree (WS1, US-UMT-F01) from flat provider paths.

    IMAP/Graph expose nested folders as delimited paths (e.g. ``INBOX/Receipts``).
    The structure is real (from the path); counts are ``None`` because a flat
    listing can't report unread/total without per-folder queries — drivers that
    can report counts should implement ``list_folder_tree`` instead.
    """
    nodes: dict[str, dict[str, object]] = {}
    roots: list[dict[str, object]] = []
    for path in folders:
        segments = [segment for segment in path.split(delimiter) if segment]
        for depth in range(len(segments)):
            node_id = delimiter.join(segments[: depth + 1])
            if node_id in nodes:
                continue
            parent_id = delimiter.join(segments[:depth]) or None
            node: dict[str, object] = {
                "id": node_id,
                "name": segments[depth],
                "parent_id": parent_id,
                "unread": None,
                "total": None,
                "children": [],
            }
            nodes[node_id] = node
            if parent_id is None:
                roots.append(node)
            else:
                nodes[parent_id]["children"].append(node)  # type: ignore[union-attr]
    return roots


def _decode_outbound_attachments(items: list[OutboundAttachmentInput]) -> list[OutboundAttachment]:
    """Decode base64 draft attachments into driver-ready OutboundAttachments."""
    decoded: list[OutboundAttachment] = []
    for item in items:
        try:
            content = base64.b64decode(item.content_base64, validate=True)
        except ValueError as exc:  # binascii.Error subclasses ValueError
            raise ToolValidationError(f"attachment {item.filename!r} is not valid base64") from exc
        decoded.append(
            OutboundAttachment(filename=item.filename, mime_type=item.mime_type, content=content)
        )
    return decoded


def _serialize_draft_attachments(items: list[OutboundAttachmentInput]) -> list[dict[str, Any]]:
    """Store a draft's attachments in the artifact content (exact bytes as base64, plus the
    id/size/sha256 identity the UI keeps them by) so a draft keeps its files across
    autosaves and reconstructs them at send time."""
    return [
        serialize_draft_attachment(attachment, {"source": "upload"})
        for attachment in _decode_outbound_attachments(items)
    ]


def _merge_draft_attachments(
    stored: Any, items: list[DraftAttachmentInput]
) -> list[dict[str, Any]]:
    """A draft update's new FULL attachment set: ``{"id"}`` keeps a stored file (exact bytes,
    never re-uploaded); ``{"filename", "mime_type", "content_base64"}`` adds one. Unknown ids
    raise (422) rather than silently dropping a file the editor still shows."""
    merged: list[dict[str, Any]] = []
    for item in items:
        if item.id and item.content_base64 is None:
            merged.append(keep_draft_attachment(stored, item.id))
            continue
        if not item.filename or item.content_base64 is None:
            raise ToolValidationError("a new draft attachment needs filename and content_base64")
        (attachment,) = _decode_outbound_attachments(
            [OutboundAttachmentInput(filename=item.filename, mime_type=item.mime_type, content_base64=item.content_base64)]
        )
        merged.append(serialize_draft_attachment(attachment, {"source": "upload"}))
    return merged


def _outbound_from_draft_content(content: Mapping[str, object]) -> OutboundMessage:
    """Reconstruct an OutboundMessage from a local draft's stored content (send time).
    Threading headers and the exact stored attachment bytes round-trip from the artifact;
    a missing/corrupt attachment raises (422) instead of the draft going out without it."""
    attachments = outbound_attachments_from_draft(content)
    references = content.get("references") or []
    return OutboundMessage(
        to=list(content.get("to") or []),
        cc=list(content.get("cc") or []),
        bcc=list(content.get("bcc") or []),
        subject=str(content.get("subject") or ""),
        text_body=str(content.get("body") or ""),
        html_body=content.get("body_html"),
        in_reply_to=content.get("in_reply_to"),
        references=list(references) if isinstance(references, list) else [],
        attachments=attachments,
    )


# Served with every file response. `sandbox` + `default-src 'none'` means nothing active can
# run from our origin even if a browser renders the bytes as a document; images/PDFs still
# display (verified: the built-in PDF viewer renders under this policy).
FILE_CONTENT_SECURITY_POLICY = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"


def inline_preview_allowed(mime_type: str | None) -> bool:
    """Only PDFs and raster images may render inline; everything else (HTML, SVG, XML,
    scripts, office docs, …) is always served as a download."""
    mime = normalize_mime(mime_type)
    return mime == "application/pdf" or (mime.startswith("image/") and "svg" not in mime)


def file_response(data: bytes, *, filename: str | None, mime_type: str | None, disposition: str = "attachment") -> Response:
    """A user-file download/preview response. ``disposition="inline"`` is honored only for
    ``inline_preview_allowed`` types; the served type is never sniffed and the CSP forbids
    any active content, so a hostile upload can't execute from our origin."""
    mime = normalize_mime(mime_type) or "application/octet-stream"
    inline = disposition == "inline" and inline_preview_allowed(mime)
    quoted = urllib.parse.quote(filename or "download")
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quoted}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": FILE_CONTENT_SECURITY_POLICY,
            "Cache-Control": "private, no-cache",
        },
    )


def _public_origin(request: Request) -> str:
    """Browser-facing origin (scheme://host) for OAuth redirect URIs.

    Honors a reverse proxy's X-Forwarded-Proto/Host so an https deployment resolves to
    its real https origin even when the app itself is reached over http internally.
    """
    forwarded_proto = request.headers.get("x-forwarded-proto")
    scheme = forwarded_proto.split(",")[0].strip() if forwarded_proto else request.url.scheme
    forwarded_host = request.headers.get("x-forwarded-host")
    host = forwarded_host.split(",")[0].strip() if forwarded_host else request.url.netloc
    return f"{scheme}://{host}"


def _read_session_token(request: Request) -> str | None:
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie:
        return cookie
    authorization = request.headers.get("Authorization")
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and value:
            return value
    return None
