"""A draft must never go out twice: once the user sends (or discards) it by hand, the
agent's pending send approval is stale — approving it re-sent the same email live."""

from __future__ import annotations

import asyncio

from automailic.events import ApprovalRequestedPayload, EventSource, EventType, create_event
from automailic.tool_framework import ToolInvocationStatus

from tests.test_email_tools import seed_runtime


def _draft(registry, conversation_id: str) -> str:
    from tests.test_email_tools import invoke_tool

    created = invoke_tool(
        registry, conversation_id, "run_d", "email.compose",
        {"to": ["x@example.com"], "subject": "Unsubscribe", "body": "Please remove me.", "mode": "draft"},
    )
    assert created.status == ToolInvocationStatus.COMPLETED, created
    return created.result.data["draft_id"]


def test_send_draft_is_idempotent_after_a_manual_send(tmp_path) -> None:
    from tests.test_email_tools import grant_tool_approval, invoke_tool

    persistence, manager, registry, fake_driver, conversation_id = seed_runtime(tmp_path)
    draft_id = _draft(registry, conversation_id)
    # The user sends it from the editor: the route marks the artifact sent.
    artifact = persistence.get_artifact("tenant_a", draft_id)
    persistence.update_artifact("tenant_a", draft_id, {"state": "sent", "metadata": {**artifact.metadata, "sent_message_id": "<manual@example.com>"}})
    sent_before = len(fake_driver.sent_messages)

    blocked = invoke_tool(registry, conversation_id, "run_s", "email.send_draft", {"draft_id": draft_id})
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    grant_tool_approval(manager, conversation_id, blocked.approval_request_id or "missing")
    resumed = invoke_tool(
        registry, conversation_id, "run_s", "email.send_draft", {"draft_id": draft_id},
        approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
    )
    assert resumed.status == ToolInvocationStatus.COMPLETED
    assert resumed.result.data["already_sent"] is True
    assert resumed.result.data["message_id"] == "<manual@example.com>"
    assert len(fake_driver.sent_messages) == sent_before  # nothing went out again


def test_manual_send_expires_the_agents_pending_send_approval(tmp_path) -> None:
    _, manager, _, _, conversation_id = seed_runtime(tmp_path)
    asyncio.run(manager.append_event(
        "tenant_a", conversation_id,
        create_event(
            conversation_id, EventType.APPROVAL_REQUESTED, EventSource(kind="agent", identity="run_x"),
            ApprovalRequestedPayload(
                request_id="req_1", action_type="tool_call", description="Approve tool email.send_draft",
                target_call_id="call_1", target_draft_id="draft_1", urgency="normal",
            ),
        ),
        dispatch_wake=False,
    ))
    assert [e.payload.model_dump()["request_id"] for e in asyncio.run(manager.get_pending_approvals("tenant_a", conversation_id))] == ["req_1"]
    expired = asyncio.run(manager.expire_approvals_for_draft("tenant_a", conversation_id, "draft_1", reason="draft sent by the user"))
    assert expired == ["req_1"]
    assert asyncio.run(manager.get_pending_approvals("tenant_a", conversation_id)) == []
    # Unrelated drafts are untouched.
    assert asyncio.run(manager.expire_approvals_for_draft("tenant_a", conversation_id, "draft_other", reason="x")) == []
