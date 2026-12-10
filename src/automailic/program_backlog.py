"""Run the automation program over mail that is already in the mailbox, from headers alone.

The program normally runs once, as each message arrives. Mail that came before the program
existed never went through it. This module replays the program over a selection of
catalogued messages (sender, subject, date, folder: what the header scan stored) and works
out what each step would have done, WITHOUT calling any model:

- A message is followed down the program top to bottom, like on arrival.
- When it reaches a ``classify`` step, it stops there and is counted as "needs a model":
  what happens next depends on tags no model has produced. Nothing is done to it.
- When it reaches a step whose conditions need something the catalog doesn't have
  (recipient, attachments, labels, thread length...), it stops there too, as "needs more
  than headers".
- Otherwise the steps that fire decide it: ``move``, ``copy`` and ``later`` become mail
  operations. A ``later`` whose wait already ran out (counted from the message's date) is
  done now; one still running is scheduled for when it would have run. Arrival-only
  effects (forward, notify, escalate, run, labels, assistant settings) are reported and
  not applied to old mail.

Messages with the same outcome form a bucket; each bucket becomes a selection, and the
buckets together a plan (``plan_tools.py``) the owner approves once.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from automailic.rules import (
    RoutingAction,
    RuleDefinition,
    RuleEvaluationContext,
    RuleMatchConditions,
    conditions_match,
    step_id_for,
)

# Conditions the header catalog can't answer for old mail.
_UNKNOWN_FIELDS = (
    "recipient",
    "label",
    "skill_active",
    "has_attachment",
    "attachment_type",
    "intent",
    "thread_length",
    "conversation_age",
    "custom",
)
ARCHIVE = "\0archive"
TRASH = "\0trash"
REMOVE = "\0remove"


def _split(conditions: RuleMatchConditions) -> tuple[RuleMatchConditions, list[str]]:
    unknown = [name for name in _UNKNOWN_FIELDS if getattr(conditions, name, None) is not None]
    if not unknown:
        return conditions, []
    return conditions.model_copy(update={name: None for name in unknown}), unknown


def _arrival_only(rule: RuleDefinition) -> list[str]:
    effects = rule.effects
    out: list[str] = []
    route = effects.route
    if route is not None and route.action is RoutingAction.REDIRECT_TO:
        out.append("forward")
    if effects.set_label or (route is not None and route.action is RoutingAction.APPLY_LABEL):
        out.append("label")
    if effects.notify:
        out.append("notify")
    if effects.escalate:
        out.append("escalate")
    if effects.force_tool:
        out.append("run")
    if any(
        getattr(effects, name, None) not in (None, [], {})
        for name in ("automation_mode", "initialization_policy", "prompt_overlay", "assign_prompt", "assign_skill",
                     "inject_context", "assign_model", "stop_automation")
    ):
        out.append("assistant settings")
    return out


def _parse_date(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass
class Outcome:
    kind: str  # "act" | "nothing" | "model" | "unknown"
    steps: tuple[str, ...] = ()
    copies: tuple[str, ...] = ()
    flag: str | None = None  # mark_read / mark_unread
    star: str | None = None  # star / unstar (a `mark: flagged` / `mark: unflagged`)
    final: str | None = None  # a folder, ARCHIVE, TRASH or REMOVE
    scheduled: tuple[tuple[str, str], ...] = ()  # (step, json entry) still waiting
    stopped_at: str | None = None
    unknown: tuple[str, ...] = ()
    arrival_only: tuple[str, ...] = ()

    def key(self) -> tuple[Any, ...]:
        return (
            self.kind, self.steps, self.copies, self.flag, self.star, self.final, self.scheduled, self.stopped_at,
            self.unknown,
        )


def follow(
    row: dict[str, Any],
    steps: list[RuleDefinition],
    *,
    tenant_id: str,
    mailbox_id: str,
    now: datetime,
) -> Outcome:
    """What the program would do to one catalogued message, from its headers alone."""
    sent = _parse_date(row.get("date")) or now
    ctx = RuleEvaluationContext(
        tenant_id=tenant_id,
        mailbox_id=mailbox_id,
        sender=row.get("from_address") or None,
        subject=row.get("subject") or "",
        folder=row.get("folder"),
        event_timestamp=sent,
    )
    fired: list[str] = []
    copies: list[str] = []
    flag: str | None = None
    star: str | None = None
    final: str | None = None
    scheduled: list[tuple[str, str]] = []
    arrival_only: list[str] = []
    asserted: set[str] = set()  # tags `tag:` steps gave it: they preempt the classifier
    for rule in steps:
        if not rule.enabled or rule.dry_run or not rule.in_force(now=now):
            continue
        known, unknown = _split(rule.match)
        if not conditions_match(known, ctx, fired, []):
            continue
        if unknown:
            return Outcome("unknown", tuple(fired), stopped_at=rule.name, unknown=tuple(unknown))
        excepted = False
        for exception in rule.exceptions:
            known_exc, unknown_exc = _split(exception)
            if conditions_match(known_exc, ctx, fired, []):
                if unknown_exc:
                    return Outcome("unknown", tuple(fired), stopped_at=rule.name, unknown=tuple(unknown_exc))
                excepted = True
                break
        if excepted:
            continue
        if rule.effects.classify and not any(
            tag in asserted for spec in rule.effects.classify for tag in spec.tags
        ):
            return Outcome("model", tuple(fired), stopped_at=rule.name)
        fired.append(rule.name)
        effects = rule.effects
        for tag in effects.add_tags:
            asserted.add(tag)
            if tag not in ctx.tags:
                ctx.tags.append(tag)
        copies.extend(folder for folder in effects.copy_to if folder not in copies)
        for word in effects.mark:
            if word in ("read", "unread"):
                flag = f"mark_{word}"
            else:
                star = "star" if word == "flagged" else "unstar"
        route = effects.route
        if route is not None and route.action is RoutingAction.MOVE_TO_FOLDER and route.folder:
            final = route.folder
            ctx.folder = route.folder
        for entry in effects.later:
            due = sent + timedelta(seconds=int(entry["after"]))
            if due > now:
                scheduled.append((rule.name, json.dumps(entry, sort_keys=True)))
                continue
            for action in entry["do"]:
                verb, arg = next(iter(action.items())) if isinstance(action, dict) else (action, None)
                if verb == "copy" and arg and arg not in copies:
                    copies.append(arg)
                elif verb in ("mark_read", "mark_unread"):
                    flag = verb
                elif verb == "move":
                    final = arg
                elif verb == "archive":
                    final = ARCHIVE
                elif verb == "remove":
                    final = REMOVE
                elif verb == "delete":
                    final = TRASH
        arrival_only.extend(name for name in _arrival_only(rule) if name not in arrival_only)
        if effects.stop:
            break
    if not fired:
        return Outcome("nothing")
    acts = bool(copies or flag or star or (final and final != row.get("folder")) or scheduled)
    return Outcome(
        "act" if acts else "nothing",
        tuple(fired),
        copies=tuple(copies),
        flag=flag,
        star=star,
        final=final if final != row.get("folder") else None,
        scheduled=tuple(scheduled),
        arrival_only=tuple(arrival_only),
    )


def select_steps(programs: list[Any], names: list[str] | None) -> list[RuleDefinition]:
    """Every step of the programs in run order, or only the named ones (by name, ignoring
    case and punctuation). Raises ValueError naming any step that doesn't exist."""
    steps = [step for program in programs for step in program.steps]
    if not names:
        return steps
    wanted = {step_id_for(name): name for name in names}
    chosen = [step for step in steps if step_id_for(step.name) in wanted]
    missing = [name for key, name in wanted.items() if key not in {step_id_for(s.name) for s in chosen}]
    if missing:
        raise ValueError(f"no step named {', '.join(map(repr, missing))}; steps: {', '.join(s.name for s in steps)}")
    return chosen


@dataclass
class Bucket:
    outcome: Outcome
    ids: list[str] = field(default_factory=list)
    senders: Counter[str] = field(default_factory=Counter)


def bucket_rows(
    rows: list[dict[str, Any]], steps: list[RuleDefinition], *, tenant_id: str, mailbox_id: str, now: datetime | None = None
) -> list[Bucket]:
    """The selection's messages grouped by what the program would do to them, largest first."""
    moment = now or datetime.now(timezone.utc)
    buckets: dict[tuple[Any, ...], Bucket] = {}
    for row in rows:
        outcome = follow(row, steps, tenant_id=tenant_id, mailbox_id=mailbox_id, now=moment)
        bucket = buckets.setdefault(outcome.key(), Bucket(outcome))
        bucket.ids.append(row["provider_message_id"])
        bucket.senders[row.get("from_address") or ""] += 1
    return sorted(buckets.values(), key=lambda b: -len(b.ids))


def describe(outcome: Outcome, *, gmail: bool) -> str:
    """One line for a card: what happens to a bucket's messages."""
    parts = [f"copy to {folder}" for folder in outcome.copies]
    if outcome.flag:
        parts.append(outcome.flag.replace("_", " "))
    if outcome.star:
        parts.append("flag" if outcome.star == "star" else "unflag")
    final = terminal_action(outcome, gmail=gmail)
    if final is not None:
        action, folder = final
        parts.append({"archive": "archive", "trash": "move to Trash", "move": f"move to {folder}"}[action])
    for step, entry in outcome.scheduled:
        spec = json.loads(entry)
        parts.append(f"schedule `later` of {step} ({spec['after']}s after arrival)")
    return ", then ".join(parts) or "nothing"


def terminal_action(outcome: Outcome, *, gmail: bool) -> tuple[str, str | None] | None:
    """The batch action that ends a bucket's operations: ``("move", folder)``,
    ``("archive", None)`` or ``("trash", None)``; None when the messages stay put.
    ``remove`` means "out of this folder": on Gmail that drops the label (archive); elsewhere
    a message that was copied somewhere goes to Trash (the copy remains), else it is archived."""
    final = outcome.final
    if final is None:
        return None
    if final == ARCHIVE:
        return ("archive", None)
    if final == TRASH:
        return ("trash", None)
    if final == REMOVE:
        return ("archive", None) if gmail or not outcome.copies else ("trash", None)
    return ("move", final)


def plan_entries(outcome: Outcome, selection_id: str, *, gmail: bool) -> list[dict[str, Any]]:
    """The batch steps that carry out a bucket, in order: copies, flag, then the final move,
    then `later` actions still waiting (scheduled per message from its date)."""
    entries: list[dict[str, Any]] = [
        {"selection_id": selection_id, "action": "copy", "folder": folder} for folder in outcome.copies
    ]
    if outcome.flag:
        entries.append({"selection_id": selection_id, "action": outcome.flag})
    if outcome.star:
        entries.append({"selection_id": selection_id, "action": outcome.star})
    final = terminal_action(outcome, gmail=gmail)
    if final is not None:
        action, folder = final
        entries.append({"selection_id": selection_id, "action": action, **({"folder": folder} if folder else {})})
    for step, entry in outcome.scheduled:
        entries.append({"selection_id": selection_id, "action": "later", "step": step, "entry": json.loads(entry)})
    return entries


__all__ = [
    "Bucket",
    "Outcome",
    "bucket_rows",
    "describe",
    "follow",
    "plan_entries",
    "select_steps",
    "terminal_action",
]
