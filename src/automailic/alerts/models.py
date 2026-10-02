"""Alert domain models and topic helpers (Domain 13).

The store-vs-query decision (``docs/alerts-and-visibility.md`` §10): the ``AlertRecord``
holds only the *coordination state* that cannot live on an immutable event — lifecycle,
claim, dedup multiplicity, snooze/expiry — and points at its **source event** for content.
"Attention is a query" therefore means a query over ``AlertRecord``s joined to their source
events.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field

from automailic.events import utc_now


class AlertSeverity(StrEnum):
    """The system severity axis. Maps onto the vitals tokens in the UI (§11). The user
    never names these — they speak loudness (§13); the classifier/rule/agent set severity."""

    INFO = "info"  # ambient / FYI — recedes
    NOTICE = "notice"  # worth a look
    WARNING = "warning"  # "needs you" — a decision
    CRITICAL = "critical"  # act now


class AlertState(StrEnum):
    RAISED = "raised"
    SEEN = "seen"
    CLAIMED = "claimed"
    RESOLVED = "resolved"
    EXPIRED = "expired"


# Severities that count toward the "needs you" badge. info/notice are awareness-only.
NEEDS_YOU: frozenset[AlertSeverity] = frozenset({AlertSeverity.WARNING, AlertSeverity.CRITICAL})

# Lifecycle states that no longer demand attention.
TERMINAL_STATES: frozenset[AlertState] = frozenset({AlertState.RESOLVED, AlertState.EXPIRED})


class AudienceSpec(BaseModel):
    """Who an alert is addressed to — a *responsibility*, resolved to users at delivery.

    Rides the same axis approvals use (``required_permission`` ↔ ``User.roles``) plus
    ``Group`` membership. ``user`` is the resolved leaf; ``role``/``group`` fan out via
    the ``AudienceResolver`` (Domain 13 P4).
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["user", "role", "group"]
    ref: str  # user_id | role string | group_id


class AlertSource(BaseModel):
    """A pointer back to what produced the alert. Content is projected from here, not
    copied — so a single source event and its alert never drift."""

    model_config = ConfigDict(extra="forbid")

    # approval | rule_notify | rule_escalate | agent | aggregate | watch | system
    kind: str
    conversation_id: str | None = None
    event_id: str | None = None
    rule_id: str | None = None
    # For aggregate alerts: the Domain-12 query filter the alert "opens" as a draining queue.
    queue_filter: dict[str, Any] | None = None


class AlertRecord(BaseModel):
    """The thin, durable coordination record. One per live ``dedup_key``; a re-fire bumps
    ``count`` rather than stacking a new row (§8)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    tenant_id: str
    audience: AudienceSpec
    severity: AlertSeverity
    category: str  # tag/queue/source family — the coalescing key family
    dedup_key: str
    source: AlertSource
    title: str  # "what + the decision"
    reason: str = ""  # one-line "why it fired"
    evidence_ref: str | None = None  # a quotable snippet / event pointer

    state: AlertState = AlertState.RAISED
    claimed_by: str | None = None
    count: int = 1  # dedup multiplicity ("12×")
    first_seen: datetime = Field(default_factory=utc_now)
    last_seen: datetime = Field(default_factory=utc_now)
    snoozed_until: datetime | None = None
    expires_at: datetime | None = None  # watches / temporary
    resolved_at: datetime | None = None
    # --- mcp oauth --- Structured, non-secret hints for the UI, e.g. a one-click action:
    # {"action": {"kind": "mcp_sign_in", "server_id": "hub"}} (docs/mcp-oauth.md).
    metadata: dict[str, Any] = Field(default_factory=dict)
    # --- end mcp oauth ---

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def needs_you(self) -> bool:
        """True when this alert should count toward the 'needs you' badge — a non-terminal,
        non-snoozed warning/critical."""
        if self.is_terminal:
            return False
        if self.severity not in NEEDS_YOU:
            return False
        return True


# --- Topic helpers (Domain 13) ---------------------------------------------------------
#
# Alerts publish to audience topics on the shared EventBus so one SSE connection at the
# app shell can watch them. A user subscribes to their own user topic plus the role/group
# topics they belong to (resolved at connect time).


def user_alert_topic(tenant_id: str, user_id: str) -> str:
    return f"alerts:{tenant_id}:user:{user_id}"


def role_alert_topic(tenant_id: str, role: str) -> str:
    return f"alerts:{tenant_id}:role:{role}"


def group_alert_topic(tenant_id: str, group_id: str) -> str:
    return f"alerts:{tenant_id}:group:{group_id}"


def tenant_alert_topic(tenant_id: str) -> str:
    """A tenant-wide broadcast topic. P0 operator/admin streams subscribe here to see every
    alert; per-audience subscription (user + their roles/groups) arrives with the
    AudienceResolver (Domain 13 P4)."""
    return f"alerts:{tenant_id}:all"


def audience_topic(tenant_id: str, audience: AudienceSpec) -> str:
    """The single topic an alert publishes to, given its audience."""
    if audience.kind == "user":
        return user_alert_topic(tenant_id, audience.ref)
    if audience.kind == "role":
        return role_alert_topic(tenant_id, audience.ref)
    return group_alert_topic(tenant_id, audience.ref)


# --- Spec interpreters -----------------------------------------------------------------
#
# Rule `notify`/`escalate` effects are free-form author-supplied dicts (notify_spec /
# escalate_spec). These map a spec onto the alert's severity and audience defensively, so a
# loosely-authored rule still produces a sane alert. The user never writes "severity":
# the loudness vocabulary (§13) compiles to these via the config tools, but we accept the
# common synonyms here too.

_SEVERITY_WORDS: dict[str, AlertSeverity] = {
    "critical": AlertSeverity.CRITICAL,
    "urgent": AlertSeverity.CRITICAL,
    "high": AlertSeverity.CRITICAL,
    "warning": AlertSeverity.WARNING,
    "needs_you": AlertSeverity.WARNING,
    "medium": AlertSeverity.WARNING,
    "notice": AlertSeverity.NOTICE,
    "normal": AlertSeverity.NOTICE,
    "low": AlertSeverity.NOTICE,
    "info": AlertSeverity.INFO,
    "fyi": AlertSeverity.INFO,
}


def severity_from_spec(
    spec: Mapping[str, Any], default: AlertSeverity = AlertSeverity.NOTICE
) -> AlertSeverity:
    raw = str(spec.get("severity") or spec.get("priority") or spec.get("urgency") or "").lower()
    return _SEVERITY_WORDS.get(raw, default)


def audience_from_spec(spec: Mapping[str, Any], *, default_role: str = "operator") -> AudienceSpec:
    """Resolve an audience from a notify/escalate spec. Accepts explicit
    ``user``/``role``/``group`` keys, or a ``to``/``recipient(s)``/``target`` address; falls
    back to the operator role so an alert is never addressed to nobody."""
    for kind in ("user", "role", "group"):
        ref = spec.get(kind)
        if isinstance(ref, str) and ref:
            return AudienceSpec(kind=kind, ref=ref)  # type: ignore[arg-type]
    to: Any = (
        spec.get("to")
        or spec.get("target")
        or spec.get("recipient")
        or spec.get("recipients")
    )
    if isinstance(to, (list, tuple)) and to:
        to = to[0]
    if isinstance(to, str) and to:
        return AudienceSpec(kind="user", ref=to)
    return AudienceSpec(kind="role", ref=default_role)
