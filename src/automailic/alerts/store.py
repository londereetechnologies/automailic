"""AlertStore — the alert coordination store (Domain 13, T13.2).

In-memory for P0: holds the thin lifecycle/dedup state and publishes to the audience topic
on the shared ``EventBus`` so subscribed SSE connections stream alerts live. The interface
is deliberately persistence-shaped (``raise_alert`` / ``list`` / state transitions /
``resolve_by_source``) so it can be swapped for a driver-backed store later without changing
callers — see ``docs/alerts-and-visibility.md`` §10 / §16.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Callable, Iterable

from automailic.alerts.budget import AttentionBudget
from automailic.alerts.models import (
    AlertRecord,
    AlertSeverity,
    AlertSource,
    AlertState,
    AudienceSpec,
    audience_topic,
    tenant_alert_topic,
)
from automailic.events import EventBus, utc_now

logger = logging.getLogger(__name__)

# Severity ordering for the "raise to the max" rule on a dedup re-fire.
_SEVERITY_RANK: dict[AlertSeverity, int] = {
    AlertSeverity.INFO: 0,
    AlertSeverity.NOTICE: 1,
    AlertSeverity.WARNING: 2,
    AlertSeverity.CRITICAL: 3,
}


def _max_severity(a: AlertSeverity, b: AlertSeverity) -> AlertSeverity:
    return a if _SEVERITY_RANK[a] >= _SEVERITY_RANK[b] else b


class AlertStore:
    def __init__(
        self,
        bus: EventBus | None = None,
        *,
        now: Callable[[], datetime] = utc_now,
        budget: AttentionBudget | None = None,
        bus_provider: Callable[[], EventBus] | None = None,
    ) -> None:
        self._by_id: dict[tuple[str, str], AlertRecord] = {}
        # (tenant_id, dedup_key) -> alert_id, but only for *active* (non-terminal) alerts,
        # so a recurrence after resolution starts a genuinely new alert.
        self._dedup: dict[tuple[str, str], str] = {}
        self._bus = bus
        # The process singleton follows the process bus at publish time instead of pinning the
        # one it was created with, so a replaced bus (tests reset events._event_bus) never
        # leaves alerts publishing into a bus nobody listens to.
        self._bus_provider = bus_provider
        self._now = now
        # The token-bucket layer of the attention budget (the dedup layer is built in above).
        self._budget = budget

    def clear(self) -> None:
        """Empty the store in place (alerts + dedup index + budget windows). Used by
        ``reset_alert_store`` so the process keeps ONE store object — holders captured at
        bootstrap (the fork, the aggregate monitor, the conversation manager) never go stale."""
        self._by_id.clear()
        self._dedup.clear()
        if self._budget is not None:
            self._budget = AttentionBudget()

    # --- Creation / dedup --------------------------------------------------------------

    def raise_alert(
        self,
        *,
        tenant_id: str,
        audience: AudienceSpec,
        severity: AlertSeverity,
        category: str,
        dedup_key: str,
        source: AlertSource,
        title: str,
        reason: str = "",
        evidence_ref: str | None = None,
        expires_at: datetime | None = None,
        budget_key: str | None = None,
        metadata: dict | None = None,  # --- mcp oauth --- UI hints (AlertRecord.metadata)
    ) -> AlertRecord:
        """Create an alert, or fold into an existing active one with the same ``dedup_key``.

        On a re-fire of an active alert: bump ``count`` and ``last_seen``, raise severity to
        the max, refresh the latest source pointer/title/reason, and re-surface it (``SEEN``
        reverts to ``RAISED``; a ``CLAIMED`` alert stays claimed). This is the attention
        budget's dedup layer — twelve firings become "12×", not twelve rows.

        ``budget_key`` (e.g. a rule id) enables the token-bucket layer: a flood of *distinct*
        alerts under one key is capped, and the overflow collapses into a single throttle
        summary instead of new rows — so a misfiring rule can't bury the stream (US-BUDGET-03).
        """
        now = self._now()
        existing_id = self._dedup.get((tenant_id, dedup_key))
        if existing_id is None and budget_key is not None and self._budget is not None:
            # A genuinely new alert (not a dedup fold) under a budgeted key: throttle the flood.
            if not self._budget.check(f"{tenant_id}:{budget_key}"):
                return self._raise_throttle_summary(tenant_id, audience, budget_key)
        if existing_id is not None:
            record = self._by_id[(tenant_id, existing_id)]
            record.count += 1
            record.last_seen = now
            record.severity = _max_severity(record.severity, severity)
            record.title = title
            record.reason = reason
            record.evidence_ref = evidence_ref
            record.source = source
            if metadata is not None:  # --- mcp oauth ---
                record.metadata = dict(metadata)
            if expires_at is not None:
                record.expires_at = expires_at
            if record.state is AlertState.SEEN:
                record.state = AlertState.RAISED
            self._publish(record)
            return record

        record = AlertRecord(
            id=uuid.uuid4().hex,
            tenant_id=tenant_id,
            audience=audience,
            severity=severity,
            category=category,
            dedup_key=dedup_key,
            source=source,
            title=title,
            reason=reason,
            evidence_ref=evidence_ref,
            first_seen=now,
            last_seen=now,
            expires_at=expires_at,
            metadata=dict(metadata or {}),  # --- mcp oauth ---
        )
        self._by_id[(tenant_id, record.id)] = record
        self._dedup[(tenant_id, dedup_key)] = record.id
        self._publish(record)
        return record

    def _raise_throttle_summary(
        self, tenant_id: str, audience: AudienceSpec, budget_key: str
    ) -> AlertRecord:
        """Fold an over-budget alert into a single per-key throttle summary. Re-suppression
        bumps its count and refreshes the suppressed total — one row, not the flood."""
        suppressed = self._budget.suppressed(f"{tenant_id}:{budget_key}") if self._budget else 0
        return self.raise_alert(
            tenant_id=tenant_id,
            audience=audience,
            severity=AlertSeverity.NOTICE,
            category="throttle",
            dedup_key=f"throttle:{budget_key}",
            source=AlertSource(kind="system", rule_id=budget_key),
            title=f"'{budget_key}' is firing a lot — {suppressed} alert(s) suppressed. Review it?",
            reason="Throttled to keep your Attention stream meaningful.",
        )

    def ensure_alert(self, *, tenant_id: str, dedup_key: str, **kwargs: object) -> AlertRecord:
        """Idempotent projection of live state into an alert. Creates the alert if no active
        one exists for ``dedup_key``; otherwise returns the existing record **without** bumping
        ``count`` — so re-reconciling (e.g. on every ``GET /api/alerts``) doesn't inflate
        multiplicity. This is how derived sources (pending approvals) stay in sync (T13.3).
        """
        existing_id = self._dedup.get((tenant_id, dedup_key))
        if existing_id is not None:
            return self._by_id[(tenant_id, existing_id)]
        return self.raise_alert(tenant_id=tenant_id, dedup_key=dedup_key, **kwargs)  # type: ignore[arg-type]

    # --- Reads -------------------------------------------------------------------------

    def get(self, tenant_id: str, alert_id: str) -> AlertRecord | None:
        return self._by_id.get((tenant_id, alert_id))

    def list(
        self,
        tenant_id: str,
        *,
        audience_refs: Iterable[str] | None = None,
        include_terminal: bool = False,
        needs_you_only: bool = False,
    ) -> list[AlertRecord]:
        """List alerts for a tenant, newest first.

        ``audience_refs`` filters to alerts addressed to any of these refs (a user's own id
        plus the roles/groups they belong to). ``None`` means all (operator/admin view).
        """
        refs = set(audience_refs) if audience_refs is not None else None
        out: list[AlertRecord] = []
        for (tid, _), record in self._by_id.items():
            if tid != tenant_id:
                continue
            if refs is not None and record.audience.ref not in refs:
                continue
            if not include_terminal and record.is_terminal:
                continue
            if needs_you_only and not record.needs_you():
                continue
            out.append(record)
        out.sort(key=lambda r: r.last_seen, reverse=True)
        return out

    def badge_count(self, tenant_id: str, audience_refs: Iterable[str] | None = None) -> int:
        """Count of alerts that need *this* audience — the trustworthy badge number."""
        return sum(
            1
            for r in self.list(tenant_id, audience_refs=audience_refs, needs_you_only=True)
        )

    # --- Lifecycle transitions ---------------------------------------------------------

    def mark_seen(self, tenant_id: str, alert_id: str) -> AlertRecord | None:
        record = self.get(tenant_id, alert_id)
        if record is None or record.is_terminal:
            return record
        if record.state is AlertState.RAISED:
            record.state = AlertState.SEEN
            self._publish(record)
        return record

    def claim(self, tenant_id: str, alert_id: str, user_id: str) -> AlertRecord | None:
        record = self.get(tenant_id, alert_id)
        if record is None or record.is_terminal:
            return record
        record.state = AlertState.CLAIMED
        record.claimed_by = user_id
        self._publish(record)
        return record

    def snooze(self, tenant_id: str, alert_id: str, until: datetime) -> AlertRecord | None:
        record = self.get(tenant_id, alert_id)
        if record is None or record.is_terminal:
            return record
        record.snoozed_until = until
        self._publish(record)
        return record

    def resolve(self, tenant_id: str, alert_id: str) -> AlertRecord | None:
        record = self.get(tenant_id, alert_id)
        if record is None:
            return None
        return self._resolve_record(record)

    def _resolve_record(self, record: AlertRecord) -> AlertRecord:
        if not record.is_terminal:
            record.state = AlertState.RESOLVED
            record.resolved_at = self._now()
            # Free the dedup slot so a genuine recurrence later starts a new alert.
            self._dedup.pop((record.tenant_id, record.dedup_key), None)
            self._publish(record)
        return record

    def expire_due(self, tenant_id: str, *, asof: datetime | None = None) -> list[AlertRecord]:
        """Expire watches/temporary alerts whose ``expires_at`` has passed. Returns the
        ones expired this pass (a cleanup sweep runs this periodically)."""
        cutoff = asof or self._now()
        expired: list[AlertRecord] = []
        for record in self.list(tenant_id, include_terminal=False):
            if record.expires_at is not None and record.expires_at <= cutoff:
                record.state = AlertState.EXPIRED
                record.resolved_at = cutoff
                self._dedup.pop((record.tenant_id, record.dedup_key), None)
                self._publish(record)
                expired.append(record)
        return expired

    def resolve_by_source(
        self,
        tenant_id: str,
        *,
        event_id: str | None = None,
        conversation_id: str | None = None,
        rule_id: str | None = None,
    ) -> list[AlertRecord]:
        """Auto-resolve alerts whose source matches — the lifecycle's self-clearing path
        (T13.3). E.g. when an approval is granted, the alert projected from its request
        clears itself, so the center trends to zero without manual dismissal (§9).
        """
        resolved: list[AlertRecord] = []
        for record in self.list(tenant_id, include_terminal=False):
            src = record.source
            if event_id is not None and src.event_id == event_id:
                pass
            elif rule_id is not None and src.rule_id == rule_id:
                pass
            elif (
                conversation_id is not None
                and event_id is None
                and rule_id is None
                and src.conversation_id == conversation_id
            ):
                pass
            else:
                continue
            resolved.append(self._resolve_record(record))
        return resolved

    # --- Delivery ----------------------------------------------------------------------

    def _publish(self, record: AlertRecord) -> None:
        bus = self._bus_provider() if self._bus_provider is not None else self._bus
        if bus is None:
            return
        try:
            bus.publish_topic(audience_topic(record.tenant_id, record.audience), record)
            bus.publish_topic(tenant_alert_topic(record.tenant_id), record)
        except Exception:  # noqa: BLE001 — delivery must never break a state transition
            logger.debug("alert publish failed for %s", record.id, exc_info=True)


# Module-level singleton, mirroring events.get_event_bus(), so background producers (the
# conversation manager raising rule notify/escalate alerts, ingestion, the agent) and the
# API layer share one store within a process.
_alert_store: AlertStore | None = None


def get_alert_store() -> AlertStore:
    global _alert_store
    if _alert_store is None:
        from automailic.events import get_event_bus

        _alert_store = AlertStore(budget=AttentionBudget(), bus_provider=get_event_bus)
    return _alert_store


def reset_alert_store() -> AlertStore:
    """Empty the process store and return it. Called at app construction so each app instance
    (and each test) starts clean. It clears the existing store **in place** rather than
    replacing the object, so references captured at bootstrap time (the user-orchestration fork,
    the aggregate monitor) keep pointing at the live store instead of a discarded one."""
    store = get_alert_store()
    store.clear()
    return store
