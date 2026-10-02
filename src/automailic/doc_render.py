"""Document renderers for attachment text extraction (Domain 06).

Pure functions that turn business-document bytes into model-friendly text:
PDF (pypdf), XLSX (openpyxl), DOCX (python-docx), and optional OCR (pytesseract).
Kept separate from ``attachment_tools`` so they are unit-testable without a
mailbox/driver and so the heavy imports stay lazy.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class PdfText:
    pages: list[str]
    total_pages: int
    encrypted: bool = False
    locked: bool = False  # encrypted AND we couldn't decrypt with an empty password

    @property
    def is_scanned(self) -> bool:
        """No extractable text on any page → image-only (scanned); route to OCR."""
        return self.total_pages > 0 and not any(page.strip() for page in self.pages)


def extract_pdf_text(payload: bytes) -> PdfText:
    """Extract per-page text from a PDF. Never raises — failures map to flags."""
    from pypdf import PdfReader  # noqa: PLC0415

    # pypdf parses lazily, so is_encrypted / .pages can raise well after open();
    # keep the whole read defensive — a malformed PDF maps to total_pages=0.
    try:
        reader = PdfReader(io.BytesIO(payload))
        encrypted = bool(reader.is_encrypted)
        if encrypted:
            # Many PDFs are "encrypted" only with an empty owner password.
            try:
                if not reader.decrypt(""):
                    return PdfText(pages=[], total_pages=0, encrypted=True, locked=True)
            except Exception:
                return PdfText(pages=[], total_pages=0, encrypted=True, locked=True)
        pages: list[str] = []
        for page in reader.pages:
            try:
                pages.append(page.extract_text() or "")
            except Exception:
                pages.append("")
    except Exception:
        logger.warning("pypdf could not read PDF attachment", exc_info=True)
        return PdfText(pages=[], total_pages=0)
    return PdfText(pages=pages, total_pages=len(pages), encrypted=encrypted)


def _cell(value: object) -> str:
    if value is None:
        return ""
    return str(value).replace("\n", " ").replace("|", "\\|").strip()


def render_xlsx(payload: bytes, *, max_rows: int = 100, max_cols: int = 30) -> str:
    """Render an .xlsx workbook to Markdown: an index plus a capped table per sheet."""
    from openpyxl import load_workbook  # noqa: PLC0415

    workbook = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
    sheet_names = workbook.sheetnames
    sections: list[str] = [
        "# Workbook",
        "",
        "Sheets: " + ", ".join(sheet_names),
        "",
    ]
    for name in sheet_names:
        sheet = workbook[name]
        sections.append(f"## {name}")
        rows: list[list[str]] = []
        row_count = 0
        truncated_rows = False
        truncated_cols = False
        for row in sheet.iter_rows(values_only=True):
            if row_count >= max_rows:
                truncated_rows = True
                break
            cells = [_cell(value) for value in row[:max_cols]]
            if len(row) > max_cols:
                truncated_cols = True
            if any(cell for cell in cells):  # skip wholly empty rows
                rows.append(cells)
            row_count += 1
        sections.append(_rows_to_markdown(rows) if rows else "_(empty)_")
        notes = []
        if truncated_rows:
            notes.append(f"rows capped at {max_rows}")
        if truncated_cols:
            notes.append(f"columns capped at {max_cols}")
        if notes:
            sections.append(f"_({'; '.join(notes)})_")
        sections.append("")
    workbook.close()
    return "\n".join(sections).strip()


def _rows_to_markdown(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    header = rows[0] + [""] * (width - len(rows[0]))
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in range(width)) + " |"]
    for row in rows[1:]:
        padded = row + [""] * (width - len(row))
        lines.append("| " + " | ".join(padded) + " |")
    return "\n".join(lines)


def render_docx(payload: bytes) -> str:
    """Render a .docx to Markdown, preserving headings, lists, and tables in order."""
    from docx import Document  # noqa: PLC0415
    from docx.oxml.ns import qn  # noqa: PLC0415
    from docx.table import Table  # noqa: PLC0415
    from docx.text.paragraph import Paragraph  # noqa: PLC0415

    document = Document(io.BytesIO(payload))
    lines: list[str] = []
    body = document.element.body
    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            lines.append(_paragraph_markdown(Paragraph(child, document)))
        elif child.tag == qn("w:tbl"):
            table_rows = [[_cell(c.text) for c in row.cells] for row in Table(child, document).rows]
            lines.append(_rows_to_markdown(table_rows))
            lines.append("")
    return "\n".join(line for line in lines if line is not None).strip()


def _paragraph_markdown(paragraph: object) -> str:
    text = paragraph.text.strip()  # type: ignore[attr-defined]
    if not text:
        return ""
    style = (getattr(paragraph, "style", None).name or "").lower() if getattr(paragraph, "style", None) else ""
    if style.startswith("heading"):
        digits = "".join(ch for ch in style if ch.isdigit())
        level = int(digits) if digits else 1
        return f"{'#' * min(level, 6)} {text}"
    if "list" in style:
        return f"- {text}"
    return text


def ocr_image(payload: bytes) -> str | None:
    """OCR image bytes → text, or ``None`` when pytesseract/Tesseract is unavailable."""
    try:
        import pytesseract  # noqa: PLC0415
        from PIL import Image  # noqa: PLC0415
    except ImportError:
        return None
    try:
        return pytesseract.image_to_string(Image.open(io.BytesIO(payload)))
    except Exception:
        # TesseractNotFoundError (binary missing) or a decode error.
        logger.info("OCR unavailable or failed", exc_info=True)
        return None
