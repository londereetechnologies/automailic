"""Phase 4 attachment tools built on top of mailbox-backed drivers."""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from automailic.doc_render import extract_pdf_text, ocr_image, render_docx, render_xlsx
from automailic.domain import Mailbox, MessageRecord
from automailic.drivers.manager import AsyncPersistedMailboxDriverManager
from automailic.email import AsyncEmailDriver, AttachmentDescriptor, EmailNotFoundError
from automailic.message_ids import min_collision_free_length, resolve_agent_message_id
from automailic.persistence.base import AsyncPersistenceDriver
from automailic.tool_framework import (
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
    ToolValidationError,
)
from automailic.tool_schema import ToolInput

# ---------------------------------------------------------------------------
# Image + PDF MIME constants
# ---------------------------------------------------------------------------

# MIME types that Pillow can open as images.
_PILLOW_IMAGE_MIME_TYPES = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/bmp", "image/tiff",
    "image/webp", "image/x-tiff", "image/x-bmp",
})
# MIME types we can extract text from directly.
_TEXT_EXTRACTABLE_MIME_PREFIXES = ("text/",)
_TEXT_EXTRACTABLE_MIME_TYPES = frozenset({
    "application/json", "application/xml", "application/yaml",
    "application/x-yaml", "application/csv",
})

_PAGES_PATTERN = re.compile(r"^(\d+)(?:-(\d+))?$")

TEXT_LIKE_MIME_PREFIXES = ("text/",)
PREVIEWABLE_MIME_PREFIXES = {
    "application/json",
    "application/xml",
    "application/yaml",
    "application/x-yaml",
}
CSV_MIME_TYPES = {"text/csv", "application/csv", "text/tab-separated-values"}
JSON_MIME_TYPES = {"application/json", "text/json"}
XML_MIME_TYPES = {"application/xml", "text/xml"}
CODE_EXTENSIONS = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".json",
    ".md",
    ".txt",
    ".sql",
    ".yaml",
    ".yml",
    ".xml",
    ".csv",
    ".log",
}


logger = logging.getLogger(__name__)

# Office MIME types (T06.2/T06.3).
_XLSX_MIME_TYPES = frozenset({
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
})
_DOCX_MIME_TYPES = frozenset({
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/msword",
})


def _spreadsheet_manifest_text(payload: bytes, filename: str, mime_type: str) -> str:
    """A compact, shape-only manifest of a spreadsheet (Domain 11, T11.6).

    Reuses the parse + table detection from ``spreadsheet_tools`` (imported lazily to avoid the
    ``vfs`` ↔ ``attachment_tools`` import cycle). Reports sheet shapes and each detected table's
    columns/types — never the data rows — and points the agent at the sheet.* query tools.
    """
    from automailic.spreadsheet_tools import parse_workbook  # noqa: PLC0415 (lazy: breaks import cycle)

    workbook = parse_workbook(filename, filename, mime_type, payload)
    lines: list[str] = [
        f"# Spreadsheet: {filename}",
        "",
        (
            f"{len(workbook.sheets)} sheet(s). This is a shape-only MANIFEST, not the data. Read "
            "or query it without loading the whole grid using the spreadsheet tools: sheet.open "
            "(this manifest), sheet.profile (a table's columns/types), sheet.query "
            "(filter/sort/aggregate — answer questions server-side), sheet.peek (a bounded cell "
            "window), and sheet.find (grep). Pass full=true to attachment.view for a raw dump."
        ),
        "",
    ]
    for sheet in workbook.sheets:
        used = sheet.used_range() or "(empty)"
        lines.append(
            f"## {sheet.name} — {used}, {sheet.non_empty_cells()} non-empty cells, "
            f"{len(sheet.regions)} table(s)"
        )
        if sheet.truncated:
            lines.append("_(large sheet — parsed up to the cell ceiling)_")
        for region in sheet.regions:
            cols = ", ".join(f"{c.header or c.column} ({c.dtype})" for c in region.columns)
            lines.append(f"- table {region.region_id} [{region.a1_range}], {region.row_count} rows: {cols}")
        lines.append("")
    return "\n".join(lines).strip()



def _handle(record) -> str:
    """The LLM-safe handle for a message: the short deterministic hash, never the RFC id."""
    from automailic.message_ids import agent_message_id

    return record.agent_message_id or agent_message_id(record.message_id)

class AttachmentToolService:
    def __init__(
        self,
        persistence: AsyncPersistenceDriver,
        driver_manager: AsyncPersistedMailboxDriverManager,
        *,
        ocr_enabled: bool | None = None,
    ) -> None:
        self._persistence = persistence
        self._driver_manager = driver_manager
        # OCR is opt-in (heavy dep + Tesseract binary). Defaults from the
        # AUTOMAILIC_OCR_ENABLED env var when not set explicitly (T06.4).
        if ocr_enabled is None:
            ocr_enabled = os.getenv("AUTOMAILIC_OCR_ENABLED", "").lower() in {"1", "true", "yes"}
        self._ocr_enabled = ocr_enabled

    async def attachment_list(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        attachments = await driver.list_attachments(mailbox.id, provider_message_id)
        return {
            "agent_message_id": _handle(message_record),
            "attachments": [self._descriptor_to_dict(descriptor) for descriptor in attachments],
        }

    async def attachment_get_content(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        _, mailbox, driver, provider_message_id, descriptor = await self._resolve_attachment(args, context)
        output_format = str(args.get("output_format", "text"))
        content = self._extract_attachment_content(
            await driver.get_attachment(mailbox.id, provider_message_id, descriptor.id),
            descriptor,
            output_format=output_format,
        )
        return {
            "attachment_id": descriptor.id,
            "filename": descriptor.filename,
            "mime_type": descriptor.mime_type,
            "output_format": output_format,
            **content,
        }

    async def attachment_preview(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        preview_characters = int(args.get("max_characters", 500))
        if preview_characters <= 0:
            raise ToolValidationError("max_characters must be positive")
        content = await self.attachment_get_content({**args, "output_format": "text"}, context)
        preview_source = content.get("content")
        if isinstance(preview_source, str):
            preview = preview_source[:preview_characters]
            truncated = len(preview_source) > preview_characters
        else:
            serialized = json.dumps(preview_source, indent=2, sort_keys=True)
            preview = serialized[:preview_characters]
            truncated = len(serialized) > preview_characters
        return {
            "attachment_id": content["attachment_id"],
            "filename": content["filename"],
            "mime_type": content["mime_type"],
            "preview": preview,
            "truncated": truncated,
        }

    async def attachment_view(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        """View an attachment in image or text mode with page-slice support.

        Output is templated to name the file and report page context.

        Parameters
        ----------
        agent_message_id / message_id:
            The message that holds the attachment.
        attachment_id:
            The attachment to view (from attachment.list).
        mode:
            ``"image"`` — render pages to base64 PNG via Pillow (vision).
            ``"text"`` — extract text from the file (default).
        pages:
            Page slice to view, e.g. ``"1"``, ``"2-4"``.  1-based.  Only
            meaningful for multi-page formats (TIFF, PDF).  Defaults to page 1.

        Format support:
        - Pillow-supported images (PNG/JPEG/GIF/BMP/TIFF/WEBP) in both modes; text
          mode OCRs them when OCR is enabled.
        - Plain-text files in text mode.
        - PDF: text mode extracts embedded text (pypdf); scanned PDFs route to OCR
          when enabled. Image mode requires Ghostscript.
        - XLSX (openpyxl) and DOCX (python-docx) render to Markdown text.
        """
        _, mailbox, driver, provider_message_id, descriptor = await self._resolve_attachment(args, context)
        mode = str(args.get("mode", "text"))
        if mode not in {"image", "text"}:
            raise ToolValidationError("mode must be 'image' or 'text'")
        pages_arg = args.get("pages")
        payload = await driver.get_attachment(mailbox.id, provider_message_id, descriptor.id)

        mime_type = descriptor.mime_type.lower()
        filename = descriptor.filename
        ext = Path(filename).suffix.lower()

        # Detect whether this is an image Pillow can handle.
        is_pillow_image = mime_type in _PILLOW_IMAGE_MIME_TYPES or ext in {
            ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".tif", ".webp",
        }
        is_pdf = mime_type == "application/pdf" or ext == ".pdf"
        is_xlsx = mime_type in _XLSX_MIME_TYPES or ext in {".xlsx", ".xlsm"}
        is_docx = mime_type in _DOCX_MIME_TYPES or ext == ".docx"
        is_text = (
            mime_type.startswith(_TEXT_EXTRACTABLE_MIME_PREFIXES)
            or mime_type in _TEXT_EXTRACTABLE_MIME_TYPES
            or ext in {".txt", ".csv", ".json", ".xml", ".yaml", ".yml", ".log", ".md"}
        )

        if is_pillow_image:
            return self._view_pillow_image(payload, descriptor, mode=mode, pages_arg=pages_arg)
        if is_pdf:
            return self._view_pdf(payload, descriptor, mode=mode, pages_arg=pages_arg)
        if is_xlsx:
            return self._view_spreadsheet(payload, descriptor, full=bool(args.get("full")))
        if is_docx:
            return self._view_office(payload, descriptor, kind="docx")
        if is_text:
            return self._view_text(payload, descriptor, pages_arg=pages_arg)

        # Unsupported format.
        return {
            "filename": filename,
            "mime_type": descriptor.mime_type,
            "mode": mode,
            "supported": False,
            "content": None,
            "note": (
                f"Attachment '{filename}' ({descriptor.mime_type}) is not a supported format.  "
                "Supported: images (PNG/JPEG/TIFF/GIF/BMP/WEBP), PDF, XLSX, DOCX, and plain text."
            ),
        }

    # ------------------------------------------------------------------
    # attachment_view helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_pages(pages_arg: Any, total_pages: int) -> tuple[int, int]:
        """Return (first, last) 1-based page indices from a pages string.

        Raises ToolValidationError if the slice is invalid or out of range.
        """
        if pages_arg is None:
            return 1, min(1, total_pages)
        pages_str = str(pages_arg).strip()
        match = _PAGES_PATTERN.match(pages_str)
        if not match:
            raise ToolValidationError(
                f"pages must be a page number ('1') or range ('2-4'), got {pages_str!r}"
            )
        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) else first
        if first < 1 or last < first:
            raise ToolValidationError(f"invalid page range: {pages_str!r}")
        if total_pages > 0 and last > total_pages:
            raise ToolValidationError(
                f"page range {pages_str!r} exceeds total page count ({total_pages})"
            )
        return first, last

    def _view_pillow_image(
        self,
        payload: bytes,
        descriptor: AttachmentDescriptor,
        *,
        mode: str,
        pages_arg: Any,
    ) -> dict[str, Any]:
        try:
            from PIL import Image  # noqa: PLC0415
        except ImportError:
            return {
                "filename": descriptor.filename,
                "mime_type": descriptor.mime_type,
                "mode": mode,
                "supported": False,
                "content": None,
                "note": "Pillow is not installed; image rendering unavailable.",
            }

        img = Image.open(io.BytesIO(payload))
        # For TIFF and GIF, count frames as pages.
        try:
            total_pages = getattr(img, "n_frames", 1)
        except Exception:
            total_pages = 1

        first, last = self._parse_pages(pages_arg, total_pages)
        results: list[dict[str, Any]] = []
        for page_num in range(first, last + 1):
            try:
                img.seek(page_num - 1)
            except EOFError:
                break
            frame = img.copy().convert("RGB")
            if mode == "image":
                buf = io.BytesIO()
                frame.save(buf, format="PNG")
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                results.append({
                    "page": page_num,
                    "width": frame.width,
                    "height": frame.height,
                    "data_url": f"data:image/png;base64,{b64}",
                })
            else:
                # text mode: OCR the frame when enabled (T06.4), else dimensions + note.
                ocr_text: str | None = None
                if self._ocr_enabled:
                    buf = io.BytesIO()
                    frame.save(buf, format="PNG")
                    ocr_text = ocr_image(buf.getvalue())
                results.append({
                    "page": page_num,
                    "width": frame.width,
                    "height": frame.height,
                    "text": (ocr_text or "").strip() or None,
                    "note": None
                    if ocr_text and ocr_text.strip()
                    else (
                        "OCR produced no text for this image."
                        if self._ocr_enabled
                        else "Text extraction from images requires OCR (install the 'ocr' extra + Tesseract)."
                    ),
                })

        return {
            "filename": descriptor.filename,
            "mime_type": descriptor.mime_type,
            "mode": mode,
            "total_pages": total_pages,
            "pages_shown": [first, last],
            "supported": True,
            "pages": results,
        }

    def _view_pdf(
        self,
        payload: bytes,
        descriptor: AttachmentDescriptor,
        *,
        mode: str,
        pages_arg: Any,
    ) -> dict[str, Any]:
        if mode == "image":
            # Pillow PDF open requires Ghostscript on PATH. T06.5: log failures
            # rather than swallowing them, then fall back to a clear note.
            try:
                from PIL import Image  # noqa: PLC0415

                Image.open(io.BytesIO(payload))  # probe; raises if Ghostscript absent
                return self._view_pillow_image(payload, descriptor, mode=mode, pages_arg=pages_arg)
            except Exception:
                logger.info(
                    "PDF image render unavailable for %s (Pillow/Ghostscript); using text fallback",
                    descriptor.filename,
                    exc_info=True,
                )
            total_pages = extract_pdf_text(payload).total_pages
            return {
                "filename": descriptor.filename,
                "mime_type": descriptor.mime_type,
                "mode": mode,
                "total_pages": total_pages,
                "supported": False,
                "content": None,
                "note": (
                    "PDF image rendering requires Ghostscript on PATH. "
                    f"Total pages: {total_pages}. Use mode='text' for extracted text."
                ),
            }

        # T06.1: real text extraction via pypdf.
        extracted = extract_pdf_text(payload)
        total_pages = extracted.total_pages
        if extracted.locked:
            return self._pdf_unreadable(descriptor, "the PDF is encrypted and could not be opened.")
        if total_pages == 0:
            return self._pdf_unreadable(descriptor, "the PDF could not be parsed.")
        first, last = self._parse_pages(pages_arg, total_pages)
        page_texts = extracted.pages[first - 1 : last]
        content = "\n\n".join(text for text in page_texts if text.strip())

        if not content.strip():
            # T06.4: no embedded text → image-only (scanned). OCR when enabled.
            if extracted.is_scanned and self._ocr_enabled:
                ocr_text = self._ocr_pdf_pages(payload)
                if ocr_text:
                    content = ocr_text
            if not content.strip():
                note = (
                    "This PDF has no embedded text (it appears scanned). "
                    + (
                        "OCR ran but produced no text."
                        if self._ocr_enabled
                        else "Enable OCR (install the 'ocr' extra + Tesseract) to read scanned PDFs."
                    )
                )
                return {
                    "filename": descriptor.filename,
                    "mime_type": descriptor.mime_type,
                    "mode": "text",
                    "total_pages": total_pages,
                    "pages_shown": [first, last],
                    "supported": True,
                    "scanned": True,
                    "content": None,
                    "note": note,
                }

        return {
            "filename": descriptor.filename,
            "mime_type": descriptor.mime_type,
            "mode": "text",
            "total_pages": total_pages,
            "pages_shown": [first, last],
            "supported": True,
            "content": content,
        }

    def _pdf_unreadable(self, descriptor: AttachmentDescriptor, reason: str) -> dict[str, Any]:
        return {
            "filename": descriptor.filename,
            "mime_type": descriptor.mime_type,
            "mode": "text",
            "total_pages": 0,
            "supported": False,
            "content": None,
            "note": f"Could not extract text: {reason}",
        }

    def _ocr_pdf_pages(self, payload: bytes) -> str | None:
        """OCR a scanned PDF by rasterizing via Pillow (needs Ghostscript), then OCR."""
        try:
            from PIL import Image  # noqa: PLC0415

            image = Image.open(io.BytesIO(payload))
        except Exception:
            logger.info("Cannot rasterize PDF for OCR (Ghostscript missing?)", exc_info=True)
            return None
        texts: list[str] = []
        page = 0
        while True:
            try:
                image.seek(page)
            except EOFError:
                break
            buf = io.BytesIO()
            image.copy().convert("RGB").save(buf, format="PNG")
            page_text = ocr_image(buf.getvalue())
            if page_text:
                texts.append(page_text)
            page += 1
        return "\n\n".join(texts) if texts else None

    def _view_office(
        self, payload: bytes, descriptor: AttachmentDescriptor, *, kind: str
    ) -> dict[str, Any]:
        """Render an .xlsx (T06.2) or .docx (T06.3) attachment to Markdown text."""
        try:
            content = render_xlsx(payload) if kind == "xlsx" else render_docx(payload)
        except Exception:
            logger.warning("Failed to render %s attachment %s", kind, descriptor.filename, exc_info=True)
            return {
                "filename": descriptor.filename,
                "mime_type": descriptor.mime_type,
                "mode": "text",
                "supported": False,
                "content": None,
                "note": f"Could not render {kind.upper()} attachment '{descriptor.filename}'.",
            }
        return {
            "filename": descriptor.filename,
            "mime_type": descriptor.mime_type,
            "mode": "text",
            "format": "markdown",
            "supported": True,
            "content": content,
        }

    def _view_spreadsheet(
        self, payload: bytes, descriptor: AttachmentDescriptor, *, full: bool
    ) -> dict[str, Any]:
        """View a spreadsheet attachment (Domain 11, T11.6).

        Default is a shape-only MANIFEST — sheet shapes + detected-table columns/types — so the
        whole grid never floods context; the agent reads/queries it with the sheet.* tools. The
        old full-grid Markdown dump (``render_xlsx``) is kept as an explicit ``full=true`` fallback.
        """
        if not full:
            try:
                content = _spreadsheet_manifest_text(payload, descriptor.filename, descriptor.mime_type)
            except Exception:
                logger.warning("xlsx manifest failed; falling back to dump", exc_info=True)
            else:
                return {
                    "filename": descriptor.filename,
                    "mime_type": descriptor.mime_type,
                    "mode": "text",
                    "format": "markdown",
                    "representation": "manifest",
                    "supported": True,
                    "content": content,
                }
        return self._view_office(payload, descriptor, kind="xlsx")

    def _view_text(
        self,
        payload: bytes,
        descriptor: AttachmentDescriptor,
        *,
        pages_arg: Any,
    ) -> dict[str, Any]:
        text = payload.decode("utf-8", errors="replace")
        # Treat each 200-line block as a "page" for paging purposes.
        lines = text.splitlines()
        page_size = 200
        total_pages = max(1, (len(lines) + page_size - 1) // page_size) if lines else 1

        first, last = self._parse_pages(pages_arg, total_pages)
        start_line = (first - 1) * page_size
        end_line = last * page_size
        sliced = "\n".join(lines[start_line:end_line])
        return {
            "filename": descriptor.filename,
            "mime_type": descriptor.mime_type,
            "mode": "text",
            "total_pages": total_pages,
            "pages_shown": [first, last],
            "supported": True,
            "content": sliced,
        }

    async def _resolve_message(
        self,
        args: dict[str, Any],
        context: ToolExecutionContext,
    ) -> tuple[MessageRecord, Mailbox, AsyncEmailDriver, str]:
        """Resolve a message from args; accepts agent_message_id or full message_id."""
        raw_agent_id = args.get("agent_message_id")
        raw_message_id = args.get("message_id")

        if raw_agent_id is not None:
            if not isinstance(raw_agent_id, str) or not raw_agent_id:
                raise ToolValidationError("agent_message_id must be a non-empty string")
            all_records = await self._persistence.list_messages_by_conversation(
                context.tenant_id, context.conversation_id
            )
            all_message_ids = [r.message_id for r in all_records]
            length = min_collision_free_length(all_message_ids)
            canonical_id = resolve_agent_message_id(all_message_ids, raw_agent_id, length=length)
            if canonical_id is None:
                raise ToolValidationError(
                    f"no message with agent_message_id {raw_agent_id!r} found in this conversation"
                )
            message_record = next(r for r in all_records if r.message_id == canonical_id)
            if message_record.conversation_id != context.conversation_id:
                raise ToolValidationError("message is not part of the current conversation")
        else:
            if not isinstance(raw_message_id, str) or not raw_message_id:
                raise ToolValidationError("agent_message_id (or message_id) is required")
            message_record = await self._persistence.get_message(context.tenant_id, raw_message_id)
            if message_record.conversation_id != context.conversation_id:
                raise ToolValidationError("message is not part of the current conversation")

        mailbox = await self._persistence.get_mailbox(context.tenant_id, message_record.mailbox_id)
        provider_ref = message_record.provider_refs[0] if message_record.provider_refs else None
        if provider_ref is None:
            raise EmailNotFoundError(f"message {message_record.message_id!r} has no provider reference")
        driver = await self._driver_manager.get_driver(context.tenant_id, mailbox.id)
        return message_record, mailbox, driver, provider_ref.provider_message_id

    async def _resolve_attachment(
        self,
        args: dict[str, Any],
        context: ToolExecutionContext,
    ) -> tuple[MessageRecord, Mailbox, AsyncEmailDriver, str, AttachmentDescriptor]:
        message_record, mailbox, driver, provider_message_id = await self._resolve_message(args, context)
        attachment_id = args.get("attachment_id")
        if not isinstance(attachment_id, str) or not attachment_id:
            raise ToolValidationError("attachment_id is required")
        descriptors = await driver.list_attachments(mailbox.id, provider_message_id)
        descriptor = next((item for item in descriptors if item.id == attachment_id), None)
        if descriptor is None:
            raise EmailNotFoundError(f"attachment {attachment_id!r} was not found")
        return message_record, mailbox, driver, provider_message_id, descriptor

    def _descriptor_to_dict(self, descriptor: AttachmentDescriptor) -> dict[str, Any]:
        return {
            "attachment_id": descriptor.id,
            "filename": descriptor.filename,
            "mime_type": descriptor.mime_type,
            "size_bytes": descriptor.size_bytes,
            "disposition": descriptor.disposition,
            "content_id": None,
            "preview_available": self._preview_available(descriptor),
        }

    def _preview_available(self, descriptor: AttachmentDescriptor) -> bool:
        extension = Path(descriptor.filename).suffix.lower()
        if descriptor.mime_type.startswith(TEXT_LIKE_MIME_PREFIXES):
            return True
        if descriptor.mime_type in PREVIEWABLE_MIME_PREFIXES | CSV_MIME_TYPES | JSON_MIME_TYPES | XML_MIME_TYPES:
            return True
        return extension in CODE_EXTENSIONS

    def _extract_attachment_content(
        self,
        payload: bytes,
        descriptor: AttachmentDescriptor,
        *,
        output_format: str,
    ) -> dict[str, Any]:
        mime_type = descriptor.mime_type.lower()
        extension = Path(descriptor.filename).suffix.lower()
        if output_format == "raw_bytes":
            return {
                "content": base64.b64encode(payload).decode("ascii"),
                "encoding": "base64",
                "structured": False,
            }

        if mime_type in JSON_MIME_TYPES or extension == ".json":
            return self._extract_json(payload, output_format)
        if mime_type in CSV_MIME_TYPES or extension in {".csv", ".tsv"}:
            delimiter = "\t" if mime_type == "text/tab-separated-values" or extension == ".tsv" else ","
            return self._extract_csv(payload, output_format, delimiter=delimiter)
        if mime_type in XML_MIME_TYPES or extension in {".xml", ".html", ".htm"}:
            text = payload.decode("utf-8", errors="replace")
            return {
                "content": text,
                "structured": output_format == "structured_json",
                "structure": {"type": "xml_like", "length": len(text)} if output_format == "structured_json" else None,
            }
        if mime_type.startswith(TEXT_LIKE_MIME_PREFIXES) or extension in CODE_EXTENSIONS:
            text = payload.decode("utf-8", errors="replace")
            return {
                "content": text,
                "structured": False,
            }

        # Business document formats (Domain 06).
        if mime_type == "application/pdf" or extension == ".pdf":
            extracted = extract_pdf_text(payload)
            text = "\n\n".join(page for page in extracted.pages if page.strip())
            if text.strip():
                return {"content": text, "structured": False, "total_pages": extracted.total_pages}
        if mime_type in _XLSX_MIME_TYPES or extension in {".xlsx", ".xlsm"}:
            # Default to the shape-only manifest (Domain 11, T11.6) so the grid never floods
            # context; the sheet.* tools read/query the data. render_xlsx remains the fallback.
            try:
                return {
                    "content": _spreadsheet_manifest_text(payload, descriptor.filename, mime_type),
                    "structured": False,
                    "representation": "manifest",
                }
            except Exception:
                logger.warning("xlsx manifest failed in get_content; falling back to dump", exc_info=True)
            try:
                return {"content": render_xlsx(payload), "structured": False}
            except Exception:
                logger.warning("xlsx render failed in get_content", exc_info=True)
        if mime_type in _DOCX_MIME_TYPES or extension == ".docx":
            try:
                return {"content": render_docx(payload), "structured": False}
            except Exception:
                logger.warning("docx render failed in get_content", exc_info=True)

        snippet = payload[:256].hex()
        return {
            "content": snippet if output_format in {"text", "markdown"} else {"hex_preview": snippet},
            "structured": output_format == "structured_json",
            "unsupported": True,
        }

    def _extract_json(self, payload: bytes, output_format: str) -> dict[str, Any]:
        text = payload.decode("utf-8", errors="replace")
        parsed = json.loads(text)
        if output_format == "structured_json":
            return {"content": parsed, "structured": True}
        rendered = json.dumps(parsed, indent=2, sort_keys=True)
        return {"content": rendered, "structured": False}

    def _extract_csv(self, payload: bytes, output_format: str, *, delimiter: str) -> dict[str, Any]:
        text = payload.decode("utf-8", errors="replace")
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        if output_format == "structured_json":
            if rows:
                header = rows[0]
                records = [dict(zip(header, row, strict=False)) for row in rows[1:]]
            else:
                records = []
            return {"content": records, "structured": True}
        if output_format == "markdown":
            return {"content": self._csv_to_markdown(rows), "structured": False}
        return {"content": text, "structured": False}

    def _csv_to_markdown(self, rows: list[list[str]]) -> str:
        if not rows:
            return ""
        header = rows[0]
        divider = ["---" for _ in header]
        lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(divider) + " |"]
        for row in rows[1:]:
            padded = [*row, *([""] * max(0, len(header) - len(row)))]
            lines.append("| " + " | ".join(padded[: len(header)]) + " |")
        return "\n".join(lines)


class _AttachmentMessageRefMixin(ToolInput):
    """Shared agent_message_id / message_id fields for attachment-selecting tools."""

    agent_message_id: str | None = Field(
        default=None,
        description=(
            "Short agent-facing message id (8-hex prefix shown in the projected turn).  "
            "Preferred over message_id."
        ),
    )
    message_id: str | None = Field(
        default=None,
        description="Full canonical RFC 2822 message id (back-compat).  Prefer agent_message_id.",
    )


class AttachmentListInput(_AttachmentMessageRefMixin):
    pass


class AttachmentGetContentInput(_AttachmentMessageRefMixin):
    attachment_id: str = Field(description="The attachment ID from attachment.list.")
    output_format: Literal["text", "markdown", "structured_json", "raw_bytes"] | None = Field(
        default=None, description="Output format."
    )


class AttachmentPreviewInput(_AttachmentMessageRefMixin):
    attachment_id: str = Field(description="The attachment ID from attachment.list.")
    max_characters: int | None = Field(default=None, description="Maximum preview length in characters.")


class AttachmentViewInput(_AttachmentMessageRefMixin):
    attachment_id: str = Field(description="The attachment ID from attachment.list.")
    mode: Literal["image", "text"] | None = Field(
        default=None,
        description=(
            "'image' — render pages as base64 PNG via Pillow (for vision models).  "
            "'text' — extract text content (default).  "
            "Images and TIFF support both modes.  PDF supports text mode only in v1."
        ),
    )
    pages: str | None = Field(
        default=None,
        description=(
            "Page slice to view, e.g. '1', '2-4'.  1-based.  "
            "Only meaningful for multi-page formats (TIFF, PDF).  Defaults to page 1."
        ),
    )
    full: bool | None = Field(
        default=None,
        description=(
            "Spreadsheets only.  By default a spreadsheet returns a shape-only MANIFEST "
            "(use the sheet.* tools to read/query it without flooding context).  Set full=true "
            "to force a raw table dump of the whole workbook instead."
        ),
    )


async def register_builtin_attachment_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    service: AttachmentToolService,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    definitions_and_executors: list[
        tuple[ToolDefinition, Callable[[dict[str, Any], ToolExecutionContext], Any], type[ToolInput]]
    ] = [
        (
            ToolDefinition(
                id="builtin_attachment_list",
                tenant_id=tenant_id,
                name="attachment.list",
                requires=["mailbox"],
                description="List attachments for a conversation message.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.attachment_list,
            AttachmentListInput,
        ),
        (
            ToolDefinition(
                id="builtin_attachment_get_content",
                tenant_id=tenant_id,
                name="attachment.get_content",
                requires=["mailbox"],
                description="Extract or return content for a message attachment.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.attachment_get_content,
            AttachmentGetContentInput,
        ),
        (
            ToolDefinition(
                id="builtin_attachment_preview",
                tenant_id=tenant_id,
                name="attachment.preview",
                requires=["mailbox"],
                description="Return a lightweight preview for a message attachment.",
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.attachment_preview,
            AttachmentPreviewInput,
        ),
        (
            ToolDefinition(
                id="builtin_attachment_view",
                tenant_id=tenant_id,
                name="attachment.view",
                requires=["mailbox"],
                description=(
                    "View an attachment in image or text mode with optional page slicing.  "
                    "Output is templated to name the file and report page context.  "
                    "Supports: Pillow images (PNG/JPEG/GIF/BMP/TIFF/WEBP), PDF (text stub in v1), "
                    "and plain-text formats.  "
                    "mode='image' renders pages as base64 PNG (vision).  "
                    "mode='text' extracts text; pages='2-4' selects a page range."
                ),
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
            ),
            service.attachment_view,
            AttachmentViewInput,
        ),
    ]

    registered: list[ToolDefinition] = []
    for definition, executor, input_model in definitions_and_executors:
        registered.append(
            await tool_registry.register_tool(definition, executor=executor, input_model=input_model, persist=persist)
        )
    return registered