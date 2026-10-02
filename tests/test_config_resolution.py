"""G10 / T14.G1–G3 — Config resolution contract golden tests.

Freezes the program-run contract and authority-boundary behaviour as a release
contract.  Any change to these tests requires a corresponding update to
``docs/config-model.md`` / ``docs/automation-program.md``.

Test taxonomy
-------------
- ``TestProgramRun``          — G1 golden tests: org program then mailbox program, in order.
- ``TestToolConfigLayering``  — G1 golden tests for enable/disable, arg-defaults, approval.
- ``TestAuditModeLifecycle``  — G2 named audit mode enter/exit/predicate.
- ``TestAuthorityBoundaries`` — G3 authority invariants (USER/MAILBOX/GLOBAL write gates).
"""

from __future__ import annotations

import asyncio
import pytest

from automailic.authz import (
    ALLOW_USER_TOOLS_DECLARATIVE_ONLY,
    ROLE_ORG_ADMIN,
    can_write_scope,
    effective_allow_user_tools_policy,
    mailbox_admin_role,
    required_permission_for_scope,
)
from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    RuleScope,
    Tenant,
    User,
)
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import (
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleMatchConditions,
    RulesEngine,
)
from automailic.setup.admin_scope import conversation_audit_mode_active
from automailic.tool_framework import (
    conversation_audit_mode_active as tf_audit_mode_active,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_driver(tmp_path, tenant_id: str = "t1") -> SQLitePersistenceDriver:
    driver = SQLitePersistenceDriver(tmp_path / "config_test.db")
    driver.upsert_tenant(Tenant(id=tenant_id, name="Test Tenant"))
    driver.upsert_user(User(id="user_a", tenant_id=tenant_id, email="a@example.com"))
    driver.upsert_user(User(id="user_b", tenant_id=tenant_id, email="b@example.com"))
    # A USER scope resolves to the user's mailbox program, so each user owns a mailbox.
    driver.upsert_mailbox(Mailbox(id="mbx_a", tenant_id=tenant_id, user_id="user_a", provider="imap", address="a@example.com"))
    driver.upsert_mailbox(Mailbox(id="mbx_b", tenant_id=tenant_id, user_id="user_b", provider="imap", address="b@example.com"))
    return driver


def _make_engine(driver: SQLitePersistenceDriver) -> RulesEngine:
    return RulesEngine(ensure_async_persistence(driver))


def _ctx(tenant_id: str = "t1", **kwargs) -> RuleEvaluationContext:
    return RuleEvaluationContext(tenant_id=tenant_id, subject="test", **kwargs)


def _rule(
    rule_id: str,
    tenant_id: str = "t1",
    *,
    scope: RuleScope = RuleScope.global_(),
    effects: RuleEffects,
) -> RuleDefinition:
    return RuleDefinition(
        id=rule_id,
        tenant_id=tenant_id,
        name=rule_id,
        scope=scope,
        match=RuleMatchConditions(subject="test"),
        effects=effects,
    )


def _conversation_with_metadata(metadata: dict) -> ConversationRecord:
    return ConversationRecord(
        id="conv_a",
        tenant_id="t1",
        mailbox_id="mbx_a",
        state=ConversationState.ACTIVE,
        automation_mode=AutomationMode.AUTOMATED,
        root_message_id="root@example.com",
        subject="Hello",
        metadata=metadata,
    )


# ---------------------------------------------------------------------------
# G1 — Program run golden tests
# ---------------------------------------------------------------------------

class TestProgramRun:
    """evaluate_rules freezes the two-program contract: org steps, then mailbox steps."""

    def test_org_then_mailbox_steps_run_in_order(self, tmp_path) -> None:
        """Org program runs first; the mailbox program follows and sees its facts."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.create_rule(
            _rule("r_global", effects=RuleEffects(assign_model="cheap-model", set_label=["global"]))
        ))
        asyncio.run(engine.create_rule(
            _rule("r_mailbox", scope=RuleScope.mailbox("mbx_a"),
                  effects=RuleEffects(prompt_overlay=["mailbox prompt"], set_label=["mailbox"]))
        ))

        result = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mbx_a")))
        assert result.matched_rule_ids == ["r-global", "r-mailbox"]
        assert result.merged_effects.assign_model == "cheap-model"
        assert result.merged_effects.prompt_overlay == ["mailbox prompt"]
        assert result.merged_effects.set_label == ["global", "mailbox"]

    def test_user_scope_resolves_to_the_users_mailbox_program(self, tmp_path) -> None:
        """A USER-scope step lands in that user's mailbox program (there is no USER plane)."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        created = asyncio.run(engine.create_rule(
            _rule("r_user", scope=RuleScope.user("user_a"), effects=RuleEffects(set_label=["user"]))
        ))
        assert created.scope == RuleScope.mailbox("mbx_a")

        mine = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mbx_a")))
        assert "r-user" in mine.matched_rule_ids
        theirs = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mbx_b")))
        assert "r-user" not in theirs.matched_rule_ids

    def test_user_without_mailbox_cannot_own_a_program(self, tmp_path) -> None:
        driver = _make_driver(tmp_path)
        driver.upsert_user(User(id="user_c", tenant_id="t1", email="c@example.com"))
        engine = _make_engine(driver)
        with pytest.raises(ValueError, match="no mailbox"):
            asyncio.run(engine.create_rule(
                _rule("r_c", scope=RuleScope.user("user_c"), effects=RuleEffects(set_label=["c"]))
            ))

    def test_no_mailbox_context_runs_only_the_org_program(self, tmp_path) -> None:
        """Without ``mailbox_id`` on the context, mailbox steps are not evaluated."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.create_rule(
            _rule("r_mailbox", scope=RuleScope.mailbox("mbx_a"), effects=RuleEffects(set_label=["mailbox-only"]))
        ))
        result = asyncio.run(engine.evaluate_rules(_ctx()))
        assert "r-mailbox" not in result.matched_rule_ids
        assert result.trace == []

    def test_later_step_wins_for_scalar_effects(self, tmp_path) -> None:
        """Scalars are assignments: the step lower in the program wins."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.create_rule(_rule("r_first", effects=RuleEffects(assign_model="cheap-model"))))
        asyncio.run(engine.create_rule(_rule("r_second", effects=RuleEffects(assign_model="premium-model"))))
        result = asyncio.run(engine.evaluate_rules(_ctx()))
        assert result.merged_effects.assign_model == "premium-model"

    def test_mailbox_step_overwrites_org_scalar(self, tmp_path) -> None:
        """The mailbox program runs after the org program, so its assignment wins."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.create_rule(_rule("r_org", effects=RuleEffects(assign_model="org-model"))))
        asyncio.run(engine.create_rule(
            _rule("r_mbx", scope=RuleScope.mailbox("mbx_a"), effects=RuleEffects(assign_model="my-model"))
        ))
        result = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mbx_a")))
        assert result.merged_effects.assign_model == "my-model"

    def test_org_stop_does_not_stop_the_mailbox_program(self, tmp_path) -> None:
        """``stop`` ends the current program only; the mailbox program still runs."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.create_rule(_rule("r_stop", effects=RuleEffects(set_label=["org"], stop=True))))
        asyncio.run(engine.create_rule(_rule("r_after", effects=RuleEffects(set_label=["never"]))))
        asyncio.run(engine.create_rule(
            _rule("r_mbx", scope=RuleScope.mailbox("mbx_a"), effects=RuleEffects(set_label=["mailbox"]))
        ))
        result = asyncio.run(engine.evaluate_rules(_ctx(mailbox_id="mbx_a")))
        assert result.matched_rule_ids == ["r-stop", "r-mbx"]
        assert result.merged_effects.set_label == ["org", "mailbox"]


# ---------------------------------------------------------------------------
# G1 — Tool config layering golden tests
# ---------------------------------------------------------------------------

class TestToolConfigLayering:
    """Tool config layering: enable/disable, arg-defaults, approval."""

    def test_enable_tools_is_additive(self, tmp_path) -> None:
        """enable_tools from multiple steps unions (additive, not last-writer-wins)."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.create_rule(_rule("r1", effects=RuleEffects(enable_tools=["tool.a"]))))
        asyncio.run(engine.create_rule(_rule("r2", effects=RuleEffects(enable_tools=["tool.b"]))))
        result = asyncio.run(engine.evaluate_rules(_ctx()))
        assert "tool.a" in result.merged_effects.enable_tools
        assert "tool.b" in result.merged_effects.enable_tools

    def test_tool_argument_defaults_later_step_wins(self, tmp_path) -> None:
        """tool_argument_defaults: per (glob, key) assignment — the later step overwrites."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.create_rule(
            _rule("r_first", effects=RuleEffects(tool_argument_defaults={"email.*": {"tone": "formal", "sign": True}}))
        ))
        asyncio.run(engine.create_rule(
            _rule("r_second", effects=RuleEffects(tool_argument_defaults={"email.*": {"tone": "casual"}}))
        ))
        result = asyncio.run(engine.evaluate_rules(_ctx()))
        assert result.merged_effects.tool_argument_defaults["email.*"] == {"tone": "casual", "sign": True}

    def test_require_approval_later_step_wins(self, tmp_path) -> None:
        """require_approval is a scalar — the later step's assignment wins."""
        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.create_rule(_rule("r_first", effects=RuleEffects(set_label=["x"]))))
        asyncio.run(engine.create_rule(_rule("r_second", effects=RuleEffects(require_approval=True))))
        result = asyncio.run(engine.evaluate_rules(_ctx()))
        assert result.merged_effects.require_approval is True

    def test_tool_policy_overlay_at_call_time(self, tmp_path) -> None:
        """A ``policies`` entry overlays approval only when its glob matches ``tool_name``."""
        from automailic.program.model import Program
        from automailic.rules import ToolPolicy

        driver = _make_driver(tmp_path)
        engine = _make_engine(driver)
        asyncio.run(engine.put_program("t1", Program(
            tenant_id="t1",
            scope=RuleScope.global_(),
            steps=[_rule("r", effects=RuleEffects(enable_tools=["email.send"]))],
            policies=[ToolPolicy(tool="email.send", approval="required", permission="mail.send")],
        )))
        gated = asyncio.run(engine.evaluate_rules(_ctx(tool_name="email.send")))
        assert gated.merged_effects.require_approval is True
        assert gated.merged_effects.required_permission == "mail.send"
        other = asyncio.run(engine.evaluate_rules(_ctx(tool_name="crm.lookup")))
        assert other.merged_effects.require_approval is None


# ---------------------------------------------------------------------------
# G2 — Audit mode lifecycle
# ---------------------------------------------------------------------------

class TestAuditModeLifecycle:
    """Named audit mode enter/exit and predicates."""

    def _make_conversation_meta(self, *, active: bool) -> dict:
        if active:
            return {"audit_mode": {"active": True, "requested": True}}
        return {}

    def test_audit_mode_active_predicate_admin_scope(self) -> None:
        """conversation_audit_mode_active (admin_scope) detects active audit mode."""
        assert conversation_audit_mode_active({"audit_mode": {"active": True}}) is True
        assert conversation_audit_mode_active({"audit_mode": {"active": False}}) is False
        assert conversation_audit_mode_active({}) is False
        assert conversation_audit_mode_active({"audit_mode": "not-a-dict"}) is False

    def test_audit_mode_active_predicate_tool_framework(self) -> None:
        """conversation_audit_mode_active (tool_framework) detects active audit mode on a record."""
        conv_on = _conversation_with_metadata({"audit_mode": {"active": True}})
        conv_off = _conversation_with_metadata({})
        assert tf_audit_mode_active(conv_on) is True
        assert tf_audit_mode_active(conv_off) is False

    def test_audit_mode_enter_exit(self, tmp_path) -> None:
        """enter_audit_mode / exit_audit_mode write and clear metadata correctly."""
        from tests.support_setup_runtime import seed_setup_runtime
        runtime, _, conversation_id = seed_setup_runtime(tmp_path)

        # Enter audit mode.
        result = asyncio.run(
            runtime.setup_service.enter_audit_mode(
                "tenant_a", conversation_id,
                actor="audit-agent",
                actor_user_id="user_a",
                reason="reviewing config proposals",
            )
        )
        assert result["audit_mode"]["active"] is True
        assert result["audit_mode"]["actor_user_id"] == "user_a"

        # Verify persistence.
        conversation = asyncio.run(
            runtime.persistence.get_conversation("tenant_a", conversation_id)
        )
        assert conversation_audit_mode_active(conversation.metadata) is True

        # Exit audit mode.
        exit_result = asyncio.run(
            runtime.setup_service.exit_audit_mode(
                "tenant_a", conversation_id, actor="audit-agent"
            )
        )
        assert exit_result["audit_mode"]["active"] is False

        # Verify cleared.
        conversation = asyncio.run(
            runtime.persistence.get_conversation("tenant_a", conversation_id)
        )
        assert conversation_audit_mode_active(conversation.metadata) is False

    def test_audit_tools_registered(self, tmp_path) -> None:
        """audit.enter and audit.exit are registered in the tool registry."""
        from tests.support_setup_runtime import seed_setup_runtime
        runtime, _, _ = seed_setup_runtime(tmp_path)
        tool_names = {t.name for t in runtime.tool_registry.list_tools("tenant_a")}
        assert "audit.enter" in tool_names
        assert "audit.exit" in tool_names

    def test_audit_mode_independent_of_admin_mode(self, tmp_path) -> None:
        """Audit mode and admin mode are independent metadata keys; both can be active."""
        meta = {"admin_mode": {"active": True}, "audit_mode": {"active": True}}
        conv = _conversation_with_metadata(meta)
        from automailic.tool_framework import conversation_admin_mode_active
        assert conversation_admin_mode_active(conv) is True
        assert tf_audit_mode_active(conv) is True


# ---------------------------------------------------------------------------
# G3 — Authority-boundary tests
# ---------------------------------------------------------------------------

class TestAuthorityBoundaries:
    """Prove the authority boundary invariants from docs/config-model.md §5.3."""

    # --- can_write_scope behaviour ---

    def test_user_cannot_write_global_scope(self) -> None:
        """A plain user (no roles) cannot write GLOBAL scope."""
        assert can_write_scope([], RuleScope.global_(), actor_user_id="user_a") is False

    def test_user_cannot_write_others_user_scope(self) -> None:
        """A user cannot write another user's USER scope."""
        assert can_write_scope([], RuleScope.user("user_b"), actor_user_id="user_a") is False

    def test_user_can_write_own_user_scope(self) -> None:
        """USER scope is self-owned — user_a may write their own USER scope."""
        assert can_write_scope([], RuleScope.user("user_a"), actor_user_id="user_a") is True

    def test_org_admin_can_write_every_scope(self) -> None:
        """org_admin is a config superuser — may write GLOBAL, MAILBOX, and USER scopes."""
        roles = [ROLE_ORG_ADMIN]
        assert can_write_scope(roles, RuleScope.global_(), actor_user_id="user_a") is True
        assert can_write_scope(roles, RuleScope.mailbox("mbx_a"), actor_user_id="user_a") is True
        assert can_write_scope(roles, RuleScope.user("user_b"), actor_user_id="user_a") is True

    def test_mailbox_admin_can_write_own_mailbox(self) -> None:
        """mailbox_admin:<id> may write that MAILBOX scope."""
        roles = [mailbox_admin_role("mbx_a")]
        assert can_write_scope(roles, RuleScope.mailbox("mbx_a"), actor_user_id="user_a") is True

    def test_mailbox_admin_cannot_write_other_mailbox(self) -> None:
        """mailbox_admin:<id> cannot write a different MAILBOX scope."""
        roles = [mailbox_admin_role("mbx_a")]
        assert can_write_scope(roles, RuleScope.mailbox("mbx_b"), actor_user_id="user_a") is False

    def test_mailbox_admin_cannot_write_global(self) -> None:
        """mailbox_admin:<id> cannot write GLOBAL scope (requires org_admin)."""
        roles = [mailbox_admin_role("mbx_a")]
        assert can_write_scope(roles, RuleScope.global_(), actor_user_id="user_a") is False

    # --- required_permission_for_scope ---

    def test_required_permission_global(self) -> None:
        assert required_permission_for_scope(RuleScope.global_()) == "config.global"

    def test_required_permission_mailbox(self) -> None:
        assert required_permission_for_scope(RuleScope.mailbox("mbx_a")) == "config.mailbox.mbx_a"

    def test_required_permission_user_is_none(self) -> None:
        """USER scope is self-owned; no additional permission is needed."""
        assert required_permission_for_scope(RuleScope.user("user_a")) is None

    # --- Authority check in audit mode ---

    def test_user_write_global_authority_check_in_audit_mode(self, tmp_path) -> None:
        """audit-mode check returns allowed=False (not raise) for USER→GLOBAL write."""
        from tests.support_setup_runtime import seed_setup_runtime
        runtime, _, _ = seed_setup_runtime(tmp_path)
        result = asyncio.run(
            runtime.setup_service.check_scope_write_authority_for_audit(
                "tenant_a",
                RuleScope.global_(),
                actor_user_id="user_member",  # a non-admin user (owner user_a is now org_admin)
            )
        )
        assert result["allowed"] is False
        assert result["required_permission"] == "config.global"

    def test_org_admin_write_global_authority_check_in_audit_mode(self, tmp_path) -> None:
        """audit-mode check returns allowed=True for org_admin writing GLOBAL."""
        from tests.support_setup_runtime import seed_setup_runtime
        runtime, _, _ = seed_setup_runtime(tmp_path)
        # Grant org_admin role.
        asyncio.run(runtime.persistence.upsert_user(
            User(id="user_a", tenant_id="tenant_a", email="ops@example.com", roles=[ROLE_ORG_ADMIN])
        ))
        result = asyncio.run(
            runtime.setup_service.check_scope_write_authority_for_audit(
                "tenant_a",
                RuleScope.global_(),
                actor_user_id="user_a",
            )
        )
        assert result["allowed"] is True

    def test_user_write_own_scope_allowed_in_audit_mode(self, tmp_path) -> None:
        """audit-mode check: USER writing their own USER scope → allowed=True."""
        from tests.support_setup_runtime import seed_setup_runtime
        runtime, _, _ = seed_setup_runtime(tmp_path)
        result = asyncio.run(
            runtime.setup_service.check_scope_write_authority_for_audit(
                "tenant_a",
                RuleScope.user("user_a"),
                actor_user_id="user_a",
            )
        )
        assert result["allowed"] is True

    # --- allow_user_tools policy ---

    def test_declarative_only_is_default_policy(self) -> None:
        """effective_allow_user_tools_policy returns declarative_only by default."""
        assert effective_allow_user_tools_policy({}) == ALLOW_USER_TOOLS_DECLARATIVE_ONLY
        assert effective_allow_user_tools_policy({"allow_user_tools": "declarative_only"}) == ALLOW_USER_TOOLS_DECLARATIVE_ONLY
