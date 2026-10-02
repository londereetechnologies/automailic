"""Design-time risk assessment for tool approval defaults (US-SDA-F03).

Pure heuristics the configuration agent uses to identify which tools perform
consequential / risky actions and should therefore require operator approval by
default. The platform stores the decision on ``ToolDefinition.requires_approval``;
this module only *reasons* about consequence. It is intentionally safety-biased:
when consequence is uncertain it recommends gating.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field

from automailic.tool_framework import ToolCategory, ToolDefinition

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Verbs/nouns that signal an irreversible action, a financial commitment, or an
# external commitment (a booking, a send, a deletion, etc.).
CONSEQUENTIAL_KEYWORDS: frozenset[str] = frozenset(
    {
        "book",
        "booking",
        "pay",
        "payment",
        "purchase",
        "buy",
        "order",
        "charge",
        "refund",
        "transfer",
        "wire",
        "send",
        "delete",
        "remove",
        "destroy",
        "cancel",
        "sign",
        "submit",
        "issue",
        "checkout",
        "reserve",
        "provision",
        "deploy",
        "publish",
        "invoice",
        "execute",
    }
)

# Read-only verbs that, absent any consequential signal, mark a tool as safe.
SAFE_KEYWORDS: frozenset[str] = frozenset(
    {
        "search",
        "lookup",
        "read",
        "get",
        "list",
        "fetch",
        "detect",
        "summarize",
        "classify",
        "preview",
        "inspect",
        "check",
        "view",
        "find",
    }
)

# Categories whose tools act on external state by nature.
CONSEQUENTIAL_CATEGORIES: frozenset[ToolCategory] = frozenset({ToolCategory.EMAIL_ACTIONS})


class RiskLevel(StrEnum):
    LOW = "low"
    ELEVATED = "elevated"
    CONSEQUENTIAL = "consequential"


class ToolRiskAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_id: str
    tool_name: str
    risk_level: RiskLevel
    recommend_requires_approval: bool
    current_requires_approval: bool
    changes_default: bool
    signals: list[str] = Field(default_factory=list)
    rationale: str


def _tokenize(*texts: str) -> set[str]:
    tokens: set[str] = set()
    for text in texts:
        if text:
            tokens.update(_TOKEN_RE.findall(text.lower()))
    return tokens


def assess_tool(definition: ToolDefinition) -> ToolRiskAssessment:
    """Assess one tool and recommend whether it should require approval by default."""
    name_tokens = _tokenize(definition.name)
    all_tokens = name_tokens | _tokenize(definition.description)

    matched_keywords = sorted(CONSEQUENTIAL_KEYWORDS & all_tokens)
    category_signal = definition.category in CONSEQUENTIAL_CATEGORIES
    has_safe_verb = bool(name_tokens & SAFE_KEYWORDS)

    signals: list[str] = []
    if definition.side_effects:
        signals.append("declares side_effects")
    if category_signal:
        signals.append(f"category:{definition.category}")
    signals.extend(f"keyword:{keyword}" for keyword in matched_keywords)

    consequence_signal = definition.side_effects or bool(matched_keywords) or category_signal
    read_only = has_safe_verb and not definition.side_effects and not matched_keywords and not category_signal

    if read_only:
        signals.append("read-only verb, no side effects")

    recommend = consequence_signal and not read_only
    if not recommend:
        level = RiskLevel.LOW
    elif definition.side_effects:
        level = RiskLevel.CONSEQUENTIAL
    else:
        # Keyword/category suggests consequence even though side_effects was not
        # declared. Safety-biased: gate it and flag the discrepancy.
        level = RiskLevel.ELEVATED

    changes_default = recommend != definition.default_requires_approval
    return ToolRiskAssessment(
        tool_id=definition.id,
        tool_name=definition.name,
        risk_level=level,
        recommend_requires_approval=recommend,
        current_requires_approval=definition.default_requires_approval,
        changes_default=changes_default,
        signals=signals,
        rationale=_rationale(definition, level, matched_keywords, category_signal, read_only),
    )


def assess_tools(definitions: Iterable[ToolDefinition]) -> list[ToolRiskAssessment]:
    return [assess_tool(definition) for definition in definitions]


def _rationale(
    definition: ToolDefinition,
    level: RiskLevel,
    matched_keywords: list[str],
    category_signal: bool,
    read_only: bool,
) -> str:
    if level is RiskLevel.LOW:
        if read_only:
            return "Read-only action with no declared side effects; approval not required by default."
        return "No consequence signals detected; approval not required by default."
    reasons: list[str] = []
    if matched_keywords:
        reasons.append(f"name/description implies a consequential action ({', '.join(matched_keywords)})")
    if category_signal:
        reasons.append(f"acts on external state ({definition.category})")
    if definition.side_effects:
        reasons.append("declares side effects")
    detail = "; ".join(reasons) or "potential external commitment"
    if level is RiskLevel.ELEVATED and not definition.side_effects:
        return (
            f"Likely consequential ({detail}) but does not declare side effects. "
            "Gating by default; review whether the tool should declare side_effects."
        )
    return f"Consequential action ({detail}); require operator approval by default."
