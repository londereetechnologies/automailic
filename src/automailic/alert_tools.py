"""The agent escalation tool (Domain 13, T13.5).

``raise_alert`` lets the agent promote *its own* conversation to a human's Attention surface —
ungated and side-effect-free. It's the last-mile filter for the novel "a human should really
look at this" case that rules can't name. Crucially it is NOT approval-gated: raising your hand
is how the agent *asks* for a human, so gating it would be backwards (cf. approvals, which gate
*acting*). The agent is prompted to use it sparingly so the channel stays meaningful.
"""

from __future__ import annotations

from typing import Any, Literal

from automailic.alerts import AlertSeverity, AlertSource, AudienceSpec, get_alert_store
from automailic.tool_framework import (
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
)
from automailic.tool_schema import ToolInput


class RaiseAlertInput(ToolInput):
    reason: str
    severity: Literal["info", "notice", "warning", "critical"] = "warning"
    # A short headline for the alert card ("what + the ask"); falls back to the reason.
    title: str | None = None


async def raise_alert(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
    try:
        severity = AlertSeverity(str(args.get("severity", "warning")))
    except ValueError:
        severity = AlertSeverity.WARNING
    reason = str(args.get("reason", "")).strip()
    title = str(args.get("title") or reason or "The agent flagged this thread")
    record = get_alert_store().raise_alert(
        tenant_id=context.tenant_id,
        # Addressed to whoever operates this tenant. Per-recipient routing (the AudienceResolver,
        # Domain 13 P4) can later target the conversation's owner specifically.
        audience=AudienceSpec(kind="role", ref="operator"),
        severity=severity,
        category="agent",
        # One escalation per conversation: re-raising bumps the count rather than stacking.
        dedup_key=f"agent:{context.conversation_id}",
        source=AlertSource(kind="agent", conversation_id=context.conversation_id),
        title=title[:200],
        reason=reason,
    )
    return {"raised": True, "alert_id": record.id, "severity": severity.value}


async def register_builtin_alert_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    definition = ToolDefinition(
        id="builtin_raise_alert",
        tenant_id=tenant_id,
        name="raise_alert",
        description=(
            "Escalate THIS conversation to a human's attention when you judge it genuinely "
            "needs human eyes or a decision you shouldn't make alone — the novel case your "
            "rules can't catch. Side-effect-free and never requires approval (it's how you ask "
            "for a human). Use sparingly: an over-used escalation channel stops being trusted. "
            "Set severity by how urgently a person should look: info/notice (FYI), warning "
            "(needs a decision), critical (act now)."
        ),
        source=ToolSource.BUILTIN,
        category=ToolCategory.AUTOMATION,
        side_effects=False,
        requires_approval=False,
    )
    registered = await tool_registry.register_tool(
        definition,
        executor=raise_alert,
        input_model=RaiseAlertInput,
        persist=persist,
    )
    return [registered]
