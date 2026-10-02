"""The aggregate tier (Domain 13, T13.7).

The structural guarantee of the whole design: notifications fire on transitions in *aggregate*
state — not per task. The per-message rules engine catches singleton exceptions; this second
tier watches counts and ages across the live attention population and fires ONE breach alert
when a threshold is crossed (and auto-resolves it when the queue drains back under). Because a
breach is a single threshold-crossing, its alert volume is bounded by how the queue moves
relative to thresholds — independent of throughput.

P0 of the tier evaluates over the alert store's own active alerts grouped by category (a live,
in-memory proxy for "how many things of this kind need attention" / "how stale is the oldest").
Learned baselines / anomaly detection need a periodic sampler rather than read-triggered
evaluation, and are a documented follow-up.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from automailic.alerts.models import (
    AlertRecord,
    AlertSeverity,
    AlertSource,
    AudienceSpec,
)
from automailic.alerts.store import AlertStore
from automailic.events import utc_now
from automailic.persistence.base import AsyncPersistenceDriver

# Categories that are themselves aggregate/budget outputs — never aggregate over them.
_DERIVED_CATEGORIES = frozenset({"aggregate", "throttle"})

CONFIG_KEY = "alerts.aggregate_rules"


class AggregateMetric(StrEnum):
    DEPTH = "depth"  # number of active alerts in the category
    OLDEST_AGE_SECONDS = "oldest_age_seconds"  # SLA: age of the oldest active alert


class AggregateRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    category: str  # the alert category to aggregate over (e.g. "approval", "rule_notify")
    metric: AggregateMetric = AggregateMetric.DEPTH
    threshold: float  # depth: a count; oldest_age_seconds: seconds
    severity: AlertSeverity = AlertSeverity.WARNING
    audience: AudienceSpec = Field(default_factory=lambda: AudienceSpec(kind="role", ref="operator"))


class AggregateMonitor:
    def __init__(
        self,
        alert_store: AlertStore,
        persistence: AsyncPersistenceDriver,
        *,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._store = alert_store
        self._persistence = persistence
        self._now = now

    # --- Rule config (persisted per tenant) --------------------------------------------

    async def list_rules(self, tenant_id: str) -> list[AggregateRule]:
        raw = await self._persistence.get_config(tenant_id, CONFIG_KEY)
        if not isinstance(raw, list):
            return []
        return [AggregateRule.model_validate(item) for item in raw]

    async def upsert_rule(self, tenant_id: str, rule: AggregateRule) -> AggregateRule:
        rules = [r for r in await self.list_rules(tenant_id) if r.id != rule.id]
        rules.append(rule)
        await self._persistence.set_config(
            tenant_id, CONFIG_KEY, [r.model_dump(mode="json") for r in rules]
        )
        return rule

    async def delete_rule(self, tenant_id: str, rule_id: str) -> bool:
        rules = await self.list_rules(tenant_id)
        kept = [r for r in rules if r.id != rule_id]
        if len(kept) == len(rules):
            return False
        await self._persistence.set_config(
            tenant_id, CONFIG_KEY, [r.model_dump(mode="json") for r in kept]
        )
        return True

    # --- Evaluation --------------------------------------------------------------------

    async def evaluate(self, tenant_id: str) -> list[AlertRecord]:
        """Recompute every aggregate rule against the live alert population, raising a breach
        alert per crossed threshold and auto-resolving breaches that have dropped back under.
        Idempotent — safe to call on every read."""
        rules = await self.list_rules(tenant_id)
        if not rules:
            return []
        active = [
            a
            for a in self._store.list(tenant_id)
            if a.category not in _DERIVED_CATEGORIES
        ]
        raised: list[AlertRecord] = []
        for rule in rules:
            population = [a for a in active if a.category == rule.category]
            value, breaching = self._measure(rule, population)
            agg_source_id = f"agg:{rule.id}"
            if breaching:
                raised.append(self._raise_breach(tenant_id, rule, value, agg_source_id))
            else:
                # Self-resolve: the queue drained back under the threshold.
                self._store.resolve_by_source(tenant_id, rule_id=agg_source_id)
        return raised

    def _measure(self, rule: AggregateRule, population: list[AlertRecord]) -> tuple[float, bool]:
        if rule.metric is AggregateMetric.DEPTH:
            value = float(len(population))
            return value, value > rule.threshold
        # OLDEST_AGE_SECONDS
        if not population:
            return 0.0, False
        now = self._now()
        oldest = max((now - a.first_seen).total_seconds() for a in population)
        return oldest, oldest > rule.threshold

    def _raise_breach(
        self, tenant_id: str, rule: AggregateRule, value: float, agg_source_id: str
    ) -> AlertRecord:
        if rule.metric is AggregateMetric.DEPTH:
            headline = f"{rule.name}: {int(value)} waiting (over {int(rule.threshold)})"
        else:
            headline = f"{rule.name}: oldest is {int(value)}s (SLA {int(rule.threshold)}s)"
        return self._store.raise_alert(
            tenant_id=tenant_id,
            audience=rule.audience,
            severity=rule.severity,
            category="aggregate",
            dedup_key=f"aggregate:{rule.id}",
            # Clicking the alert opens the matching slice as a draining queue (Domain 12).
            source=AlertSource(
                kind="aggregate",
                rule_id=agg_source_id,
                queue_filter={"alert_category": rule.category},
            ),
            title=headline,
            reason="Aggregate threshold crossed — work the queue to clear it.",
        )
