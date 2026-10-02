from __future__ import annotations

import io

import pytest

from automailic.doc_render import extract_pdf_text, ocr_image, render_docx, render_xlsx


def _make_text_pdf(text: str = "Hello PDF") -> bytes:
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
    ]
    stream = b"BT /F1 24 Tf 72 720 Td (" + text.encode() + b") Tj ET"
    objs.append(b"<</Length " + str(len(stream)).encode() + b">>stream\n" + stream + b"\nendstream")
    objs.append(b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>")
    pdf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for idx, body in enumerate(objs, start=1):
        offsets.append(len(pdf))
        pdf += str(idx).encode() + b" 0 obj" + body + b"endobj\n"
    xref_pos = len(pdf)
    pdf += b"xref\n0 " + str(len(objs) + 1).encode() + b"\n0000000000 65535 f \n"
    for off in offsets:
        pdf += ("%010d 00000 n \n" % off).encode()
    pdf += b"trailer<</Size " + str(len(objs) + 1).encode() + b"/Root 1 0 R>>\nstartxref\n"
    pdf += str(xref_pos).encode() + b"\n%%EOF"
    return bytes(pdf)


def _make_scanned_pdf() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (60, 60), "white").save(buf, format="PDF")
    return buf.getvalue()


def _make_xlsx() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(["Name", "Amount"])
    ws.append(["Acme", 100])
    ws.append(["Beta", 200])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_docx() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading("Invoice", level=1)
    doc.add_paragraph("Total due: $300")
    table = doc.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Item"
    table.rows[0].cells[1].text = "Qty"
    table.rows[1].cells[0].text = "Widget"
    table.rows[1].cells[1].text = "3"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_extract_pdf_text_returns_content() -> None:
    result = extract_pdf_text(_make_text_pdf("Hello PDF"))
    assert result.total_pages == 1
    assert "Hello PDF" in result.pages[0]
    assert result.is_scanned is False
    assert result.encrypted is False


def test_extract_pdf_text_detects_scanned() -> None:
    result = extract_pdf_text(_make_scanned_pdf())
    assert result.total_pages >= 1
    assert result.is_scanned is True


def test_extract_pdf_text_handles_garbage() -> None:
    result = extract_pdf_text(b"not a pdf at all")
    assert result.total_pages == 0


def test_render_xlsx_emits_index_and_table() -> None:
    md = render_xlsx(_make_xlsx())
    assert "Sheets: Data" in md
    assert "## Data" in md
    assert "| Name | Amount |" in md
    assert "| Acme | 100 |" in md


def test_render_xlsx_caps_large_sheets() -> None:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    for i in range(500):
        ws.append([f"r{i}", i])
    buf = io.BytesIO()
    wb.save(buf)
    md = render_xlsx(buf.getvalue(), max_rows=10)
    assert "rows capped at 10" in md


def test_render_docx_preserves_heading_and_table() -> None:
    md = render_docx(_make_docx())
    assert "# Invoice" in md
    assert "Total due: $300" in md
    assert "| Item | Qty |" in md
    assert "| Widget | 3 |" in md


def test_ocr_image_returns_none_when_unavailable() -> None:
    # Tesseract is not installed in CI; ocr_image must degrade to None, not raise.
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(buf, format="PNG")
    result = ocr_image(buf.getvalue())
    assert result is None or isinstance(result, str)
