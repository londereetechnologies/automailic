"""Agent-generated documents attached to outbound mail: preview → approve → exact bytes out.

A reply that attaches a ``/workspace`` file is blocked for approval with a structured preview
(recipients, sanitized body, attachment chips) and its ``file_ref`` pinned to the reviewed
version + sha256; approving it sends exactly those bytes even when the file was rewritten in
the meantime, and fails loudly when the approved version is gone. Drafts keep their files
through the agent path, the approval path and the UI autosave (PUT) round-trip.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.domain import AutomationMode
from automailic.events import EventType
from automailic.tool_framework import (
    ApprovalPreview,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolInvocationStatus,
    ToolSource,
    ToolValidationError,
)

from tests.support_setup_runtime import grant_tool_approval, seed_setup_runtime

QUOTE_V1 = b"%PDF-1.4 quote v1"
QUOTE_V2 = b"%PDF-1.4 quote v2 -- rewritten after the proposal"
BROCHURE = b"%PDF-1.4 brochure"
QUOTE_REF = "/workspace/design/Quote.pdf"
BROCHURE_REF = "/workspace/drive/Brochure.pdf"
HEADERS = {"X-Tenant-Id": "tenant_a"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _connect_fake_mailbox(runtime) -> None:
    run = asyncio.run
    run(runtime.persistence.set_config(
        "tenant_a", "email.credentials.mailbox_a", {"kind": "password", "values": {"username": "ops@example.com"}},
    ))
    run(runtime.persistence.set_config(
        "tenant_a", "email.connection.mailbox_a",
        {"provider": "fake", "driver_config": {}, "credential_ref": "email.credentials.mailbox_a"},
    ))
    mailbox = run(runtime.persistence.get_mailbox("tenant_a", "mailbox_a"))
    run(runtime.persistence.upsert_mailbox(mailbox.model_copy(update={"connection_config_ref": "email.connection.mailbox_a"})))


def _seed(tmp_path, *, mode: AutomationMode = AutomationMode.ASSISTED):
    runtime, driver, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    _connect_fake_mailbox(runtime)
    conversation = asyncio.run(runtime.persistence.get_conversation("tenant_a", conversation_id))
    asyncio.run(runtime.persistence.upsert_conversation(conversation.model_copy(update={"automation_mode": mode})))
    return runtime, driver, conversation_id


def _write(runtime, conversation_id: str, path: str, data: bytes, mime: str = "application/pdf"):
    return asyncio.run(runtime.vfs.write("tenant_a", conversation_id, path, data, mime_type=mime))


def _invoke(runtime, conversation_id: str, tool_name: str, arguments: dict, **kwargs):
    return asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", tool_name, arguments, **kwargs))


def _events(runtime, conversation_id: str, event_type: EventType):
    events = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    return [event for event in events if event.type == event_type]


def _approve_and_resume(runtime, conversation_id: str, blocked):
    """Mirror AgentRuntime._resume_pending_tool: re-invoke with the STORED (pinned) args."""
    grant_tool_approval(runtime, conversation_id, blocked.approval_request_id)
    return _invoke(
        runtime, conversation_id, blocked.tool_name, dict(blocked.arguments),
        approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
    )


def _reply_args(*refs: str, mode: str = "send") -> dict:
    return {
        "message_id": "root@example.com",
        "body": "Here is your **quote** and our brochure.",
        "mode": mode,
        "attachments": [{"file_ref": ref} for ref in refs],
    }


# ---------------------------------------------------------------------------
# Reply (send mode): preview → pin → approve → exact bytes
# ---------------------------------------------------------------------------


def test_reply_is_previewed_pinned_and_sends_the_approved_bytes(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    _write(runtime, conversation_id, BROCHURE_REF, BROCHURE)

    blocked = _invoke(runtime, conversation_id, "email.reply", _reply_args(QUOTE_REF, BROCHURE_REF))
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL

    # The stored proposal is pinned to the exact bytes the reviewer is about to see.
    quote_pin, brochure_pin = blocked.arguments["attachments"]
    assert quote_pin == {"file_ref": QUOTE_REF, "version": 1, "sha256": _sha(QUOTE_V1)}
    assert brochure_pin["version"] == 1 and brochure_pin["sha256"] == _sha(BROCHURE)

    (blocked_event,) = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)
    preview = blocked_event.payload.preview
    assert preview["kind"] == "email" and preview["action"] == "reply" and preview["mode"] == "send"
    assert preview["to"] == ["client@example.com"]
    assert preview["subject"] == "Re: Need expense review"
    assert preview["reply_to_message_id"] == "root@example.com"
    assert "<strong>quote</strong>" in preview["body_html"]
    assert "Please review the attached expenses." in preview["body_text"]  # the quoted original
    assert preview["attachments"][0] == {
        "filename": "Quote.pdf", "mime_type": "application/pdf", "size_bytes": len(QUOTE_V1),
        "sha256": _sha(QUOTE_V1), "file_ref": QUOTE_REF, "version": 1, "source": "file_ref",
    }
    assert blocked_event.payload.arguments["attachments"][0]["version"] == 1

    (requested,) = _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED)
    assert requested.payload.description == "Send reply to Client — 2 attachments"
    assert requested.payload.preview == preview

    # The generator rewrites the quote AFTER the human reviewed v1.
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V2)

    resumed = _approve_and_resume(runtime, conversation_id, blocked)
    assert resumed.status == ToolInvocationStatus.COMPLETED, resumed.result
    sent = driver.sent_messages[-1]
    assert [(a.filename, a.content) for a in sent.attachments] == [("Quote.pdf", QUOTE_V1), ("Brochure.pdf", BROCHURE)]

    (sent_event,) = _events(runtime, conversation_id, EventType.EMAIL_SENT)
    assert [a["filename"] for a in sent_event.payload.attachments] == ["Quote.pdf", "Brochure.pdf"]
    assert sent_event.payload.attachments[0]["version"] == 1
    assert sent_event.payload.attachments[0]["size_bytes"] == len(QUOTE_V1)


def test_approved_version_that_no_longer_exists_fails_loudly(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    blocked = _invoke(runtime, conversation_id, "email.reply", _reply_args(QUOTE_REF))
    asyncio.run(runtime.vfs.delete("tenant_a", conversation_id, QUOTE_REF))

    resumed = _approve_and_resume(runtime, conversation_id, blocked)
    assert resumed.status == ToolInvocationStatus.FAILED
    assert "no longer exists" in (resumed.result.message or "")
    assert driver.sent_messages == []


def test_pinned_sha256_mismatch_refuses_to_send(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    blocked = _invoke(runtime, conversation_id, "email.reply", _reply_args(QUOTE_REF))
    tampered = dict(blocked.arguments)
    tampered["attachments"] = [{**blocked.arguments["attachments"][0], "sha256": "0" * 64}]
    grant_tool_approval(runtime, conversation_id, blocked.approval_request_id)
    resumed = _invoke(
        runtime, conversation_id, "email.reply", tampered,
        approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
    )
    assert resumed.status == ToolInvocationStatus.FAILED
    assert "no longer matches" in (resumed.result.message or "")
    assert driver.sent_messages == []


def test_missing_file_fails_before_a_human_is_asked(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    outcome = _invoke(runtime, conversation_id, "email.reply", _reply_args("/workspace/nope.pdf"))
    assert outcome.status == ToolInvocationStatus.FAILED
    assert outcome.result.error_code == "ValidationError"
    assert _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED) == []


def test_automated_reply_sends_directly_with_attachment_metadata(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path, mode=AutomationMode.AUTOMATED)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    outcome = _invoke(runtime, conversation_id, "email.reply", _reply_args(QUOTE_REF))
    assert outcome.status == ToolInvocationStatus.COMPLETED
    assert driver.sent_messages[-1].attachments[0].content == QUOTE_V1
    assert _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED) == []
    (sent_event,) = _events(runtime, conversation_id, EventType.EMAIL_SENT)
    assert sent_event.payload.attachments[0]["filename"] == "Quote.pdf"


# ---------------------------------------------------------------------------
# Draft path: mode=draft → send_draft approval
# ---------------------------------------------------------------------------


def _reply_draft(runtime, conversation_id: str) -> tuple[str, str]:
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    created = _invoke(runtime, conversation_id, "email.reply", _reply_args(QUOTE_REF, mode="draft"))
    assert created.status == ToolInvocationStatus.COMPLETED, created.result
    return created.result.data["draft_id"], created.result.data["attachments"][0]["attachment_id"]


def test_reply_draft_keeps_attachments_through_the_send_draft_approval(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    draft_id, attachment_id = _reply_draft(runtime, conversation_id)

    artifact = asyncio.run(runtime.persistence.get_artifact("tenant_a", draft_id))
    (stored,) = artifact.content["attachments"]
    assert stored["id"] == attachment_id
    assert (stored["file_ref"], stored["version"], stored["sha256"]) == (QUOTE_REF, 1, _sha(QUOTE_V1))
    assert base64.b64decode(stored["content_base64"]) == QUOTE_V1

    (draft_event,) = _events(runtime, conversation_id, EventType.EMAIL_DRAFT_CREATED)
    assert draft_event.payload.attachments == ["Quote.pdf"]
    (detail,) = draft_event.payload.attachment_details
    assert detail["id"] == attachment_id and detail["file_ref"] == QUOTE_REF and "content_base64" not in detail

    # The file moves on after drafting; the draft keeps the snapshot it was written with.
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V2)

    blocked = _invoke(runtime, conversation_id, "email.send_draft", {"draft_id": draft_id})
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    assert blocked.arguments["expected_version"] == artifact.version
    (blocked_event,) = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)
    preview = blocked_event.payload.preview
    assert preview["kind"] == "email" and preview["action"] == "send_draft" and preview["draft_kind"] == "reply"
    assert preview["attachments"][0]["draft_id"] == draft_id
    assert preview["attachments"][0]["attachment_id"] == attachment_id
    assert preview["attachments"][0]["sha256"] == _sha(QUOTE_V1)
    (requested,) = _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED)
    assert requested.payload.target_draft_id == draft_id
    assert requested.payload.description == "Send reply to client@example.com — 1 attachment"

    resumed = _approve_and_resume(runtime, conversation_id, blocked)
    assert resumed.status == ToolInvocationStatus.COMPLETED, resumed.result
    assert driver.sent_messages[-1].attachments[0].content == QUOTE_V1
    (sent_event,) = _events(runtime, conversation_id, EventType.EMAIL_SENT)
    assert sent_event.payload.attachments[0]["filename"] == "Quote.pdf"


def test_send_draft_refuses_a_draft_edited_after_the_proposal(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    draft_id, _ = _reply_draft(runtime, conversation_id)
    blocked = _invoke(runtime, conversation_id, "email.send_draft", {"draft_id": draft_id})
    edited = _invoke(runtime, conversation_id, "email.update_draft", {"draft_id": draft_id, "body": "changed"})
    assert edited.status == ToolInvocationStatus.COMPLETED

    resumed = _approve_and_resume(runtime, conversation_id, blocked)
    assert resumed.status == ToolInvocationStatus.FAILED
    assert "changed after this send was proposed" in (resumed.result.message or "")
    assert driver.sent_messages == []


def test_update_draft_attachments_keep_add_and_remove(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    _write(runtime, conversation_id, BROCHURE_REF, BROCHURE)
    created = _invoke(runtime, conversation_id, "email.compose", {
        "to": ["client@example.com"], "subject": "Your trip", "body": "Attached.", "mode": "draft",
        "attachments": [{"file_ref": QUOTE_REF}, {"filename": "notes.txt", "mime_type": "text/plain", "content": "hi"}],
    })
    draft_id = created.result.data["draft_id"]
    quote_id, _notes_id = [item["attachment_id"] for item in created.result.data["attachments"]]

    updated = _invoke(runtime, conversation_id, "email.update_draft", {
        "draft_id": draft_id, "attachments": [{"attachment_id": quote_id}, {"file_ref": BROCHURE_REF}],
    })
    assert updated.status == ToolInvocationStatus.COMPLETED, updated.result
    artifact = asyncio.run(runtime.persistence.get_artifact("tenant_a", draft_id))
    assert [item["filename"] for item in artifact.content["attachments"]] == ["Quote.pdf", "Brochure.pdf"]
    assert artifact.content["attachments"][0]["id"] == quote_id
    assert base64.b64decode(artifact.content["attachments"][1]["content_base64"]) == BROCHURE
    update_event = _events(runtime, conversation_id, EventType.EMAIL_DRAFT_UPDATED)[-1]
    assert [d["filename"] for d in update_event.payload.attachment_details] == ["Quote.pdf", "Brochure.pdf"]

    # Omitting attachments leaves them untouched; an unknown id is an error, not a silent drop.
    _invoke(runtime, conversation_id, "email.update_draft", {"draft_id": draft_id, "subject": "Your trip (v2)"})
    artifact = asyncio.run(runtime.persistence.get_artifact("tenant_a", draft_id))
    assert len(artifact.content["attachments"]) == 2
    bad = _invoke(runtime, conversation_id, "email.update_draft", {"draft_id": draft_id, "attachments": [{"attachment_id": "att_nope"}]})
    assert bad.status == ToolInvocationStatus.FAILED
    assert "att_nope" in (bad.result.message or "")


def test_send_draft_on_a_discarded_draft_is_a_clean_validation_error(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    draft_id, _ = _reply_draft(runtime, conversation_id)
    _invoke(runtime, conversation_id, "email.discard_draft", {"draft_id": draft_id})
    blocked = _invoke(runtime, conversation_id, "email.send_draft", {"draft_id": draft_id})
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    resumed = _approve_and_resume(runtime, conversation_id, blocked)
    assert resumed.status == ToolInvocationStatus.FAILED
    assert resumed.result.error_code == "ToolValidationError"  # was a NameError
    assert "discarded" in (resumed.result.message or "")
    assert driver.sent_messages == []


# ---------------------------------------------------------------------------
# Inline attachment content contract
# ---------------------------------------------------------------------------


def test_inline_attachment_content_contract(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    context = ToolExecutionContext(
        conversation_id=conversation_id, run_id="run_1", tenant_id="tenant_a",
        tool_name="email.compose", persistence=runtime.persistence,
    )

    def resolve(item: dict) -> bytes:
        return asyncio.run(runtime.email_tool_service._resolve_attachment_arg(item, context)).content

    pdf_b64 = base64.b64encode(QUOTE_V1).decode("ascii")
    # A non-text type carrying valid base64 is decoded…
    assert resolve({"filename": "q.pdf", "mime_type": "application/pdf", "content": pdf_b64}) == QUOTE_V1
    # …a text type stays text unless base64 is declared…
    assert resolve({"filename": "n.txt", "mime_type": "text/plain", "content": "aGVsbG8="}) == b"aGVsbG8="
    assert resolve({"filename": "n.txt", "mime_type": "text/plain", "content": "aGVsbG8=", "encoding": "base64"}) == b"hello"
    # …non-base64 content is sent as the text it is, and utf-8 forces text.
    assert resolve({"filename": "a.bin", "mime_type": "application/octet-stream", "content": "not base64!"}) == b"not base64!"
    assert resolve({"filename": "q.pdf", "mime_type": "application/pdf", "content": pdf_b64, "encoding": "utf-8"}) == pdf_b64.encode()
    assert resolve({"filename": "q.pdf", "mime_type": "application/pdf", "content_base64": pdf_b64}) == QUOTE_V1
    with pytest.raises(ToolValidationError):
        resolve({"filename": "q.pdf", "mime_type": "application/pdf", "content": "@@@", "encoding": "base64"})
    with pytest.raises(ToolValidationError):
        resolve({"filename": "q.pdf", "mime_type": "application/pdf", "content": "x", "encoding": "rot13"})


# ---------------------------------------------------------------------------
# Generic approval-preview hook (framework level)
# ---------------------------------------------------------------------------


def _register_hooked_tool(runtime, hook, name: str = "workflow.enable"):
    async def executor(args, context):
        return {"enabled": True}

    asyncio.run(runtime.tool_registry.register_tool(
        ToolDefinition(
            id=f"test_{name}", tenant_id="tenant_a", name=name, description="Turn on a workflow.",
            source=ToolSource.CUSTOM, category=ToolCategory.AUTOMATION, side_effects=True,
            requires_approval=True, approval_preview=hook,
        ),
        executor=executor,
        persist=False,
    ))


def test_generic_summary_preview_rides_on_the_approval_events(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    summary = {
        "kind": "summary",
        "title": "Turn on the quote workflow",
        "summary": ["Replies to quote requests with a PDF quote", "Every send still needs your approval"],
        "details": [{"label": "Mailbox", "value": "ops@example.com"}],
    }

    async def hook(args, context):
        return ApprovalPreview(preview=summary)

    _register_hooked_tool(runtime, hook)
    blocked = _invoke(runtime, conversation_id, "workflow.enable", {})
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    (blocked_event,) = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)
    assert blocked_event.payload.preview == summary
    (requested,) = _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED)
    assert requested.payload.description == "Turn on the quote workflow"  # title → description
    # The hook is runtime-only: never serialized with the definition.
    definition = runtime.tool_registry.get_tool("tenant_a", "workflow.enable")
    assert "approval_preview" not in definition.model_dump(mode="json")


def test_preview_hook_failure_degrades_but_validation_errors_fail_fast(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)

    def broken(args, context):
        raise RuntimeError("renderer down")

    def invalid(args, context):
        raise ToolValidationError("workflow has no steps")

    _register_hooked_tool(runtime, broken, name="workflow.broken")
    _register_hooked_tool(runtime, invalid, name="workflow.invalid")
    degraded = _invoke(runtime, conversation_id, "workflow.broken", {})
    assert degraded.status == ToolInvocationStatus.PENDING_APPROVAL
    (requested,) = _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED)
    assert requested.payload.description == "Approve tool workflow.broken" and requested.payload.preview is None
    failed = _invoke(runtime, conversation_id, "workflow.invalid", {})
    assert failed.status == ToolInvocationStatus.FAILED and "no steps" in (failed.result.message or "")


# ---------------------------------------------------------------------------
# HTTP: draft PUT round-trip, draft attachment preview, manual send expiring approvals
# ---------------------------------------------------------------------------


def test_ui_put_round_trips_agent_draft_attachments(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    draft_id, attachment_id = _reply_draft(runtime, conversation_id)
    base = {"to": ["client@example.com"], "subject": "Re: Need expense review", "body": "edited", "body_html": "<p>edited</p>"}

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        # An autosave that never mentions attachments keeps the agent's file.
        kept = client.put(f"/api/drafts/{draft_id}", headers=HEADERS, json=base)
        assert kept.status_code == 200, kept.text
        assert [a["id"] for a in kept.json()["attachments"]] == [attachment_id]

        # The full-set form: keep by id (no bytes re-uploaded) + add a new upload.
        notes = base64.b64encode(b"bring passports").decode("ascii")
        merged = client.put(f"/api/drafts/{draft_id}", headers=HEADERS, json={
            **base,
            "attachments": [{"id": attachment_id}, {"filename": "notes.txt", "mime_type": "text/plain", "content_base64": notes}],
        })
        assert merged.status_code == 200, merged.text
        details = merged.json()["attachments"]
        assert [d["filename"] for d in details] == ["Quote.pdf", "notes.txt"]
        assert details[0]["file_ref"] == QUOTE_REF and details[0]["version"] == 1
        events = client.get(f"/api/conversations/{conversation_id}/events", headers=HEADERS).json()["events"]
        update = [e for e in events if e["type"] == "email.draft_updated"][-1]
        assert [d["filename"] for d in update["payload"]["attachment_details"]] == ["Quote.pdf", "notes.txt"]

        # Keeping an id the draft doesn't have is rejected, not silently dropped.
        unknown = client.put(f"/api/drafts/{draft_id}", headers=HEADERS, json={**base, "attachments": [{"id": "att_nope"}]})
        assert unknown.status_code == 422

        # The chip's Preview serves the exact stored bytes inline.
        preview = client.get(
            f"/api/drafts/{draft_id}/attachments/{attachment_id}", headers=HEADERS, params={"disposition": "inline"}
        )
        assert preview.status_code == 200 and preview.content == QUOTE_V1
        assert preview.headers["content-disposition"].startswith("inline")
        assert preview.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in preview.headers["content-security-policy"]
        assert client.get(f"/api/drafts/{draft_id}/attachments/att_nope", headers=HEADERS).status_code == 404

        sent = client.post(f"/api/drafts/{draft_id}/send", headers=HEADERS)
        assert sent.status_code == 200, sent.text
        assert [(a.filename, a.content) for a in driver.sent_messages[-1].attachments] == [
            ("Quote.pdf", QUOTE_V1), ("notes.txt", b"bring passports"),
        ]
        assert [a["filename"] for a in sent.json()["event"]["payload"]["attachments"]] == ["Quote.pdf", "notes.txt"]


def test_manual_send_expires_the_agents_real_send_draft_approval(tmp_path) -> None:
    runtime, driver, conversation_id = _seed(tmp_path)
    draft_id, _ = _reply_draft(runtime, conversation_id)
    blocked = _invoke(runtime, conversation_id, "email.send_draft", {"draft_id": draft_id})
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        assert client.post(f"/api/drafts/{draft_id}/send", headers=HEADERS).status_code == 200
    (expired,) = _events(runtime, conversation_id, EventType.APPROVAL_EXPIRED)
    assert expired.payload.request_id == blocked.approval_request_id
    assert asyncio.run(runtime.conversation_manager.get_pending_approvals("tenant_a", conversation_id)) == []
    assert len(driver.sent_messages) == 1


def test_file_content_route_inline_rules_and_versions(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V2)
    _write(runtime, conversation_id, "/workspace/page.html", b"<script>alert(1)</script>", mime="text/html")
    _write(runtime, conversation_id, "/workspace/logo.svg", b"<svg onload='alert(1)'/>", mime="image/svg+xml")
    _write(runtime, conversation_id, "/workspace/photo.png", b"\x89PNG\r\n", mime="image/png")
    url = f"/api/conversations/{conversation_id}/files/content"

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        def get(**params):
            return client.get(url, headers=HEADERS, params=params)

        pdf = get(ref=QUOTE_REF, disposition="inline")
        assert pdf.status_code == 200 and pdf.content == QUOTE_V2
        assert pdf.headers["content-disposition"].startswith("inline")
        assert pdf.headers["content-type"].startswith("application/pdf")
        assert pdf.headers["x-content-type-options"] == "nosniff"
        csp = pdf.headers["content-security-policy"]
        assert "sandbox" in csp and "default-src 'none'" in csp

        pinned = get(ref=QUOTE_REF, version=1)
        assert pinned.content == QUOTE_V1 and pinned.headers["content-disposition"].startswith("attachment")
        assert get(ref=QUOTE_REF, version=9).status_code == 422

        for ref in ("/workspace/page.html", "/workspace/logo.svg"):
            active = get(ref=ref, disposition="inline")
            assert active.status_code == 200
            assert active.headers["content-disposition"].startswith("attachment")  # never rendered inline
            assert active.headers["x-content-type-options"] == "nosniff"
            assert "sandbox" in active.headers["content-security-policy"]
        assert get(ref="/workspace/photo.png", disposition="inline").headers["content-disposition"].startswith("inline")
        assert get(ref=QUOTE_REF, disposition="render").status_code == 422


def test_plugin_file_route_is_header_authenticated(tmp_path) -> None:
    runtime, _, conversation_id = _seed(tmp_path)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V1)
    _write(runtime, conversation_id, QUOTE_REF, QUOTE_V2)
    url = f"/api/plugin/conversations/{conversation_id}/files/content"

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        session = client.post("/api/plugin/session", json={
            "provider": "generic", "auth_method": "token_exchange", "tenant_id": "tenant_a",
            "user_id": "user_a", "mailbox_ids": ["mailbox_a"], "external_token": "plugin-token",
        })
        assert session.status_code == 200, session.text
        token = session.json()["session_token"]

        # No session header → refused (the token is never accepted from the URL).
        assert client.get(url, params={"ref": QUOTE_REF, "session": token}).status_code in {401, 403}
        pinned = client.get(
            url, headers={"X-Plugin-Session": token}, params={"ref": QUOTE_REF, "version": 1, "disposition": "inline"}
        )
        assert pinned.status_code == 200 and pinned.content == QUOTE_V1
        assert pinned.headers["content-disposition"].startswith("inline")
        assert "sandbox" in pinned.headers["content-security-policy"]
