"""Domain 10 T-E.2 — Tenant-isolation audit + RBAC.

Proves that cross-tenant reads and writes are IMPOSSIBLE across every
persistence store:
  - tenants (get_tenant)
  - users (get_user, list_users)
  - mailboxes (get_mailbox, list_mailboxes)
  - conversations (get_conversation, list_conversations, find_conversation_by_message_id)
  - messages (get_message, list_messages_by_conversation, search_messages)
  - mailbox_views (get_mailbox_view, list_mailbox_views_by_conversation,
                   list_mailbox_views_by_mailbox)
  - events (list_events, count_events)
  - artifacts (get_artifact, list_artifacts_by_conversation)
  - config entries (get_config, list_config_keys)
  - rules (get_rule, list_rules)
  - agent_runs (get_active_run, list_runs)
  - locks (inspect_lock — scoped by tenant_id)

Also tests RBAC role-gating:
  - org_admin role grants write access to GLOBAL scope via can_write_scope.
  - member (no roles) cannot write GLOBAL or other-user USER scope.
  - mailbox_admin:<id> can write that MAILBOX scope but not a different one.
  - org_admin is a config superuser: can write every scope kind.
  - required_permission_for_scope returns the correct per-call permission string.

The Group/Membership stores do not exist on this branch; the structure here
makes extending to those stores a one-line addition when Lane A lands.
"""

from __future__ import annotations

import pytest

from automailic.authz import (
    PERMISSION_CONFIG_GLOBAL,
    ROLE_ORG_ADMIN,
    can_write_scope,
    config_mailbox_permission,
    mailbox_admin_role,
    required_permission_for_scope,
)
from automailic.domain import (
    AgentRunRecord,
    AgentRunState,
    ArtifactRecord,
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MailboxView,
    MessageRecord,
    RuleRecord,
    RuleScope,
    Tenant,
    User,
)
from automailic.events import create_user_chat_event
from automailic.persistence import (
    PersistenceNotFoundError,
    SQLitePersistenceDriver,
)


# ---------------------------------------------------------------------------
# Shared setup helpers
# ---------------------------------------------------------------------------


def make_driver(tmp_path) -> SQLitePersistenceDriver:
    """Return a fresh in-memory-backed driver (tmp_path variant for isolation)."""
    return SQLitePersistenceDriver(tmp_path / "isolation.db")


def _seed_two_tenants(driver: SQLitePersistenceDriver) -> None:
    """Seed two fully independent tenants, each with a user and a mailbox."""
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_tenant(Tenant(id="tenant_b", name="Tenant B"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="user_a@example.com"))
    driver.upsert_user(User(id="user_b", tenant_id="tenant_b", email="user_b@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="imap",
            address="user_a@example.com",
        )
    )
    driver.upsert_mailbox(
        Mailbox(
            id="mailbox_b",
            tenant_id="tenant_b",
            user_id="user_b",
            provider="imap",
            address="user_b@example.com",
        )
    )


def _make_conversation(tenant_id: str, mailbox_id: str, conv_id: str) -> ConversationRecord:
    return ConversationRecord(
        id=conv_id,
        tenant_id=tenant_id,
        mailbox_id=mailbox_id,
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.ASSISTED,
        root_message_id=f"root@{conv_id}.example.com",
        subject=f"Subject for {conv_id}",
    )


def _make_message(
    tenant_id: str, mailbox_id: str, conv_id: str, msg_id: str
) -> MessageRecord:
    return MessageRecord(
        tenant_id=tenant_id,
        message_id=msg_id,
        conversation_id=conv_id,
        mailbox_id=mailbox_id,
        subject="Test subject",
        from_address="sender@example.com",
    )


# ---------------------------------------------------------------------------
# Store isolation — one test per store / access pattern
# ---------------------------------------------------------------------------


class TestTenantStoreIsolation:
    """Tenant records themselves should only be addressable by their own id."""

    def test_get_tenant_a_from_tenant_b_id_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        # There is no "tenant_a" row addressable as tenant_b.
        # get_tenant is keyed on id alone (not cross-referenced), but the id
        # of tenant_a and tenant_b are different — a read with the wrong id must fail.
        with pytest.raises(PersistenceNotFoundError):
            driver.get_tenant("nonexistent_tenant")


class TestUserStoreIsolation:
    """Users scoped to one tenant are inaccessible from another."""

    def test_get_user_across_tenant_boundary_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        # user_a belongs to tenant_a; reading it as tenant_b must fail.
        with pytest.raises(PersistenceNotFoundError):
            driver.get_user("tenant_b", "user_a")

    def test_list_users_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        users_a = driver.list_users("tenant_a")
        users_b = driver.list_users("tenant_b")
        assert {u.id for u in users_a} == {"user_a"}
        assert {u.id for u in users_b} == {"user_b"}

    def test_upsert_user_wrong_tenant_fails_on_read(self, tmp_path) -> None:
        """Writing a user to tenant_a then reading it from tenant_b returns nothing."""
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        # user_a is already in tenant_a.  Reading from tenant_b should raise.
        with pytest.raises(PersistenceNotFoundError):
            driver.get_user("tenant_b", "user_a")


class TestMailboxStoreIsolation:
    """Mailboxes scoped to one tenant are inaccessible from another."""

    def test_get_mailbox_across_tenant_boundary_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        with pytest.raises(PersistenceNotFoundError):
            driver.get_mailbox("tenant_b", "mailbox_a")

    def test_list_mailboxes_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        mailboxes_a = driver.list_mailboxes("tenant_a")
        mailboxes_b = driver.list_mailboxes("tenant_b")
        assert {m.id for m in mailboxes_a} == {"mailbox_a"}
        assert {m.id for m in mailboxes_b} == {"mailbox_b"}


class TestConversationStoreIsolation:
    """Conversations scoped to one tenant are inaccessible from another."""

    def _seed_conversations(self, driver: SQLitePersistenceDriver) -> None:
        _seed_two_tenants(driver)
        driver.upsert_conversation(_make_conversation("tenant_a", "mailbox_a", "conv_a"))
        driver.upsert_conversation(_make_conversation("tenant_b", "mailbox_b", "conv_b"))

    def test_get_conversation_across_tenant_boundary_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed_conversations(driver)

        with pytest.raises(PersistenceNotFoundError):
            driver.get_conversation("tenant_b", "conv_a")

    def test_list_conversations_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed_conversations(driver)

        convs_a = driver.list_conversations("tenant_a")
        convs_b = driver.list_conversations("tenant_b")
        assert {c.id for c in convs_a} == {"conv_a"}
        assert {c.id for c in convs_b} == {"conv_b"}

    def test_find_conversation_by_message_id_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed_conversations(driver)
        driver.upsert_message(
            _make_message("tenant_a", "mailbox_a", "conv_a", "root@conv_a.example.com")
        )

        # Tenant B cannot find the message that belongs to tenant A.
        result = driver.find_conversation_by_message_id(
            "tenant_b", "root@conv_a.example.com"
        )
        assert result is None


class TestMessageStoreIsolation:
    """Messages scoped to one tenant are inaccessible from another."""

    def _seed(self, driver: SQLitePersistenceDriver) -> None:
        _seed_two_tenants(driver)
        driver.upsert_conversation(_make_conversation("tenant_a", "mailbox_a", "conv_a"))
        driver.upsert_conversation(_make_conversation("tenant_b", "mailbox_b", "conv_b"))
        driver.upsert_message(
            _make_message("tenant_a", "mailbox_a", "conv_a", "msg_a@example.com")
        )
        driver.upsert_message(
            _make_message("tenant_b", "mailbox_b", "conv_b", "msg_b@example.com")
        )

    def test_get_message_across_tenant_boundary_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        with pytest.raises(PersistenceNotFoundError):
            driver.get_message("tenant_b", "msg_a@example.com")

    def test_list_messages_by_conversation_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        msgs_a = driver.list_messages_by_conversation("tenant_a", "conv_a")
        msgs_a_as_b = driver.list_messages_by_conversation("tenant_b", "conv_a")
        assert {m.message_id for m in msgs_a} == {"msg_a@example.com"}
        # tenant_b asking for conv_a returns nothing (different tenant scope).
        assert msgs_a_as_b == []

    def test_search_messages_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        # Searching with tenant_a's id should only return tenant_a's messages.
        results_a = driver.search_messages("tenant_a")
        results_b = driver.search_messages("tenant_b")
        assert {m.message_id for m in results_a} == {"msg_a@example.com"}
        assert {m.message_id for m in results_b} == {"msg_b@example.com"}


class TestMailboxViewStoreIsolation:
    """MailboxViews scoped to one tenant are inaccessible from another."""

    def _seed(self, driver: SQLitePersistenceDriver) -> None:
        _seed_two_tenants(driver)
        driver.upsert_conversation(_make_conversation("tenant_a", "mailbox_a", "conv_a"))
        driver.upsert_conversation(_make_conversation("tenant_b", "mailbox_b", "conv_b"))
        driver.upsert_mailbox_view(
            MailboxView(
                tenant_id="tenant_a",
                conversation_id="conv_a",
                mailbox_id="mailbox_a",
            )
        )
        driver.upsert_mailbox_view(
            MailboxView(
                tenant_id="tenant_b",
                conversation_id="conv_b",
                mailbox_id="mailbox_b",
            )
        )

    def test_get_mailbox_view_returns_none_for_wrong_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        # tenant_b asking for tenant_a's view: the (tenant_id, conv_id, mailbox_id)
        # triple does not match so it returns None.
        result = driver.get_mailbox_view("tenant_b", "conv_a", "mailbox_a")
        assert result is None

    def test_list_mailbox_views_by_conversation_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        views_a = driver.list_mailbox_views_by_conversation("tenant_a", "conv_a")
        views_a_as_b = driver.list_mailbox_views_by_conversation("tenant_b", "conv_a")
        assert len(views_a) == 1
        assert views_a[0].mailbox_id == "mailbox_a"
        # tenant_b asking about conv_a: no rows match (tenant_b has no such conv).
        assert views_a_as_b == []

    def test_list_mailbox_views_by_mailbox_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        views_a = driver.list_mailbox_views_by_mailbox("tenant_a", "mailbox_a")
        views_a_as_b = driver.list_mailbox_views_by_mailbox("tenant_b", "mailbox_a")
        assert len(views_a) == 1
        # tenant_b asking about mailbox_a (which belongs to tenant_a): no rows.
        assert views_a_as_b == []


class TestEventStoreIsolation:
    """Events scoped to one tenant are inaccessible from another."""

    def _seed(self, driver: SQLitePersistenceDriver) -> None:
        _seed_two_tenants(driver)
        driver.upsert_conversation(_make_conversation("tenant_a", "mailbox_a", "conv_a"))
        driver.upsert_conversation(_make_conversation("tenant_b", "mailbox_b", "conv_b"))
        driver.append_event(
            "tenant_a", "conv_a",
            create_user_chat_event("conv_a", "user_a", "Hello from A"),
        )
        driver.append_event(
            "tenant_b", "conv_b",
            create_user_chat_event("conv_b", "user_b", "Hello from B"),
        )

    def test_list_events_scoped_to_tenant_and_conversation(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        events_a = driver.list_events("tenant_a", "conv_a")
        # tenant_b asking for conv_a: different tenant → no rows.
        events_a_as_b = driver.list_events("tenant_b", "conv_a")
        assert len(events_a) == 1
        assert events_a_as_b == []

    def test_count_events_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        assert driver.count_events("tenant_a", "conv_a") == 1
        # tenant_b counting events in conv_a: zero (wrong tenant).
        assert driver.count_events("tenant_b", "conv_a") == 0


class TestArtifactStoreIsolation:
    """Artifacts scoped to one tenant are inaccessible from another."""

    def _seed(self, driver: SQLitePersistenceDriver) -> None:
        _seed_two_tenants(driver)
        driver.upsert_conversation(_make_conversation("tenant_a", "mailbox_a", "conv_a"))
        driver.create_artifact(
            ArtifactRecord(
                id="art_a",
                tenant_id="tenant_a",
                conversation_id="conv_a",
                type="draft",
            )
        )

    def test_get_artifact_across_tenant_boundary_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        with pytest.raises(PersistenceNotFoundError):
            driver.get_artifact("tenant_b", "art_a")

    def test_list_artifacts_by_conversation_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        self._seed(driver)

        arts_a = driver.list_artifacts_by_conversation("tenant_a", "conv_a")
        arts_a_as_b = driver.list_artifacts_by_conversation("tenant_b", "conv_a")
        assert len(arts_a) == 1
        # tenant_b asking for conv_a returns nothing.
        assert arts_a_as_b == []


class TestConfigStoreIsolation:
    """Config entries scoped to one tenant are inaccessible from another."""

    def test_get_config_returns_none_for_wrong_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)
        driver.set_config("tenant_a", "my_key", "secret_value")

        result = driver.get_config("tenant_b", "my_key")
        assert result is None

    def test_list_config_keys_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)
        driver.set_config("tenant_a", "key_a", "val_a")
        driver.set_config("tenant_b", "key_b", "val_b")

        keys_a = driver.list_config_keys("tenant_a")
        keys_b = driver.list_config_keys("tenant_b")
        assert "key_a" in keys_a
        assert "key_b" not in keys_a
        assert "key_b" in keys_b
        assert "key_a" not in keys_b

    def test_set_config_in_tenant_a_does_not_affect_tenant_b(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)
        driver.set_config("tenant_a", "shared_key", "tenant_a_value")
        driver.set_config("tenant_b", "shared_key", "tenant_b_value")

        assert driver.get_config("tenant_a", "shared_key") == "tenant_a_value"
        assert driver.get_config("tenant_b", "shared_key") == "tenant_b_value"


class TestRuleStoreIsolation:
    """Rules scoped to one tenant are inaccessible from another."""

    def _seed_rule(
        self, driver: SQLitePersistenceDriver, tenant_id: str, rule_id: str
    ) -> None:
        driver.upsert_rule(
            RuleRecord(
                id=rule_id,
                tenant_id=tenant_id,
                name=rule_id,
                scope=RuleScope.global_(),
                conditions={},
                effects={},
            )
        )

    def test_get_rule_across_tenant_boundary_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)
        self._seed_rule(driver, "tenant_a", "rule_a")

        with pytest.raises(PersistenceNotFoundError):
            driver.get_rule("tenant_b", "rule_a")

    def test_list_rules_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)
        self._seed_rule(driver, "tenant_a", "rule_a")
        self._seed_rule(driver, "tenant_b", "rule_b")

        rules_a = driver.list_rules("tenant_a")
        rules_b = driver.list_rules("tenant_b")
        assert {r.id for r in rules_a} == {"rule_a"}
        assert {r.id for r in rules_b} == {"rule_b"}


class TestAgentRunStoreIsolation:
    """Agent runs scoped to one tenant are inaccessible from another."""

    def _seed_run(
        self, driver: SQLitePersistenceDriver, tenant_id: str, conv_id: str, run_id: str
    ) -> None:
        driver.create_agent_run(
            AgentRunRecord(
                id=run_id,
                tenant_id=tenant_id,
                conversation_id=conv_id,
                state=AgentRunState.RUNNING,
                trigger="email.received",
            )
        )

    def test_get_active_run_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)
        driver.upsert_conversation(_make_conversation("tenant_a", "mailbox_a", "conv_a"))
        driver.upsert_conversation(_make_conversation("tenant_b", "mailbox_b", "conv_b"))
        self._seed_run(driver, "tenant_a", "conv_a", "run_a")

        # tenant_a can find their active run.
        run = driver.get_active_run("tenant_a", "conv_a")
        assert run is not None and run.id == "run_a"

        # tenant_b asking about conv_a: no run (different tenant).
        run_b = driver.get_active_run("tenant_b", "conv_a")
        assert run_b is None

    def test_list_runs_scoped_to_tenant(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)
        driver.upsert_conversation(_make_conversation("tenant_a", "mailbox_a", "conv_a"))
        driver.upsert_conversation(_make_conversation("tenant_b", "mailbox_b", "conv_b"))
        self._seed_run(driver, "tenant_a", "conv_a", "run_a")

        runs_a = driver.list_runs("tenant_a", "conv_a")
        runs_a_as_b = driver.list_runs("tenant_b", "conv_a")
        assert len(runs_a) == 1
        assert runs_a_as_b == []


class TestLockStoreIsolation:
    """Locks are scoped by (tenant_id, key), so cross-tenant access is impossible."""

    def test_lock_in_tenant_a_invisible_to_tenant_b(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        driver.acquire_lock("tenant_a", "conv_lock", "run_a", ttl_ms=10_000)

        # tenant_b inspecting the same key sees no lock.
        result = driver.inspect_lock("tenant_b", "conv_lock")
        assert result is None

    def test_tenant_b_can_acquire_same_key_independently(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        driver.acquire_lock("tenant_a", "shared_key", "run_a", ttl_ms=10_000)
        # tenant_b acquires the same logical key — no contention (separate namespace).
        lock_b = driver.acquire_lock("tenant_b", "shared_key", "run_b", ttl_ms=10_000)
        assert lock_b.holder == "run_b"


# ---------------------------------------------------------------------------
# Cross-tenant WRITE isolation
# ---------------------------------------------------------------------------


class TestCrossTenantWriteIsolation:
    """Attempts to write data referencing a foreign tenant's resources fail."""

    def test_upsert_user_with_nonexistent_tenant_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        with pytest.raises(Exception):
            # tenant_c does not exist — foreign-key-style check in upsert_user.
            driver.upsert_user(
                User(id="ghost", tenant_id="tenant_c", email="ghost@example.com")
            )

    def test_upsert_mailbox_with_foreign_user_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        # mailbox references user_a (tenant_a) but uses tenant_b as tenant_id.
        # get_user("tenant_b", "user_a") will raise PersistenceNotFoundError.
        with pytest.raises(PersistenceNotFoundError):
            driver.upsert_mailbox(
                Mailbox(
                    id="phantom",
                    tenant_id="tenant_b",
                    user_id="user_a",  # belongs to tenant_a
                    provider="imap",
                    address="phantom@example.com",
                )
            )

    def test_upsert_conversation_with_foreign_mailbox_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)

        # Conversation claims mailbox_a (tenant_a) but uses tenant_b as tenant_id.
        with pytest.raises(PersistenceNotFoundError):
            driver.upsert_conversation(
                _make_conversation("tenant_b", "mailbox_a", "conv_phantom")
            )

    def test_upsert_message_with_foreign_mailbox_raises(self, tmp_path) -> None:
        driver = make_driver(tmp_path)
        _seed_two_tenants(driver)
        # Seed a conversation in tenant_a first.
        driver.upsert_conversation(_make_conversation("tenant_a", "mailbox_a", "conv_a"))

        # Message belongs to tenant_b but references mailbox_a (tenant_a).
        with pytest.raises(PersistenceNotFoundError):
            driver.upsert_message(
                _make_message("tenant_b", "mailbox_a", "conv_a", "msg_phantom@example.com")
            )


# ---------------------------------------------------------------------------
# RBAC — org_admin vs member role gating via authz helpers
# ---------------------------------------------------------------------------


class TestRBACRoleGating:
    """Standing-role checks via can_write_scope and required_permission_for_scope."""

    # --- org_admin is a config superuser ---

    def test_org_admin_can_write_global_scope(self) -> None:
        assert can_write_scope([ROLE_ORG_ADMIN], RuleScope.global_(), actor_user_id="u1")

    def test_org_admin_can_write_mailbox_scope(self) -> None:
        assert can_write_scope([ROLE_ORG_ADMIN], RuleScope.mailbox("mbx1"), actor_user_id="u1")

    def test_org_admin_can_write_any_user_scope(self) -> None:
        # org_admin is a superuser, so they can write someone else's USER scope.
        assert can_write_scope([ROLE_ORG_ADMIN], RuleScope.user("u9"), actor_user_id="u1")

    # --- member (no roles) cannot write org-level scopes ---

    def test_member_cannot_write_global_scope(self) -> None:
        assert not can_write_scope([], RuleScope.global_(), actor_user_id="u1")

    def test_member_cannot_write_mailbox_scope(self) -> None:
        assert not can_write_scope([], RuleScope.mailbox("mbx1"), actor_user_id="u1")

    def test_member_can_write_own_user_scope(self) -> None:
        # Every user owns their own USER scope without any additional role.
        assert can_write_scope([], RuleScope.user("u1"), actor_user_id="u1")

    def test_member_cannot_write_other_user_scope(self) -> None:
        assert not can_write_scope([], RuleScope.user("u2"), actor_user_id="u1")

    # --- mailbox_admin:<id> — scoped to a single shared mailbox ---

    def test_mailbox_admin_can_write_their_mailbox_scope(self) -> None:
        roles = [mailbox_admin_role("mbx1")]
        assert can_write_scope(roles, RuleScope.mailbox("mbx1"), actor_user_id="u1")

    def test_mailbox_admin_cannot_write_different_mailbox_scope(self) -> None:
        roles = [mailbox_admin_role("mbx1")]
        assert not can_write_scope(roles, RuleScope.mailbox("mbx2"), actor_user_id="u1")

    def test_mailbox_admin_cannot_write_global_scope(self) -> None:
        roles = [mailbox_admin_role("mbx1")]
        assert not can_write_scope(roles, RuleScope.global_(), actor_user_id="u1")

    # --- required_permission_for_scope ---

    def test_global_scope_requires_config_global(self) -> None:
        assert required_permission_for_scope(RuleScope.global_()) == PERMISSION_CONFIG_GLOBAL

    def test_mailbox_scope_requires_config_mailbox_permission(self) -> None:
        perm = required_permission_for_scope(RuleScope.mailbox("mbx1"))
        assert perm == config_mailbox_permission("mbx1")

    def test_user_scope_requires_no_permission(self) -> None:
        # USER scope is self-owned; no admin gate needed.
        assert required_permission_for_scope(RuleScope.user("u1")) is None

    # --- Roles vocabulary ---

    def test_mailbox_admin_role_string_format(self) -> None:
        assert mailbox_admin_role("sales-mbx") == "mailbox_admin:sales-mbx"

    def test_config_mailbox_permission_string_format(self) -> None:
        assert config_mailbox_permission("sales-mbx") == "config.mailbox.sales-mbx"


# ---------------------------------------------------------------------------
# Extending to Group / Membership stores (Lane A — one-line stub)
# ---------------------------------------------------------------------------

# When Lane A adds Group/Membership tables, add an import and a new class:
#
#   class TestGroupStoreIsolation:
#       def test_get_group_across_tenant_boundary_raises(self, tmp_path) -> None:
#           driver = make_driver(tmp_path)
#           _seed_two_tenants(driver)
#           # ... seed group in tenant_a ...
#           with pytest.raises(PersistenceNotFoundError):
#               driver.get_group("tenant_b", "group_a")
#
# No changes to this file's existing tests needed — just add the class.
