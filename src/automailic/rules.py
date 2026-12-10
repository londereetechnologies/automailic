"""Automation programs: ordered steps, assignment semantics, inline classifiers.

See docs/automation-program.md. There is no priority: a step's position in its program
is its execution order, ``stop`` is an action, and settings are assignments.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from datetime import datetime, time
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from automailic.domain import AutomationMode, RuleScope, RuleScopeKind, utc_now
from automailic.persistence.base import AsyncPersistenceDriver, PersistenceNotFoundError

if TYPE_CHECKING:
    from automailic.program.model import Program

logger = logging.getLogger(__name__)

REGEX_SPEC_RE = re.compile(r"^/(.*?)/([a-zA-Z]*)$")


def step_id_for(name: str) -> str:
    """A step's id is derived from its name: the name is the step's only identity."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "step"

# ---------------------------------------------------------------------------
# T04.2 — Custom predicate evaluator
# ---------------------------------------------------------------------------

# Fields on RuleEvaluationContext that custom predicates may address.
# metadata.<key> is handled separately via dotted lookup.
_CUSTOM_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "sender",
        "sender_domain",
        "subject",
        "folder",
        "intent",
        "thread_length",
        "automation_mode",
    }
)

# Operators supported in leaf predicates.
_CUSTOM_ALLOWED_OPS: frozenset[str] = frozenset(
    {
        "eq",
        "ne",
        "contains",
        "startswith",
        "endswith",
        "in",
        "gt",
        "gte",
        "lt",
        "lte",
        "regex",
        "exists",
    }
)


def _validate_custom_predicate(predicate: Any, *, path: str = "custom") -> None:
    """Raise ValueError with a descriptive message if *predicate* is malformed.

    Accepted shapes::

        {"field": str, "op": str, "value": Any}   # leaf — value not required for "exists"
        {"all": [...]}                              # AND — each element recursively valid
        {"any": [...]}                              # OR  — each element recursively valid
        {"not": {...}}                              # NOT — child recursively valid
    """
    if not isinstance(predicate, dict):
        raise ValueError(
            f"custom predicate at {path!r} must be a dict, got {type(predicate).__name__}"
        )

    keys = set(predicate.keys())

    if "all" in keys:
        if keys != {"all"}:
            raise ValueError(
                f"custom predicate at {path!r}: 'all' node must have exactly one key 'all', got {sorted(keys)}"
            )
        items = predicate["all"]
        if not isinstance(items, list) or not items:
            raise ValueError(
                f"custom predicate at {path!r}: 'all' value must be a non-empty list"
            )
        for i, item in enumerate(items):
            _validate_custom_predicate(item, path=f"{path}.all[{i}]")
        return

    if "any" in keys:
        if keys != {"any"}:
            raise ValueError(
                f"custom predicate at {path!r}: 'any' node must have exactly one key 'any', got {sorted(keys)}"
            )
        items = predicate["any"]
        if not isinstance(items, list) or not items:
            raise ValueError(
                f"custom predicate at {path!r}: 'any' value must be a non-empty list"
            )
        for i, item in enumerate(items):
            _validate_custom_predicate(item, path=f"{path}.any[{i}]")
        return

    if "not" in keys:
        if keys != {"not"}:
            raise ValueError(
                f"custom predicate at {path!r}: 'not' node must have exactly one key 'not', got {sorted(keys)}"
            )
        _validate_custom_predicate(predicate["not"], path=f"{path}.not")
        return

    # Leaf node: must have "field" and "op"; "value" required unless op == "exists".
    if "field" not in keys:
        raise ValueError(
            f"custom predicate at {path!r}: leaf node must have 'field' key, got keys {sorted(keys)}"
        )
    if "op" not in keys:
        raise ValueError(
            f"custom predicate at {path!r}: leaf node must have 'op' key, got keys {sorted(keys)}"
        )

    field = predicate["field"]
    op = predicate["op"]

    if not isinstance(field, str):
        raise ValueError(
            f"custom predicate at {path!r}: 'field' must be a string, got {type(field).__name__}"
        )
    if not isinstance(op, str):
        raise ValueError(
            f"custom predicate at {path!r}: 'op' must be a string, got {type(op).__name__}"
        )

    # Allow "metadata.<key>" with a non-empty key.
    if field.startswith("metadata."):
        meta_key = field[len("metadata."):]
        if not meta_key:
            raise ValueError(
                f"custom predicate at {path!r}: 'metadata.' field must be followed by a non-empty key"
            )
    elif field not in _CUSTOM_ALLOWED_FIELDS:
        raise ValueError(
            f"custom predicate at {path!r}: unknown field {field!r}; "
            f"allowed fields are {sorted(_CUSTOM_ALLOWED_FIELDS)} plus 'metadata.<key>'"
        )

    if op not in _CUSTOM_ALLOWED_OPS:
        raise ValueError(
            f"custom predicate at {path!r}: unknown op {op!r}; allowed ops are {sorted(_CUSTOM_ALLOWED_OPS)}"
        )

    if op != "exists" and "value" not in keys:
        raise ValueError(
            f"custom predicate at {path!r}: op {op!r} requires a 'value' key"
        )


def _resolve_custom_field(field: str, context: "RuleEvaluationContext") -> tuple[bool, Any]:
    """Return (found, value) for *field* from *context*.

    Returns (False, None) when the field is absent/None so callers can
    distinguish "field not set" from "field equals None".
    """
    if field.startswith("metadata."):
        meta_key = field[len("metadata."):]
        if meta_key not in context.metadata:
            return False, None
        return True, context.metadata[meta_key]

    if field == "sender_domain":
        # Derive domain from sender — mirrors _sender_domain helper.
        sender = context.sender
        if sender is None or "@" not in sender:
            return False, None
        return True, sender.split("@", 1)[1].lower()

    # Direct attribute lookup from whitelist.
    value = getattr(context, field, None)
    return (value is not None, value)


def _evaluate_custom_predicate(predicate: dict[str, Any], context: "RuleEvaluationContext") -> bool:
    """Evaluate a validated custom predicate against *context*.

    The predicate must already have been validated by _validate_custom_predicate.
    """
    if "all" in predicate:
        return all(_evaluate_custom_predicate(child, context) for child in predicate["all"])

    if "any" in predicate:
        return any(_evaluate_custom_predicate(child, context) for child in predicate["any"])

    if "not" in predicate:
        return not _evaluate_custom_predicate(predicate["not"], context)

    # Leaf node.
    field = predicate["field"]
    op = predicate["op"]
    value = predicate.get("value")

    found, ctx_value = _resolve_custom_field(field, context)

    if op == "exists":
        return found

    if not found:
        # Field absent — numeric/comparison ops return False; eq/ne special-cased.
        if op == "ne":
            return True  # absent ≠ any value
        return False

    # String normalisation: lower-case both sides for text ops.
    def _s(v: Any) -> str:
        return str(v).lower() if v is not None else ""

    if op == "eq":
        return ctx_value == value
    if op == "ne":
        return ctx_value != value
    if op == "contains":
        return _s(value) in _s(ctx_value)
    if op == "startswith":
        return _s(ctx_value).startswith(_s(value))
    if op == "endswith":
        return _s(ctx_value).endswith(_s(value))
    if op == "in":
        if not isinstance(value, list):
            value = [value]
        return ctx_value in value or _s(ctx_value) in [_s(v) for v in value]
    if op == "gt":
        return ctx_value > value
    if op == "gte":
        return ctx_value >= value
    if op == "lt":
        return ctx_value < value
    if op == "lte":
        return ctx_value <= value
    if op == "regex":
        return re.search(str(value), str(ctx_value), re.IGNORECASE) is not None

    # Should never be reached after validation.
    return False




# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class RulesModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AutomationStartPolicy(StrEnum):
    USER_INPUT = "user_input"
    USER_VIEW = "user_view"
    MESSAGE_RECEIVED = "message_received"
    BUTTON = "button"


class NumericRange(RulesModel):
    gt: int | None = None
    gte: int | None = None
    lt: int | None = None
    lte: int | None = None
    eq: int | None = None
    between: tuple[int, int] | None = None

    def matches(self, value: int) -> bool:
        if self.eq is not None and value != self.eq:
            return False
        if self.gt is not None and value <= self.gt:
            return False
        if self.gte is not None and value < self.gte:
            return False
        if self.lt is not None and value >= self.lt:
            return False
        if self.lte is not None and value > self.lte:
            return False
        if self.between is not None and not (self.between[0] <= value <= self.between[1]):
            return False
        return True


class TimeRange(RulesModel):
    between: tuple[str, str]

    @model_validator(mode="before")
    @classmethod
    def _coerce_times(cls, data: Any) -> Any:
        # YAML 1.1 reads an unquoted 17:30 as the integer 1050 (base-60). Turn it back into
        # the clock time the author wrote instead of failing on a quoting technicality.
        if not isinstance(data, dict) or not isinstance(data.get("between"), (list, tuple)):
            return data
        coerced = []
        for value in data["between"]:
            if isinstance(value, int) and not isinstance(value, bool):
                value = f"{value // 60:02d}:{value % 60:02d}" if value < 24 * 60 else (
                    f"{value // 3600:02d}:{value // 60 % 60:02d}:{value % 60:02d}"
                )
            coerced.append(value)
        return {**data, "between": coerced}

    @model_validator(mode="after")
    def _valid_times(self) -> TimeRange:
        for value in self.between:
            try:
                time.fromisoformat(value)
            except ValueError as exc:
                raise ValueError(f"time_of_day needs clock times like '09:00' (got {value!r})") from exc
        return self

    def matches(self, value: datetime) -> bool:
        start = time.fromisoformat(self.between[0])
        end = time.fromisoformat(self.between[1])
        current = value.timetz().replace(tzinfo=None)
        if start <= end:
            return start <= current <= end
        return current >= start or current <= end


class RoutingAction(StrEnum):
    MOVE_TO_FOLDER = "move_to_folder"
    APPLY_LABEL = "apply_label"
    TAG = "tag"
    REDIRECT_TO = "redirect_to"
    COPY_TO = "copy_to"
    CLASSIFY_ONLY = "classify_only"


class RoutingPolicy(RulesModel):
    action: RoutingAction
    folder: str | None = None
    labels: list[str] = Field(default_factory=list)
    targets: list[str] = Field(default_factory=list)
    classification: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_lists(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        coerced = dict(data)
        for field in ("labels", "targets"):
            value = coerced.get(field)
            if isinstance(value, str):
                coerced[field] = [value]
        return coerced

    @model_validator(mode="after")
    def _validate_action_fields(self) -> RoutingPolicy:
        if self.action is RoutingAction.MOVE_TO_FOLDER and not self.folder:
            raise ValueError("move_to_folder routing requires 'folder'")
        if self.action in (RoutingAction.APPLY_LABEL, RoutingAction.TAG) and not self.labels:
            raise ValueError(f"{self.action} routing requires 'labels'")
        if self.action in (RoutingAction.REDIRECT_TO, RoutingAction.COPY_TO) and not self.targets:
            raise ValueError(f"{self.action} routing requires 'targets'")
        return self

    def applied_labels(self) -> list[str]:
        """Labels this routing policy contributes to a conversation."""
        if self.action in (RoutingAction.APPLY_LABEL, RoutingAction.TAG):
            return list(self.labels)
        return []

    def tool_call(self, message_id: str) -> tuple[str, dict[str, Any]] | None:
        """Map this routing policy to the email-action tool that enacts it."""
        if self.action is RoutingAction.MOVE_TO_FOLDER:
            return "email.move", {"message_id": message_id, "folder": self.folder}
        if self.action in (RoutingAction.APPLY_LABEL, RoutingAction.TAG):
            return "email.label", {"message_id": message_id, "add": list(self.labels)}
        if self.action in (RoutingAction.REDIRECT_TO, RoutingAction.COPY_TO):
            return "email.forward", {"message_id": message_id, "to": list(self.targets)}
        return None


class RuleMatchConditions(RulesModel):
    """The ``when`` of a step. Every set field must hold (AND). Empty = always.

    String specs accept ``/regex/flags``, a glob (``*?[]``) or a case-insensitive
    literal (``subject`` matches as a substring). ``fired`` names steps above this one
    (by id or name) that must have fired in this evaluation.
    """

    sender: str | list[str] | None = None
    sender_domain: str | list[str] | None = None
    recipient: str | list[str] | None = None
    subject: str | list[str] | None = None
    label: str | list[str] | None = None
    tag: str | list[str] | None = None
    missing_tag: str | list[str] | None = None
    skill_active: str | list[str] | None = None
    folder: str | list[str] | None = None
    has_attachment: bool | None = None
    attachment_type: str | list[str] | None = None
    intent: str | list[str] | None = None
    thread_length: int | NumericRange | None = None
    time_of_day: TimeRange | None = None
    day_of_week: list[str | int] | None = None
    conversation_age: NumericRange | None = None
    fired: str | list[str] | None = None
    custom: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_custom(self) -> RuleMatchConditions:
        if self.custom is not None:
            _validate_custom_predicate(self.custom)
        for day in self.day_of_week or []:
            if isinstance(day, int) and not isinstance(day, bool) and 0 <= day <= 6:
                continue
            if isinstance(day, str) and day.strip().lower() in _DAY_NAMES:
                continue
            raise ValueError(f"day_of_week takes day names like 'sat' or 'saturday' (got {day!r})")
        return self

    def is_empty(self) -> bool:
        return not any(value is not None for value in self.model_dump().values())

    def tags_read(self) -> list[str]:
        """Every tag this condition set reads (``tag`` + ``missing_tag``)."""
        out: list[str] = []
        for spec in (self.tag, self.missing_tag):
            if isinstance(spec, str):
                out.append(spec)
            elif isinstance(spec, list):
                out.extend(str(item) for item in spec)
        return out

    def steps_read(self) -> list[str]:
        if isinstance(self.fired, str):
            return [self.fired]
        return [str(item) for item in self.fired or []]


class ClassifySpec(RulesModel):
    """An inline classifier: one model call that emits tags.

    Lives in the step that runs it, so the tags it declares are visible to every
    step below and to nothing above. ``classes`` maps tag -> description.

    It runs on the tenant's decision model when one is connected (a small classifier
    that reports how sure it is, e.g. TypeSafe Jev), else on the assistant's model;
    ``model: assistant`` keeps it on the assistant's model regardless. With
    ``min_confidence`` a class is tagged only when the model is at least that sure;
    ``uncertain`` names a tag added instead when it is not (or the call fails), so a
    step below can send the message to a person.
    """

    name: str
    classes: dict[str, str]
    multi_label: bool = True
    description: str | None = None
    min_confidence: float | None = None
    uncertain: str | None = None
    model: Literal["decision", "assistant"] | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_classes(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        coerced = dict(data)
        classes = coerced.get("classes")
        if isinstance(classes, list):
            mapping: dict[str, str] = {}
            for item in classes:
                if isinstance(item, str):
                    mapping[item] = ""
                elif isinstance(item, dict) and isinstance(item.get("tag"), str):
                    mapping[item["tag"]] = str(item.get("description") or "")
            coerced["classes"] = mapping
        return coerced

    @model_validator(mode="after")
    def _ensure_classes(self) -> ClassifySpec:
        if not self.classes:
            raise ValueError(f"classifier '{self.name}' needs at least one class")
        if self.min_confidence is not None and not 0 < self.min_confidence <= 1:
            raise ValueError("min_confidence is a number above 0 and at most 1, e.g. 0.8 for 80% sure")
        if self.uncertain is not None:
            self.uncertain = self.uncertain.strip()
            if not self.uncertain:
                raise ValueError("uncertain names the tag to add when the model is not sure, e.g. needs-review")
            if self.uncertain in self.classes:
                raise ValueError(f"uncertain tag '{self.uncertain}' must differ from the classes")
        return self

    @property
    def tags(self) -> list[str]:
        """The classes: tags the model chooses between."""
        return list(self.classes)

    @property
    def declared_tags(self) -> list[str]:
        """Every tag this classifier can add: the classes, then its ``uncertain`` tag."""
        return [*self.classes, *([self.uncertain] if self.uncertain else [])]


class RuleEffects(RulesModel):
    """Everything a fired step does. Assignment semantics when several steps fire:
    lists append (deduplicated), mappings merge per key, scalars overwrite. There is
    no priority and no merge conflict: a later step simply writes over an earlier one.
    """

    automation_mode: AutomationMode | None = None
    initialization_policy: AutomationStartPolicy | None = None
    enable_tools: list[str] = Field(default_factory=list)
    disable_tools: list[str] = Field(default_factory=list)
    require_approval: bool | None = None
    required_permission: str | None = None
    auto_approve_tools: list[str] = Field(default_factory=list)
    tool_argument_defaults: dict[str, dict[str, Any]] = Field(default_factory=dict)
    tool_context_overlays: dict[str, dict[str, Any]] = Field(default_factory=dict)
    inject_context: list[str] = Field(default_factory=list)
    prompt_overlay: list[str] = Field(default_factory=list)
    assign_prompt: str | None = None
    assign_model: str | None = None
    assign_skill: list[str] = Field(default_factory=list)
    # Inline classifiers this step runs (in order). Executed by the program run; the
    # produced tags become facts for the steps below. Never merged into a result.
    classify: list[ClassifySpec] = Field(default_factory=list)
    # Tags this step gives the message outright (the program's `tag:`): what is known for
    # certain about a sender becomes a tag the same tag steps act on, instead of a route
    # of its own. Like classifier tags, facts for the steps below; never merged.
    add_tags: list[str] = Field(default_factory=list)
    force_tool: dict[str, Any] | None = None
    route: RoutingPolicy | None = None
    # Put a copy of the message in these folders as it arrives; it stays where it is too.
    copy_to: list[str] = Field(default_factory=list)
    # Flags to set on the message as it arrives: read, unread, flagged, unflagged.
    mark: list[str] = Field(default_factory=list)
    # Mail actions to carry out on this message after a wait: [{after: seconds, do: [...]}].
    # The program language's `later:`; see automailic/delayed_actions.py.
    later: list[dict[str, Any]] = Field(default_factory=list)
    notify: list[dict[str, Any]] = Field(default_factory=list)
    set_label: list[str] = Field(default_factory=list)
    set_priority: str | None = None
    set_response_policy: dict[str, Any] | None = None
    escalate: dict[str, Any] | None = None
    body_char_budget: int | None = None
    inline_image_limit: int | None = None
    signature_policy: Literal["keep", "strip", "compress"] | None = None
    fetch_remote_images: bool | None = None
    remote_image_max_bytes: int | None = None
    # Promote the conversation to the org-shared run (Domain 10). Org program only.
    start_global_orchestration: bool | None = None
    # Stop automating this thread (ConversationRecord.non_actionable). Reversible, silent.
    stop_automation: bool | None = None
    # Security containment: freeze the thread to all automation. Org program only.
    contain: bool | None = None
    # Program control flow: end this program for this message after this step.
    stop: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_lists(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        coerced = dict(data)
        for field in LIST_EFFECT_FIELDS:
            value = coerced.get(field)
            if isinstance(value, str):
                coerced[field] = [value]
        notify = coerced.get("notify")
        if isinstance(notify, dict):
            coerced["notify"] = [notify]
        classify = coerced.get("classify")
        if isinstance(classify, dict):
            coerced["classify"] = [classify]
        return coerced

    @classmethod
    def empty(cls) -> RuleEffects:
        return cls()

    def is_empty(self) -> bool:
        return not any(_effect_is_set(value) for value in self.model_dump().values())

    def tags_declared(self) -> list[str]:
        out: list[str] = []
        for spec in self.classify:
            out.extend(spec.declared_tags)
        out.extend(tag for tag in self.add_tags if tag not in out)
        return out


LIST_EFFECT_FIELDS: tuple[str, ...] = (
    "copy_to",
    "mark",
    "later",
    "enable_tools",
    "disable_tools",
    "auto_approve_tools",
    "inject_context",
    "prompt_overlay",
    "assign_skill",
    "set_label",
)
MAPPING_EFFECT_FIELDS: tuple[str, ...] = ("tool_argument_defaults", "tool_context_overlays")
# Effects a mailbox program may not use; they are org-level authority.
ORG_ONLY_EFFECTS: frozenset[str] = frozenset({"contain", "start_global_orchestration"})


def _effect_is_set(value: Any) -> bool:
    """None / [] / {} mean "not set". ``False`` IS a value (``approval: auto``)."""
    return value is not None and value not in ([], {})


def apply_effects(accumulated: dict[str, Any], effects: RuleEffects) -> None:
    """Assignment semantics: write ``effects`` over ``accumulated`` in place."""
    # `assistant:` is one setting in the document but two fields here (off = stop_automation,
    # on-* = initialization_policy). A later step's value replaces the earlier one either way.
    if effects.stop_automation:
        accumulated.pop("initialization_policy", None)
    elif effects.initialization_policy is not None:
        accumulated.pop("stop_automation", None)
    for field, value in effects.model_dump().items():
        if field in ("classify", "add_tags") or not _effect_is_set(value):
            continue
        if field in LIST_EFFECT_FIELDS or field == "notify":
            current = list(accumulated.get(field) or [])
            for item in value:
                if item not in current:
                    current.append(item)
            accumulated[field] = current
        elif field in MAPPING_EFFECT_FIELDS:
            current = {k: dict(v) for k, v in (accumulated.get(field) or {}).items()}
            for key, mapping in value.items():
                merged = dict(current.get(key) or {})
                merged.update(mapping)
                current[key] = merged
            accumulated[field] = current
        else:
            accumulated[field] = value


class RuleDefinition(RulesModel):
    """One step of a program. Its position in the program is its execution order."""

    id: str
    tenant_id: str
    name: str
    description: str | None = None
    enabled: bool = True
    match: RuleMatchConditions = Field(default_factory=RuleMatchConditions)
    effects: RuleEffects
    exceptions: list[RuleMatchConditions] = Field(default_factory=list)
    scope: RuleScope = Field(default_factory=RuleScope)
    created_by: str = "user"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    fire_count: int = 0
    dry_run: bool = False
    tags: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None
    one_shot: bool = False
    # Source line of the step heading in its program (for compiler messages).
    line: int | None = Field(default=None, exclude=True)

    def in_force(self, *, now: datetime | None = None) -> bool:
        moment = now or utc_now()
        if self.expires_at is not None and moment >= self.expires_at:
            return False
        if self.one_shot and self.fire_count >= 1:
            return False
        return True

    @model_validator(mode="after")
    def _ensure_effects_non_empty(self) -> RuleDefinition:
        if self.effects.is_empty():
            raise ValueError("a step needs at least one action")
        return self


class ClassifyOutcome(RulesModel):
    """What one classify call decided. ``probabilities`` maps class -> how sure the model
    is (empty when the model reports none, as the assistant's model doesn't); ``uncertain``
    means it was not sure enough for ``min_confidence``. A classifier that returns a plain
    list of tags (a stand-in, or the assistant's model) is an outcome with no probabilities."""

    tags: list[str] = Field(default_factory=list)
    probabilities: dict[str, float] = Field(default_factory=dict)
    uncertain: bool = False
    model: str | None = None
    latency_ms: int | None = None
    # Why there is no answer (the call failed); shown in the trace.
    error: str | None = None

    @classmethod
    def of(cls, value: Any) -> ClassifyOutcome:
        if isinstance(value, ClassifyOutcome):
            return value
        return cls(tags=[tag for tag in value or [] if isinstance(tag, str)])


class ClassifierUnavailableError(RuntimeError):
    """No model can run classify steps (none is configured): the step is skipped."""


class ClassifierFailedError(RuntimeError):
    """A model was asked and could not answer. The message says why, in plain words."""


# How sure the decision model must be that a policy's check holds, unless it says otherwise.
DEFAULT_CHECK_CONFIDENCE = 0.9


class ToolCheck(RulesModel):
    """A policy check in force for one tool call (see ``ToolPolicy.check``)."""

    tool: str
    statement: str
    min_confidence: float = DEFAULT_CHECK_CONFIDENCE


class ToolPolicy(RulesModel):
    """Call-time approval policy for tools matching ``tool`` (a glob). Not a step:
    evaluated when a tool is about to be invoked, so it has no place in the order.

    ``check`` is a statement the decision model must find true of the call (what it will
    send or change) before a call that would otherwise run without asking may do so; if
    it is less than ``min_confidence`` sure (default 0.9), or no decision model can
    answer, the call waits for a person instead. It never lets a call skip approval."""

    tool: str
    approval: Literal["required", "auto"] | None = None
    permission: str | None = None
    check: str | None = None
    min_confidence: float | None = None

    @model_validator(mode="after")
    def _validate_check(self) -> ToolPolicy:
        if self.check is not None:
            self.check = self.check.strip()
            if not self.check:
                raise ValueError("check is a statement that must be true of the call, e.g. 'The reply promises no refund'")
        if self.min_confidence is not None:
            if self.check is None:
                raise ValueError("min_confidence belongs with a check (how sure the decision model must be)")
            if not 0 < self.min_confidence <= 1:
                raise ValueError("min_confidence is a number above 0 and at most 1, e.g. 0.9 for 90% sure")
        return self

    def matches(self, tool_name: str) -> bool:
        return fnmatch.fnmatch(tool_name, self.tool)

    def tool_check(self) -> ToolCheck | None:
        if self.check is None:
            return None
        return ToolCheck(tool=self.tool, statement=self.check, min_confidence=self.min_confidence or DEFAULT_CHECK_CONFIDENCE)

    def as_effects(self) -> RuleEffects:
        data: dict[str, Any] = {}
        if self.approval == "required":
            data["require_approval"] = True
        elif self.approval == "auto":
            data["auto_approve_tools"] = [self.tool]
        if self.permission:
            data["required_permission"] = self.permission
        return RuleEffects.model_validate(data)


class RuleEvaluationContext(RulesModel):
    tenant_id: str
    mailbox_id: str | None = None
    sender: str | None = None
    recipients: list[str] = Field(default_factory=list)
    subject: str = ""
    labels: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    active_skills: list[str] = Field(default_factory=list)
    folder: str | None = None
    has_attachment: bool = False
    attachment_types: list[str] = Field(default_factory=list)
    intent: str | None = None
    thread_length: int = 1
    automation_mode: AutomationMode | None = None
    event_timestamp: datetime = Field(default_factory=utc_now)
    conversation_created_at: datetime | None = None
    wake_source: AutomationStartPolicy | None = None
    # Call-time only: the tool about to be invoked (drives ToolPolicy overlay).
    tool_name: str | None = None
    # Text handed to inline classifiers (subject + unique body). Empty => classify skipped.
    message_text: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class RuleTrace(RulesModel):
    rule_id: str
    matched: bool
    skipped_by_exception: bool = False
    reasons: list[str] = Field(default_factory=list)
    rule_name: str | None = None
    scope: RuleScope | None = None
    # Program-run facts: tags this step's classifiers produced, whether it ended the
    # program, and why it was not evaluated (after a stop, or disabled).
    produced_tags: list[str] = Field(default_factory=list)
    stopped: bool = False
    not_reached: str | None = None


class RuleEvaluationResult(RulesModel):
    matched_rules: list[RuleDefinition] = Field(default_factory=list)
    matched_rule_ids: list[str] = Field(default_factory=list)
    merged_effects: RuleEffects
    trace: list[RuleTrace] = Field(default_factory=list)
    dry_run_rules: list[RuleDefinition] = Field(default_factory=list)
    produced_tags: list[str] = Field(default_factory=list)
    stopped_at: str | None = None
    # The message's facts after the run: steps that move or label mail change what the
    # steps below them (and the next program) see.
    final_folder: str | None = None
    final_labels: list[str] = Field(default_factory=list)
    # What each classify call decided, by classifier name (kept on the message, so a
    # replay can say how sure the model was when the message arrived).
    classifications: dict[str, ClassifyOutcome] = Field(default_factory=dict)
    # Call-time only: the policy checks in force for ``context.tool_name``.
    tool_checks: list[ToolCheck] = Field(default_factory=list)


# ``classify(spec, text)``: the tags, or a ClassifyOutcome that also says how sure the
# model was. Raises ClassifierUnavailableError when no model can run it.
ClassifyFn = Callable[[ClassifySpec, str], Awaitable["list[str] | ClassifyOutcome"]]


# ---------------------------------------------------------------------------
# Condition matching
# ---------------------------------------------------------------------------


def _sender_domain(sender: str | None) -> str | None:
    if sender is None or "@" not in sender:
        return None
    return sender.split("@", 1)[1].lower()


def _match_text(spec: str | list[str], value: str | None, *, substring: bool = False) -> bool:
    if isinstance(spec, list):
        return any(_match_text(entry, value, substring=substring) for entry in spec)
    if value is None:
        return False
    regex_match = REGEX_SPEC_RE.match(spec)
    if regex_match:
        pattern, flag_spec = regex_match.groups()
        flags = re.IGNORECASE if "i" in flag_spec else 0
        return re.search(pattern, value, flags) is not None
    if any(char in spec for char in "*?[]"):
        return fnmatch.fnmatch(value.lower(), spec.lower())
    if substring:
        return spec.lower() in value.lower()
    return spec.lower() == value.lower()


def _match_collection(spec: str | list[str], values: list[str]) -> bool:
    return any(_match_text(spec, value) for value in values)


_DAY_NAMES = {
    "mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2, "thu": 3,
    "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5, "sun": 6, "sunday": 6,
}


def _normalize_day_of_week(value: str | int) -> int:
    if isinstance(value, int):
        return value
    return _DAY_NAMES[value.strip().lower()]


def _percent(value: float) -> str:
    return f"{round(value * 100)}%"


def _outcome_note(outcome: ClassifyOutcome) -> str:
    """How sure the model was, for the trace: ' (rfq 93%, junk 2%; jev-latest)'."""
    if outcome.error:
        return f" (no answer: {outcome.error})"
    parts: list[str] = []
    if outcome.probabilities:
        ranked = sorted(outcome.probabilities.items(), key=lambda item: item[1], reverse=True)[:4]
        parts.append(", ".join(f"{tag} {_percent(p)}" for tag, p in ranked))
        if outcome.uncertain:
            parts[-1] += ", not sure enough"
    if outcome.model:
        parts.append(outcome.model)
    return f" ({'; '.join(parts)})" if parts else ""


def _arrival_note(ctx: RuleEvaluationContext, spec: ClassifySpec) -> str:
    """In a replay: what the classifier decided when the message arrived, if recorded."""
    classifications = ctx.metadata.get("classifications")
    recorded = classifications.get(spec.name) if isinstance(classifications, dict) else None
    if not isinstance(recorded, dict):
        return ""
    try:
        outcome = ClassifyOutcome.model_validate(recorded)
    except ValueError:
        return ""
    note = _outcome_note(outcome)
    return f"; on arrival it said {_shown(outcome.tags)}{note}" if note else ""


def _shown(values: list[str] | str | None) -> str:
    if values is None or values == []:
        return "none"
    if isinstance(values, str):
        return values
    return ", ".join(values[:6]) + (f" (+{len(values) - 6} more)" if len(values) > 6 else "")


def _local(moment: datetime) -> datetime:
    """Days and clock times are judged in the local time of the machine running
    Automailic, whatever offset the sender's Date header carried."""
    return moment.astimezone() if moment.tzinfo is not None else moment


def conditions_match(
    conditions: RuleMatchConditions,
    context: RuleEvaluationContext,
    fired: list[str],
    reasons: list[str],
) -> bool:
    """True when every set condition holds. ``fired`` holds ids and names of steps that
    already fired in this evaluation (for ``fired``). Each reason names the value that
    decided it, so a trace answers "why" without a second lookup."""
    checks = [
        (conditions.sender, context.sender, lambda s, v: _match_text(s, v), "sender"),
        (conditions.sender_domain, _sender_domain(context.sender), lambda s, v: _match_text(s, v), "sender_domain"),
        (conditions.subject, context.subject, lambda s, v: _match_text(s, v, substring=True), "subject"),
        (conditions.intent, context.intent, lambda s, v: _match_text(s, v), "intent"),
    ]
    for spec, value, matcher, label in checks:
        if spec is None:
            continue
        if value is None or not matcher(spec, value):
            reasons.append(f"{label} did not match ({_shown(value)})")
            return False
        reasons.append(f"{label} matched ({value})")

    collection_checks = [
        (conditions.recipient, context.recipients, "recipient"),
        (conditions.label, context.labels, "label"),
        (conditions.tag, context.tags, "tag"),
        (conditions.skill_active, context.active_skills, "skill_active"),
        (conditions.attachment_type, context.attachment_types, "attachment_type"),
    ]
    for spec, values, label in collection_checks:
        if spec is None:
            continue
        hits = [value for value in values if _match_text(spec, value)]
        if not hits:
            reasons.append(f"{label} did not match ({_shown(values)})")
            return False
        reasons.append(f"{label} matched ({_shown(hits)})")

    if conditions.fired is not None:
        # Step references match by name, ignoring case and punctuation.
        wanted = {step_id_for(ref) for ref in conditions.steps_read()}
        hits = [name for name in fired if step_id_for(name) in wanted]
        if not hits:
            reasons.append(f"fired did not match (steps that ran: {_shown(list(dict.fromkeys(fired)))})")
            return False
        reasons.append(f"fired matched ({_shown(hits)})")

    if conditions.missing_tag is not None:
        present = [tag for tag in context.tags if _match_text(conditions.missing_tag, tag)]
        if present:
            reasons.append(f"missing_tag failed: the message has {_shown(present)}")
            return False
        reasons.append("missing_tag matched")

    if conditions.folder is not None:
        if context.folder is None or not _match_text(conditions.folder, context.folder):
            reasons.append(f"folder did not match ({_shown(context.folder)})")
            return False
        reasons.append(f"folder matched ({context.folder})")

    if conditions.has_attachment is not None:
        if conditions.has_attachment != context.has_attachment:
            reasons.append(f"has_attachment did not match ({context.has_attachment})")
            return False
        reasons.append("has_attachment matched")

    if conditions.thread_length is not None:
        if isinstance(conditions.thread_length, NumericRange):
            ok = conditions.thread_length.matches(context.thread_length)
        else:
            ok = context.thread_length == conditions.thread_length
        if not ok:
            reasons.append(f"thread_length did not match ({context.thread_length})")
            return False
        reasons.append(f"thread_length matched ({context.thread_length})")

    local = _local(context.event_timestamp)
    if conditions.time_of_day is not None:
        if not conditions.time_of_day.matches(local):
            reasons.append(f"time_of_day did not match ({local.strftime('%H:%M')})")
            return False
        reasons.append(f"time_of_day matched ({local.strftime('%H:%M')})")

    if conditions.day_of_week is not None:
        normalized = {_normalize_day_of_week(value) for value in conditions.day_of_week}
        if local.weekday() not in normalized:
            reasons.append(f"day_of_week did not match ({local.strftime('%a').lower()})")
            return False
        reasons.append(f"day_of_week matched ({local.strftime('%a').lower()})")

    if conditions.conversation_age is not None:
        if context.conversation_created_at is None:
            reasons.append("conversation_age did not match")
            return False
        age_seconds = int((context.event_timestamp - context.conversation_created_at).total_seconds())
        if not conditions.conversation_age.matches(age_seconds):
            reasons.append("conversation_age did not match")
            return False
        reasons.append("conversation_age matched")

    if conditions.custom is not None:
        if not _evaluate_custom_predicate(conditions.custom, context):
            reasons.append("custom predicate did not match")
            return False
        reasons.append("custom predicate matched")

    if not reasons:
        reasons.append("always")
    return True


# ---------------------------------------------------------------------------
# Execution: top to bottom, stop is an action, settings are assignments
# ---------------------------------------------------------------------------


async def run_rule_set(
    context: RuleEvaluationContext,
    rules: list[RuleDefinition],
    *,
    classify: ClassifyFn | None = None,
    fired: list[str] | None = None,
    now: datetime | None = None,
    replay: bool = False,
) -> RuleEvaluationResult:
    """Execute ``rules`` in order against ``context``.

    For each step: if it is enabled and in force, ``match`` holds and no exception
    holds, run its effects. Inline classifiers run through ``classify`` (skipped, with
    a trace note, when no model is available) and their tags are appended to the
    context so later steps see them. ``move`` and ``label`` update the message's folder
    and labels for the steps below. ``stop`` ends the run. Every step gets a trace entry
    saying what happened to it and why. ``replay`` marks a re-evaluation of mail that
    already arrived: classifiers are not re-run and the message keeps the tags it got.
    ``fired`` holds the names of steps that already ran (an earlier program).
    """
    moment = now or utc_now()
    ctx = context.model_copy(deep=True)
    fired_names: list[str] = list(fired or [])
    matched_rules: list[RuleDefinition] = []
    matched_rule_ids: list[str] = []
    dry_run_rules: list[RuleDefinition] = []
    trace: list[RuleTrace] = []
    produced: list[str] = []
    classifications: dict[str, ClassifyOutcome] = {}
    accumulated: dict[str, Any] = {}
    stopped_at: str | None = None
    # Tags `tag:` steps gave the message: a classify step below that could produce one of
    # them is skipped (the rule preempted it).
    asserted: set[str] = set()

    for rule in rules:
        if stopped_at is not None:
            trace.append(RuleTrace(rule_id=rule.id, matched=False, rule_name=rule.name, scope=rule.scope,
                                   not_reached=f"program stopped at '{stopped_at}'"))
            continue
        if not rule.enabled:
            trace.append(RuleTrace(rule_id=rule.id, matched=False, rule_name=rule.name, scope=rule.scope,
                                   not_reached="disabled"))
            continue
        if not rule.in_force(now=moment):
            trace.append(RuleTrace(rule_id=rule.id, matched=False, rule_name=rule.name, scope=rule.scope,
                                   not_reached="expired" if rule.expires_at else "one-shot already fired"))
            continue
        reasons: list[str] = []
        if not conditions_match(rule.match, ctx, fired_names, reasons):
            trace.append(RuleTrace(rule_id=rule.id, matched=False, reasons=reasons, rule_name=rule.name, scope=rule.scope))
            continue
        if any(conditions_match(exc, ctx, fired_names, []) for exc in rule.exceptions):
            trace.append(RuleTrace(rule_id=rule.id, matched=False, skipped_by_exception=True, reasons=reasons,
                                   rule_name=rule.name, scope=rule.scope))
            continue
        entry = RuleTrace(rule_id=rule.id, matched=True, reasons=reasons, rule_name=rule.name, scope=rule.scope)
        trace.append(entry)
        if rule.dry_run:
            dry_run_rules.append(rule)
            continue
        matched_rules.append(rule)
        matched_rule_ids.append(rule.id)
        fired_names.append(rule.name)

        for spec in rule.effects.classify:
            if replay:
                entry.reasons.append(
                    f"classify '{spec.name}' not re-run; the message's tags from arrival: {_shown(ctx.tags)}"
                    + _arrival_note(ctx, spec)
                )
                continue
            # A rule above already said what this message is (`tag:` for a well-known
            # sender): that preempts the model call; the tag steps below file it as usual.
            preset = [tag for tag in spec.tags if tag in asserted]
            if preset:
                entry.reasons.append(
                    f"classify '{spec.name}' skipped: already tagged {', '.join(preset)} by a rule above"
                )
                continue
            if classify is None or not ctx.message_text:
                entry.reasons.append(f"classify '{spec.name}' skipped: no model is configured")
                continue
            try:
                outcome = ClassifyOutcome.of(await classify(spec, ctx.message_text))
            except ClassifierUnavailableError:
                entry.reasons.append(f"classify '{spec.name}' skipped: no model is configured")
                continue
            except Exception as exc:  # noqa: BLE001 - a classifier failure must not abort the program
                if isinstance(exc, ClassifierFailedError):
                    logger.warning("classifier %s failed: %s", spec.name, exc)
                else:
                    logger.exception("classifier %s failed", spec.name)
                entry.reasons.append(f"classify '{spec.name}' failed")
                # No answer is not a "no": a step that names an `uncertain` tag gets it.
                outcome = ClassifyOutcome(
                    uncertain=True,
                    error=str(exc) if isinstance(exc, ClassifierFailedError) else "the model call failed",
                )
            allowed = set(spec.tags)
            tags = [tag for tag in outcome.tags if tag in allowed]
            if outcome.uncertain and spec.uncertain and spec.uncertain not in tags:
                tags.append(spec.uncertain)
            for tag in tags:
                if tag not in ctx.tags:
                    ctx.tags.append(tag)
                if tag not in produced:
                    produced.append(tag)
                if tag not in entry.produced_tags:
                    entry.produced_tags.append(tag)
            classifications[spec.name] = outcome.model_copy(update={"tags": tags})
            entry.reasons.append(
                f"classify '{spec.name}' -> {entry.produced_tags or 'no tags'}{_outcome_note(outcome)}"
            )

        given = [tag for tag in rule.effects.add_tags if tag not in ctx.tags]
        asserted.update(rule.effects.add_tags)
        for tag in rule.effects.add_tags:
            if tag not in ctx.tags:
                ctx.tags.append(tag)
            if tag not in produced:
                produced.append(tag)
            if tag not in entry.produced_tags:
                entry.produced_tags.append(tag)
        if rule.effects.add_tags:
            entry.reasons.append(f"tagged {', '.join(rule.effects.add_tags)}" + ("" if given else " (already had them)"))

        apply_effects(accumulated, rule.effects)
        # Facts follow the actions: a moved message is in its new folder, a labelled one
        # carries the label, for every step below this one.
        route = rule.effects.route
        if route is not None and route.action is RoutingAction.MOVE_TO_FOLDER and route.folder:
            ctx.folder = route.folder
        for label in [*rule.effects.set_label, *(route.applied_labels() if route is not None else [])]:
            if label not in ctx.labels:
                ctx.labels.append(label)
        if rule.effects.stop:
            entry.stopped = True
            stopped_at = rule.name

    return RuleEvaluationResult(
        matched_rules=matched_rules,
        matched_rule_ids=matched_rule_ids,
        merged_effects=RuleEffects.model_validate(accumulated) if accumulated else RuleEffects.empty(),
        trace=trace,
        dry_run_rules=dry_run_rules,
        produced_tags=produced,
        classifications=classifications,
        stopped_at=stopped_at,
        final_folder=ctx.folder,
        final_labels=list(ctx.labels),
    )


def evaluate_rule_set(
    context: RuleEvaluationContext,
    rules: list[RuleDefinition],
    *,
    fired: list[str] | None = None,
    now: datetime | None = None,
) -> RuleEvaluationResult:
    """Deterministic re-run of ``rules`` for mail that already arrived (no classifier
    calls: the message keeps its tags). Same order and stop semantics as ``run_rule_set``."""
    coro = run_rule_set(context, rules, classify=None, fired=fired, now=now, replay=True)
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    coro.close()
    raise RuntimeError("deterministic evaluation unexpectedly suspended")


def apply_tool_policies(
    result: RuleEvaluationResult, policies: list[ToolPolicy], tool_name: str | None
) -> RuleEvaluationResult:
    """Overlay the call-time policies that match ``tool_name`` (later policy wins). Their
    ``check`` statements are collected into ``tool_checks``: every one must hold."""
    if not tool_name or not policies:
        return result
    accumulated = result.merged_effects.model_dump()
    accumulated = {k: v for k, v in accumulated.items() if _effect_is_set(v)}
    checks: list[ToolCheck] = []
    for policy in policies:
        if policy.matches(tool_name):
            apply_effects(accumulated, policy.as_effects())
            check = policy.tool_check()
            if check is not None:
                checks.append(check)
    return result.model_copy(
        update={"merged_effects": RuleEffects.model_validate(accumulated), "tool_checks": checks}
    )


# ---------------------------------------------------------------------------
# RulesEngine: the program store
# ---------------------------------------------------------------------------

PROGRAM_ORG_KEY = "program.org"
PROGRAM_MAILBOX_KEY_PREFIX = "program.mailbox."
PROGRAM_FIRE_COUNTS_KEY = "program.fire_counts"


def program_config_key(scope: RuleScope) -> str:
    if scope.kind == RuleScopeKind.GLOBAL:
        return PROGRAM_ORG_KEY
    if scope.kind == RuleScopeKind.MAILBOX:
        return f"{PROGRAM_MAILBOX_KEY_PREFIX}{scope.ref}"
    raise ValueError("a program is either the org program or a mailbox program")


class RulesEngine:
    """Owns the two kinds of program and runs them.

    - The **org program** (``RuleScope.global_()``) runs for every inbound message.
    - A **mailbox program** (``RuleScope.mailbox(id)``) runs after it, for messages in
      that mailbox, seeing the org program's facts (tags, fired steps).

    A USER scope is resolved to the user's mailbox program: a person's automation is
    their mailbox's program. Programs are stored as their source text (config keys)
    and parsed on read; ``list_rules`` and friends present the steps as
    ``RuleDefinition`` rows so existing surfaces (watches, skills, change-sets) keep
    working without knowing about the file.
    """

    def __init__(self, persistence: AsyncPersistenceDriver) -> None:
        self._persistence = persistence
        self._on_change: Callable[[str], None] | None = None
        self._parse_cache: dict[tuple[str, str, str], Any] = {}

    def set_change_hook(self, hook: Callable[[str], None] | None) -> None:
        self._on_change = hook

    def _notify_change(self, tenant_id: str) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(tenant_id)
        except Exception:  # noqa: BLE001
            logger.debug("rule change hook failed for tenant %s", tenant_id, exc_info=True)

    # -- scope resolution ---------------------------------------------------

    async def resolve_scope(self, tenant_id: str, scope: RuleScope) -> RuleScope:
        """Map any scope to the program that owns it (USER -> the user's mailbox)."""
        if scope.kind != RuleScopeKind.USER:
            return scope
        mailbox_id = await self.mailbox_for_user(tenant_id, scope.ref or "")
        if mailbox_id is None:
            raise ValueError(f"user '{scope.ref}' has no mailbox, so no mailbox program to write to")
        return RuleScope.mailbox(mailbox_id)

    async def mailbox_for_user(self, tenant_id: str, user_id: str) -> str | None:
        for mailbox in await self._persistence.list_mailboxes(tenant_id):
            if mailbox.user_id == user_id and not self._is_system_mailbox(mailbox):
                return mailbox.id
        return None

    @staticmethod
    def _is_system_mailbox(mailbox: Any) -> bool:
        return getattr(mailbox, "provider", None) == "system" or bool(
            (getattr(mailbox, "settings", None) or {}).get("system_mailbox")
        )

    async def program_scopes(self, tenant_id: str) -> list[RuleScope]:
        scopes = [RuleScope.global_()]
        for mailbox in await self._persistence.list_mailboxes(tenant_id):
            if not self._is_system_mailbox(mailbox):
                scopes.append(RuleScope.mailbox(mailbox.id))
        return scopes

    # -- program text -------------------------------------------------------

    async def get_program_text(self, tenant_id: str, scope: RuleScope) -> str | None:
        scope = await self.resolve_scope(tenant_id, scope)
        value = await self._persistence.get_config(tenant_id, program_config_key(scope))
        return value if isinstance(value, str) else None

    async def put_program_text(self, tenant_id: str, scope: RuleScope, text: str) -> None:
        scope = await self.resolve_scope(tenant_id, scope)
        await self._persistence.set_config(tenant_id, program_config_key(scope), text)
        self._notify_change(tenant_id)

    async def get_program(self, tenant_id: str, scope: RuleScope) -> "Program":
        from automailic.program.parse import parse_program

        scope = await self.resolve_scope(tenant_id, scope)
        text = await self.get_program_text(tenant_id, scope) or ""
        key = (tenant_id, program_config_key(scope), text)
        cached = self._parse_cache.get(key)
        if cached is None:
            cached = parse_program(text, tenant_id=tenant_id, scope=scope, strict=False)
            if len(self._parse_cache) > 64:
                self._parse_cache.clear()
            self._parse_cache[key] = cached
        program = cached.program
        counts = await self._fire_counts(tenant_id)
        steps = [
            step.model_copy(update={"fire_count": counts.get(step.id, 0)}) if step.id in counts else step
            for step in program.steps
        ]
        return program.model_copy(update={"steps": steps})

    async def put_program(self, tenant_id: str, program: "Program") -> None:
        from automailic.program.parse import parse_program
        from automailic.program.render import render_program

        # Stored without the reference header: readers get it fresh from program.get.
        text = render_program(program, include_header=False)
        # Never store what cannot be read back: a step that fails to parse would silently
        # vanish from the program on the next read.
        check = parse_program(text, tenant_id=tenant_id, scope=program.scope, strict=False)
        if check.errors:
            raise ValueError("; ".join(check.errors))
        await self.put_program_text(tenant_id, program.scope, text)

    async def list_programs(self, tenant_id: str) -> list["Program"]:
        return [await self.get_program(tenant_id, scope) for scope in await self.program_scopes(tenant_id)]

    async def programs_for(self, tenant_id: str, mailbox_id: str | None) -> list["Program"]:
        """The org program, then the mailbox program (when a mailbox is given)."""
        programs = [await self.get_program(tenant_id, RuleScope.global_())]
        if mailbox_id:
            programs.append(await self.get_program(tenant_id, RuleScope.mailbox(mailbox_id)))
        return programs

    # -- step rows (RuleDefinition view) ------------------------------------

    async def list_rules(self, tenant_id: str, *, enabled_only: bool = False) -> list[RuleDefinition]:
        rules: list[RuleDefinition] = []
        for program in await self.list_programs(tenant_id):
            rules.extend(step for step in program.steps if step.enabled or not enabled_only)
        return rules

    async def list_rules_in_scope(
        self,
        tenant_id: str,
        *,
        mailbox_id: str | None = None,
        user_id: str | None = None,
        enabled_only: bool = False,
    ) -> list[RuleDefinition]:
        """Org steps, then the steps of the mailbox program in force for this context."""
        if mailbox_id is None and user_id is not None:
            mailbox_id = await self.mailbox_for_user(tenant_id, user_id)
        rules: list[RuleDefinition] = []
        for program in await self.programs_for(tenant_id, mailbox_id):
            rules.extend(step for step in program.steps if step.enabled or not enabled_only)
        return rules

    async def get_rule(self, tenant_id: str, rule_id: str) -> RuleDefinition:
        """A step by id or by name (the id is derived from the name)."""
        wanted = step_id_for(rule_id)
        for rule in await self.list_rules(tenant_id):
            if rule.id == rule_id or rule.id == wanted:
                return rule
        raise PersistenceNotFoundError(f"Rule {rule_id}")

    async def create_rule(self, rule: RuleDefinition | dict[str, Any], *, unique_name: bool = False) -> RuleDefinition:
        """Append a step to the program its scope names. The step's name is its identity
        (its id is derived from it); a taken name raises, or with ``unique_name`` gets a
        numeric suffix ("Watch: invoices (2)")."""
        definition = rule if isinstance(rule, RuleDefinition) else RuleDefinition.model_validate(rule)
        scope = await self.resolve_scope(definition.tenant_id, definition.scope)
        program = await self.get_program(definition.tenant_id, scope)
        taken = {step.id for step in program.steps}
        name = definition.name
        if step_id_for(name) in taken:
            if not unique_name:
                raise ValueError(f"a step named '{name}' already exists in this program")
            suffix = 2
            while step_id_for(f"{definition.name} ({suffix})") in taken:
                suffix += 1
            name = f"{definition.name} ({suffix})"
        definition = definition.model_copy(update={"scope": scope, "name": name, "id": step_id_for(name)})
        await self.put_program(definition.tenant_id, program.model_copy(update={"steps": [*program.steps, definition]}))
        return definition

    async def update_rule(self, tenant_id: str, rule_id: str, changes: dict[str, Any]) -> RuleDefinition:
        current = await self.get_rule(tenant_id, rule_id)
        raw = current.model_dump(mode="json")
        raw.update({k: v for k, v in changes.items() if k not in {"scope", "tenant_id", "fire_count"}})
        raw["updated_at"] = utc_now()
        updated = RuleDefinition.model_validate(raw)
        updated = updated.model_copy(update={"fire_count": current.fire_count, "id": step_id_for(updated.name)})
        program = await self.get_program(tenant_id, current.scope)
        if updated.id != current.id and any(step.id == updated.id for step in program.steps):
            raise ValueError(f"a step named '{updated.name}' already exists in this program")
        steps = [updated if step.id == current.id else step for step in program.steps]
        await self.put_program(tenant_id, program.model_copy(update={"steps": steps}))
        return updated

    async def delete_rule(self, tenant_id: str, rule_id: str) -> bool:
        """Delete a step by id or by name."""
        wanted = {rule_id, step_id_for(rule_id)}
        for program in await self.list_programs(tenant_id):
            if any(step.id in wanted for step in program.steps):
                steps = [step for step in program.steps if step.id not in wanted]
                await self.put_program(tenant_id, program.model_copy(update={"steps": steps}))
                return True
        return False

    async def _fire_counts(self, tenant_id: str) -> dict[str, int]:
        raw = await self._persistence.get_config(tenant_id, PROGRAM_FIRE_COUNTS_KEY)
        return {str(k): int(v) for k, v in raw.items()} if isinstance(raw, dict) else {}

    async def increment_fire_count(self, tenant_id: str, rule_id: str, *, by: int = 1) -> None:
        counts = await self._fire_counts(tenant_id)
        counts[rule_id] = counts.get(rule_id, 0) + by
        await self._persistence.set_config(tenant_id, PROGRAM_FIRE_COUNTS_KEY, counts)

    async def sweep_expired(self, tenant_id: str, *, now: datetime | None = None) -> list[str]:
        moment = now or utc_now()
        swept: list[str] = []
        for rule in await self.list_rules(tenant_id, enabled_only=True):
            if not rule.in_force(now=moment):
                await self.update_rule(tenant_id, rule.id, {"enabled": False})
                swept.append(rule.id)
        return swept

    # -- evaluation ---------------------------------------------------------

    async def run_programs(
        self,
        context: RuleEvaluationContext,
        *,
        mailbox_id: str | None = None,
        classify: ClassifyFn | None = None,
    ) -> RuleEvaluationResult:
        """The message-arrival run: org program, then the mailbox program, with inline
        classifiers live. This is the one place tags are produced."""
        mailbox_id = mailbox_id or context.mailbox_id
        programs = await self.programs_for(context.tenant_id, mailbox_id)
        return await self._run(context, programs, classify=classify)

    async def evaluate_rules(self, context: RuleEvaluationContext) -> RuleEvaluationResult:
        """Deterministic re-evaluation (no classifier calls; tags come from the context).
        Overlays call-time tool policies when ``context.tool_name`` is set."""
        programs = await self.programs_for(context.tenant_id, context.mailbox_id)
        result = await self._run(context, programs, classify=None, replay=True)
        policies = [policy for program in programs for policy in program.policies]
        return apply_tool_policies(result, policies, context.tool_name)

    async def _run(
        self,
        context: RuleEvaluationContext,
        programs: list["Program"],
        *,
        classify: ClassifyFn | None,
        replay: bool = False,
    ) -> RuleEvaluationResult:
        ctx = context
        fired: list[str] = []
        combined: RuleEvaluationResult | None = None
        for program in programs:
            result = await run_rule_set(ctx, program.steps, classify=classify, fired=fired, replay=replay)
            # The next program sees what this one did: its tags, the folder it moved the
            # message to, the labels it added, and which steps ran.
            ctx = ctx.model_copy(
                update={
                    "tags": list(dict.fromkeys([*ctx.tags, *result.produced_tags])),
                    "folder": result.final_folder,
                    "labels": list(result.final_labels),
                }
            )
            fired.extend(rule.name for rule in result.matched_rules)
            if combined is None:
                combined = result
                continue
            accumulated = {k: v for k, v in combined.merged_effects.model_dump().items() if _effect_is_set(v)}
            apply_effects(accumulated, result.merged_effects)
            combined = RuleEvaluationResult(
                matched_rules=[*combined.matched_rules, *result.matched_rules],
                matched_rule_ids=[*combined.matched_rule_ids, *result.matched_rule_ids],
                merged_effects=RuleEffects.model_validate(accumulated) if accumulated else RuleEffects.empty(),
                trace=[*combined.trace, *result.trace],
                dry_run_rules=[*combined.dry_run_rules, *result.dry_run_rules],
                produced_tags=list(dict.fromkeys([*combined.produced_tags, *result.produced_tags])),
                stopped_at=result.stopped_at or combined.stopped_at,
                final_folder=result.final_folder,
                final_labels=list(result.final_labels),
                classifications={**combined.classifications, **result.classifications},
            )
        return combined or RuleEvaluationResult(merged_effects=RuleEffects.empty())

    async def evaluate_rule(
        self,
        context: RuleEvaluationContext,
        rule: RuleDefinition | dict[str, Any],
    ) -> RuleEvaluationResult:
        definition = rule if isinstance(rule, RuleDefinition) else RuleDefinition.model_validate(rule)
        return evaluate_rule_set(context, [definition])

    evaluate_rule_set = staticmethod(evaluate_rule_set)


__all__ = [
    "AutomationStartPolicy",
    "ClassifierFailedError",
    "ClassifierUnavailableError",
    "ClassifyFn",
    "ClassifyOutcome",
    "ClassifySpec",
    "DEFAULT_CHECK_CONFIDENCE",
    "LIST_EFFECT_FIELDS",
    "MAPPING_EFFECT_FIELDS",
    "NumericRange",
    "ORG_ONLY_EFFECTS",
    "PROGRAM_FIRE_COUNTS_KEY",
    "PROGRAM_MAILBOX_KEY_PREFIX",
    "PROGRAM_ORG_KEY",
    "RoutingAction",
    "RoutingPolicy",
    "RuleDefinition",
    "RuleEffects",
    "RuleEvaluationContext",
    "RuleEvaluationResult",
    "RuleMatchConditions",
    "RuleTrace",
    "RulesEngine",
    "RulesModel",
    "TimeRange",
    "ToolCheck",
    "ToolPolicy",
    "apply_effects",
    "apply_tool_policies",
    "conditions_match",
    "evaluate_rule_set",
    "program_config_key",
    "run_rule_set",
    "step_id_for",
]
