"""Domain 10 T-E.1 — InvitationService tests.

Covers:
- invite_user (requires org_admin; creates a pending invitation with token)
- revoke_invitation (requires org_admin; non-PENDING raises AlreadyUsed)
- accept_invitation (validates token; provisions User + Mailbox; transitions to accepted)
- Expiry enforcement
- register_shared_mailbox / map_user_to_shared_mailbox / set_default_responder
- list_invitations / list_shared_mailboxes
- Role-gating: every org-write op raises InsufficientPermissionsError for non-admin actors
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from automailic.authz import ROLE_ORG_ADMIN
from automailic.domain import (
    InvitationStatus,
    Mailbox,
    Tenant,
    User,
    utc_now,
)
from automailic.identity import (
    InsufficientPermissionsError,
    InvitationAlreadyUsedError,
    InvitationExpiredError,
    InvitationNotFoundError,
    InvitationService,
)
from automailic.persistence import PersistenceNotFoundError, SQLitePersistenceDriver


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def make_driver(tmp_path) -> SQLitePersistenceDriver:
    driver = SQLitePersistenceDriver(tmp_path / "test.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_tenant(Tenant(id="tenant_b", name="Tenant B"))
    # Seed an org_admin user for tenant_a.
    driver.upsert_user(
        User(
            id="admin_a",
            tenant_id="tenant_a",
            email="admin@example.com",
            roles=[ROLE_ORG_ADMIN],
        )
    )
    return driver


def make_service(driver: SQLitePersistenceDriver) -> InvitationService:
    return InvitationService(driver)


ADMIN_ROLES = [ROLE_ORG_ADMIN]
MEMBER_ROLES: list[str] = []


# ---------------------------------------------------------------------------
# Invitation lifecycle
# ---------------------------------------------------------------------------


def test_invite_user_creates_pending_invitation(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    inv = svc.invite_user(
        "tenant_a",
        "newuser@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
        roles=["mailbox_admin:mbx1"],
        ttl_hours=48,
    )

    assert inv.tenant_id == "tenant_a"
    assert inv.email == "newuser@example.com"
    assert inv.status == InvitationStatus.PENDING
    assert len(inv.token) > 16  # opaque secret
    assert inv.roles == ["mailbox_admin:mbx1"]
    assert inv.expires_at is not None


def test_invite_user_requires_org_admin(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    with pytest.raises(InsufficientPermissionsError):
        svc.invite_user(
            "tenant_a",
            "newuser@example.com",
            inviter_user_id="admin_a",
            actor_roles=MEMBER_ROLES,
        )


def test_revoke_invitation_transitions_to_revoked(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    inv = svc.invite_user(
        "tenant_a",
        "target@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
    )
    revoked = svc.revoke_invitation("tenant_a", inv.id, actor_roles=ADMIN_ROLES)

    assert revoked.status == InvitationStatus.REVOKED
    assert revoked.revoked_at is not None


def test_revoke_invitation_requires_org_admin(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    inv = svc.invite_user(
        "tenant_a",
        "target@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
    )
    with pytest.raises(InsufficientPermissionsError):
        svc.revoke_invitation("tenant_a", inv.id, actor_roles=MEMBER_ROLES)


def test_revoke_nonpending_invitation_raises(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    inv = svc.invite_user(
        "tenant_a",
        "target@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
    )
    # Revoke once.
    svc.revoke_invitation("tenant_a", inv.id, actor_roles=ADMIN_ROLES)
    # Second revoke should fail: not PENDING.
    with pytest.raises(InvitationAlreadyUsedError):
        svc.revoke_invitation("tenant_a", inv.id, actor_roles=ADMIN_ROLES)


def test_accept_invitation_provisions_user_and_mailbox(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    inv = svc.invite_user(
        "tenant_a",
        "newuser@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
        roles=["mailbox_admin:mbx1"],
    )
    updated_inv, user, mailbox = svc.accept_invitation(
        "tenant_a",
        inv.token,
        user_id="new_user_1",
        display_name="New User",
    )

    # Invitation transitions to accepted.
    assert updated_inv.status == InvitationStatus.ACCEPTED
    assert updated_inv.accepted_user_id == "new_user_1"
    assert updated_inv.accepted_at is not None

    # User is persisted with the correct roles.
    persisted_user = driver.get_user("tenant_a", "new_user_1")
    assert persisted_user.email == "newuser@example.com"
    assert persisted_user.roles == ["mailbox_admin:mbx1"]

    # Personal mailbox is provisioned.
    persisted_mailbox = driver.get_mailbox("tenant_a", mailbox.id)
    assert persisted_mailbox.user_id == "new_user_1"
    assert persisted_mailbox.address == "newuser@example.com"


def test_accept_invitation_with_wrong_token_raises(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    svc.invite_user(
        "tenant_a",
        "newuser@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
    )
    with pytest.raises(InvitationNotFoundError):
        svc.accept_invitation("tenant_a", "bad_token", user_id="x")


def test_accept_already_used_invitation_raises(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    inv = svc.invite_user(
        "tenant_a",
        "newuser@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
    )
    svc.accept_invitation("tenant_a", inv.token, user_id="user_x1")

    with pytest.raises(InvitationAlreadyUsedError):
        svc.accept_invitation("tenant_a", inv.token, user_id="user_x2")


def test_accept_expired_invitation_raises(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    inv = svc.invite_user(
        "tenant_a",
        "newuser@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
        ttl_hours=0,  # zero hours → already expired
    )
    # Manually set expires_at in the past.
    past = utc_now() - timedelta(hours=1)
    expired_inv = inv.model_copy(update={"expires_at": past})
    svc._save_invitation(expired_inv)

    with pytest.raises(InvitationExpiredError):
        svc.accept_invitation("tenant_a", inv.token, user_id="never")


def test_list_invitations_returns_all_for_tenant(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    svc.invite_user("tenant_a", "a@x.com", inviter_user_id="admin_a", actor_roles=ADMIN_ROLES)
    svc.invite_user("tenant_a", "b@x.com", inviter_user_id="admin_a", actor_roles=ADMIN_ROLES)

    invitations = svc.list_invitations("tenant_a")
    assert len(invitations) == 2
    emails = {i.email for i in invitations}
    assert emails == {"a@x.com", "b@x.com"}


# ---------------------------------------------------------------------------
# Shared-mailbox mapping
# ---------------------------------------------------------------------------


def test_register_shared_mailbox_creates_record_and_backing_mailbox(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    shared = svc.register_shared_mailbox(
        "tenant_a",
        mailbox_id="sales-mbx",
        address="sales@example.com",
        display_name="Sales",
        viewer_user_ids=["admin_a"],
        is_distribution_list=False,
        actor_roles=ADMIN_ROLES,
    )

    assert shared.id == "sales-mbx"
    assert shared.address == "sales@example.com"
    assert "admin_a" in shared.viewer_user_ids

    # A backing Mailbox record should exist for the rest of the layer.
    backing = driver.get_mailbox("tenant_a", "sales-mbx")
    assert backing.address == "sales@example.com"


def test_register_shared_mailbox_requires_org_admin(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    with pytest.raises(InsufficientPermissionsError):
        svc.register_shared_mailbox(
            "tenant_a",
            mailbox_id="sales-mbx",
            address="sales@example.com",
            actor_roles=MEMBER_ROLES,
        )


def test_map_user_to_shared_mailbox_adds_viewer(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)
    # Seed a second user.
    driver.upsert_user(User(id="user_b", tenant_id="tenant_a", email="b@example.com"))

    svc.register_shared_mailbox(
        "tenant_a",
        mailbox_id="sales-mbx",
        address="sales@example.com",
        actor_roles=ADMIN_ROLES,
    )
    updated = svc.map_user_to_shared_mailbox(
        "tenant_a", "sales-mbx", "user_b", actor_roles=ADMIN_ROLES
    )
    assert "user_b" in updated.viewer_user_ids


def test_map_user_to_shared_mailbox_is_idempotent(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    svc.register_shared_mailbox(
        "tenant_a",
        mailbox_id="sales-mbx",
        address="sales@example.com",
        viewer_user_ids=["admin_a"],
        actor_roles=ADMIN_ROLES,
    )
    updated = svc.map_user_to_shared_mailbox(
        "tenant_a", "sales-mbx", "admin_a", actor_roles=ADMIN_ROLES
    )
    # Should not duplicate.
    assert updated.viewer_user_ids.count("admin_a") == 1


def test_set_default_responder_configures_author(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)
    driver.upsert_user(User(id="responder_u", tenant_id="tenant_a", email="resp@example.com"))

    svc.register_shared_mailbox(
        "tenant_a",
        mailbox_id="sales-mbx",
        address="sales@example.com",
        actor_roles=ADMIN_ROLES,
    )
    updated = svc.set_default_responder(
        "tenant_a",
        "sales-mbx",
        responder_user_id="responder_u",
        author_name="Sales Team",
        actor_roles=ADMIN_ROLES,
    )
    assert updated.default_responder_user_id == "responder_u"
    assert updated.default_author_name == "Sales Team"


def test_set_default_responder_requires_org_admin(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    svc.register_shared_mailbox(
        "tenant_a",
        mailbox_id="sales-mbx",
        address="sales@example.com",
        actor_roles=ADMIN_ROLES,
    )
    with pytest.raises(InsufficientPermissionsError):
        svc.set_default_responder(
            "tenant_a",
            "sales-mbx",
            responder_user_id="anyone",
            actor_roles=MEMBER_ROLES,
        )


def test_list_shared_mailboxes_returns_all(tmp_path) -> None:
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    svc.register_shared_mailbox(
        "tenant_a",
        mailbox_id="dl-support",
        address="support@example.com",
        is_distribution_list=True,
        actor_roles=ADMIN_ROLES,
    )
    svc.register_shared_mailbox(
        "tenant_a",
        mailbox_id="dl-sales",
        address="sales@example.com",
        is_distribution_list=True,
        actor_roles=ADMIN_ROLES,
    )
    listed = svc.list_shared_mailboxes("tenant_a")
    assert len(listed) == 2
    addresses = {s.address for s in listed}
    assert addresses == {"support@example.com", "sales@example.com"}


# ---------------------------------------------------------------------------
# Cross-tenant isolation for InvitationService
# ---------------------------------------------------------------------------


def test_invitation_is_isolated_to_its_tenant(tmp_path) -> None:
    """An invitation created in tenant_a is invisible to tenant_b."""
    driver = make_driver(tmp_path)
    # Seed admin for tenant_b as well.
    driver.upsert_user(
        User(id="admin_b", tenant_id="tenant_b", email="admin@b.com", roles=[ROLE_ORG_ADMIN])
    )
    svc = make_service(driver)

    svc.invite_user(
        "tenant_a",
        "user@example.com",
        inviter_user_id="admin_a",
        actor_roles=ADMIN_ROLES,
    )
    # tenant_b has no invitations.
    assert svc.list_invitations("tenant_b") == []


def test_shared_mailbox_is_isolated_to_its_tenant(tmp_path) -> None:
    """A shared mailbox registered in tenant_a is invisible to tenant_b."""
    driver = make_driver(tmp_path)
    svc = make_service(driver)

    svc.register_shared_mailbox(
        "tenant_a",
        mailbox_id="dl-sales",
        address="sales@example.com",
        actor_roles=ADMIN_ROLES,
    )
    assert svc.list_shared_mailboxes("tenant_b") == []
