"""End-to-end VFS file delivery: attach-by-reference, artifact capture, download endpoint."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.tool_framework import ToolExecutionContext

from tests.support_setup_runtime import seed_setup_runtime


def _ctx(runtime, conversation_id, tool_name="email.reply") -> ToolExecutionContext:
    return ToolExecutionContext(
        conversation_id=conversation_id,
        run_id="run-1",
        tenant_id="tenant_a",
        tool_name=tool_name,
        persistence=runtime.persistence,
    )


def test_resolve_attachment_from_generated_workspace_file(tmp_path):
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)

    # An integrated tool wrote a generated quote into the workspace.
    asyncio.run(
        runtime.vfs.write(
            "tenant_a", conversation_id, "/workspace/quote.pdf", b"%PDF-quote", mime_type="application/pdf"
        )
    )

    ctx = _ctx(runtime, conversation_id)
    attachments = asyncio.run(
        runtime.email_tool_service._resolve_attachments([{"file_ref": "/workspace/quote.pdf"}], ctx)
    )
    assert len(attachments) == 1
    assert attachments[0].filename == "quote.pdf"
    assert attachments[0].mime_type == "application/pdf"
    assert attachments[0].content == b"%PDF-quote"


def _configure_mailbox_credentials(runtime):
    """Give the fake mailbox inline credentials so the driver (which fetches mail
    attachment bytes) can connect."""
    sync = runtime.persistence.sync_driver
    mailbox = sync.get_mailbox("tenant_a", "mailbox_a")
    sync.upsert_mailbox(
        mailbox.model_copy(
            update={
                "settings": {
                    **mailbox.settings,
                    "connection": {
                        "provider": "fake",
                        "credentials": {
                            "kind": "password",
                            "values": {"username": "ops@example.com", "password": "x"},
                        },
                    },
                }
            }
        )
    )


def test_resolve_attachment_from_existing_mail_attachment(tmp_path):
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    _configure_mailbox_credentials(runtime)

    # Discover the inbound message's attachment ref via the VFS.
    mail_root = asyncio.run(runtime.vfs.list_dir("tenant_a", conversation_id, "/mail"))
    message_dir = mail_root[0].path  # /mail/<agent_id>
    ref = f"{message_dir}/expenses.csv"

    ctx = _ctx(runtime, conversation_id)
    attachments = asyncio.run(
        runtime.email_tool_service._resolve_attachments([{"file_ref": ref}], ctx)
    )
    assert attachments[0].filename == "expenses.csv"
    assert attachments[0].content == b"name,amount\ntravel,1200\n"


def test_artifact_binary_capture_writes_downloadable_file(tmp_path):
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)

    artifact = asyncio.run(
        runtime.artifact_manager.capture(
            "tenant_a",
            conversation_id,
            lineage="quote_doc",
            content={"template": "disney"},
            data=b"%PDF-generated",
            filename="quote.pdf",
            mime_type="application/pdf",
        )
    )
    assert artifact.content["file_ref"] == "/workspace/quote.pdf"
    assert artifact.content["size_bytes"] == len(b"%PDF-generated")

    _, mime, data = asyncio.run(
        runtime.vfs.resolve_bytes("tenant_a", conversation_id, artifact.content["file_ref"])
    )
    assert data == b"%PDF-generated" and mime == "application/pdf"


def test_download_endpoint_streams_workspace_file(tmp_path):
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(
        runtime.vfs.write(
            "tenant_a", conversation_id, "/workspace/quote.pdf", b"%PDF-quote", mime_type="application/pdf"
        )
    )

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        resp = client.get(
            f"/api/conversations/{conversation_id}/files/content",
            params={"ref": "/workspace/quote.pdf"},
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert resp.status_code == 200
        assert resp.content == b"%PDF-quote"
        assert resp.headers["content-type"].startswith("application/pdf")
        assert "quote.pdf" in resp.headers["content-disposition"]


def test_files_list_endpoint(tmp_path):
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    asyncio.run(runtime.vfs.write("tenant_a", conversation_id, "/workspace/a.txt", b"hi"))

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        resp = client.get(
            f"/api/conversations/{conversation_id}/files",
            params={"path": "/workspace"},
            headers={"X-Tenant-Id": "tenant_a"},
        )
        assert resp.status_code == 200
        assert [e["path"] for e in resp.json()["entries"]] == ["/workspace/a.txt"]
