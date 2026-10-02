from __future__ import annotations

from automailic.risk import RiskLevel, assess_tool, assess_tools
from automailic.tool_framework import ToolCategory, ToolDefinition, ToolSource


def _tool(name: str, **kwargs) -> ToolDefinition:
    return ToolDefinition(
        id=kwargs.pop("id", name.replace(".", "_")),
        tenant_id="tenant_a",
        name=name,
        description=kwargs.pop("description", ""),
        source=ToolSource.CUSTOM,
        **kwargs,
    )


def test_read_only_tool_is_low_risk_and_not_gated() -> None:
    assessment = assess_tool(_tool("crm.lookup", description="Look up a contact"))
    assert assessment.risk_level is RiskLevel.LOW
    assert assessment.recommend_requires_approval is False
    assert assessment.changes_default is False


def test_side_effecting_email_action_is_consequential() -> None:
    assessment = assess_tool(
        _tool("email.move", side_effects=True, category=ToolCategory.EMAIL_ACTIONS)
    )
    assert assessment.risk_level is RiskLevel.CONSEQUENTIAL
    assert assessment.recommend_requires_approval is True
    # default_requires_approval already True (side_effects), so no change.
    assert assessment.changes_default is False


def test_booking_keyword_without_side_effects_is_gated_and_changes_default() -> None:
    assessment = assess_tool(_tool("travel.book_trip", description="Book a flight and hotel"))
    assert assessment.risk_level is RiskLevel.ELEVATED
    assert assessment.recommend_requires_approval is True
    # side_effects not declared -> default would be False; we gate it -> changes default.
    assert assessment.changes_default is True
    assert any(signal.startswith("keyword:book") for signal in assessment.signals)


def test_explicit_requires_approval_false_on_consequential_tool_changes_default() -> None:
    assessment = assess_tool(
        _tool("payments.charge_card", side_effects=True, requires_approval=False)
    )
    assert assessment.recommend_requires_approval is True
    assert assessment.current_requires_approval is False
    assert assessment.changes_default is True


def test_assess_tools_returns_one_assessment_per_tool() -> None:
    tools = [_tool("crm.lookup"), _tool("orders.cancel", side_effects=True)]
    assessments = assess_tools(tools)
    assert [a.tool_name for a in assessments] == ["crm.lookup", "orders.cancel"]
    assert assessments[1].recommend_requires_approval is True
