"""Program model and the action <-> effects mapping.

A step is a ``RuleDefinition``; its ``do`` list in the file is a sequence of actions
that compile to one ``RuleEffects``. The mapping is bijective enough to round-trip
anything the engine can store, so rows created by other surfaces (watches, skill
activation) render as readable steps.
"""

from __future__ import annotations

import re

import difflib
from typing import Any

from pydantic import Field

from automailic.domain import AutomationMode, RuleScope, RuleScopeKind
from automailic.rules import (
    AutomationStartPolicy,
    ClassifySpec,
    RoutingAction,
    RoutingPolicy,
    RuleDefinition,
    RuleEffects,
    RulesModel,
    ToolPolicy,
    step_id_for,
)

FILE_FORMAT_VERSION = 3

# The verbs a step may use, in the order the renderer writes them.
ACTION_KEYS: tuple[str, ...] = (
    "move",
    "copy",
    "mark",
    "later",
    "forward",
    "label",
    "tag",
    "classify",
    "run",
    "set",
    "notify",
    "escalate",
    "contain",
    "stop",
)

# ``set:`` keys. Each maps the document's word to the RuleEffects field it writes.
# DOCUMENTED keys are the language (the reference lists them); ADVANCED keys are
# accepted and rendered under the same name but kept out of the headline reference.
SET_KEYS: dict[str, str] = {
    "assistant": "*assistant",  # special: stop_automation / initialization_policy
    "replies": "automation_mode",
    "approval": "require_approval",
    "skills": "assign_skill",
    "tools": "enable_tools",
    "disable_tools": "disable_tools",
    "model": "assign_model",
    "instructions": "prompt_overlay",
}
ADVANCED_SET_KEYS: dict[str, str] = {
    "context": "inject_context",
    "prompt_template": "assign_prompt",
    "permission": "required_permission",
    "auto_approve_tools": "auto_approve_tools",
    "tool_argument_defaults": "tool_argument_defaults",
    "tool_context_overlays": "tool_context_overlays",
    "body_char_budget": "body_char_budget",
    "inline_image_limit": "inline_image_limit",
    "signature_policy": "signature_policy",
    "fetch_remote_images": "fetch_remote_images",
    "remote_image_max_bytes": "remote_image_max_bytes",
    "start_global_orchestration": "start_global_orchestration",
}
# Spellings stored programs may still contain. Read leniently; a NEW write that uses one
# is refused with the replacement, so agents only ever learn the documented words.
LEGACY_SET_KEYS: dict[str, tuple[str, str]] = {
    "automation": ("*automation", "use `assistant:` for when the assistant starts (off | on-arrival | on-open | on-request) and `replies:` for draft | send"),
    "automation_mode": ("automation_mode", "use `replies: draft` or `replies: send`"),
    "initialization_policy": ("initialization_policy", "use `assistant: on-arrival | on-open | on-request`"),
    "stop_automation": ("stop_automation", "use `assistant: off`"),
    "prompt": ("assign_prompt", "use `instructions: '...'` for text, or `prompt_template: <template id>`"),
    "prompt_overlay": ("prompt_overlay", "use `instructions:`"),
    "inject_context": ("inject_context", "use `context:`"),
    "assign_prompt": ("assign_prompt", "use `prompt_template:`"),
    "assign_model": ("assign_model", "use `model:`"),
    "assign_skill": ("assign_skill", "use `skills:`"),
    "skill": ("assign_skill", "use `skills: [..]`"),
    "enable_tools": ("enable_tools", "use `tools:`"),
    "require_approval": ("require_approval", "use `approval: required | auto`"),
    "required_permission": ("required_permission", "use `permission:`"),
    "priority": ("set_priority", "there is no priority: steps run in the order they are written"),
    "set_priority": ("set_priority", "there is no priority: steps run in the order they are written"),
    "response_policy": ("set_response_policy", "response_policy has no effect; remove it"),
    "set_response_policy": ("set_response_policy", "response_policy has no effect; remove it"),
}
_LIST_FIELDS: frozenset[str] = frozenset(
    {"enable_tools", "disable_tools", "auto_approve_tools", "inject_context", "prompt_overlay", "assign_skill"}
)

ASSISTANT_VALUES: dict[str, str] = {
    "off": "off",
    "never": "off",
    "false": "off",
    "on": "on-arrival",
    "true": "on-arrival",
    "on-arrival": "on-arrival",
    "on_arrival": "on-arrival",
    "on-open": "on-open",
    "on_open": "on-open",
    "on-request": "on-request",
    "on_request": "on-request",
}
_START_POLICY_FOR: dict[str, AutomationStartPolicy] = {
    "on-arrival": AutomationStartPolicy.MESSAGE_RECEIVED,
    "on-open": AutomationStartPolicy.USER_VIEW,
    "on-request": AutomationStartPolicy.USER_INPUT,
}
_REPLIES_FOR: dict[str, AutomationMode] = {"draft": AutomationMode.ASSISTED, "send": AutomationMode.AUTOMATED}

# Effects that have their own verb and therefore never appear under ``set:``.
_VERB_EFFECTS: frozenset[str] = frozenset(
    {"route", "set_label", "classify", "force_tool", "notify", "escalate", "contain", "stop"}
)


def slugify(name: str) -> str:
    return step_id_for(name)


class ProgramError(ValueError):
    """A file-level problem, carrying the source line it came from."""

    def __init__(self, message: str, *, line: int | None = None) -> None:
        super().__init__(message)
        self.line = line

    def __str__(self) -> str:
        base = super().__str__()
        return f"line {self.line}: {base}" if self.line is not None else base


class Program(RulesModel):
    tenant_id: str
    scope: RuleScope
    title: str | None = None
    steps: list[RuleDefinition] = Field(default_factory=list)
    policies: list[ToolPolicy] = Field(default_factory=list)

    @property
    def is_org(self) -> bool:
        return self.scope.kind == RuleScopeKind.GLOBAL

    def step(self, ref: str) -> RuleDefinition | None:
        for step in self.steps:
            if step.id == ref or step.name == ref:
                return step
        return None

    def tags_declared(self) -> list[str]:
        out: list[str] = []
        for step in self.steps:
            out.extend(step.effects.tags_declared())
        return out


def program_title(scope: RuleScope, *, mailbox_label: str | None = None) -> str:
    if scope.kind == RuleScopeKind.GLOBAL:
        return "Organization program"
    return f"Mailbox program: {mailbox_label or scope.ref}"


# ---------------------------------------------------------------------------
# actions -> effects
# ---------------------------------------------------------------------------


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def friendly_validation_error(exc: Exception, *, prefix: str = "") -> str:
    """One readable line per problem from a pydantic error (no URLs, no input dumps)."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return str(exc)
    lines = []
    for error in errors():
        loc = ".".join(str(part) for part in error.get("loc", ()) if part not in ("__root__",))
        msg = str(error.get("msg", "")).removeprefix("Value error, ")
        lines.append(f"{prefix}{loc}: {msg}" if loc else f"{prefix}{msg}".rstrip(": "))
    return "; ".join(lines) or str(exc)


def _did_you_mean(word: str, options: list[str]) -> str:
    close = difflib.get_close_matches(word, options, n=1, cutoff=0.6)
    return f" Did you mean '{close[0]}'?" if close else ""


def _assistant_value(value: Any, *, line: int | None) -> str:
    text = str(value).strip().lower() if not isinstance(value, bool) else ("true" if value else "false")
    if text not in ASSISTANT_VALUES:
        raise ProgramError(
            f"set.assistant is off | on-arrival | on-open | on-request (got {value!r})", line=line
        )
    return ASSISTANT_VALUES[text]


def _apply_setting(data: dict[str, Any], key: str, value: Any, *, strict: bool, line: int | None) -> None:
    if key in SET_KEYS or key in ADVANCED_SET_KEYS:
        target = SET_KEYS.get(key) or ADVANCED_SET_KEYS[key]
    elif key in LEGACY_SET_KEYS:
        target, hint = LEGACY_SET_KEYS[key]
        if strict:
            raise ProgramError(f"set.{key} is not a setting: {hint}", line=line)
    elif key in _VERB_EFFECTS:
        raise ProgramError(f"use the '{_verb_for(key)}' action instead of set.{key}", line=line)
    else:
        known = [*SET_KEYS, *ADVANCED_SET_KEYS]
        raise ProgramError(
            f"unknown setting '{key}'.{_did_you_mean(key, known)} Settings: {', '.join(SET_KEYS)}; "
            f"advanced: {', '.join(ADVANCED_SET_KEYS)}",
            line=line,
        )

    if target == "*assistant":
        choice = _assistant_value(value, line=line)
        if choice == "off":
            data["stop_automation"] = True
        else:
            data["initialization_policy"] = _START_POLICY_FOR[choice]
        return
    if target == "*automation":  # legacy: one word for two things
        _apply_legacy_automation(data, value, line=line)
        return
    if key == "replies":
        choice = str(value).strip().lower()
        if choice not in _REPLIES_FOR:
            raise ProgramError(f"set.replies is draft | send (got {value!r})", line=line)
        data["automation_mode"] = _REPLIES_FOR[choice]
        return
    if target == "require_approval":
        data[target] = _approval_value(value, line=line)
        return
    if target in _LIST_FIELDS:
        data[target] = [*data.get(target, []), *_as_list(value)]
        return
    data[target] = value


def _approval_value(value: Any, *, line: int | None) -> bool:
    if isinstance(value, bool):
        return value
    lowered = str(value).strip().lower()
    if lowered in {"required", "require", "yes", "true"}:
        return True
    if lowered in {"auto", "no", "false", "none"}:
        return False
    raise ProgramError(f"set.approval is required | auto (got {value!r})", line=line)


def _apply_legacy_automation(data: dict[str, Any], value: Any, *, line: int | None) -> None:
    text = str(value).strip().lower() if not isinstance(value, bool) else ("on" if value else "off")
    if text in {"off", "none", "stop", "false"}:
        data["stop_automation"] = True
        return
    if text in {"on", "message_received", "auto_start", "true"}:
        data["initialization_policy"] = AutomationStartPolicy.MESSAGE_RECEIVED
        return
    try:
        data["automation_mode"] = AutomationMode(text)
    except ValueError as exc:
        raise ProgramError("set.automation is 'off', 'on', or a mode (manual, assisted, automated)", line=line) from exc


# Keys a classify action takes, in the order they are written back.
CLASSIFY_KEYS: tuple[str, ...] = (
    "name", "classes", "multi_label", "description", "min_confidence", "uncertain", "model",
)


def _classify_spec(value: Any, *, line: int | None) -> dict[str, Any]:
    if not isinstance(value, dict) or not value.get("name") or not value.get("classes"):
        raise ProgramError(
            "classify needs {name: ..., classes: {tag: 'what it means', ...}} with at least one class", line=line
        )
    unknown = sorted(set(value) - set(CLASSIFY_KEYS))
    if unknown:
        raise ProgramError(f"classify takes {', '.join(CLASSIFY_KEYS)} (not {', '.join(unknown)})", line=line)
    model = value.get("model")
    if model is not None and model not in ("decision", "assistant"):
        raise ProgramError(
            "classify.model is 'assistant' (run on the assistant's model) or 'decision' (the decision "
            f"model, the default when one is connected), not {model!r}",
            line=line,
        )
    confidence = value.get("min_confidence")
    if isinstance(confidence, str) and confidence.strip().endswith("%"):
        try:
            value = {**value, "min_confidence": float(confidence.strip().rstrip("%")) / 100}
        except ValueError:
            pass
    try:
        return ClassifySpec.model_validate(value).model_dump()
    except ValueError as exc:
        raise ProgramError(friendly_validation_error(exc, prefix="classify."), line=line) from exc


_DURATION_RE = re.compile(r"^\s*(\d+)\s*(s|sec|m|min|h|hr|hours?|d|days?)?\s*$", re.IGNORECASE)
_DURATION_UNITS = {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600, "d": 86400, "day": 86400, "days": 86400}


def parse_duration(value: Any) -> int | None:
    """'30m', '4h', '2d', '90s' or a bare number of minutes -> seconds (None if unreadable)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value * 60
    match = _DURATION_RE.match(str(value))
    if match is None:
        return None
    unit = (match.group(2) or "m").lower()
    return int(match.group(1)) * _DURATION_UNITS[unit]


def format_duration(seconds: int) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


#: What `mark:` may set as the message arrives.
MARK_FLAGS: tuple[str, ...] = ("read", "unread", "flagged", "unflagged")

#: What a `later:` may do to the message once the wait is over. The last four take it out of
#: the folder it is in, so at most one of them, and it comes last.
LATER_ACTIONS: tuple[str, ...] = ("copy", "mark_read", "mark_unread", "move", "archive", "remove", "delete")
_LATER_TERMINAL = frozenset({"move", "archive", "remove", "delete"})
MAX_LATER_SECONDS = 90 * 24 * 3600


def _later_spec(value: Any, *, line: int | None) -> dict[str, Any]:
    """``{after: 4h, do: [remove]}`` -> ``{"after": 14400, "do": ["remove"]}``."""
    hint = "later needs {after: <wait>, do: [actions]}, e.g. '- later: {after: 4h, do: [remove]}'"
    if not isinstance(value, dict):
        raise ProgramError(hint, line=line)
    unknown = set(value) - {"after", "do"}
    if unknown:
        raise ProgramError(f"later takes only 'after' and 'do' (got {sorted(unknown)}). {hint}", line=line)
    seconds = parse_duration(value.get("after"))
    if seconds is None:
        raise ProgramError(f"later.after must be a wait like 30m, 4h or 2d. {hint}", line=line)
    if not 60 <= seconds <= MAX_LATER_SECONDS:
        raise ProgramError("later.after must be between 1m and 90d", line=line)
    raw = value.get("do")
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ProgramError(f"later.do must list at least one action. {hint}", line=line)
    steps: list[Any] = []
    for index, item in enumerate(raw):
        if isinstance(item, str):
            verb, arg = item.strip().lower(), None
        elif isinstance(item, dict) and len(item) == 1:
            verb, arg = next(iter(item.items()))
            verb = str(verb).strip().lower()
        else:
            raise ProgramError(f"each later.do action is one verb (got {item!r})", line=line)
        if verb not in LATER_ACTIONS:
            raise ProgramError(
                f"later can't '{verb}'.{_did_you_mean(verb, list(LATER_ACTIONS))} It can: {', '.join(LATER_ACTIONS)}",
                line=line,
            )
        if verb in ("move", "copy"):
            if not isinstance(arg, str) or not arg.strip():
                raise ProgramError(f"later {verb} needs a folder, e.g. '{verb}: Archive'", line=line)
            steps.append({verb: arg.strip()})
        else:
            if arg not in (None, True):
                raise ProgramError(f"later '{verb}' takes no value; write '- {verb}'", line=line)
            steps.append(verb)
        if verb in _LATER_TERMINAL and index != len(raw) - 1:
            raise ProgramError(
                f"'{verb}' takes the message out of its folder, so it must be the last later action", line=line
            )
    return {"after": seconds, "do": steps}


def actions_to_effects(actions: Any, *, line: int | None = None, strict: bool = True) -> RuleEffects:
    """Compile a ``do:`` list into one ``RuleEffects``.

    Each item is a one-key mapping (``move: Junk``) or a bare verb (``stop``,
    ``contain``). Raises ``ProgramError`` on an unknown verb or a malformed value.
    ``strict`` refuses legacy ``set:`` spellings (new writes); stored programs are read
    with ``strict=False``.
    """
    if actions is None:
        raise ProgramError("a step needs a 'do' list with at least one action", line=line)
    if isinstance(actions, (str, dict)):
        actions = [actions]
    if not isinstance(actions, list) or not actions:
        raise ProgramError("'do' must be a list of actions", line=line)

    data: dict[str, Any] = {}
    classify: list[dict[str, Any]] = []
    notify: list[dict[str, Any]] = []

    for item in actions:
        if isinstance(item, str):
            verb, value = item.strip(), True
        elif isinstance(item, dict) and len(item) == 1:
            verb, value = next(iter(item.items()))
        else:
            raise ProgramError(
                f"each action is one verb, e.g. '- move: Junk Email' or '- stop' (got {item!r})", line=line
            )
        verb = str(verb).strip().lower()
        if verb not in ACTION_KEYS:
            raise ProgramError(
                f"unknown action '{verb}'.{_did_you_mean(verb, list(ACTION_KEYS))} Actions: {', '.join(ACTION_KEYS)}",
                line=line,
            )
        if verb == "move":
            if not isinstance(value, str) or not value.strip():
                raise ProgramError("move needs a folder name, e.g. '- move: Archive'", line=line)
            if data.get("route") is not None:
                raise ProgramError("a step may move or forward once", line=line)
            data["route"] = RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder=value.strip())
        elif verb == "copy":
            folders = _as_list(value) if value is not True else []
            if not folders or not all(isinstance(f, str) and f.strip() for f in folders):
                raise ProgramError("copy needs a folder name, e.g. '- copy: Alerts'", line=line)
            data["copy_to"] = [*data.get("copy_to", []), *(f.strip() for f in folders)]
        elif verb == "mark":
            marks = _as_list(value) if value is not True else []
            words = [str(m).strip().lower() for m in marks]
            bad = [w for w in words if w not in MARK_FLAGS]
            if not words or bad:
                raise ProgramError(
                    f"mark takes {', '.join(MARK_FLAGS)}, e.g. '- mark: read' or '- mark: [read, flagged]'"
                    + (f" (got {', '.join(bad)})" if bad else ""),
                    line=line,
                )
            for pair in (("read", "unread"), ("flagged", "unflagged")):
                if set(pair) <= set(words):
                    raise ProgramError(f"mark can't be both {pair[0]} and {pair[1]}", line=line)
            data["mark"] = list(dict.fromkeys([*data.get("mark", []), *words]))
        elif verb == "tag":
            tags = _as_list(value) if value is not True else []
            names = [str(t).strip() for t in tags if str(t).strip()]
            if not names or len(names) != len(tags):
                raise ProgramError("tag needs tag names, e.g. '- tag: family' or '- tag: [alert, social]'", line=line)
            data["add_tags"] = list(dict.fromkeys([*data.get("add_tags", []), *names]))
        elif verb == "later":
            data["later"] = [*data.get("later", []), _later_spec(value, line=line)]
        elif verb == "forward":
            targets = _as_list(value)
            if not targets or value is True:
                raise ProgramError("forward needs an address, e.g. '- forward: ops@example.com'", line=line)
            if data.get("route") is not None:
                raise ProgramError("a step may move or forward once", line=line)
            data["route"] = RoutingPolicy(action=RoutingAction.REDIRECT_TO, targets=targets)
        elif verb == "label":
            labels = _as_list(value) if value is not True else []
            if not labels:
                raise ProgramError("label needs at least one label, e.g. '- label: [VIP]'", line=line)
            data["set_label"] = [*data.get("set_label", []), *labels]
        elif verb == "classify":
            classify.append(_classify_spec(value, line=line))
        elif verb == "run":
            if not isinstance(value, dict):
                raise ProgramError("run needs {tool: name, args: {...}, as: result_name}", line=line)
            tool = value.get("tool") or value.get("tool_name") or value.get("name")
            if not isinstance(tool, str) or not tool:
                raise ProgramError("run needs a tool name: {tool: name, args: {...}}", line=line)
            args = value.get("args", value.get("arguments", {})) or {}
            if not isinstance(args, dict):
                raise ProgramError("run.args must be a mapping", line=line)
            forced: dict[str, Any] = {"tool_name": tool, "arguments": args}
            capture = value.get("as") or value.get("capture_as")
            if isinstance(capture, str) and capture:
                forced["capture_as"] = capture
            data["force_tool"] = forced
        elif verb == "set":
            if not isinstance(value, dict) or not value:
                raise ProgramError("set needs settings, e.g. '- set: {assistant: off}'", line=line)
            for raw_key, raw_value in value.items():
                _apply_setting(data, str(raw_key).strip(), raw_value, strict=strict, line=line)
        elif verb == "notify":
            if isinstance(value, str):
                value = {"message": value}
            if not isinstance(value, dict) or (strict and not value.get("message")):
                raise ProgramError("notify needs {message: ...}", line=line)
            notify.append(value)
        elif verb == "escalate":
            if isinstance(value, str):
                value = {"message": value}
            if not isinstance(value, dict) or (strict and not value.get("message")):
                raise ProgramError("escalate needs {message: ..., severity: warning | critical}", line=line)
            data["escalate"] = value
        elif verb == "contain":
            if value is True:
                data["contain"] = True
        elif verb == "stop":
            if value is True:
                data["stop"] = True

    if classify:
        data["classify"] = classify
    if notify:
        data["notify"] = notify
    try:
        return RuleEffects.model_validate(data)
    except ValueError as exc:
        raise ProgramError(friendly_validation_error(exc, prefix="set."), line=line) from exc


def _verb_for(effect: str) -> str:
    return {
        "route": "move / forward",
        "copy_to": "copy",
        "mark": "mark",
        "later": "later",
        "set_label": "label",
        "add_tags": "tag",
        "classify": "classify",
        "force_tool": "run",
        "notify": "notify",
        "escalate": "escalate",
        "contain": "contain",
        "stop": "stop",
    }.get(effect, effect)


# ---------------------------------------------------------------------------
# effects -> actions
# ---------------------------------------------------------------------------

_POLICY_WORD: dict[AutomationStartPolicy, str] = {
    AutomationStartPolicy.MESSAGE_RECEIVED: "on-arrival",
    AutomationStartPolicy.USER_VIEW: "on-open",
    AutomationStartPolicy.USER_INPUT: "on-request",
    AutomationStartPolicy.BUTTON: "on-request",
}
# (document key, RuleEffects field) in the order a step's settings are written.
_RENDER_ORDER: tuple[tuple[str, str], ...] = (
    ("skills", "assign_skill"),
    ("tools", "enable_tools"),
    ("disable_tools", "disable_tools"),
    ("model", "assign_model"),
    ("instructions", "prompt_overlay"),
    *((key, field) for key, field in ADVANCED_SET_KEYS.items()),
)


def _settings(effects: RuleEffects) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    if effects.stop_automation:
        settings["assistant"] = "off"
    elif effects.initialization_policy is not None:
        settings["assistant"] = _POLICY_WORD[effects.initialization_policy]
    if effects.automation_mode is AutomationMode.AUTOMATED:
        settings["replies"] = "send"
    elif effects.automation_mode is not None:
        # MANUAL (legacy) = drafts only and no automatic start.
        settings["replies"] = "draft"
        if effects.automation_mode is AutomationMode.MANUAL and "assistant" not in settings:
            settings["assistant"] = "on-request"
    if effects.require_approval is not None:
        settings["approval"] = "required" if effects.require_approval else "auto"
    dumped = effects.model_dump(mode="json")
    for key, field in _RENDER_ORDER:
        value = dumped.get(field)
        if value is None or value in ([], {}) or value is False:
            continue
        if field in ("prompt_overlay", "inject_context") and len(value) == 1:
            value = value[0]
        settings[key] = value
    # Settings that no longer do anything are still written back (under their old words)
    # so nothing silently disappears; a new write that uses them is told to remove them.
    if effects.set_priority is not None:
        settings["priority"] = effects.set_priority
    if effects.set_response_policy is not None:
        settings["response_policy"] = effects.set_response_policy
    return settings


def effects_to_actions(effects: RuleEffects) -> list[Any]:
    """Render ``effects`` as the ``do:`` list the parser accepts, in document words."""
    actions: list[Any] = []
    route = effects.route
    if route is not None:
        if route.action is RoutingAction.MOVE_TO_FOLDER:
            actions.append({"move": route.folder})
        elif route.action in (RoutingAction.REDIRECT_TO, RoutingAction.COPY_TO):
            actions.append({"forward": list(route.targets) if len(route.targets) > 1 else route.targets[0]})
        elif route.action in (RoutingAction.APPLY_LABEL, RoutingAction.TAG):
            actions.append({"label": list(route.labels)})
    if effects.copy_to:
        actions.append({"copy": effects.copy_to[0] if len(effects.copy_to) == 1 else list(effects.copy_to)})
    if effects.mark:
        actions.append({"mark": effects.mark[0] if len(effects.mark) == 1 else list(effects.mark)})
    for entry in effects.later:
        actions.append({"later": {"after": format_duration(int(entry["after"])), "do": list(entry["do"])}})
    if effects.set_label:
        actions.append({"label": list(effects.set_label)})
    if effects.add_tags:
        actions.append({"tag": effects.add_tags[0] if len(effects.add_tags) == 1 else list(effects.add_tags)})
    for spec in effects.classify:
        payload: dict[str, Any] = {"name": spec.name, "classes": dict(spec.classes)}
        if not spec.multi_label:
            payload["multi_label"] = False
        if spec.description:
            payload["description"] = spec.description
        if spec.min_confidence is not None:
            payload["min_confidence"] = spec.min_confidence
        if spec.uncertain:
            payload["uncertain"] = spec.uncertain
        if spec.model is not None:
            payload["model"] = spec.model
        actions.append({"classify": payload})
    forced = effects.force_tool
    if isinstance(forced, dict):
        run: dict[str, Any] = {"tool": forced.get("tool_name") or forced.get("name")}
        if forced.get("arguments"):
            run["args"] = forced["arguments"]
        if forced.get("capture_as"):
            run["as"] = forced["capture_as"]
        actions.append({"run": run})
    settings = _settings(effects)
    if settings:
        actions.append({"set": settings})
    for entry in effects.notify:
        actions.append({"notify": entry})
    if effects.escalate is not None:
        actions.append({"escalate": effects.escalate})
    if effects.contain:
        actions.append("contain")
    if effects.stop:
        actions.append("stop")
    return actions


__all__ = [
    "ACTION_KEYS",
    "ADVANCED_SET_KEYS",
    "CLASSIFY_KEYS",
    "FILE_FORMAT_VERSION",
    "LEGACY_SET_KEYS",
    "Program",
    "ProgramError",
    "SET_KEYS",
    "actions_to_effects",
    "effects_to_actions",
    "friendly_validation_error",
    "program_title",
    "slugify",
]


# ---------------------------------------------------------------------------
# Scope refs ("org" / "mailbox:<id>" / "user:<id>")
# ---------------------------------------------------------------------------


def scope_to_ref(scope: RuleScope) -> str:
    if scope.kind == RuleScopeKind.GLOBAL:
        return "org"
    return f"{scope.kind.value}:{scope.ref}"


def parse_scope_ref(text: str) -> RuleScope:
    """Parse ``org`` (or ``global``), ``mailbox:<id>`` or ``user:<id>``."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("scope is required")
    kind, sep, ref = raw.partition(":")
    kind = kind.strip().lower()
    ref = ref.strip()
    if kind in {"org", "global", "organization", "organisation"}:
        if ref:
            raise ValueError(f"the org scope takes no ref (got {raw!r})")
        return RuleScope.global_()
    if kind == "mailbox":
        if not sep or not ref:
            raise ValueError(f"mailbox scope needs an id: 'mailbox:<id>' (got {raw!r})")
        return RuleScope.mailbox(ref)
    if kind in {"user", "me", "personal"}:
        if kind != "user" or not ref:
            raise ValueError("use 'mailbox:<id>' or 'user:<id>'; 'mailbox' alone means the caller's own mailbox")
        return RuleScope.user(ref)
    raise ValueError(f"unknown scope {raw!r}; expected 'org', 'mailbox:<id>' or 'user:<id>'")
