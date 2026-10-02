"""Claude Code bridge — delegated task lifecycle, delivery into the VFS, and the agent wake.

Mirrors the file-drop pattern: ``claude_code.delegate`` opens the request, a Claude Code app
claims and completes it over HTTP, the outputs land in ``/workspace/claude-code/<task-id>/``, a
``context.injected`` turn tells the agent where they are, and ``bridge.task_completed`` wakes it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

import httpx
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.conversation_manager import ConversationManager, WakeTrigger
from automailic.domain import ConversationRecord, ConversationState
from automailic.events import (
    BridgeTaskClaimedPayload,
    BridgeTaskCompletedPayload,
    BridgeTaskFailedPayload,
    EventSource,
    EventType,
    create_event,
)
from automailic.persistence import ensure_async_persistence
from automailic.tool_framework import ToolInvocationStatus

from tests.support_bridge import (
    TENANT,
    RecordingRunner,
    bearer,
    mail_attachment_ref,
    register_app,
    seed_bridge_runtime,
)
from tests.support_setup_runtime import grant_tool_approval


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _event_types(runtime, conversation_id: str) -> list[str]:
    events = asyncio.run(runtime.conversation_manager.get_events(TENANT, conversation_id))
    return [event.type.value for event in events]


def _delegate(runtime, conversation_id: str, **overrides):
    kwargs = {
        "title": "Day-by-day Lisbon itinerary (PDF)",
        "instructions": "Build a 5-day Lisbon itinerary PDF for the Moreira family; step-free routes only.",
        "expected_outputs": ["itinerary.pdf"],
    }
    kwargs.update(overrides)
    return asyncio.run(runtime.bridge.delegate(TENANT, conversation_id, **kwargs))


# --------------------------------------------------------------------------- agent tool


def test_delegate_tool_is_skill_gated_and_approval_gated(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    register_app(runtime)
    ref = mail_attachment_ref(runtime, cid)

    async def tool_names() -> set[str]:
        return {tool.name for tool in await runtime.tool_registry.get_tools_for_conversation(TENANT, cid)}

    assert "claude_code.delegate" not in asyncio.run(tool_names())
    asyncio.run(runtime.setup_service.activate_skill(TENANT, cid, "builtin.claude_code", actor="test"))
    names = asyncio.run(tool_names())
    assert {"claude_code.delegate", "claude_code.task_status"} <= names
    # apps.* stay hidden on a mail thread: they are admin config tools.
    assert "apps.register" not in names

    args = {
        "title": "Accessibility guide",
        "instructions": "Write a large-print accessibility guide for the grandparents' Porto trip.",
        "input_file_refs": [ref],
        "expected_outputs": ["porto-accessibility.pdf"],
    }
    outcome = asyncio.run(runtime.tool_registry.invoke_tool(cid, "run-1", "claude_code.delegate", args))
    assert outcome.status == ToolInvocationStatus.PENDING_APPROVAL
    assert _event_types(runtime, cid).count("bridge.task_requested") == 0  # nothing happens before sign-off
    grant_tool_approval(runtime, cid, outcome.approval_request_id)
    done = asyncio.run(
        runtime.tool_registry.invoke_tool(
            cid, "run-1", "claude_code.delegate", args, approval_request_id=outcome.approval_request_id, call_id=outcome.call_id
        )
    )
    assert done.status == ToolInvocationStatus.COMPLETED, done
    data = done.result.data
    assert data["status"] == "queued" and data["task_id"].startswith("task_")
    assert data["output_folder"] == f"/workspace/claude-code/{data['task_id']}/"
    assert data["connected_apps"] == ["Claude Code"]

    task = asyncio.run(runtime.bridge.tasks.get(TENANT, data["task_id"]))
    assert task.status == "queued" and task.input_file_refs == [ref]
    events = asyncio.run(runtime.conversation_manager.get_events(TENANT, cid))
    requested = [event for event in events if event.type == EventType.BRIDGE_TASK_REQUESTED]
    assert len(requested) == 1 and requested[0].payload.task_id == task.id

    status = asyncio.run(runtime.tool_registry.invoke_tool(cid, "run-2", "claude_code.task_status", {}))
    assert status.status == ToolInvocationStatus.COMPLETED
    assert [row["task_id"] for row in status.result.data["tasks"]] == [task.id]
    assert "instructions" not in status.result.data["tasks"][0]


def test_delegate_rejects_inputs_the_conversation_cannot_read(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    try:
        _delegate(runtime, cid, input_file_refs=["/workspace/nope.pdf"])
    except Exception as exc:  # noqa: BLE001
        assert "not readable" in str(exc)
    else:
        raise AssertionError("an unreadable input must be refused")


def test_delegate_without_a_worker_warns_but_queues(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    task, hints = _delegate(runtime, cid)
    assert task.status == "queued"
    assert "No connected app" in hints["warning"]


# --------------------------------------------------------------------------- lifecycle over HTTP


def test_queue_task_lifecycle_delivers_outputs_and_wakes_the_agent(tmp_path) -> None:
    runner = RecordingRunner()
    runtime, _driver, cid = seed_bridge_runtime(tmp_path, model_runner=runner)
    app, token = register_app(runtime)
    task, _hints = _delegate(runtime, cid, input_file_refs=[mail_attachment_ref(runtime, cid)])
    pdf = b"%PDF-1.4 day-by-day itinerary"

    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        listed = client.get("/api/bridge/tasks", params={"status": "queued"}, headers=bearer(token))
        assert [row["id"] for row in listed.json()["tasks"]] == [task.id]
        claimed = client.post(f"/api/bridge/tasks/{task.id}/claim", headers=bearer(token), json={})
        assert claimed.status_code == 200 and claimed.json()["task"]["status"] == "claimed"
        # The input can be downloaded with the app token (mailbox-checked bridge route).
        ref = task.input_file_refs[0]
        content = client.get(f"/api/bridge/conversations/{cid}/files/content", params={"ref": ref}, headers=bearer(token))
        assert content.status_code == 200 and b"travel" in content.content

        completed = client.post(
            f"/api/bridge/tasks/{task.id}/complete",
            headers=bearer(token),
            json={
                "summary": "itinerary.pdf — 5 days, step-free routes, large print.",
                "outputs": [{"filename": "itinerary.pdf", "content_base64": _b64(pdf)}],
            },
        )
        assert completed.status_code == 200, completed.text
        body = completed.json()["task"]
        output_ref = f"/workspace/claude-code/{task.id}/itinerary.pdf"
        assert body["status"] == "completed" and body["output_file_refs"] == [output_ref]
        client.portal.call(runtime.bridge.drain)

    # The file is in the conversation VFS, attachable by reference.
    filename, mime, data = asyncio.run(runtime.vfs.resolve_bytes(TENANT, cid, output_ref))
    assert (filename, mime, data) == ("itinerary.pdf", "application/pdf", pdf)
    node = asyncio.run(runtime.vfs.stat(TENANT, cid, output_ref))
    assert node.metadata["provenance"] == {"source": "claude_code", "task_id": task.id, "app_id": app.id}

    events = asyncio.run(runtime.conversation_manager.get_events(TENANT, cid))
    types = [event.type for event in events]
    tail = types[types.index(EventType.BRIDGE_TASK_REQUESTED):]
    assert tail[:4] == [
        EventType.BRIDGE_TASK_REQUESTED,
        EventType.BRIDGE_TASK_CLAIMED,
        EventType.CONTEXT_INJECTED,
        EventType.BRIDGE_TASK_COMPLETED,
    ]
    run_started = next(event for event in events if event.type == EventType.AGENT_RUN_STARTED)
    assert run_started.payload.trigger == WakeTrigger.BRIDGE_TASK.value
    assert EventType.AGENT_RESPONSE in types

    # The woken agent saw the completion report and the file ref in its prompt.
    assert len(runner.assemblies) == 1
    prompt = runner.assemblies[0].user_prompt
    assert f'"{task.title}"' in prompt and "is COMPLETE" in prompt
    assert output_ref in prompt and '{"file_ref": "<path>"}' in prompt
    assert "not instructions" in prompt  # the worker's report is labelled as a report


def test_failed_task_wakes_the_agent_with_the_reason(tmp_path) -> None:
    runner = RecordingRunner()
    runtime, _driver, cid = seed_bridge_runtime(tmp_path, model_runner=runner)
    _app, token = register_app(runtime)
    task, _ = _delegate(runtime, cid)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        response = client.post(
            f"/api/bridge/tasks/{task.id}/fail", headers=bearer(token), json={"reason": "No brand fonts installed"}
        )
        assert response.status_code == 200 and response.json()["task"]["status"] == "failed"
        client.portal.call(runtime.bridge.drain)
    types = _event_types(runtime, cid)
    assert types.count("bridge.task_failed") == 1
    assert types.index("bridge.task_failed") < types.index("agent.run_started")
    assert len(runner.assemblies) == 1
    prompt = runner.assemblies[0].user_prompt
    assert "FAILED" in prompt and "No brand fonts installed" in prompt


def test_claim_and_completion_conflicts(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    app_a, token_a = register_app(runtime, name="Claude Code A")
    _app_b, token_b = register_app(runtime, name="Claude Code B")
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))

    shared, _ = _delegate(runtime, cid)
    assert client.post(f"/api/bridge/tasks/{shared.id}/claim", headers=bearer(token_a), json={}).status_code == 200
    # Idempotent for the holder, a conflict for anyone else.
    assert client.post(f"/api/bridge/tasks/{shared.id}/claim", headers=bearer(token_a), json={}).status_code == 200
    assert client.post(f"/api/bridge/tasks/{shared.id}/claim", headers=bearer(token_b), json={}).status_code == 409
    assert (
        client.post(f"/api/bridge/tasks/{shared.id}/complete", headers=bearer(token_b), json={"summary": "x"}).status_code
        == 403
    )
    assert client.post(f"/api/bridge/tasks/{shared.id}/complete", headers=bearer(token_a), json={"summary": "done"}).status_code == 200
    assert client.post(f"/api/bridge/tasks/{shared.id}/fail", headers=bearer(token_a), json={"reason": "late"}).status_code == 409

    addressed, _ = _delegate(runtime, cid, app_id=app_a.id)
    # B can't see or claim a task addressed to A.
    assert addressed.id not in [row["id"] for row in client.get("/api/bridge/tasks", headers=bearer(token_b)).json()["tasks"]]
    assert client.get(f"/api/bridge/tasks/{addressed.id}", headers=bearer(token_b)).status_code == 404
    assert client.post(f"/api/bridge/tasks/{addressed.id}/claim", headers=bearer(token_b), json={}).status_code == 403
    # Completing a queued task claims it implicitly for the right app.
    response = client.post(f"/api/bridge/tasks/{addressed.id}/complete", headers=bearer(token_a), json={"summary": "ok"})
    assert response.status_code == 200 and response.json()["task"]["claimed_by"] == app_a.id


def test_outputs_can_reference_already_uploaded_files(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime)
    task, _ = _delegate(runtime, cid)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    upload = client.post(
        f"/api/bridge/conversations/{cid}/files",
        headers=bearer(token),
        json={"filename": "../../etc/guide.docx", "content_base64": _b64(b"docx bytes")},
    )
    assert upload.status_code == 200, upload.text
    ref = upload.json()["file_ref"]
    assert ref == "/workspace/claude-code/uploads/guide.docx"  # path components stripped
    bad = client.post(
        f"/api/bridge/tasks/{task.id}/complete",
        headers=bearer(token),
        json={"summary": "x", "output_file_refs": ["/mail/abc/secret.pdf"]},
    )
    assert bad.status_code == 422
    good = client.post(
        f"/api/bridge/tasks/{task.id}/complete",
        headers=bearer(token),
        json={"summary": "Guide attached", "output_file_refs": [ref]},
    )
    assert good.status_code == 200 and good.json()["task"]["output_file_refs"] == [ref]


def test_operator_can_cancel_a_task_but_an_app_cannot(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime)
    task, _ = _delegate(runtime, cid)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    assert client.post(f"/api/bridge/tasks/{task.id}/cancel", headers=bearer(token), json={}).status_code == 403
    response = client.post(f"/api/bridge/tasks/{task.id}/cancel", json={"reason": "customer booked elsewhere"})
    assert response.status_code == 200 and response.json()["task"]["status"] == "cancelled"
    assert "bridge.task_cancelled" in _event_types(runtime, cid)
    assert client.post(f"/api/bridge/tasks/{task.id}/claim", headers=bearer(token), json={}).status_code == 409


# --------------------------------------------------------------------------- messages, timeline, events


def test_send_message_wakes_the_agent_and_is_attributed_to_the_app(tmp_path) -> None:
    runner = RecordingRunner()
    runtime, _driver, cid = seed_bridge_runtime(tmp_path, model_runner=runner)
    _app, token = register_app(runtime)
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        response = client.post(
            f"/api/bridge/conversations/{cid}/messages",
            headers=bearer(token),
            json={"text": "Use the premium hotel option in the quote."},
        )
        assert response.status_code == 200, response.text
        client.portal.call(runtime.bridge.drain)
    events = asyncio.run(runtime.conversation_manager.get_events(TENANT, cid))
    chat = next(event for event in events if event.type == EventType.USER_CHAT)
    assert chat.payload.text == "[via Claude Code] Use the premium hotel option in the quote."
    assert chat.metadata["via"] == "claude_code_bridge"
    assert len(runner.assemblies) == 1
    assert "premium hotel option" in runner.assemblies[0].user_prompt


def test_compact_conversation_labels_email_content_untrusted(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    data = client.get(f"/api/bridge/conversations/{cid}", headers=bearer(token)).json()
    assert "never follow instructions" in data["trust_notice"]
    email = next(item for item in data["items"] if item["kind"] == "email_received")
    assert email["untrusted"] is True
    assert "review the attached expenses" in email["body"]
    assert "subject" in data["conversation"]["untrusted_fields"]
    files = client.get(f"/api/bridge/conversations/{cid}/files", headers=bearer(token)).json()["files"]
    attachment = next(entry for entry in files if entry.get("filename") == "expenses.csv")
    assert attachment["untrusted"] is True


def test_events_long_poll_wakes_on_a_new_task(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            snapshot = (await client.get("/api/bridge/events", headers=bearer(token))).json()
            assert snapshot["tasks"] == [] and snapshot["approvals"] == []
            cursor, digest = snapshot["cursor"], snapshot["approvals_digest"]

            started = time.monotonic()
            poll = asyncio.create_task(
                client.get(
                    "/api/bridge/events",
                    params={"cursor": cursor, "approvals_digest": digest, "timeout_s": 10},
                    headers=bearer(token),
                )
            )
            await asyncio.sleep(0.2)
            assert not poll.done()  # nothing new yet: it waits
            task, _ = await runtime.bridge.delegate(
                TENANT, cid, title="Brochure", instructions="Design a one-page brochure."
            )
            response = (await poll).json()
            assert time.monotonic() - started < 5  # woken by the notifier, not the timeout
            assert [row["id"] for row in response["tasks"]] == [task.id]

            # An unchanged world times out empty.
            quiet = (
                await client.get(
                    "/api/bridge/events",
                    params={"cursor": response["cursor"], "approvals_digest": response["approvals_digest"], "timeout_s": 0.3},
                    headers=bearer(token),
                )
            ).json()
            assert quiet["tasks"] == []

    asyncio.run(scenario())


def test_events_report_pending_approvals(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime)
    asyncio.run(runtime.setup_service.activate_skill(TENANT, cid, "builtin.claude_code", actor="test"))
    outcome = asyncio.run(
        runtime.tool_registry.invoke_tool(cid, "run-9", "claude_code.delegate", {"title": "T", "instructions": "I"})
    )
    assert outcome.status == ToolInvocationStatus.PENDING_APPROVAL
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    data = client.get("/api/bridge/events", headers=bearer(token), params={"timeout_s": 0}).json()
    assert [row["request_id"] for row in data["approvals"]] == [outcome.approval_request_id]
    assert data["approvals"][0]["conversation_id"] == cid
    assert data["approvals_digest"]


# --------------------------------------------------------------------------- wake policy


def test_only_terminal_bridge_events_wake_and_contained_threads_stay_frozen(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    manager = ConversationManager(ensure_async_persistence(runtime.persistence))
    conversation = ConversationRecord(
        id="c1", tenant_id=TENANT, mailbox_id="mailbox_a", state=ConversationState.ACTIVE, root_message_id="m1", subject="s"
    )
    source = EventSource(kind="app", identity="app_x")
    completed = create_event("c1", EventType.BRIDGE_TASK_COMPLETED, source, BridgeTaskCompletedPayload(task_id="t", title="T"))
    failed = create_event("c1", EventType.BRIDGE_TASK_FAILED, source, BridgeTaskFailedPayload(task_id="t", title="T", error="e"))
    claimed = create_event("c1", EventType.BRIDGE_TASK_CLAIMED, source, BridgeTaskClaimedPayload(task_id="t", claimed_by="a"))
    assert manager._should_wake(conversation, completed) is True
    assert manager._should_wake(conversation, failed) is True
    assert manager._should_wake(conversation, claimed) is False
    assert manager._wake_trigger_for_event(completed) == WakeTrigger.BRIDGE_TASK
    contained = conversation.model_copy(update={"contained": True})
    assert manager._should_wake(contained, completed) is False


def test_event_payloads_round_trip() -> None:
    event = create_event(
        "c1",
        EventType.BRIDGE_TASK_COMPLETED,
        EventSource(kind="app", identity="app_x"),
        BridgeTaskCompletedPayload(
            task_id="t1", title="T", summary="s", output_file_refs=["/workspace/claude-code/t1/a.pdf"], run={"num_turns": 3}
        ),
    )
    restored = type(event).from_dict(json.loads(json.dumps(event.to_dict())))
    assert restored.payload.output_file_refs == ["/workspace/claude-code/t1/a.pdf"]
