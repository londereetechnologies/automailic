"""Outbound attachment contracts shared by the agent email tools and the drafts API.

Three contracts live here so the agent path and the UI path can't drift:

* **Inline content** — ``{"filename", "mime_type", "content", "encoding"?}``. ``content`` is
  base64-decoded when ``encoding == "base64"``, or when the MIME type is not textual (not
  ``text/*``, JSON, XML, …) and the content is valid base64; otherwise it is taken as UTF-8
  text. ``encoding: "utf-8"`` forces text. ``content_base64`` always carries raw bytes.
* **Pinned file references** — ``{"file_ref", "version"?, "sha256"?}``. ``version`` selects an
  exact ``/workspace`` version and ``sha256`` must match the resolved bytes, so a proposal
  approved by a human sends exactly the bytes that human reviewed (or fails loudly).
* **Stored draft attachments** (``ArtifactRecord.content["attachments"]``) — each item keeps the
  exact bytes that will be sent (``content_base64``) plus identity metadata: a stable ``id``
  (used to keep it across edits without re-uploading), ``size_bytes``, ``sha256``, and the
  source ``file_ref``/``version`` when it came from the conversation's file system.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from automailic.email import OutboundAttachment
from automailic.tool_framework import ToolValidationError

# MIME types whose inline ``content`` is text even though they aren't ``text/*``.
_TEXTUAL_MIME_TYPES = frozenset(
    {
        "application/json",
        "application/ld+json",
        "application/xml",
        "application/javascript",
        "application/ecmascript",
        "application/x-yaml",
        "application/yaml",
        "application/toml",
        "application/csv",
        "application/x-www-form-urlencoded",
        "application/x-sh",
        "application/sql",
        "image/svg+xml",
        "message/rfc822",
    }
)

# Metadata keys a chip may carry (never bytes). Shared by events, previews and API payloads.
_DETAIL_KEYS = ("file_ref", "version", "source", "pages")


def normalize_mime(mime_type: str | None) -> str:
    """Lower-cased MIME type without parameters (``"Text/HTML; charset=x"`` → ``"text/html"``)."""
    return (mime_type or "").split(";", 1)[0].strip().lower()


def is_textual_mime(mime_type: str | None) -> bool:
    mime = normalize_mime(mime_type)
    return (
        mime.startswith("text/")
        or mime in _TEXTUAL_MIME_TYPES
        or mime.endswith("+json")
        or mime.endswith("+xml")
    )


def _strict_b64decode(raw: str) -> bytes:
    compact = "".join(raw.split())
    return base64.b64decode(compact, validate=True)


def decode_inline_content(item: Mapping[str, Any], *, filename: str, mime_type: str) -> bytes:
    """Bytes for an inline attachment item (see the module docstring for the contract)."""
    content_base64 = item.get("content_base64")
    if content_base64 is not None:
        try:
            return _strict_b64decode(str(content_base64))
        except (binascii.Error, ValueError) as exc:
            raise ToolValidationError(f"attachment {filename!r}: content_base64 is not valid base64") from exc
    content = item.get("content", "")
    if content is None:
        content = ""
    if isinstance(content, bytes):
        return content
    if not isinstance(content, str):
        raise ToolValidationError(f"attachment {filename!r}: content must be a string")
    encoding = str(item.get("encoding") or "").strip().lower()
    if encoding == "base64":
        try:
            return _strict_b64decode(content)
        except (binascii.Error, ValueError) as exc:
            raise ToolValidationError(
                f"attachment {filename!r}: encoding is 'base64' but content is not valid base64"
            ) from exc
    if encoding not in {"", "auto", "utf-8", "utf8", "text"}:
        raise ToolValidationError(
            f"attachment {filename!r}: unsupported encoding {encoding!r} (use 'base64' or 'utf-8')"
        )
    if encoding in {"", "auto"} and content and not is_textual_mime(mime_type):
        try:
            return _strict_b64decode(content)
        except (binascii.Error, ValueError):
            pass  # not base64 after all — send it as the text it is
    return content.encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- shared file_ref pinning (email attachments + generic tool file inputs) -------------


async def resolve_pinned_file(
    vfs: Any,
    tenant_id: str,
    conversation_id: str,
    file_ref: Any,
    *,
    version: Any = None,
    sha256: Any = None,
    what: str = "attachment",
) -> tuple[Any, dict[str, Any]]:
    """Resolve a (possibly pinned) ``file_ref`` to exact bytes and return ``(resolved, pin)``.

    ``version`` selects an exact ``/workspace`` version (a version that is gone raises); a
    given ``sha256`` must match the resolved bytes — the pin an approved proposal carries, so
    the approved bytes go out or the call fails loudly. ``pin`` is
    ``{"file_ref", "version"?, "sha256"}`` (``/mail`` files are immutable: no version).
    ``resolved`` is the VFS ``ResolvedFile``. Shared by the email attachment path and the tool
    registry's generic file inputs (``tool_framework`` — file inputs).
    """
    if version is not None and (isinstance(version, bool) or not isinstance(version, int) or version < 1):
        raise ToolValidationError(f"{what} {file_ref!r}: version must be a positive integer")
    resolved = await vfs.resolve_file(tenant_id, conversation_id, str(file_ref), version=version)
    if sha256 is not None and str(sha256).lower() != resolved.sha256:
        raise ToolValidationError(
            f"{what} {resolved.path!r} no longer matches the reviewed file "
            "(content changed since it was approved); nothing was sent"
        )
    pin: dict[str, Any] = {"file_ref": resolved.path}
    if resolved.version is not None:
        pin["version"] = resolved.version
    pin["sha256"] = resolved.sha256
    return resolved, pin


@dataclass(slots=True)
class ResolvedAttachmentArg:
    """One ``attachments`` argument item resolved to exact bytes."""

    attachment: OutboundAttachment
    # Chip metadata (no bytes): filename, mime_type, size_bytes, sha256, source, file_ref?, version?, pages?
    meta: dict[str, Any]
    # The argument item rewritten to pin these exact bytes (file_ref → + version + sha256).
    pinned: dict[str, Any]


def attachment_meta(
    attachment: OutboundAttachment, *, source: str, **extra: Any
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "filename": attachment.filename,
        "mime_type": attachment.mime_type,
        "size_bytes": len(attachment.content),
        "sha256": sha256_hex(attachment.content),
        "source": source,
    }
    for key, value in extra.items():
        if value is not None:
            meta[key] = value
    return meta


def chip_summary(meta: Mapping[str, Any]) -> dict[str, Any]:
    """The public chip shape (events, previews): identity + size, never bytes."""
    summary: dict[str, Any] = {
        "filename": str(meta.get("filename") or "attachment"),
        "mime_type": str(meta.get("mime_type") or "application/octet-stream"),
        "size_bytes": int(meta.get("size_bytes") or 0),
    }
    for key in ("sha256", *_DETAIL_KEYS, "id"):
        if meta.get(key) is not None:
            summary[key] = meta[key]
    return summary


# ---------------------------------------------------------------------------
# Stored draft attachments
# ---------------------------------------------------------------------------


def new_attachment_id() -> str:
    return f"att_{secrets.token_hex(6)}"


def draft_attachment_id(item: Mapping[str, Any], index: int) -> str:
    """The stable id of a stored draft attachment. Items written before ids existed get a
    deterministic one derived from their identity, persisted the next time the draft saves."""
    stored = item.get("id")
    if isinstance(stored, str) and stored:
        return stored
    seed = f"{item.get('filename', '')}\0{item.get('content_base64', '')}\0{index}"
    return f"att_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"


def serialize_draft_attachment(
    attachment: OutboundAttachment, meta: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """A stored draft item: the exact bytes to send plus identity metadata."""
    meta = meta or {}
    item: dict[str, Any] = {
        "id": str(meta.get("id") or new_attachment_id()),
        "filename": attachment.filename,
        "mime_type": attachment.mime_type,
        "size_bytes": len(attachment.content),
        "sha256": sha256_hex(attachment.content),
        "content_base64": base64.b64encode(attachment.content).decode("ascii"),
    }
    for key in _DETAIL_KEYS:
        if meta.get(key) is not None:
            item[key] = meta[key]
    return item


def _draft_items(content_or_items: Any) -> list[Any]:
    if isinstance(content_or_items, Mapping):
        items = content_or_items.get("attachments") or []
    else:
        items = content_or_items or []
    return list(items) if isinstance(items, list) else []


def decode_draft_attachment(item: Mapping[str, Any]) -> OutboundAttachment:
    """Rebuild the exact bytes of a stored draft attachment. A missing or corrupt payload
    raises — a draft never goes out silently missing a file the reviewer saw."""
    filename = str(item.get("filename") or "attachment")
    raw = item.get("content_base64")
    if raw is None:
        raise ToolValidationError(f"draft attachment {filename!r} has no stored content; nothing was sent")
    try:
        data = _strict_b64decode(str(raw))
    except (binascii.Error, ValueError) as exc:
        raise ToolValidationError(f"draft attachment {filename!r} is corrupt (invalid base64); nothing was sent") from exc
    return OutboundAttachment(
        filename=filename,
        mime_type=str(item.get("mime_type") or "application/octet-stream"),
        content=data,
    )


def outbound_attachments_from_draft(content_or_items: Any) -> list[OutboundAttachment]:
    return [decode_draft_attachment(item) for item in _draft_items(content_or_items) if isinstance(item, Mapping)]


def draft_attachment_details(content_or_items: Any) -> list[dict[str, Any]]:
    """Chip metadata (no bytes) for a draft's stored attachments, in order."""
    details: list[dict[str, Any]] = []
    for index, item in enumerate(_draft_items(content_or_items)):
        if not isinstance(item, Mapping):
            continue
        size = item.get("size_bytes")
        digest = item.get("sha256")
        if not isinstance(size, int) or not isinstance(digest, str) or not digest:
            try:
                data = _strict_b64decode(str(item.get("content_base64") or ""))
            except (binascii.Error, ValueError):
                data = b""
            size = size if isinstance(size, int) else len(data)
            digest = digest if isinstance(digest, str) and digest else sha256_hex(data)
        detail: dict[str, Any] = {
            "id": draft_attachment_id(item, index),
            "filename": str(item.get("filename") or "attachment"),
            "mime_type": str(item.get("mime_type") or "application/octet-stream"),
            "size_bytes": size,
            "sha256": digest,
        }
        for key in _DETAIL_KEYS:
            if item.get(key) is not None:
                detail[key] = item[key]
        details.append(detail)
    return details


def keep_draft_attachment(stored: Any, attachment_id: str) -> dict[str, Any]:
    """The stored item with ``attachment_id`` (its id persisted), for a full-set update that
    keeps it. Unknown ids raise: the caller asked to keep a file the draft doesn't have."""
    for index, item in enumerate(_draft_items(stored)):
        if isinstance(item, Mapping) and draft_attachment_id(item, index) == attachment_id:
            return {**dict(item), "id": attachment_id}
    raise ToolValidationError(f"the draft has no attachment with id {attachment_id!r}")
