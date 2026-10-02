from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.events import (
    ApprovalRequestedPayload,
    EventSource,
    EventType,
    create_event,
)

from tests.support_setup_runtime import seed_setup_runtime

H = {"X-Tenant-Id": "tenant_a"}


def _append_approval(runtime, conversation_id: str, request_id: str, urgency: str = "normal") -> None:
    asyncio.run(
        runtime.conversation_manager.append_event(
            "tenant_a",
            conversation_id,
            create_event(
                conversation_id,
                EventType.APPROVAL_REQUESTED,
                EventSource(kind="agent", identity="run_approval"),
                ApprovalRequestedPayload(
                    request_id=request_id,
                    action_type="tool_call",
                    description="Approve draft send",
                    target_call_id=f"call-{request_id}",
                    urgency=urgency,
                ),
            ),
            dispatch_wake=False,
        )
    )


def test_alerts_surface_pending_approvals_and_auto_resolve(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        empty = client.get("/api/alerts", headers=H)
        assert empty.status_code == 200
        assert empty.json()["alerts"] == []
        assert empty.json()["badge"] == 0

        _append_approval(runtime, conversation_id, "req-1")

        listed = client.get("/api/alerts", headers=H).json()
        assert len(listed["alerts"]) == 1
        alert = listed["alerts"][0]
        assert alert["category"] == "approval"
        assert alert["severity"] == "warning"  # needs you
        assert listed["badge"] == 1
        assert client.get("/api/alerts/badge", headers=H).json()["count"] == 1

        alert_id = alert["id"]

        # Acknowledging marks it seen without resolving the underlying approval.
        ack = client.post(f"/api/alerts/{alert_id}/ack", headers=H)
        assert ack.status_code == 200
        assert ack.json()["alert"]["state"] == "seen"
        # Still needs you (ack != resolve), and reconcile keeps it (approval still pending).
        assert client.get("/api/alerts/badge", headers=H).json()["count"] == 1

        # Granting the approval auto-resolves the alert (self-clearing lifecycle).
        approve = client.post(
            f"/api/conversations/{conversation_id}/approve",
            headers=H,
            json={"request_id": "req-1", "comment": "ok"},
        )
        assert approve.status_code == 200

        after = client.get("/api/alerts", headers=H).json()
        assert after["alerts"] == []
        assert after["badge"] == 0

        resolved = client.get("/api/alerts?include_resolved=true", headers=H).json()
        assert any(
            a["id"] == alert_id and a["state"] == "resolved" for a in resolved["alerts"]
        )


def test_high_urgency_approval_is_critical(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        _append_approval(runtime, conversation_id, "req-urgent", urgency="high")
        alerts = client.get("/api/alerts", headers=H).json()["alerts"]
        assert alerts[0]["severity"] == "critical"


def test_unknown_alert_action_rejected(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        _append_approval(runtime, conversation_id, "req-1")
        alert_id = client.get("/api/alerts", headers=H).json()["alerts"][0]["id"]
        assert client.post(f"/api/alerts/{alert_id}/frobnicate", headers=H).status_code == 400
        assert client.post("/api/alerts/nope/ack", headers=H).status_code == 404
