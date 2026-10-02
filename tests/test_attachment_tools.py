"""Tests for attachment tools — attachment.view with page slicing + mode."""

from __future__ import annotations

import asyncio
import io

import pytest

from automailic.attachment_tools import AttachmentToolService, register_builtin_attachment_tools
from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox, Tenant, User
from automailic.drivers import PersistedMailboxDriverManager
from automailic.drivers.manager import ensure_async_driver_manager
from automailic.email import AttachmentDescriptor, CredentialBundle, DriverCapabilities, OutboundMessage, RawMessage
from automailic.email_tools import EmailToolService, register_builtin_email_tools
from automailic.message_ids import agent_message_id as compute_agent_message_id
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.tool_framework import ToolInvocationStatus, ToolRegistry


# ---------------------------------------------------------------------------
# Fake driver
# ---------------------------------------------------------------------------


class FakeEmailDriver:
    def __init__(self, mailbox_id: str, address: str) -> None:
        self.mailbox_id = mailbox_id
        self.address = address
        self.connected = False
        self.messages: dict[str, RawMessage] = {}
        self.attachment_bytes: dict[str, bytes] = {}

    def connect(self, credentials: CredentialBundle) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def reconnect(self) -> None:
        self.connected = True

    def list_mailboxes(self):
        return []

    def get_mailbox(self, mailbox_id: str):
        raise NotImplementedError

    def list_messages(self, mailbox_id, folder=None, page_cursor=None, page_size=50, sort="date_desc"):
        return []

    def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        return self.messages[provider_message_id]

    def get_message_body(self, mailbox_id, provider_message_id, format="html"):
        msg = self.get_message(mailbox_id, provider_message_id)
        return msg.html_body if format == "html" else msg.text_body

    def get_message_headers(self, mailbox_id, provider_message_id):
        return self.get_message(mailbox_id, provider_message_id).raw_headers

    def search_messages(self, mailbox_id, query, folder=None, page_cursor=None):
        return []

    def list_attachments(self, mailbox_id: str, provider_message_id: str):
        return self.get_message(mailbox_id, provider_message_id).attachments

    def get_attachment(self, mailbox_id: str, provider_message_id: str, attachment_id: str) -> bytes:
        return self.attachment_bytes[attachment_id]

    def send_message(self, mailbox_id, message):
        return "<sent@example.com>"

    def send_reply(self, mailbox_id, in_reply_to, message):
        return "<reply@example.com>"

    def create_draft(self, mailbox_id, message):
        return "draft-1"

    def update_draft(self, mailbox_id, draft_id, message):
        pass

    def delete_draft(self, mailbox_id, draft_id):
        pass

    def send_draft(self, mailbox_id, draft_id):
        return "<sent-draft@example.com>"

    def list_folders(self, mailbox_id):
        return ["INBOX"]

    def list_labels(self, mailbox_id):
        return []

    def set_flags(self, mailbox_id, provider_message_id, flags):
        pass

    def get_flags(self, mailbox_id, provider_message_id):
        return {}

    def move_message(self, mailbox_id, provider_message_id, target_folder):
        pass

    def archive_message(self, mailbox_id, provider_message_id):
        pass

    def delete_message(self, mailbox_id, provider_message_id, permanent=False):
        pass

    def add_labels(self, mailbox_id, provider_message_id, labels):
        pass

    def remove_labels(self, mailbox_id, provider_message_id, labels):
        pass

    def watch(self, mailbox_id, callback):
        return "watch"

    def poll(self, mailbox_id, since_state=None):
        return []

    def stop_watch(self, mailbox_id):
        return None

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(drafts=True, labels=True)


def make_raw_message(attachments: list[AttachmentDescriptor]) -> RawMessage:
    return RawMessage(
        provider_message_id="provider-msg-1",
        message_id="root@example.com",
        raw_headers={
            "Message-ID": "<root@example.com>",
            "From": "Alice <alice@example.com>",
            "To": "Ops <ops@example.com>",
            "Subject": "Test",
            "Date": "Mon, 01 Jun 2026 10:00:00 +0000",
        },
        text_body="Hello.",
        html_body="<p>Hello.</p>",
        attachments=attachments,
        flags={"read": False, "starred": False},
        folders=["INBOX"],
        labels=[],
    )


def seed_runtime(tmp_path, attachment_bytes_map: dict[str, bytes], attachments: list[AttachmentDescriptor]):
    """Create a minimal runtime with custom attachments."""
    persistence = SQLitePersistenceDriver(tmp_path / "att_test.db")
    persistence.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="ops@example.com"))
    persistence.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="fake",
            address="ops@example.com",
            connection_config_ref="email.connection.mailbox_a",
        )
    )
    persistence.set_config(
        "tenant_a",
        "email.connection.mailbox_a",
        {
            "provider": "fake",
            "driver_config": {"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
            "credentials": {"kind": "password", "values": {"username": "ops@example.com", "password": "secret"}},
        },
    )

    async_persistence = ensure_async_persistence(persistence)
    manager = ConversationManager(async_persistence)
    result = asyncio.run(manager.ingest_message("mailbox_a", make_raw_message(attachments)))
    conversation_id = result.conversation_id

    fake_driver = FakeEmailDriver("mailbox_a", "ops@example.com")
    fake_driver.messages["provider-msg-1"] = make_raw_message(attachments)
    fake_driver.attachment_bytes = attachment_bytes_map

    driver_manager = PersistedMailboxDriverManager(
        persistence,
        provider_builders={
            "fake": lambda mailbox, connection, credential_provider: fake_driver,
        },
    )
    async_driver_manager = ensure_async_driver_manager(driver_manager)
    registry = ToolRegistry(async_persistence, manager)

    email_service = EmailToolService(async_persistence, manager, async_driver_manager)
    asyncio.run(register_builtin_email_tools(registry, "tenant_a", email_service))

    att_service = AttachmentToolService(async_persistence, async_driver_manager)
    asyncio.run(register_builtin_attachment_tools(registry, "tenant_a", att_service))

    return persistence, manager, registry, fake_driver, conversation_id


def invoke_tool(registry, conversation_id, run_id, tool_name, arguments):
    return asyncio.run(registry.invoke_tool(conversation_id, run_id, tool_name, arguments))


# ---------------------------------------------------------------------------
# Helpers for building fake attachment bytes
# ---------------------------------------------------------------------------


def make_png_bytes(width: int = 4, height: int = 4) -> bytes:
    """Return a minimal valid PNG byte string."""
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def make_tiff_bytes(frames: int = 3) -> bytes:
    """Return a multi-frame TIFF byte string."""
    from PIL import Image
    images = [Image.new("RGB", (4, 4), color=(i * 80, 0, 0)) for i in range(frames)]
    buf = io.BytesIO()
    images[0].save(buf, format="TIFF", save_all=True, append_images=images[1:])
    return buf.getvalue()


def make_text_bytes(lines: int = 10) -> bytes:
    content = "\n".join(f"Line {i}" for i in range(1, lines + 1))
    return content.encode()


def make_text_pdf_bytes(text: str = "Hello PDF") -> bytes:
    """A minimal real PDF with one text run, for extraction tests (T06.1)."""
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


def make_xlsx_bytes() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Invoices"
    ws.append(["Customer", "Total"])
    ws.append(["Acme", 1200])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_docx_bytes() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading("Statement of Work", level=1)
    doc.add_paragraph("Deliverables are due in 30 days.")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_attachment_view_text_mode_plain_text(tmp_path) -> None:
    """attachment.view with mode='text' returns text content for plain-text files."""
    payload = make_text_bytes(lines=5)
    attachments = [AttachmentDescriptor(id="att-txt", filename="notes.txt", mime_type="text/plain", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-txt": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-txt", "mode": "text"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert data["filename"] == "notes.txt"
    assert data["supported"] is True
    assert "Line 1" in data["content"]
    assert data["total_pages"] >= 1
    assert data["pages_shown"] == [1, 1]


def test_attachment_view_image_mode_png(tmp_path) -> None:
    """attachment.view with mode='image' returns base64 PNG for an image attachment."""
    payload = make_png_bytes()
    attachments = [AttachmentDescriptor(id="att-img", filename="photo.png", mime_type="image/png", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-img": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-img", "mode": "image"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert data["filename"] == "photo.png"
    assert data["supported"] is True
    assert len(data["pages"]) == 1
    page = data["pages"][0]
    # The base64 is delivered to the model as binary image content and replaced
    # in the result with a compact marker (kept out of the event log).
    assert page["data_url"].startswith("<image image/png")
    assert "base64" not in page["data_url"]
    assert page["width"] == 4
    assert page["height"] == 4
    assert result.model_image_data_urls
    assert result.model_image_data_urls[0].startswith("data:image/png;base64,")


def test_attachment_view_tiff_multi_page_total_count(tmp_path) -> None:
    """attachment.view reports correct total_pages for a multi-frame TIFF."""
    payload = make_tiff_bytes(frames=3)
    attachments = [AttachmentDescriptor(id="att-tiff", filename="scan.tiff", mime_type="image/tiff", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-tiff": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-tiff", "mode": "image", "pages": "1"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert data["total_pages"] == 3
    assert data["pages_shown"] == [1, 1]


def test_attachment_view_tiff_page_slice(tmp_path) -> None:
    """attachment.view with pages='2-3' returns only pages 2 and 3."""
    payload = make_tiff_bytes(frames=3)
    attachments = [AttachmentDescriptor(id="att-tiff", filename="scan.tiff", mime_type="image/tiff", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-tiff": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-tiff", "mode": "image", "pages": "2-3"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert data["pages_shown"] == [2, 3]
    assert len(data["pages"]) == 2
    assert data["pages"][0]["page"] == 2
    assert data["pages"][1]["page"] == 3


def test_attachment_view_invalid_page_range(tmp_path) -> None:
    """attachment.view rejects an out-of-bounds page range."""
    payload = make_tiff_bytes(frames=2)
    attachments = [AttachmentDescriptor(id="att-tiff", filename="scan.tiff", mime_type="image/tiff", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-tiff": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-tiff", "mode": "image", "pages": "5"},
    )

    assert result.status == ToolInvocationStatus.FAILED


def test_attachment_view_text_paging(tmp_path) -> None:
    """attachment.view text paging: 600 lines → 3 pages of 200; pages='2' returns lines 201–400."""
    payload = make_text_bytes(lines=600)
    attachments = [AttachmentDescriptor(id="att-big", filename="big.txt", mime_type="text/plain", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-big": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-big", "mode": "text", "pages": "2"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert data["total_pages"] == 3
    assert data["pages_shown"] == [2, 2]
    assert "Line 201" in data["content"]
    assert "Line 400" in data["content"]
    assert "Line 1\n" not in data["content"]  # page 1 not included


def test_attachment_view_accepts_agent_message_id(tmp_path) -> None:
    """attachment.view resolves message via agent_message_id."""
    payload = make_text_bytes(lines=3)
    attachments = [AttachmentDescriptor(id="att-txt", filename="notes.txt", mime_type="text/plain", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-txt": payload}, attachments)

    short_id = compute_agent_message_id("root@example.com")
    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"agent_message_id": short_id, "attachment_id": "att-txt", "mode": "text"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    assert result.result.data["filename"] == "notes.txt"


def test_attachment_view_unsupported_format_returns_note(tmp_path) -> None:
    """attachment.view returns a supported=False note for unrecognised MIME types."""
    payload = b"\x00\x01\x02\x03binary"
    attachments = [AttachmentDescriptor(id="att-bin", filename="data.bin", mime_type="application/octet-stream", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-bin": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-bin", "mode": "text"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert data["supported"] is False
    assert "note" in data


def test_attachment_view_pdf_text_mode_extracts_text(tmp_path) -> None:
    """T06.1: attachment.view extracts real text from a PDF in text mode."""
    payload = make_text_pdf_bytes("Quarterly results enclosed")
    attachments = [AttachmentDescriptor(id="att-pdf", filename="doc.pdf", mime_type="application/pdf", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-pdf": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-pdf", "mode": "text"},
    )

    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert data["filename"] == "doc.pdf"
    assert data["supported"] is True
    assert data["total_pages"] == 1
    assert "Quarterly results enclosed" in data["content"]


def test_attachment_view_pdf_garbage_is_unreadable_not_crash(tmp_path) -> None:
    """T06.5: a malformed PDF returns a clear unreadable result, not an exception."""
    payload = b"%PDF-1.4 not really a pdf"
    attachments = [AttachmentDescriptor(id="att-pdf", filename="bad.pdf", mime_type="application/pdf", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-pdf": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-pdf", "mode": "text"},
    )
    assert result.status == ToolInvocationStatus.COMPLETED
    data = result.result.data
    assert data["supported"] is False
    assert data["content"] is None
    assert "Could not extract text" in data["note"]


def test_attachment_view_scanned_pdf_flags_ocr_when_disabled(tmp_path) -> None:
    """T06.4: a scanned (image-only) PDF with OCR off is flagged, not silently empty."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (60, 60), "white").save(buf, format="PDF")
    payload = buf.getvalue()
    attachments = [AttachmentDescriptor(id="att-scan", filename="scan.pdf", mime_type="application/pdf", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-scan": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-scan", "mode": "text"},
    )
    data = result.result.data
    assert data.get("scanned") is True
    assert data["content"] is None
    assert "OCR" in data["note"]


def test_attachment_view_image_text_mode_notes_ocr_when_disabled(tmp_path) -> None:
    """T06.4: image text mode degrades to a clean OCR-disabled note (default off)."""
    payload = make_png_bytes()
    attachments = [AttachmentDescriptor(id="att-img", filename="receipt.png", mime_type="image/png", size_bytes=len(payload))]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-img": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-img", "mode": "text"},
    )
    page = result.result.data["pages"][0]
    assert page["text"] is None
    assert "OCR" in page["note"]


def test_attachment_view_xlsx_returns_manifest_by_default(tmp_path) -> None:
    """T11.6: .xlsx defaults to a shape-only manifest (no grid dump) pointing at sheet.* tools."""
    payload = make_xlsx_bytes()
    attachments = [AttachmentDescriptor(
        id="att-xlsx", filename="invoices.xlsx",
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        size_bytes=len(payload),
    )]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-xlsx": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-xlsx", "mode": "text"},
    )
    data = result.result.data
    assert data["supported"] is True
    assert data["representation"] == "manifest"
    assert "## Invoices" in data["content"]
    assert "sheet.query" in data["content"]  # points the agent at the query tools
    # The manifest reports columns/types but NOT the data rows — no grid dump.
    assert "Customer (text)" in data["content"]
    assert "1200" not in data["content"]


def test_attachment_view_xlsx_full_dumps_table(tmp_path) -> None:
    """T11.6: full=true forces the legacy raw-table dump as an explicit fallback."""
    payload = make_xlsx_bytes()
    attachments = [AttachmentDescriptor(
        id="att-xlsx", filename="invoices.xlsx",
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        size_bytes=len(payload),
    )]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-xlsx": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-xlsx", "mode": "text", "full": True},
    )
    data = result.result.data
    assert data["supported"] is True
    assert "## Invoices" in data["content"]
    assert "| Acme | 1200 |" in data["content"]


def test_attachment_view_docx_renders_text(tmp_path) -> None:
    """T06.3: .docx renders to Markdown text."""
    payload = make_docx_bytes()
    attachments = [AttachmentDescriptor(
        id="att-docx", filename="sow.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        size_bytes=len(payload),
    )]
    _, _, registry, _, conversation_id = seed_runtime(tmp_path, {"att-docx": payload}, attachments)

    result = invoke_tool(
        registry, conversation_id, "run_1", "attachment.view",
        {"message_id": "root@example.com", "attachment_id": "att-docx", "mode": "text"},
    )
    data = result.result.data
    assert data["supported"] is True
    assert "# Statement of Work" in data["content"]
    assert "Deliverables are due in 30 days." in data["content"]
