from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from automailic.domain import Mailbox, RuleScope, Tenant, User
from automailic.events import utc_now
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import (
    RuleDefinition,
    RuleEffects,
    RuleEvaluationContext,
    RuleMatchConditions,
    RulesEngine,
)


def _engine(tmp_path) -> RulesEngine:
    driver = SQLitePersistenceDriver(tmp_path / "rules.db")
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    # A USER-scope watch lives in the user's mailbox program, so u1 needs a mailbox.
    driver.upsert_user(User(id="u1", tenant_id="tenant_a", email="u1@example.com"))
    driver.upsert_mailbox(Mailbox(id="mbx_u1", tenant_id="tenant_a", user_id="u1", provider="imap", address="u1@example.com"))
    return RulesEngine(ensure_async_persistence(driver))


def _watch(rule_id: str, **overrides) -> RuleDefinition:
    kwargs = dict(
        id=rule_id,
        tenant_id="tenant_a",
        name=rule_id,
        scope=RuleScope.user("u1"),
        match=RuleMatchConditions(sender_domain="acme.com"),
        effects=RuleEffects(notify=[{"message": "Acme replied"}]),
    )
    kwargs.update(overrides)
    return RuleDefinition(**kwargs)


def _ctx() -> RuleEvaluationContext:
    return RuleEvaluationContext(tenant_id="tenant_a", sender="sales@acme.com")


def test_in_force_expiry_and_one_shot() -> None:
    now = utc_now()
    assert _watch("a").in_force(now=now)
    assert not _watch("a", expires_at=now - timedelta(minutes=1)).in_force(now=now)
    assert _watch("a", expires_at=now + timedelta(minutes=1)).in_force(now=now)
    # one_shot retires only once it has fired.
    assert _watch("a", one_shot=True, fire_count=0).in_force(now=now)
    assert not _watch("a", one_shot=True, fire_count=1).in_force(now=now)


def test_expired_rule_is_skipped_in_evaluation(tmp_path) -> None:
    engine = _engine(tmp_path)
    expired = _watch("expired", expires_at=utc_now() - timedelta(minutes=1))
    live = _watch("live")
    result = engine.evaluate_rule_set(_ctx(), [expired, live])
    assert result.matched_rule_ids == ["live"]


def test_one_shot_stops_matching_after_firing(tmp_path) -> None:
    engine = _engine(tmp_path)
    spent = _watch("spent", one_shot=True, fire_count=1)
    assert engine.evaluate_rule_set(_ctx(), [spent]).matched_rule_ids == []
    fresh = _watch("fresh", one_shot=True, fire_count=0)
    assert engine.evaluate_rule_set(_ctx(), [fresh]).matched_rule_ids == ["fresh"]


def test_sweep_expired_disables_retired_rules(tmp_path) -> None:
    engine = _engine(tmp_path)
    asyncio.run(engine.create_rule(_watch("keep")))
    asyncio.run(engine.create_rule(_watch("gone", expires_at=utc_now() - timedelta(minutes=1))))
    swept = asyncio.run(engine.sweep_expired("tenant_a"))
    assert swept == ["gone"]
    remaining = asyncio.run(engine.list_rules("tenant_a", enabled_only=True))
    assert {r.id for r in remaining} == {"keep"}
    # The watch was filed in u1's mailbox program.
    assert remaining[0].scope == RuleScope.mailbox("mbx_u1")


def test_expired_and_one_shot_steps_are_reported_as_not_reached(tmp_path) -> None:
    engine = _engine(tmp_path)
    expired = _watch("expired", expires_at=utc_now() - timedelta(minutes=1))
    spent = _watch("spent", one_shot=True, fire_count=1)
    result = engine.evaluate_rule_set(_ctx(), [expired, spent])
    by_id = {t.rule_id: t for t in result.trace}
    assert by_id["expired"].not_reached == "expired"
    assert by_id["spent"].not_reached == "one-shot already fired"
