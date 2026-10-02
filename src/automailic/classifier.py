"""Inline classifier helpers: one model call per ``classify`` action.

A classifier lives in the program step that runs it (``ClassifySpec``). On the
assistant's model it is one structured-output call (``classifier_output_model`` +
``classifier_instructions``). On a decision model (``decision_models.py``) it becomes
typed questions (``classifier_questions``): one choice among the classes for a
single-label classifier, one yes/no question per class for a multi-label one. The
answers come back with probabilities, and ``outcome_from_decision`` applies the step's
``min_confidence``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, create_model

from automailic.decision_models import Choice, Decision, Noul, Question
from automailic.rules import ClassifyOutcome, ClassifySpec

__all__ = [
    "ClassifierQuestions",
    "ClassifySpec",
    "classifier_instructions",
    "classifier_output_model",
    "classifier_questions",
    "outcome_from_decision",
    "output_to_tags",
]


def _safe_name(name: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in name) or "classifier"


def classifier_output_model(spec: ClassifySpec) -> type[BaseModel]:
    """A Pydantic model constraining the model's structured output to this classifier's tags."""
    tag_literal = Literal[tuple(spec.tags)]  # type: ignore[valid-type]
    if spec.multi_label:
        field: tuple[Any, Any] = (
            list[tag_literal],  # type: ignore[valid-type]
            Field(default_factory=list, description="All applicable tags (may be empty)."),
        )
        return create_model(f"{_safe_name(spec.name)}_Output", tags=field)
    return create_model(
        f"{_safe_name(spec.name)}_Output",
        tag=(tag_literal, Field(description="The single best-fitting tag.")),  # type: ignore[valid-type]
    )


def output_to_tags(spec: ClassifySpec, output: BaseModel) -> list[str]:
    """Pull the selected tags out of a ``classifier_output_model`` instance."""
    if spec.multi_label:
        return [tag for tag in getattr(output, "tags", []) if isinstance(tag, str)]
    tag = getattr(output, "tag", None)
    return [tag] if isinstance(tag, str) else []


def classifier_instructions(spec: ClassifySpec) -> str:
    """System prompt for a structured-output classification call."""
    described = "\n".join(
        f"- {tag}: {description}" if description else f"- {tag}" for tag, description in spec.classes.items()
    )
    kind = "all that apply" if spec.multi_label else "the single best"
    base = spec.description or "Classify the email message."
    return (
        f"{base}\nChoose {kind} of the following tags based on the message content. "
        f"If none apply, return no tags.\nTags:\n{described}"
    )


# ---------------------------------------------------------------------------
# Decision models: typed questions in, probabilities out
# ---------------------------------------------------------------------------

# The one question a single-label classifier asks.
CHOICE_QUESTION_ID = "class"
# Without min_confidence, a multi-label class is tagged when it is more likely than not.
DEFAULT_TAG_THRESHOLD = 0.5


@dataclass(frozen=True)
class ClassifierQuestions:
    questions: dict[str, Question]
    # question id -> class, when each class is its own yes/no question; empty when the
    # classifier is one choice among its classes.
    class_for: dict[str, str]

    @property
    def single_choice(self) -> bool:
        return not self.class_for


def _label(tag: str, meaning: str) -> str:
    return f"'{tag}' ({meaning.strip()})" if meaning and meaning.strip() else f"'{tag}'"


def classifier_questions(spec: ClassifySpec) -> ClassifierQuestions:
    """The questions a decision model answers for ``spec``. A multi-label classifier asks
    one yes/no question per class (a System One server reads the message once for all of
    them); a single-label one asks one choice. A one-class classifier is a yes/no question
    either way: a choice needs two options."""
    context = (spec.description or "").strip()
    lead = f"{context}\n" if context else ""
    if spec.multi_label or len(spec.classes) == 1:
        questions: dict[str, Question] = {}
        class_for: dict[str, str] = {}
        for index, (tag, meaning) in enumerate(spec.classes.items()):
            qid = f"c{index}"
            questions[qid] = Noul(f"{lead}Does the label {_label(tag, meaning)} apply to this email message?")
            class_for[qid] = tag
        return ClassifierQuestions(questions, class_for)
    return ClassifierQuestions(
        {
            CHOICE_QUESTION_ID: Choice(
                instructions=f"{lead}Which one of these labels fits this email message best?",
                options={tag: (meaning or "").strip() for tag, meaning in spec.classes.items()},
            )
        },
        {},
    )


def outcome_from_decision(spec: ClassifySpec, asked: ClassifierQuestions, decision: Decision) -> ClassifyOutcome:
    """Tags from a decision model's answers. Single-label: the most likely class, or none
    (uncertain) when it is less than ``min_confidence`` sure. Multi-label: every class it is
    at least ``min_confidence`` sure of (more likely than not, without one); uncertain when
    it is unsure either way about any class (between ``1 - min_confidence`` and
    ``min_confidence``)."""
    threshold = spec.min_confidence
    if asked.single_choice:
        answer = decision.answers[CHOICE_QUESTION_ID]
        probabilities = {tag: float(answer.probabilities.get(tag, 0.0)) for tag in spec.classes}
        best = answer.choice if answer.choice in spec.classes else max(probabilities, key=probabilities.__getitem__)
        sure = probabilities.get(best) or (answer.confidence or 0.0)
        confident = threshold is None or sure >= threshold
        return ClassifyOutcome(
            tags=[best] if confident else [],
            probabilities=probabilities,
            uncertain=not confident,
            model=decision.model,
            latency_ms=decision.latency_ms,
        )
    probabilities = {tag: float(decision.answers[qid].noul or 0.0) for qid, tag in asked.class_for.items()}
    cut = threshold if threshold is not None else DEFAULT_TAG_THRESHOLD
    uncertain = threshold is not None and any(1 - threshold < p < threshold for p in probabilities.values())
    return ClassifyOutcome(
        tags=[tag for tag, p in probabilities.items() if p >= cut],
        probabilities=probabilities,
        uncertain=uncertain,
        model=decision.model,
        latency_ms=decision.latency_ms,
    )

