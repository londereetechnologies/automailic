"""Subject templates, engagement filters, combined selections, copy/trash batches, plans
approved once, and the automation program replayed over old mail from headers alone."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from automailic.mail_catalog import CatalogFilter, subject_pattern
from automailic.plan_tools import PlanService
from automailic.program.parse import parse_program
from automailic.rules import RuleScope
from automailic.tool_framework import ToolValidationError

from tests.test_batch_tools import CTX, UidPlusImap, _Async, _driver, _resolved, _service
from tests.test_imap_bulk_triage import _raw

TRASH = "Trash"


def _box() -> dict[str, list[dict]]:
    """Deals mail (bulk, never opened), Ann's mail (personal, read), and two security
    alerts from a bank."""
    inbox = []
    for i in range(1, 7):
        inbox.append({"uid": str(i), "raw": _raw(i, "Deals <deals@shop.example>", f"Sale {i}% off", unsub=True), "flags": []})
    for i in range(7, 10):
        inbox.append({"uid": str(i), "raw": _raw(i, "Ann <ann@friend.example>", f"Dinner on the {i}th?"), "flags": [r"\Seen"]})
    for i in range(10, 12):
        inbox.append({"uid": str(i), "raw": _raw(i, "Bank <alerts@bank.example>", f"Security alert {i}"), "flags": [r"\Seen"]})
    return {"INBOX": inbox, "[Gmail]/All Mail": [], "[Gmail]/Spam": [], "Promotions": [], "Alerts": [], TRASH: []}


def _run(coro):
    return asyncio.run(coro)


async def _select(catalog, name="all", **filters) -> str:
    await catalog.refresh("t", "primary", ["INBOX"])
    return (await catalog.create_selection("t", "primary", CatalogFilter(**filters), name=name))["selection_id"]


def _folders(client: UidPlusImap) -> dict[str, int]:
    return {name: len(entries) for name, entries in client.mailboxes.items()}


PROGRAM = """# Mailbox program

## Deals
```yaml
when: {sender: '*@shop.example'}
do:
  - move: Promotions
  - stop
```

## Alerts
```yaml
when: {subject: 'security alert'}
do:
  - copy: Alerts
  - later: {after: 4h, do: [remove]}
  - stop
```

## Classify inbound
```yaml
when: {folder: INBOX}
do:
  - classify:
      name: kind
      classes: {personal: 'Mail written to the user by a person'}
```

## Personal
```yaml
when: {tag: personal}
do:
  - move: Alerts
```
"""


def _plans(client: UidPlusImap, program: str = PROGRAM):
    catalog, batches = _service(client)
    batches._folders = _with_trash(batches._folders)
    parsed = parse_program(program, tenant_id="t", scope=RuleScope.mailbox("primary"))
    assert parsed.ok, parsed.errors
    rules = SimpleNamespace(programs_for=lambda t, m: _resolved([parsed.program]))
    resolver = SimpleNamespace(resolve_mailbox=lambda ctx: _resolved(SimpleNamespace(id="primary")))
    return catalog, batches, PlanService(catalog, batches, rules, resolver)


def _with_trash(original):
    async def folders(tenant_id, mailbox_id, driver):
        found = dict(await original(tenant_id, mailbox_id, driver))
        found["trash"] = TRASH
        return found

    return folders


# --- catalog ---------------------------------------------------------------------------


def test_subject_pattern_blanks_numbers_and_dates() -> None:
    a = subject_pattern("Notification: Bus pickup @ Wed Dec 9, 2026 7:40am - 7:50am (EST)")
    b = subject_pattern("RE: Notification: Bus pickup @ Thu Dec 10, 2026 7:40am - 7:50am (EST)")
    assert a == b == "notification: bus pickup @ #am - #am (est)"
    assert subject_pattern("You may like this") == "you may like this"  # a word, not a month


def test_stats_group_by_subject_template_and_filter_by_it() -> None:
    client = UidPlusImap(_box())
    catalog, _ = _service(client)

    async def go():
        await catalog.refresh("t", "primary", ["INBOX"])
        grouped = await catalog.stats("t", "primary", CatalogFilter(), group_by="subject")
        pattern = grouped["groups"][0]["key"]
        narrowed = await catalog.stats("t", "primary", CatalogFilter(subject_patterns=[pattern]), group_by="sender")
        return grouped, pattern, narrowed

    grouped, pattern, narrowed = _run(go())
    assert pattern == "sale #% off" and grouped["groups"][0]["count"] == 6
    assert grouped["groups"][0]["example"].startswith("Sale ")
    assert narrowed["count"] == 6 and narrowed["groups"][0]["key"] == "deals@shop.example"


def test_engagement_filters_find_senders_never_opened() -> None:
    client = UidPlusImap(_box())
    catalog, _ = _service(client)

    async def go():
        await catalog.refresh("t", "primary", ["INBOX"])
        ignored = await catalog.stats(
            "t", "primary", CatalogFilter(sender_min_messages=3, sender_max_read_share=0.0), group_by="sender"
        )
        ranked = await catalog.stats("t", "primary", CatalogFilter(), group_by="sender", order_by="least_read")
        return ignored, ranked

    ignored, ranked = _run(go())
    assert [g["key"] for g in ignored["groups"]] == ["deals@shop.example"]
    assert ignored["groups"][0]["read_share"] == 0.0
    assert ranked["groups"][0]["key"] == "deals@shop.example" and ranked["groups"][-1]["read_share"] == 1.0


def test_combine_selections_union_intersect_minus() -> None:
    client = UidPlusImap(_box())
    catalog, _ = _service(client)

    async def go():
        everything = await _select(catalog, "all")
        unread = await _select(catalog, "unread", unread=True)
        ann = await _select(catalog, "ann", senders=["ann@friend.example"])
        minus = await catalog.combine_selections("t", "primary", name="m", op="minus", selection_ids=[everything, unread, ann])
        both = await catalog.combine_selections("t", "primary", name="i", op="intersect", selection_ids=[everything, unread])
        union = await catalog.combine_selections("t", "primary", name="u", op="union", selection_ids=[unread, ann])
        within = await catalog.stats("t", "primary", CatalogFilter(within_selection=minus["selection_id"]), group_by="sender")
        return minus, both, union, within

    minus, both, union, within = _run(go())
    assert (minus["count"], both["count"], union["count"]) == (2, 6, 9)
    assert [g["key"] for g in within["groups"]] == ["alerts@bank.example"]


# --- copy and trash --------------------------------------------------------------------


def test_copy_keeps_the_originals_and_undo_takes_the_copies_out() -> None:
    client = UidPlusImap(_box())
    catalog, batches = _service(client)
    batches._folders = _with_trash(batches._folders)

    async def go():
        selection = await _select(catalog, senders=["alerts@bank.example"])
        done = await batches.execute("t", "primary", selection, "copy", "alerts")
        after_copy = _folders(client)
        record = await asyncio.to_thread(catalog.catalog.batch, "t", done["batch_id"])
        undone = await batches.undo_batch("t", "primary", record)
        return done, after_copy, undone

    done, after_copy, undone = _run(go())
    assert done["target"] == "Alerts" and done["done"] == 2
    assert after_copy["INBOX"] == 11 and after_copy["Alerts"] == 2
    assert undone["restored"] == 2
    assert _folders(client)["Alerts"] == 0 and _folders(client)[TRASH] == 2 and _folders(client)["INBOX"] == 11


def test_trash_moves_to_the_trash_folder_and_undoes() -> None:
    client = UidPlusImap(_box())
    catalog, batches = _service(client)
    batches._folders = _with_trash(batches._folders)

    async def go():
        selection = await _select(catalog, senders=["deals@shop.example"])
        done = await batches.execute("t", "primary", selection, "trash")
        moved = _folders(client)
        record = await asyncio.to_thread(catalog.catalog.batch, "t", done["batch_id"])
        await batches.undo_batch("t", "primary", record)
        return moved

    moved = _run(go())
    assert moved[TRASH] == 6 and moved["INBOX"] == 5
    assert _folders(client)["INBOX"] == 11 and _folders(client)[TRASH] == 0


# --- the program over old mail ---------------------------------------------------------


def test_plan_program_decides_from_headers_and_sets_aside_what_needs_a_model() -> None:
    client = UidPlusImap(_box())
    catalog, batches, plans = _plans(client)

    async def go():
        selection = await _select(catalog)
        return await plans.plan_program({"selection_id": selection}, CTX)

    result = _run(go())
    assert result["model_calls"] == 0 and result["messages"] == 11
    buckets = {tuple(b["decided_by"]): b for b in result["buckets"]}
    assert buckets[("Deals",)]["count"] == 6 and buckets[("Deals",)]["does"] == "move to Promotions"
    # The 4h wait ran out long ago (counted from each message's date): copy, then out of the inbox.
    assert buckets[("Alerts",)]["count"] == 2
    assert buckets[("Alerts",)]["does"] == "copy to Alerts, then move to Trash"
    assert result["set_aside"]["needs_model"]["count"] == 3
    assert result["set_aside"]["needs_model"]["stopped_at_step"] == {"Classify inbound": 3}
    assert _folders(client)["INBOX"] == 11  # planning changes nothing
    assert result["plan_id"].startswith("plan_")


def test_apply_plan_runs_every_step_and_undo_reverses_the_plan() -> None:
    client = UidPlusImap(_box())
    catalog, batches, plans = _plans(client)

    async def go():
        selection = await _select(catalog)
        planned = await plans.plan_program({"selection_id": selection}, CTX)
        preview = await plans.apply_preview({"plan_id": planned["plan_id"]}, CTX)
        applied = await plans.apply({"plan_id": planned["plan_id"]}, CTX)
        after = _folders(client)
        undone = await plans.undo(planned["plan_id"], CTX)
        return preview, applied, after, undone

    preview, applied, after, undone = _run(go())
    card = preview.preview
    assert card["title"].startswith("Apply plan:")
    assert any("Move 6 messages to Promotions" in line for line in card["summary"])
    assert any("needs model: 3" in d["value"] for d in card["details"] if d["label"] == "Left alone")
    assert applied["status"] == "done" and len(applied["steps"]) == 3
    assert after["INBOX"] == 3 and after["Promotions"] == 6 and after["Alerts"] == 2 and after[TRASH] == 2
    assert len(undone["batches_undone"]) == 3
    final = _folders(client)
    assert final["INBOX"] == 11 and final["Promotions"] == 0 and final["Alerts"] == 0
    with pytest.raises(ToolValidationError):  # a plan runs once
        _run(plans.apply({"plan_id": applied["plan_id"]}, CTX))


def test_steps_needing_more_than_headers_are_left_alone() -> None:
    program = """# Mailbox program

## To my work address
```yaml
when: {recipient: 'me@work.example', sender: '*@shop.example'}
do:
  - move: Promotions
```
"""
    client = UidPlusImap(_box())
    catalog, _, plans = _plans(client, program)

    async def go():
        return await plans.plan_program({"selection_id": await _select(catalog)}, CTX)

    result = _run(go())
    assert result["plan_id"] is None and result["buckets"] == []
    held = result["set_aside"]["needs_more_than_headers"]
    assert held["count"] == 6 and held["conditions_not_in_headers"] == ["recipient"]
    assert result["set_aside"]["no_step_acts"]["count"] == 5


def test_plan_program_can_run_only_named_steps() -> None:
    client = UidPlusImap(_box())
    catalog, _, plans = _plans(client)

    async def go():
        selection = await _select(catalog)
        only = await plans.plan_program({"selection_id": selection, "steps": ["alerts"]}, CTX)
        with pytest.raises(ToolValidationError):
            await plans.plan_program({"selection_id": selection, "steps": ["nope"]}, CTX)
        return only

    only = _run(go())
    assert [b["decided_by"] for b in only["buckets"]] == [["Alerts"]]
    assert "needs_model" not in only["set_aside"]


def test_manual_plan_checks_folders_and_lists_steps() -> None:
    client = UidPlusImap(_box())
    catalog, _, plans = _plans(client)

    async def go():
        deals = await _select(catalog, "deals", senders=["deals@shop.example"])
        with pytest.raises(ToolValidationError):
            await plans.plan({"name": "x", "entries": [{"selection_id": deals, "action": "move", "folder": "Nope"}]}, CTX)
        made = await plans.plan({"name": "tidy", "entries": [
            {"selection_id": deals, "action": "mark_read"},
            {"selection_id": deals, "action": "archive"},
        ]}, CTX)
        applied = await plans.apply({"plan_id": made["plan_id"]}, CTX)
        listed = await plans.plans({}, CTX)
        return made, applied, listed

    made, applied, listed = _run(go())
    assert made["steps"][0].startswith("Mark 6 messages read")
    assert applied["status"] == "done"
    assert _folders(client)["[Gmail]/All Mail"] == 6
    assert listed["plans"][0]["status"] == "done"


def test_bulk_driver_is_used_when_the_manager_has_one() -> None:
    client = UidPlusImap(_box())
    bulk = _Async(_driver(UidPlusImap(_box())))
    catalog, batches = _service(client)
    batches._drivers.get_bulk_driver = lambda t, m: _resolved(bulk)

    async def go():
        return await batches.driver("t", "primary")

    assert _run(go()) is bulk
