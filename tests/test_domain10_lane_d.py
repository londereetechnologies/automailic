"""Tests for Domain 10 Lane D — Configuration & administration (T-D.1, T-D.2, T-D.3).

T-D.1: Scope-aware SetupService + authority
T-D.2: Config-chat scope context + agent projection (§6.5 four scenarios)
T-D.3: Scope provenance in rules.test trace
"""
from __future__ import annotations

import asyncio

import pytest

from automailic.authz import (
    ALLOW_USER_TOOLS_DECLARATIVE_ONLY,
    ALLOW_USER_TOOLS_NONE,
    ALLOW_USER_TOOLS_SETTING_KEY,
    PERMISSION_CONFIG_GLOBAL,
    ROLE_ORG_ADMIN,
    can_write_scope,
    config_mailbox_permission,
    effective_allow_user_tools_policy,
    mailbox_admin_role,
    required_permission_for_scope,
)
from automailic.domain import Mailbox, RuleScope, RuleScopeKind, Tenant, User
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import (
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleMatchConditions,
    RulesEngine,
)
from automailic.setup_tools import SetupService
from automailic.tool_framework import ToolValidationError

from tests.support_setup_runtime import seed_setup_runtime


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _engine_and_service(tmp_path):
    """Return a bare (persistence, rules_engine, setup_service) triple."""
    from automailic.conversation_manager import ConversationManager
    from automailic.tool_framework import ToolRegistry

    driver = SQLitePersistenceDriver(tmp_path / "d10d.db")
    driver.upsert_tenant(Tenant(id="t1", name="Tenant 1"))
    driver.upsert_user(User(id="admin_user", tenant_id="t1", email="admin@example.com", roles=[ROLE_ORG_ADMIN]))
    driver.upsert_user(User(id="mbx_admin", tenant_id="t1", email="shared@example.com", roles=[mailbox_admin_role("mbx1")]))
    driver.upsert_user(User(id="plain_user", tenant_id="t1", email="user@example.com", roles=[]))
    driver.upsert_user(User(id="other_user", tenant_id="t1", email="other@example.com", roles=[]))
    # USER scope resolves to the user's own mailbox program, so every user owns a mailbox.
    # mbx1 is the shared mailbox that mbx_admin administers (by role, not ownership).
    driver.upsert_mailbox(Mailbox(id="mbx1", tenant_id="t1", user_id="mbx_admin", provider="imap", address="shared@example.com"))
    driver.upsert_mailbox(Mailbox(id="mbx_admin_own", tenant_id="t1", user_id="admin_user", provider="imap", address="admin@example.com"))
    driver.upsert_mailbox(Mailbox(id="mbx_plain", tenant_id="t1", user_id="plain_user", provider="imap", address="user@example.com"))
    driver.upsert_mailbox(Mailbox(id="mbx_other", tenant_id="t1", user_id="other_user", provider="imap", address="other@example.com"))

    persistence = ensure_async_persistence(driver)
    rules_engine = RulesEngine(persistence)
    conv_manager = ConversationManager(persistence)
    tool_registry = ToolRegistry(persistence, conv_manager)
    service = SetupService(
        persistence, conv_manager, tool_registry, rules_engine=rules_engine
    )
    return persistence, rules_engine, service


def _inbox_rule(rule_id: str, scope: RuleScope, tenant_id: str = "t1") -> RuleDefinition:
    """A USER-safe (inbox-plane only) rule."""
    return RuleDefinition(
        id=rule_id,
        tenant_id=tenant_id,
        name=rule_id,
        scope=scope,
        match=RuleMatchConditions(subject="test"),
        effects=RuleEffects(set_label=["test"]),
    )


def _global_rule(rule_id: str, tenant_id: str = "t1") -> RuleDefinition:
    return _inbox_rule(rule_id, RuleScope.global_(), tenant_id)


# ===========================================================================
# T-D.1 — Authority vocabulary (authz.py constants)
# ===========================================================================

class TestAuthzVocabulary:
    """Frozen contracts from authz.py (Lane 0 + T-D.1 additions)."""

    def test_permission_strings(self) -> None:
        assert PERMISSION_CONFIG_GLOBAL == "config.global"
        assert config_mailbox_permission("mbx1") == "config.mailbox.mbx1"
        assert mailbox_admin_role("mbx1") == "mailbox_admin:mbx1"

    def test_required_permission_for_scope(self) -> None:
        assert required_permission_for_scope(RuleScope.global_()) == "config.global"
        assert required_permission_for_scope(RuleScope.mailbox("m1")) == "config.mailbox.m1"
        assert required_permission_for_scope(RuleScope.user("u1")) is None  # self-owned

    def test_can_write_scope_org_admin(self) -> None:
        roles = [ROLE_ORG_ADMIN]
        assert can_write_scope(roles, RuleScope.global_(), actor_user_id="u1")
        assert can_write_scope(roles, RuleScope.mailbox("m1"), actor_user_id="u1")
        assert can_write_scope(roles, RuleScope.user("anyone"), actor_user_id="u1")

    def test_can_write_scope_mailbox_admin(self) -> None:
        roles = [mailbox_admin_role("m1")]
        assert can_write_scope(roles, RuleScope.mailbox("m1"), actor_user_id="u1")
        assert not can_write_scope(roles, RuleScope.mailbox("m2"), actor_user_id="u1")
        assert not can_write_scope(roles, RuleScope.global_(), actor_user_id="u1")

    def test_can_write_scope_self_owned_user(self) -> None:
        roles: list[str] = []
        assert can_write_scope(roles, RuleScope.user("u1"), actor_user_id="u1")
        assert not can_write_scope(roles, RuleScope.user("u2"), actor_user_id="u1")
        assert not can_write_scope(roles, RuleScope.global_(), actor_user_id="u1")

    def test_allow_user_tools_constants(self) -> None:
        assert ALLOW_USER_TOOLS_DECLARATIVE_ONLY == "declarative_only"
        assert ALLOW_USER_TOOLS_NONE == "none"
        assert ALLOW_USER_TOOLS_SETTING_KEY == "allow_user_tools"

    def test_effective_policy_defaults_to_declarative_only(self) -> None:
        assert effective_allow_user_tools_policy({}) == ALLOW_USER_TOOLS_DECLARATIVE_ONLY
        assert effective_allow_user_tools_policy({"allow_user_tools": "none"}) == ALLOW_USER_TOOLS_NONE
        # Invalid / non-string falls back to declarative_only.
        assert effective_allow_user_tools_policy({"allow_user_tools": 42}) == ALLOW_USER_TOOLS_DECLARATIVE_ONLY


# ===========================================================================
# T-D.1 — SetupService scope authority on rules
# ===========================================================================

class TestSetupServiceScopeAuthority:
    """create_rule / update_rule / delete_rule enforce write authority when actor_user_id is given."""

    def test_org_admin_may_write_global_rule(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        result = asyncio.run(service.create_rule(
            "t1",
            _global_rule("g1"),
            actor="admin",
            actor_user_id="admin_user",  # org_admin
        ))
        assert result["id"] == "g1"

    def test_plain_user_cannot_write_global_rule(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        with pytest.raises(ToolValidationError, match="org_admin"):
            asyncio.run(service.create_rule(
                "t1",
                _global_rule("g1"),
                actor="user",
                actor_user_id="plain_user",  # no admin role
            ))

    def test_mailbox_admin_may_write_mailbox_rule(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        result = asyncio.run(service.create_rule(
            "t1",
            _inbox_rule("m1_rule", RuleScope.mailbox("mbx1")),
            actor="mbx_admin",
            actor_user_id="mbx_admin",
        ))
        assert result["id"] == "m1-rule"

    def test_mailbox_admin_cannot_write_other_mailbox(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        with pytest.raises(ToolValidationError, match="mailbox_admin"):
            asyncio.run(service.create_rule(
                "t1",
                _inbox_rule("m2_rule", RuleScope.mailbox("mbx2")),
                actor="mbx_admin",
                actor_user_id="mbx_admin",
            ))

    def test_user_may_write_own_user_scope(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        result = asyncio.run(service.create_rule(
            "t1",
            _inbox_rule("u1_rule", RuleScope.user("plain_user")),
            actor="plain_user",
            actor_user_id="plain_user",
        ))
        assert result["id"] == "u1-rule"

    def test_user_cannot_write_another_users_scope(self, tmp_path) -> None:
        """USER:other_user resolves to other_user's mailbox program, which plain_user
        neither owns nor administers."""
        _, _, service = _engine_and_service(tmp_path)
        with pytest.raises(ToolValidationError, match="mailbox_admin"):
            asyncio.run(service.create_rule(
                "t1",
                _inbox_rule("u2_rule", RuleScope.user("other_user")),
                actor="plain_user",
                actor_user_id="plain_user",
            ))

    def test_no_actor_user_id_bypasses_check(self, tmp_path) -> None:
        """Omitting actor_user_id skips the authority check (backwards compat)."""
        _, _, service = _engine_and_service(tmp_path)
        result = asyncio.run(service.create_rule(
            "t1",
            _global_rule("g_no_actor"),
            actor="system",
            # no actor_user_id — authority check is skipped
        ))
        assert result["id"] == "g-no-actor"

    def test_update_rule_enforces_authority(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        # Create as org_admin, then try to update as plain_user.
        asyncio.run(engine.create_rule(_global_rule("g_update")))
        with pytest.raises(ToolValidationError, match="org_admin"):
            asyncio.run(service.update_rule(
                "t1", "g_update", {"name": "changed"},
                actor="plain_user", actor_user_id="plain_user",
            ))

    def test_delete_rule_enforces_authority(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        asyncio.run(engine.create_rule(_global_rule("g_delete")))
        with pytest.raises(ToolValidationError, match="org_admin"):
            asyncio.run(service.delete_rule(
                "t1", "g_delete",
                actor="plain_user", actor_user_id="plain_user",
            ))

    def test_delete_rule_succeeds_for_owner(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        asyncio.run(engine.create_rule(_inbox_rule("u_del", RuleScope.user("plain_user"))))
        result = asyncio.run(service.delete_rule(
            "t1", "u_del",
            actor="plain_user", actor_user_id="plain_user",
        ))
        assert result["removed"] is True


# ===========================================================================
# T-D.1 — allow_user_tools policy
# ===========================================================================

class TestAllowUserToolsPolicy:
    """Tenant policy for user-added tools (T-D.1 §6.4)."""

    def test_get_policy_defaults_to_declarative_only(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        policy = asyncio.run(service.get_allow_user_tools_policy("t1"))
        assert policy == ALLOW_USER_TOOLS_DECLARATIVE_ONLY

    def test_set_policy_requires_org_admin(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        with pytest.raises(ToolValidationError, match="org_admin"):
            asyncio.run(service.set_allow_user_tools_policy(
                "t1", ALLOW_USER_TOOLS_NONE, actor_user_id="plain_user"
            ))

    def test_org_admin_may_set_policy(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        result = asyncio.run(service.set_allow_user_tools_policy(
            "t1", ALLOW_USER_TOOLS_NONE, actor_user_id="admin_user"
        ))
        assert result["allow_user_tools"] == ALLOW_USER_TOOLS_NONE
        # Persisted — re-read confirms.
        assert asyncio.run(service.get_allow_user_tools_policy("t1")) == ALLOW_USER_TOOLS_NONE

    def test_invalid_policy_value_rejected(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        with pytest.raises(ToolValidationError, match="Unknown allow_user_tools"):
            asyncio.run(service.set_allow_user_tools_policy(
                "t1", "arbitrary_mcp", actor_user_id="admin_user"
            ))


# ===========================================================================
# T-D.1 — generate_simple_tool scope enforcement
# ===========================================================================

class TestGenerateSimpleToolScope:
    """generate_simple_tool enforces USER scope + allow_user_tools policy."""

    def _spec_dict(self) -> dict:
        return {
            "tool_id": "my_tool",
            "name": "My Tool",
            "description": "A template tool",
            "kind": "template",
            "template": "Hello {{ name }}",
        }

    def test_user_tool_defaults_to_user_scope(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        result = asyncio.run(service.generate_simple_tool(
            "t1", self._spec_dict(),
            actor="user", actor_user_id="plain_user",
            register=False,
        ))
        assert result["scope"]["kind"] == "user"
        assert result["scope"]["ref"] == "plain_user"

    def test_user_cannot_override_to_global_scope(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        with pytest.raises(ToolValidationError, match="USER scope"):
            asyncio.run(service.generate_simple_tool(
                "t1", self._spec_dict(),
                actor="user", actor_user_id="plain_user",
                scope=RuleScope.global_(),
                register=False,
            ))

    def test_user_tool_blocked_when_policy_is_none(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        # Disable user tools via org_admin.
        asyncio.run(service.set_allow_user_tools_policy(
            "t1", ALLOW_USER_TOOLS_NONE, actor_user_id="admin_user"
        ))
        with pytest.raises(ToolValidationError, match="allow_user_tools"):
            asyncio.run(service.generate_simple_tool(
                "t1", self._spec_dict(),
                actor="user", actor_user_id="plain_user",
                register=True,
            ))

    def test_side_effecting_user_tool_defaults_to_requires_approval(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        spec_dict = {**self._spec_dict(), "side_effects": True}
        result = asyncio.run(service.generate_simple_tool(
            "t1", spec_dict,
            actor="user", actor_user_id="plain_user",
            register=False,
        ))
        assert result["requires_approval"] is True

    def test_global_scope_when_no_actor_user_id(self, tmp_path) -> None:
        _, _, service = _engine_and_service(tmp_path)
        result = asyncio.run(service.generate_simple_tool(
            "t1", self._spec_dict(),
            actor="config-agent",
            register=False,
        ))
        # Without actor_user_id, defaults to GLOBAL scope.
        assert result["scope"]["kind"] == "global"


# ===========================================================================
# T-D.2 — Config-chat scope context (§6.5 four scenarios)
# ===========================================================================

class TestConfigScopeContext:
    """get_config_scope_context implements the four §6.5 scenarios."""

    def _seed_rules(self, engine: RulesEngine, user_id: str = "plain_user") -> None:
        """Seed one rule per scope kind for richer projection tests."""
        asyncio.run(engine.create_rule(_global_rule("g1")))
        asyncio.run(engine.create_rule(_inbox_rule("m1", RuleScope.mailbox("mbx1"))))
        asyncio.run(engine.create_rule(_inbox_rule("u1", RuleScope.user(user_id))))

    # Scenario 1 & 4: user customizes personal rules / admin editing own inbox
    def test_scenario_user_personal_rules(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        self._seed_rules(engine)

        ctx = asyncio.run(service.get_config_scope_context(
            "t1", actor_user_id="plain_user"
        ))
        # Defaults to USER scope.
        assert ctx["config_scope"]["kind"] == "user"
        assert ctx["config_scope"]["ref"] == "plain_user"
        # Banner.
        assert "personal rules" in ctx["banner"].lower()
        # Ceiling is inbox-plane only.
        assert "inbox" in ctx["capability_ceiling"]["planes"]
        assert "orchestration" not in ctx["capability_ceiling"]["planes"]
        # Can apply (USER scope is self-owned, no admin gate).
        assert ctx["gate_status"]["can_apply"] is True
        assert ctx["gate_status"]["required_permission"] is None
        # The org program is read-only context; another mailbox's steps are not in scope.
        inherited_ids = {r["id"] for r in ctx["inherited_rules"]}
        assert "g1" in inherited_ids
        assert "m1" not in inherited_ids

    def test_scenario_user_personal_rules_lists_own_mailbox_steps(self, tmp_path) -> None:
        """Personal rules are the steps of the user's mailbox program."""
        _, engine, service = _engine_and_service(tmp_path)
        self._seed_rules(engine)

        ctx = asyncio.run(service.get_config_scope_context(
            "t1", actor_user_id="plain_user"
        ))
        assert [r["id"] for r in ctx["writable_rules"]] == ["u1"]
        inherited_ids = {r["id"] for r in ctx["inherited_rules"]}
        assert "g1" in inherited_ids
        assert "u1" not in inherited_ids

    # Scenario 2: mailbox admin customizes shared mailbox
    def test_scenario_mailbox_admin(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        self._seed_rules(engine)

        ctx = asyncio.run(service.get_config_scope_context(
            "t1",
            scope=RuleScope.mailbox("mbx1"),
            actor_user_id="mbx_admin",
        ))
        assert ctx["config_scope"]["kind"] == "mailbox"
        assert ctx["config_scope"]["ref"] == "mbx1"
        # Banner mentions the mailbox.
        assert "mbx1" in ctx["banner"]
        assert "everyone viewing" in ctx["banner"].lower()
        # Both planes available.
        assert "inbox" in ctx["capability_ceiling"]["planes"]
        assert "orchestration" in ctx["capability_ceiling"]["planes"]
        # Can apply (mbx_admin has the mailbox_admin:mbx1 role).
        assert ctx["gate_status"]["can_apply"] is True
        assert ctx["gate_status"]["required_permission"] == "config.mailbox.mbx1"
        # Writable = MAILBOX:mbx1 rules.
        assert [r["id"] for r in ctx["writable_rules"]] == ["m1"]
        # Inherited = GLOBAL rules.
        inherited_ids = {r["id"] for r in ctx["inherited_rules"]}
        assert "g1" in inherited_ids

    # Scenario 3: org admin customizes global
    def test_scenario_global_admin(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        self._seed_rules(engine)

        ctx = asyncio.run(service.get_config_scope_context(
            "t1",
            scope=RuleScope.global_(),
            actor_user_id="admin_user",
        ))
        assert ctx["config_scope"]["kind"] == "global"
        assert ctx["banner"].startswith("Editing organization-wide automation.")
        assert "orchestration" in ctx["capability_ceiling"]["planes"]
        assert ctx["gate_status"]["can_apply"] is True
        assert ctx["gate_status"]["required_permission"] == "config.global"
        # Writable = GLOBAL rules.
        assert [r["id"] for r in ctx["writable_rules"]] == ["g1"]
        # No inherited above GLOBAL.
        assert ctx["inherited_rules"] == []

    # Scenario 4: admin editing their own inbox drops to USER scope
    def test_scenario_admin_edits_own_inbox_drops_to_user_scope(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        # Seed a personal rule for admin_user.
        asyncio.run(engine.create_rule(_inbox_rule("admin_personal", RuleScope.user("admin_user"))))

        # No scope passed → defaults to USER:<actor_user_id>, even for org_admin.
        ctx = asyncio.run(service.get_config_scope_context(
            "t1", actor_user_id="admin_user"
        ))
        assert ctx["config_scope"]["kind"] == "user"
        assert ctx["config_scope"]["ref"] == "admin_user"
        # Ceiling is personal (inbox-plane), NOT org-wide — scope follows intent.
        assert "orchestration" not in ctx["capability_ceiling"]["planes"]
        # Can apply directly (self-owned USER scope).
        assert ctx["gate_status"]["can_apply"] is True
        # Banner says "personal".
        assert "personal" in ctx["banner"].lower()

    # Negative: plain user cannot write GLOBAL (gate_status says no).
    def test_plain_user_cannot_apply_global(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        ctx = asyncio.run(service.get_config_scope_context(
            "t1",
            scope=RuleScope.global_(),
            actor_user_id="plain_user",
        ))
        assert ctx["gate_status"]["can_apply"] is False
        assert "config.global" in (ctx["gate_status"]["required_permission"] or "")


# ===========================================================================
# T-D.2 — get_what_applies_here
# ===========================================================================

class TestWhatAppliesHere:
    def test_returns_rules_grouped_by_scope(self, tmp_path) -> None:
        _, engine, service = _engine_and_service(tmp_path)
        asyncio.run(engine.create_rule(_global_rule("g1")))
        asyncio.run(engine.create_rule(_inbox_rule("m1", RuleScope.mailbox("mbx1"))))
        asyncio.run(engine.create_rule(_inbox_rule("u1", RuleScope.user("plain_user"))))

        # A mailbox context: the org program plus that mailbox's program. The USER
        # group is always empty now — a person's steps live in their mailbox program.
        shared = asyncio.run(service.get_what_applies_here(
            "t1", mailbox_id="mbx1", user_id="plain_user"
        ))
        assert {r["id"] for r in shared["rules_by_scope"]["global"]} == {"g1"}
        assert {r["id"] for r in shared["rules_by_scope"]["mailbox"]} == {"m1"}
        assert shared["rules_by_scope"]["user"] == []
        assert shared["total_rules"] == 2

        # A user-only context resolves to that user's mailbox program.
        personal = asyncio.run(service.get_what_applies_here("t1", user_id="plain_user"))
        assert {r["id"] for r in personal["rules_by_scope"]["global"]} == {"g1"}
        assert {r["id"] for r in personal["rules_by_scope"]["mailbox"]} == {"u1"}
        assert personal["rules_by_scope"]["mailbox"][0]["_scope_ref"] == "mbx_plain"
        assert personal["rules_by_scope"]["user"] == []
        assert personal["total_rules"] == 2


# ===========================================================================
# T-D.2 — switch_config_scope
# ===========================================================================

class TestSwitchConfigScope:
    def test_switch_scope_persists_in_conversation_metadata(self, tmp_path) -> None:
        runtime, _, conv_id = seed_setup_runtime(tmp_path)
        service = runtime.setup_service

        result = asyncio.run(service.switch_config_scope(
            "tenant_a",
            conv_id,
            new_scope=RuleScope.global_(),
            actor_user_id=None,
            actor="test",
        ))
        assert result["config_scope"]["kind"] == "global"

        # Conversation metadata updated.
        conv = asyncio.run(runtime.persistence.get_conversation("tenant_a", conv_id))
        assert conv.metadata["config_scope"]["kind"] == "global"


# ===========================================================================
# T-D.3 — Scope provenance in rules.test trace
# ===========================================================================

class TestScopeInTrace:
    """RuleTrace now carries rule_name and scope fields (T-D.3)."""

    def _make_engine(self, tmp_path) -> RulesEngine:
        from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
        driver = SQLitePersistenceDriver(tmp_path / "trace.db")
        driver.upsert_tenant(Tenant(id="t1", name="T1"))
        # A USER-scope step is filed in the user's mailbox program, so u1 owns a mailbox.
        driver.upsert_user(User(id="u1", tenant_id="t1", email="u1@example.com"))
        driver.upsert_mailbox(Mailbox(id="mbx_u1", tenant_id="t1", user_id="u1", provider="imap", address="u1@example.com"))
        return RulesEngine(ensure_async_persistence(driver))

    def test_trace_carries_scope_on_match(self, tmp_path) -> None:
        """A step created at USER scope traces with the mailbox program it landed in."""
        engine = self._make_engine(tmp_path)
        asyncio.run(engine.create_rule(
            RuleDefinition(
                id="u_rule",
                tenant_id="t1",
                name="User Rule",
                scope=RuleScope.user("u1"),
                match=RuleMatchConditions(subject="hello"),
                effects=RuleEffects(set_label=["hi"]),
            )
        ))
        ctx = RuleEvaluationContext(tenant_id="t1", subject="hello", mailbox_id="mbx_u1")
        result = asyncio.run(engine.evaluate_rules(ctx))
        assert len(result.trace) >= 1
        matched = next(t for t in result.trace if t.rule_id == "user-rule")
        assert matched.matched is True
        assert matched.scope is not None
        assert matched.scope.kind == RuleScopeKind.MAILBOX
        assert matched.scope.ref == "mbx_u1"
        assert matched.rule_name == "User Rule"

    def test_trace_carries_scope_on_no_match(self, tmp_path) -> None:
        engine = self._make_engine(tmp_path)
        asyncio.run(engine.create_rule(
            RuleDefinition(
                id="g_rule",
                tenant_id="t1",
                name="Global Rule",
                scope=RuleScope.global_(),
                match=RuleMatchConditions(subject="specific"),
                effects=RuleEffects(set_label=["x"]),
            )
        ))
        ctx = RuleEvaluationContext(tenant_id="t1", subject="other")
        result = asyncio.run(engine.evaluate_rules(ctx))
        unmatched = next(t for t in result.trace if t.rule_id == "global-rule")
        assert unmatched.matched is False
        assert unmatched.scope is not None
        assert unmatched.scope.kind == RuleScopeKind.GLOBAL
        assert unmatched.rule_name == "Global Rule"

    def test_trace_serializes_scope_in_model_dump(self, tmp_path) -> None:
        """The trace serializes scope so it can be emitted in test_rule / practice."""
        engine = self._make_engine(tmp_path)
        asyncio.run(engine.create_rule(
            RuleDefinition(
                id="mbx_rule",
                tenant_id="t1",
                name="Mailbox Rule",
                scope=RuleScope.mailbox("m1"),
                match=RuleMatchConditions(subject="q"),
                effects=RuleEffects(set_label=["q"]),
            )
        ))
        # Mailbox steps are only evaluated when the context names the mailbox.
        ctx = RuleEvaluationContext(tenant_id="t1", subject="q", mailbox_id="m1")
        result = asyncio.run(engine.evaluate_rules(ctx))
        dumped = result.model_dump(mode="json")
        trace_entry = dumped["trace"][0]
        assert trace_entry["scope"]["kind"] == "mailbox"
        assert trace_entry["scope"]["ref"] == "m1"
        assert trace_entry["rule_name"] == "Mailbox Rule"

    def test_setup_service_test_rule_includes_scope_in_trace(self, tmp_path) -> None:
        """SetupService.test_rule includes scope in the trace (T-D.3 end-to-end)."""
        _, engine, service = _engine_and_service(tmp_path)
        asyncio.run(engine.create_rule(_global_rule("g1")))

        ctx = {"tenant_id": "t1", "subject": "test"}
        result = asyncio.run(service.test_rule("t1", ctx, rule_id="g1"))
        # The trace is serialized in the result.
        trace = result.get("trace", [])
        assert len(trace) >= 1
        entry = trace[0]
        assert "scope" in entry
        assert entry["scope"]["kind"] == "global"
        assert entry.get("rule_name") == "g1"

    def test_evaluate_rule_single_trace_has_scope(self, tmp_path) -> None:
        """evaluate_rule (single rule) also carries scope in its trace."""
        engine = self._make_engine(tmp_path)
        rule = RuleDefinition(
            id="r1",
            tenant_id="t1",
            name="Single Rule",
            scope=RuleScope.mailbox("mbx1"),
            match=RuleMatchConditions(subject="test"),
            effects=RuleEffects(set_label=["tag"]),
        )
        ctx = RuleEvaluationContext(tenant_id="t1", subject="test")
        result = asyncio.run(engine.evaluate_rule(ctx, rule))
        assert result.trace[0].scope is not None
        assert result.trace[0].scope.kind == RuleScopeKind.MAILBOX
        assert result.trace[0].rule_name == "Single Rule"
