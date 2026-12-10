"""Parallel writes to one conversation don't undo each other. The agent can call
``skills.activate`` alongside a tool that raises an approval card; both read the
conversation, change one field and save it whole, so without a lock the later save dropped
the activated skill (the batch tools it unlocks then looked missing)."""

from __future__ import annotations

import asyncio

from automailic.events import ApprovalRequestedPayload, EventSource, EventType, create_event

from tests.support_setup_runtime import seed_setup_runtime

TENANT = "tenant_a"


def test_a_skill_activated_beside_an_approval_card_stays_active(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    persistence = runtime.setup_service._persistence
    original_get = persistence.get_conversation

    async def slow_get(*args, **kwargs):
        record = await original_get(*args, **kwargs)
        await asyncio.sleep(0.05)  # widen the read-to-save window so the two writers overlap
        return record

    persistence.get_conversation = slow_get
    if runtime.conversation_manager._persistence is not persistence:
        runtime.conversation_manager._persistence.get_conversation = slow_get

    approval = create_event(
        conversation_id,
        EventType.APPROVAL_REQUESTED,
        EventSource(kind="system", identity="test"),
        ApprovalRequestedPayload(
            request_id="req_1", action_type="tool_call", description="admin.enter", urgency="normal"
        ),
    )

    async def both() -> None:
        await asyncio.gather(
            runtime.setup_service.activate_skill(TENANT, conversation_id, "builtin.inbox_triage", actor="agent"),
            runtime.conversation_manager.append_event(TENANT, conversation_id, approval, dispatch_wake=False),
        )

    before = asyncio.run(original_get(TENANT, conversation_id)).pending_approvals
    asyncio.run(both())
    after = asyncio.run(original_get(TENANT, conversation_id))
    assert "builtin.inbox_triage" in after.active_skills
    assert after.pending_approvals == before + 1
