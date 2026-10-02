"""Tests for Group / DistributionList / Membership domain models + persistence (T-A.2)."""

from __future__ import annotations

import pytest

from automailic.domain import (
    Group,
    GroupKind,
    Membership,
    MembershipRole,
    Tenant,
    User,
)
from automailic.persistence import PersistenceNotFoundError, SQLitePersistenceDriver


def make_driver(tmp_path) -> SQLitePersistenceDriver:
    driver = SQLitePersistenceDriver(tmp_path / "test.db")
    driver.upsert_tenant(Tenant(id="t1", name="Tenant 1"))
    driver.upsert_user(User(id="u1", tenant_id="t1", email="alice@example.com"))
    driver.upsert_user(User(id="u2", tenant_id="t1", email="bob@example.com"))
    return driver


def make_group(group_id: str = "grp1", kind: GroupKind = GroupKind.DISTRIBUTION_LIST) -> Group:
    return Group(
        id=group_id,
        tenant_id="t1",
        kind=kind,
        name="Test Group",
        email_address=f"{group_id}@example.com",
    )


# ---------------------------------------------------------------------------
# Group domain model
# ---------------------------------------------------------------------------


def test_group_model_fields() -> None:
    grp = Group(
        id="grp1",
        tenant_id="t1",
        kind=GroupKind.SHARED_MAILBOX,
        name="Sales",
        email_address="sales@example.com",
        mailbox_id="mbx_sales",
        org_orchestration=True,
    )
    assert grp.kind == GroupKind.SHARED_MAILBOX
    assert grp.email_address == "sales@example.com"
    assert grp.org_orchestration is True
    assert grp.mailbox_id == "mbx_sales"


def test_group_kind_values() -> None:
    assert GroupKind.DISTRIBUTION_LIST == "distribution_list"
    assert GroupKind.SHARED_MAILBOX == "shared_mailbox"
    assert GroupKind.TEAM == "team"


# ---------------------------------------------------------------------------
# Membership domain model
# ---------------------------------------------------------------------------


def test_membership_model_fields() -> None:
    m = Membership(
        tenant_id="t1",
        group_id="grp1",
        user_id="u1",
        role=MembershipRole.ADMIN,
        mailbox_id="mbx1",
    )
    assert m.role == MembershipRole.ADMIN
    assert m.mailbox_id == "mbx1"


def test_membership_default_role_is_member() -> None:
    m = Membership(tenant_id="t1", group_id="grp1", user_id="u1")
    assert m.role == MembershipRole.MEMBER


# ---------------------------------------------------------------------------
# Group CRUD (SQLite)
# ---------------------------------------------------------------------------


def test_upsert_and_get_group(tmp_path) -> None:
    driver = make_driver(tmp_path)
    grp = make_group()
    saved = driver.upsert_group(grp)
    assert saved.id == "grp1"
    assert saved.kind == GroupKind.DISTRIBUTION_LIST

    fetched = driver.get_group("t1", "grp1")
    assert fetched.id == "grp1"
    assert fetched.email_address == "grp1@example.com"


def test_get_group_not_found_raises(tmp_path) -> None:
    driver = make_driver(tmp_path)
    with pytest.raises(PersistenceNotFoundError):
        driver.get_group("t1", "missing")


def test_list_groups_returns_all(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    driver.upsert_group(make_group("grp2", kind=GroupKind.SHARED_MAILBOX))
    groups = driver.list_groups("t1")
    assert {g.id for g in groups} == {"grp1", "grp2"}


def test_list_groups_tenant_isolation(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_tenant(Tenant(id="t2", name="Tenant 2"))
    driver.upsert_group(make_group("grp1"))  # tenant t1

    # t2 has no groups.
    assert driver.list_groups("t2") == []


def test_upsert_group_is_idempotent(tmp_path) -> None:
    driver = make_driver(tmp_path)
    grp = make_group()
    driver.upsert_group(grp)

    updated = grp.model_copy(update={"name": "Updated Group"})
    driver.upsert_group(updated)

    fetched = driver.get_group("t1", "grp1")
    assert fetched.name == "Updated Group"


def test_delete_group(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    assert driver.delete_group("t1", "grp1") is True
    with pytest.raises(PersistenceNotFoundError):
        driver.get_group("t1", "grp1")


def test_delete_group_returns_false_when_missing(tmp_path) -> None:
    driver = make_driver(tmp_path)
    assert driver.delete_group("t1", "nonexistent") is False


# ---------------------------------------------------------------------------
# Membership CRUD (SQLite)
# ---------------------------------------------------------------------------


def test_upsert_and_get_membership(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    mem = Membership(tenant_id="t1", group_id="grp1", user_id="u1")
    driver.upsert_membership(mem)

    fetched = driver.get_membership("t1", "grp1", "u1")
    assert fetched.user_id == "u1"
    assert fetched.group_id == "grp1"


def test_get_membership_not_found_raises(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    with pytest.raises(PersistenceNotFoundError):
        driver.get_membership("t1", "grp1", "u1")


def test_list_memberships_by_group(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    driver.upsert_membership(Membership(tenant_id="t1", group_id="grp1", user_id="u1"))
    driver.upsert_membership(Membership(tenant_id="t1", group_id="grp1", user_id="u2"))

    members = driver.list_memberships_by_group("t1", "grp1")
    assert {m.user_id for m in members} == {"u1", "u2"}


def test_list_memberships_by_user(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    driver.upsert_group(make_group("grp2"))
    driver.upsert_membership(Membership(tenant_id="t1", group_id="grp1", user_id="u1"))
    driver.upsert_membership(Membership(tenant_id="t1", group_id="grp2", user_id="u1"))

    memberships = driver.list_memberships_by_user("t1", "u1")
    assert {m.group_id for m in memberships} == {"grp1", "grp2"}


def test_upsert_membership_is_idempotent(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    mem = Membership(tenant_id="t1", group_id="grp1", user_id="u1")
    driver.upsert_membership(mem)

    updated = mem.model_copy(update={"role": MembershipRole.ADMIN})
    driver.upsert_membership(updated)

    fetched = driver.get_membership("t1", "grp1", "u1")
    assert fetched.role == MembershipRole.ADMIN


def test_delete_membership(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    driver.upsert_membership(Membership(tenant_id="t1", group_id="grp1", user_id="u1"))

    assert driver.delete_membership("t1", "grp1", "u1") is True
    with pytest.raises(PersistenceNotFoundError):
        driver.get_membership("t1", "grp1", "u1")


def test_delete_group_cascades_memberships(tmp_path) -> None:
    """Deleting a group must remove its memberships."""
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    driver.upsert_membership(Membership(tenant_id="t1", group_id="grp1", user_id="u1"))

    driver.delete_group("t1", "grp1")
    # Group gone.
    with pytest.raises(PersistenceNotFoundError):
        driver.get_group("t1", "grp1")
    # Memberships gone.
    assert driver.list_memberships_by_group("t1", "grp1") == []


def test_membership_requires_valid_group(tmp_path) -> None:
    """Membership upsert must fail when the group doesn't exist."""
    driver = make_driver(tmp_path)
    # No group created.
    with pytest.raises(PersistenceNotFoundError):
        driver.upsert_membership(Membership(tenant_id="t1", group_id="nonexistent", user_id="u1"))


def test_membership_requires_valid_user(tmp_path) -> None:
    """Membership upsert must fail when the user doesn't exist."""
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    with pytest.raises(PersistenceNotFoundError):
        driver.upsert_membership(Membership(tenant_id="t1", group_id="grp1", user_id="nonexistent"))


# ---------------------------------------------------------------------------
# Group round-trip with all fields preserved
# ---------------------------------------------------------------------------


def test_group_round_trips_all_fields(tmp_path) -> None:
    driver = make_driver(tmp_path)
    grp = Group(
        id="shared1",
        tenant_id="t1",
        kind=GroupKind.SHARED_MAILBOX,
        name="Shared Sales Mailbox",
        email_address="sales@example.com",
        mailbox_id="mbx_sales",
        org_orchestration=True,
        metadata={"custom": "value"},
    )
    driver.upsert_group(grp)
    fetched = driver.get_group("t1", "shared1")
    assert fetched.kind == GroupKind.SHARED_MAILBOX
    assert fetched.mailbox_id == "mbx_sales"
    assert fetched.org_orchestration is True
    assert fetched.metadata == {"custom": "value"}


def test_membership_round_trips_mailbox_id(tmp_path) -> None:
    driver = make_driver(tmp_path)
    driver.upsert_group(make_group("grp1"))
    mem = Membership(
        tenant_id="t1",
        group_id="grp1",
        user_id="u1",
        mailbox_id="mbx1",
        role=MembershipRole.ADMIN,
        metadata={"joined": "2024-01-01"},
    )
    driver.upsert_membership(mem)
    fetched = driver.get_membership("t1", "grp1", "u1")
    assert fetched.mailbox_id == "mbx1"
    assert fetched.role == MembershipRole.ADMIN
    assert fetched.metadata == {"joined": "2024-01-01"}
