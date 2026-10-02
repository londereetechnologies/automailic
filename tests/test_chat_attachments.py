"""T03.E5 slice 3 — files attached to a user message.

Policy: every upload lands in the conversation VFS (tools can read it); images additionally inline
as multimodal input items the model sees; other files get a reference line in the message text.
"""

from __future__ import annotations

import asyncio
import base64

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.bootstrap import bootstrap_tenant, build_runtime_services
from automailic.chat_attachments import build_user_chat_content
from automailic.domain import Mailbox, Tenant, User
from automailic.email import RawMessage
from automailic.persistence import SQLitePersistenceDriver


def _runtime(tmp_path):
    raw = SQLitePersistenceDriver(tmp_path / "store.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    raw.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    raw.upsert_mailbox(Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="fake", address="ops@example.com"))
    raw.set_config("t1", "automation.default_mode", "automated")
    runtime = build_runtime_services(raw)
    asyncio.run(bootstrap_tenant(runtime, "t1"))
    return runtime


def _conversation(runtime) -> str:
    raw = RawMessage(
        provider_message_id="p-1", message_id="m1@x.com",
        raw_headers={"Message-ID": "<m1@x.com>", "From": "B <b@acme.com>", "To": "Ops <ops@example.com>",
                     "Subject": "Hi", "Date": "Wed, 10 Jun 2026 12:00:00 +0000"},
        text_body="hi", attachments=[], flags={"read": False}, folders=["INBOX"], labels=[],
    )
    return asyncio.run(runtime.conversation_manager.ingest_message("mbx", raw)).conversation_id


# --- build_user_chat_content (unit) ------------------------------------------------------

def test_image_becomes_input_item_other_becomes_reference(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    conversation_id = _conversation(runtime)

    async def scenario():
        # Two uploads in the VFS: a PNG and a PDF.
        await runtime.vfs.write("t1", conversation_id, "/workspace/uploads/pic.png", b"\x89PNGdata",
                                mime_type="image/png", filename="pic.png", kind="upload")
        await runtime.vfs.write("t1", conversation_id, "/workspace/uploads/doc.pdf", b"%PDF-1.4 body",
                                mime_type="application/pdf", filename="doc.pdf", kind="upload")

        text, content_parts, refs = await build_user_chat_content(
            runtime.vfs, "t1", conversation_id, "look at these",
            ["/workspace/uploads/pic.png", "/workspace/uploads/doc.pdf"],
        )
        # The PDF is referenced in the text; the image is inlined as an input item.
        assert "/workspace/uploads/doc.pdf" in text
        assert content_parts is not None
        kinds = [p["type"] for p in content_parts]
        assert kinds == ["text", "image"]
        assert content_parts[1]["image_data_url"].startswith("data:image/png;base64,")
        assert set(refs) == {"/workspace/uploads/pic.png", "/workspace/uploads/doc.pdf"}

    asyncio.run(scenario())


def test_non_image_only_has_no_content_parts(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    conversation_id = _conversation(runtime)

    async def scenario():
        await runtime.vfs.write("t1", conversation_id, "/workspace/uploads/doc.pdf", b"%PDF body",
                                mime_type="application/pdf", filename="doc.pdf", kind="upload")
        text, content_parts, refs = await build_user_chat_content(
            runtime.vfs, "t1", conversation_id, "the doc", ["/workspace/uploads/doc.pdf"]
        )
        assert content_parts is None  # text-only path, no behaviour change
        assert "doc.pdf" in text and refs == ["/workspace/uploads/doc.pdf"]

    asyncio.run(scenario())


# --- the assembler projects a multimodal user turn ---------------------------------------

def test_assembler_projects_image_user_turn(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    conversation_id = _conversation(runtime)

    async def scenario():
        from automailic.events import create_user_chat_event

        await runtime.vfs.write("t1", conversation_id, "/workspace/uploads/pic.png", b"img",
                                mime_type="image/png", filename="pic.png", kind="upload")
        _t, content_parts, refs = await build_user_chat_content(
            runtime.vfs, "t1", conversation_id, "see pic", ["/workspace/uploads/pic.png"]
        )
        await runtime.conversation_manager.append_event(
            "t1", conversation_id,
            create_user_chat_event(conversation_id, "u1", "see pic", file_refs=refs, content_parts=content_parts),
            dispatch_wake=False,
        )
        assembly = await runtime.prompt_assembler.assemble("t1", conversation_id)
        user_turns = [t for t in assembly.turns if t.role == "user" and isinstance(t.content, list)]
        assert user_turns, "expected a multimodal user turn"
        assert any(getattr(part, "type", None) == "image" for part in user_turns[-1].content)

    asyncio.run(scenario())


# --- HTTP: upload then chat --------------------------------------------------------------

def test_upload_then_chat_over_http(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    conversation_id = _conversation(runtime)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        headers = {"X-Tenant-Id": "t1"}
        img = client.post(
            f"/api/conversations/{conversation_id}/files",
            json={"filename": "pic.png", "content_base64": base64.b64encode(b"img").decode(), "content_type": "image/png"},
            headers=headers,
        )
        assert img.status_code == 200 and img.json()["is_image"] is True
        img_ref = img.json()["file_ref"]

        pdf = client.post(
            f"/api/conversations/{conversation_id}/files",
            json={"filename": "doc.pdf", "content_base64": base64.b64encode(b"%PDF").decode(), "content_type": "application/pdf"},
            headers=headers,
        )
        assert pdf.json()["is_image"] is False
        pdf_ref = pdf.json()["file_ref"]

        chat = client.post(
            f"/api/conversations/{conversation_id}/chat",
            json={"text": "here", "file_refs": [img_ref, pdf_ref]},
            headers=headers,
        )
        assert chat.status_code == 200
        payload = chat.json()["event"]["payload"]
        assert payload["content_parts"] is not None  # the image inlined
        assert pdf_ref in payload["text"]  # the non-image referenced
        assert set(payload["file_refs"]) == {img_ref, pdf_ref}

    # The non-image upload is readable by tools from the VFS.
    read = asyncio.run(runtime.vfs.resolve_bytes("t1", conversation_id, pdf_ref))
    assert read[2] == b"%PDF"
