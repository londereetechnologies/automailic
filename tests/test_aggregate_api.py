from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.events import ApprovalRequestedPayload, EventSource, EventType, create_event

from tests.support_setup_runtime import seed_setup_runtime

H = {"X-Tenant-Id": "tenant_a"}


def _append_approval(runtime, conversation_id: str, request_id: str) -> None:
    asyncio.run(
        runtime.conversation_manager.append_event(
            "tenant_a",
            conversation_id,
            create_event(
                conversation_id,
                EventType.APPROVAL_REQUESTED,
                EventSource(kind="agent", identity="run"),
                ApprovalRequestedPayload(
                    request_id=request_id,
                    action_type="tool_call",
                    description="approve",
                    target_call_id=f"c-{request_id}",
                    urgency="normal",
                ),
            ),
            dispatch_wake=False,
        )
    )


def test_aggregate_rule_crud_and_breach(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        created = client.post(
            "/api/aggregate-rules",
            headers=H,
            json={"name": "Approval queue", "category": "approval", "threshold": 0},
        )
        assert created.status_code == 200
        rule_id = created.json()["aggregate_rule"]["id"]

        assert len(client.get("/api/aggregate-rules", headers=H).json()["aggregate_rules"]) == 1

        # No approvals yet → no aggregate breach.
        alerts = client.get("/api/alerts", headers=H).json()["alerts"]
        assert not any(a["category"] == "aggregate" for a in alerts)

        # A pending approval pushes the category depth over 0 → one breach alert.
        _append_approval(runtime, conversation_id, "req-1")
        alerts = client.get("/api/alerts", headers=H).json()["alerts"]
        breaches = [a for a in alerts if a["category"] == "aggregate"]
        assert len(breaches) == 1
        assert breaches[0]["source"]["queue_filter"] == {"alert_category": "approval"}

        deleted = client.delete(f"/api/aggregate-rules/{rule_id}", headers=H)
        assert deleted.status_code == 200
        assert client.get("/api/aggregate-rules", headers=H).json()["aggregate_rules"] == []
