from __future__ import annotations

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app

from tests.support_setup_runtime import seed_setup_runtime

H = {"X-Tenant-Id": "tenant_a"}


def test_create_list_delete_watch(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    with TestClient(app) as client:
        assert client.get("/api/watches", headers=H).json()["watches"] == []

        created = client.post(
            "/api/watches",
            headers=H,
            json={"sender_domain": "acme.com", "about": "renewal", "mode": "once"},
        )
        assert created.status_code == 200
        watch = created.json()["watch"]
        assert watch["mode"] == "once"
        assert watch["one_shot"] is True
        assert watch["match"]["sender_domain"] == "acme.com"
        assert watch["match"]["subject"] == "renewal"

        # The watch is a step tagged `watch` in the acting user's mailbox program, created
        # by that user. NOTE: this currently fails because the program store drops
        # `created_by` on the render/parse round-trip (program/render.py step_payload never
        # writes it; program/parse.py defaults it to "program.put"), so the route's
        # `rule.created_by == user_id` filter never matches a persisted step.
        listed = client.get("/api/watches", headers=H).json()["watches"]
        assert [w["id"] for w in listed] == [watch["id"]]

        deleted = client.delete(f"/api/watches/{watch['id']}", headers=H)
        assert deleted.status_code == 200
        assert client.get("/api/watches", headers=H).json()["watches"] == []


def test_every_mode_is_a_standing_escalation(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        created = client.post(
            "/api/watches",
            headers=H,
            json={"sender": "vip@acme.com", "mode": "every", "label": "VIP"},
        )
        watch = created.json()["watch"]
        assert watch["mode"] == "every"
        assert watch["one_shot"] is False
        assert watch["label"] == "VIP"


def test_watch_requires_a_condition(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        assert client.post("/api/watches", headers=H, json={"mode": "once"}).status_code == 400
