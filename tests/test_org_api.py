"""Domain 10 T-E.1 — API routes for org management (invitations + shared mailboxes).

Tests the /api/org/* endpoints:
- POST /api/org/invitations — invite user (org_admin required)
- GET  /api/org/invitations — list invitations
- GET  /api/org/invitations/{id} — get invitation
- DELETE /api/org/invitations/{id} — revoke invitation
- POST /api/org/invitations/{id}/accept — accept invitation
- POST /api/org/shared-mailboxes — register shared mailbox (org_admin required)
- GET  /api/org/shared-mailboxes — list shared mailboxes
- POST /api/org/shared-mailboxes/{id}/viewers — map user to shared mailbox
- PUT  /api/org/shared-mailboxes/{id}/default-responder — set default responder
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from automailic.authz import ROLE_ORG_ADMIN
from automailic.domain import Tenant, User
from automailic.api import ApiSettings, create_app
from tests.support_setup_runtime import seed_setup_runtime


ADMIN_ROLES_HEADER = {"X-Actor-Roles": ROLE_ORG_ADMIN}


def _build_client(tmp_path) -> TestClient:
    """Create a TestClient backed by a seed runtime with a single tenant."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    return TestClient(app)


def test_invite_user_requires_org_admin(tmp_path) -> None:
    client = _build_client(tmp_path)

    response = client.post(
        "/api/org/invitations",
        headers={"X-Tenant-Id": "tenant_a"},  # No X-Actor-Roles = member
        json={"email": "new@example.com"},
    )
    assert response.status_code == 403


def test_invite_user_creates_pending_invitation(tmp_path) -> None:
    client = _build_client(tmp_path)

    response = client.post(
        "/api/org/invitations",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"email": "new@example.com", "roles": ["mailbox_admin:mbx1"], "ttl_hours": 48},
    )
    assert response.status_code == 200
    inv = response.json()["invitation"]
    assert inv["email"] == "new@example.com"
    assert inv["status"] == "pending"
    assert inv["roles"] == ["mailbox_admin:mbx1"]
    assert "token" in inv


def test_list_invitations_returns_all(tmp_path) -> None:
    client = _build_client(tmp_path)

    for email in ["a@example.com", "b@example.com"]:
        client.post(
            "/api/org/invitations",
            headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
            json={"email": email},
        )

    response = client.get(
        "/api/org/invitations",
        headers={"X-Tenant-Id": "tenant_a"},
    )
    assert response.status_code == 200
    invitations = response.json()["invitations"]
    assert len(invitations) == 2


def test_get_invitation_by_id(tmp_path) -> None:
    client = _build_client(tmp_path)

    create_resp = client.post(
        "/api/org/invitations",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"email": "new@example.com"},
    )
    inv_id = create_resp.json()["invitation"]["id"]

    response = client.get(
        f"/api/org/invitations/{inv_id}",
        headers={"X-Tenant-Id": "tenant_a"},
    )
    assert response.status_code == 200
    assert response.json()["invitation"]["id"] == inv_id


def test_get_invitation_not_found(tmp_path) -> None:
    client = _build_client(tmp_path)

    response = client.get(
        "/api/org/invitations/nonexistent",
        headers={"X-Tenant-Id": "tenant_a"},
    )
    assert response.status_code == 404


def test_revoke_invitation(tmp_path) -> None:
    client = _build_client(tmp_path)

    create_resp = client.post(
        "/api/org/invitations",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"email": "target@example.com"},
    )
    inv_id = create_resp.json()["invitation"]["id"]

    revoke_resp = client.delete(
        f"/api/org/invitations/{inv_id}",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
    )
    assert revoke_resp.status_code == 200
    assert revoke_resp.json()["invitation"]["status"] == "revoked"


def test_revoke_invitation_requires_org_admin(tmp_path) -> None:
    client = _build_client(tmp_path)

    create_resp = client.post(
        "/api/org/invitations",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"email": "target@example.com"},
    )
    inv_id = create_resp.json()["invitation"]["id"]

    revoke_resp = client.delete(
        f"/api/org/invitations/{inv_id}",
        headers={"X-Tenant-Id": "tenant_a"},  # No roles
    )
    assert revoke_resp.status_code == 403


def test_accept_invitation_provisions_user_and_mailbox(tmp_path) -> None:
    client = _build_client(tmp_path)

    create_resp = client.post(
        "/api/org/invitations",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"email": "newuser@example.com"},
    )
    inv = create_resp.json()["invitation"]
    inv_id = inv["id"]
    token = inv["token"]

    accept_resp = client.post(
        f"/api/org/invitations/{inv_id}/accept",
        headers={"X-Tenant-Id": "tenant_a"},
        json={"token": token, "user_id": "new_user_1", "display_name": "New User"},
    )
    assert accept_resp.status_code == 200
    body = accept_resp.json()
    assert body["invitation"]["status"] == "accepted"
    assert body["user"]["id"] == "new_user_1"
    assert body["mailbox"]["user_id"] == "new_user_1"


def test_accept_invitation_with_wrong_token_returns_404(tmp_path) -> None:
    client = _build_client(tmp_path)

    create_resp = client.post(
        "/api/org/invitations",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"email": "newuser@example.com"},
    )
    inv_id = create_resp.json()["invitation"]["id"]

    accept_resp = client.post(
        f"/api/org/invitations/{inv_id}/accept",
        headers={"X-Tenant-Id": "tenant_a"},
        json={"token": "wrong_token", "user_id": "ghost"},
    )
    assert accept_resp.status_code == 404


def test_register_shared_mailbox_requires_org_admin(tmp_path) -> None:
    client = _build_client(tmp_path)

    response = client.post(
        "/api/org/shared-mailboxes",
        headers={"X-Tenant-Id": "tenant_a"},  # No roles
        json={"mailbox_id": "sales-mbx", "address": "sales@example.com"},
    )
    assert response.status_code == 403


def test_register_shared_mailbox_creates_record(tmp_path) -> None:
    client = _build_client(tmp_path)

    response = client.post(
        "/api/org/shared-mailboxes",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={
            "mailbox_id": "sales-mbx",
            "address": "sales@example.com",
            "display_name": "Sales",
            "is_distribution_list": False,
        },
    )
    assert response.status_code == 200
    shared = response.json()["shared_mailbox"]
    assert shared["address"] == "sales@example.com"
    assert shared["display_name"] == "Sales"


def test_list_shared_mailboxes(tmp_path) -> None:
    client = _build_client(tmp_path)

    for mbx_id, address in [("dl-support", "support@example.com"), ("dl-sales", "sales@example.com")]:
        client.post(
            "/api/org/shared-mailboxes",
            headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
            json={"mailbox_id": mbx_id, "address": address, "is_distribution_list": True},
        )

    response = client.get(
        "/api/org/shared-mailboxes",
        headers={"X-Tenant-Id": "tenant_a"},
    )
    assert response.status_code == 200
    assert len(response.json()["shared_mailboxes"]) == 2


def test_map_user_to_shared_mailbox(tmp_path) -> None:
    client = _build_client(tmp_path)

    client.post(
        "/api/org/shared-mailboxes",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"mailbox_id": "sales-mbx", "address": "sales@example.com"},
    )

    response = client.post(
        "/api/org/shared-mailboxes/sales-mbx/viewers",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"user_id": "user_a"},
    )
    assert response.status_code == 200
    assert "user_a" in response.json()["shared_mailbox"]["viewer_user_ids"]


def test_set_default_responder(tmp_path) -> None:
    client = _build_client(tmp_path)

    client.post(
        "/api/org/shared-mailboxes",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"mailbox_id": "sales-mbx", "address": "sales@example.com"},
    )

    response = client.put(
        "/api/org/shared-mailboxes/sales-mbx/default-responder",
        headers={"X-Tenant-Id": "tenant_a", **ADMIN_ROLES_HEADER},
        json={"responder_user_id": "user_a", "author_name": "Sales Team"},
    )
    assert response.status_code == 200
    shared = response.json()["shared_mailbox"]
    assert shared["default_responder_user_id"] == "user_a"
    assert shared["default_author_name"] == "Sales Team"
