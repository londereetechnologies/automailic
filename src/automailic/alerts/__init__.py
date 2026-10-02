"""Cross-conversation visibility layer (Domain 13).

An alert is the cross-conversation projection of the event stream, with a lifecycle and
an attention budget. This package holds the thin coordination state (``AlertRecord`` +
``AlertStore``); alert *content* is projected from the source event by callers. See
``docs/alerts-and-visibility.md``.
"""

from automailic.alerts.models import (
    AlertRecord,
    AlertSeverity,
    AlertSource,
    AlertState,
    AudienceSpec,
    NEEDS_YOU,
    audience_from_spec,
    audience_topic,
    group_alert_topic,
    role_alert_topic,
    severity_from_spec,
    tenant_alert_topic,
    user_alert_topic,
)
from automailic.alerts.budget import AttentionBudget
from automailic.alerts.store import AlertStore, get_alert_store, reset_alert_store
from automailic.alerts.aggregate import AggregateMetric, AggregateMonitor, AggregateRule

__all__ = [
    "AggregateMetric",
    "AggregateMonitor",
    "AggregateRule",
    "AlertRecord",
    "AlertSeverity",
    "AlertSource",
    "AlertState",
    "AlertStore",
    "AttentionBudget",
    "AudienceSpec",
    "NEEDS_YOU",
    "audience_from_spec",
    "audience_topic",
    "get_alert_store",
    "group_alert_topic",
    "reset_alert_store",
    "role_alert_topic",
    "severity_from_spec",
    "tenant_alert_topic",
    "user_alert_topic",
]
