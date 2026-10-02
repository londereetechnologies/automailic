from __future__ import annotations

from datetime import timedelta

import pytest

from automailic.alerts import (
    AlertSeverity,
    AlertSource,
    AlertState,
    AlertStore,
    AttentionBudget,
    AudienceSpec,
    audience_from_spec,
    severity_from_spec,
    user_alert_topic,
)
from automailic.events import EventBus, utc_now

TENANT = "tenant_1"


def _raise(store: AlertStore, **overrides):
    kwargs = dict(
        tenant_id=TENANT,
        audience=AudienceSpec(kind="user", ref="user_a"),
        severity=AlertSeverity.WARNING,
        category="approval",
        dedup_key="dk-1",
        source=AlertSource(kind="approval", conversation_id="conv_1", event_id="evt_1"),
        title="Refund $4,200 — approve or deny",
        reason="over your $500 ceiling",
    )
    kwargs.update(overrides)
    return store.raise_alert(**kwargs)


def test_raise_creates_alert() -> None:
    store = AlertStore()
    record = _raise(store)
    assert record.state is AlertState.RAISED
    assert record.count == 1
    assert store.get(TENANT, record.id) is record


def test_dedup_folds_refire_into_count() -> None:
    store = AlertStore()
    first = _raise(store)
    second = _raise(store, reason="still over ceiling")
    assert first.id == second.id
    assert second.count == 2
    # Only one row exists for the dedup key.
    assert len(store.list(TENANT)) == 1


def test_refire_raises_severity_to_max_and_resurfaces() -> None:
    store = AlertStore()
    record = _raise(store, severity=AlertSeverity.NOTICE)
    store.mark_seen(TENANT, record.id)
    assert record.state is AlertState.SEEN
    _raise(store, severity=AlertSeverity.CRITICAL)
    assert record.severity is AlertSeverity.CRITICAL
    assert record.state is AlertState.RAISED  # re-surfaced


def test_badge_counts_needs_you_only() -> None:
    store = AlertStore()
    _raise(store, dedup_key="dk-warn", severity=AlertSeverity.WARNING)
    _raise(store, dedup_key="dk-info", severity=AlertSeverity.INFO)
    _raise(store, dedup_key="dk-crit", severity=AlertSeverity.CRITICAL)
    assert store.badge_count(TENANT) == 2  # warning + critical, not info


def test_audience_ref_filter() -> None:
    store = AlertStore()
    _raise(store, dedup_key="a", audience=AudienceSpec(kind="user", ref="user_a"))
    _raise(store, dedup_key="b", audience=AudienceSpec(kind="role", ref="refund-approver"))
    mine = store.list(TENANT, audience_refs={"user_a"})
    assert len(mine) == 1
    assert mine[0].audience.ref == "user_a"


def test_claim_and_snooze() -> None:
    store = AlertStore()
    record = _raise(store)
    store.claim(TENANT, record.id, "user_a")
    assert record.state is AlertState.CLAIMED
    assert record.claimed_by == "user_a"
    until = utc_now() + timedelta(hours=1)
    store.snooze(TENANT, record.id, until)
    assert record.snoozed_until == until


def test_resolve_frees_dedup_slot_so_recurrence_is_new() -> None:
    store = AlertStore()
    first = _raise(store)
    store.resolve(TENANT, first.id)
    assert first.state is AlertState.RESOLVED
    assert first.resolved_at is not None
    # Same dedup key after resolution is a genuinely new alert.
    second = _raise(store)
    assert second.id != first.id
    assert second.count == 1


def test_resolve_by_source_event_auto_clears() -> None:
    store = AlertStore()
    record = _raise(store)
    resolved = store.resolve_by_source(TENANT, event_id="evt_1")
    assert [r.id for r in resolved] == [record.id]
    assert record.state is AlertState.RESOLVED
    # Resolved alerts drop out of the default (non-terminal) list.
    assert store.list(TENANT) == []


def test_expire_due_expires_past_watches() -> None:
    store = AlertStore()
    past = utc_now() - timedelta(minutes=1)
    record = _raise(store, dedup_key="watch-1", expires_at=past)
    expired = store.expire_due(TENANT)
    assert [r.id for r in expired] == [record.id]
    assert record.state is AlertState.EXPIRED


def test_raise_publishes_to_audience_topic() -> None:
    bus = EventBus()
    store = AlertStore(bus=bus)
    queue = bus.subscribe_topic(user_alert_topic(TENANT, "user_a"))
    record = _raise(store)
    delivered = queue.get_nowait()
    assert delivered.id == record.id


def test_budget_throttles_distinct_rule_alerts_into_one_summary() -> None:
    store = AlertStore(budget=AttentionBudget(limit=2))
    for i in range(5):
        store.raise_alert(
            tenant_id=TENANT,
            audience=AudienceSpec(kind="role", ref="operator"),
            severity=AlertSeverity.WARNING,
            category="rule_notify",
            dedup_key=f"k{i}",  # distinct targets — dedup can't fold them
            source=AlertSource(kind="rule_notify", rule_id="rule_x"),
            title=f"hit {i}",
            budget_key="rule_x",
        )
    alerts = store.list(TENANT)
    real = [a for a in alerts if a.category == "rule_notify"]
    throttle = [a for a in alerts if a.category == "throttle"]
    assert len(real) == 2  # first two within budget
    assert len(throttle) == 1  # the overflow collapses into one summary
    assert throttle[0].count == 3  # three suppressed
    assert "rule_x" in throttle[0].title


def test_dedup_refire_is_not_throttled() -> None:
    store = AlertStore(budget=AttentionBudget(limit=2))
    for _ in range(10):
        store.raise_alert(
            tenant_id=TENANT,
            audience=AudienceSpec(kind="user", ref="u"),
            severity=AlertSeverity.WARNING,
            category="approval",
            dedup_key="same",  # same target — folds, never consumes budget
            source=AlertSource(kind="approval"),
            title="x",
            budget_key="rule_x",
        )
    alerts = store.list(TENANT)
    assert len(alerts) == 1
    assert alerts[0].count == 10


def test_severity_from_spec_maps_synonyms() -> None:
    assert severity_from_spec({"severity": "critical"}) is AlertSeverity.CRITICAL
    assert severity_from_spec({"priority": "high"}) is AlertSeverity.CRITICAL
    assert severity_from_spec({"urgency": "low"}) is AlertSeverity.NOTICE
    assert severity_from_spec({"severity": "needs_you"}) is AlertSeverity.WARNING
    # Unknown / missing falls back to the supplied default.
    assert severity_from_spec({}, AlertSeverity.WARNING) is AlertSeverity.WARNING
    assert severity_from_spec({"severity": "weird"}) is AlertSeverity.NOTICE


def test_audience_from_spec_resolution_order() -> None:
    assert audience_from_spec({"role": "refund-approver"}) == AudienceSpec(
        kind="role", ref="refund-approver"
    )
    assert audience_from_spec({"user": "u1"}) == AudienceSpec(kind="user", ref="u1")
    assert audience_from_spec({"to": ["a@x.com", "b@x.com"]}) == AudienceSpec(
        kind="user", ref="a@x.com"
    )
    # Nothing addressable → the operator role fallback (never addressed to nobody).
    assert audience_from_spec({}) == AudienceSpec(kind="role", ref="operator")
