from __future__ import annotations

import asyncio
from datetime import timedelta

from automailic.alerts import (
    AggregateMetric,
    AggregateMonitor,
    AggregateRule,
    AlertSeverity,
    AlertSource,
    AlertStore,
    AudienceSpec,
)
from automailic.events import utc_now
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.domain import Tenant

TENANT = "t"


def _setup(tmp_path):
    driver = SQLitePersistenceDriver(tmp_path / "agg.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="T"))
    ap = ensure_async_persistence(driver)
    store = AlertStore()
    return store, AggregateMonitor(store, ap)


def _seed_alerts(store: AlertStore, n: int, category: str = "approval", start: int = 0) -> None:
    for i in range(start, start + n):
        store.raise_alert(
            tenant_id=TENANT,
            audience=AudienceSpec(kind="role", ref="operator"),
            severity=AlertSeverity.WARNING,
            category=category,
            dedup_key=f"{category}-{i}",
            source=AlertSource(kind=category),
            title=f"item {i}",
        )


def test_depth_breach_raises_then_self_resolves(tmp_path) -> None:
    store, monitor = _setup(tmp_path)
    rule = AggregateRule(id="r", name="Approval queue", category="approval", threshold=3)
    asyncio.run(monitor.upsert_rule(TENANT, rule))

    # Under threshold → no breach.
    _seed_alerts(store, 3)
    assert asyncio.run(monitor.evaluate(TENANT)) == []
    assert [a for a in store.list(TENANT) if a.category == "aggregate"] == []

    # Cross the threshold → one breach alert.
    _seed_alerts(store, 2, start=3)  # now 5 > 3
    raised = asyncio.run(monitor.evaluate(TENANT))
    assert len(raised) == 1
    breach = raised[0]
    assert breach.category == "aggregate"
    assert breach.source.queue_filter == {"alert_category": "approval"}
    assert "5 waiting" in breach.title

    # Drain back under → the breach self-resolves.
    for a in [a for a in store.list(TENANT) if a.category == "approval"][:3]:
        store.resolve(TENANT, a.id)
    asyncio.run(monitor.evaluate(TENANT))
    assert [a for a in store.list(TENANT) if a.category == "aggregate"] == []


def test_breach_dedups_across_evaluations(tmp_path) -> None:
    store, monitor = _setup(tmp_path)
    asyncio.run(monitor.upsert_rule(TENANT, AggregateRule(id="r", name="Q", category="approval", threshold=1)))
    _seed_alerts(store, 4)
    asyncio.run(monitor.evaluate(TENANT))
    asyncio.run(monitor.evaluate(TENANT))
    breaches = [a for a in store.list(TENANT) if a.category == "aggregate"]
    assert len(breaches) == 1  # one breach row across repeated evaluations


def test_oldest_age_metric(tmp_path) -> None:
    store, monitor = _setup(tmp_path)
    rule = AggregateRule(
        id="r", name="SLA", category="approval",
        metric=AggregateMetric.OLDEST_AGE_SECONDS, threshold=60,
    )
    asyncio.run(monitor.upsert_rule(TENANT, rule))
    # One fresh alert → under SLA.
    _seed_alerts(store, 1)
    assert asyncio.run(monitor.evaluate(TENANT)) == []
    # Backdate it past the SLA → breach.
    old = store.list(TENANT)[0]
    old.first_seen = utc_now() - timedelta(seconds=120)
    raised = asyncio.run(monitor.evaluate(TENANT))
    assert len(raised) == 1
    assert "oldest is" in raised[0].title


def test_rule_config_roundtrip_and_delete(tmp_path) -> None:
    _, monitor = _setup(tmp_path)
    asyncio.run(monitor.upsert_rule(TENANT, AggregateRule(id="r1", name="A", category="approval", threshold=5)))
    asyncio.run(monitor.upsert_rule(TENANT, AggregateRule(id="r2", name="B", category="rule_notify", threshold=10)))
    rules = asyncio.run(monitor.list_rules(TENANT))
    assert {r.id for r in rules} == {"r1", "r2"}
    assert asyncio.run(monitor.delete_rule(TENANT, "r1")) is True
    assert {r.id for r in asyncio.run(monitor.list_rules(TENANT))} == {"r2"}
    assert asyncio.run(monitor.delete_rule(TENANT, "missing")) is False
