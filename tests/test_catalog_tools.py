"""Whole-mailbox inspection over the mail catalog: filters, grouped stats, and selections
(snapshots that later batch actions act on), plus the mail.* tools that expose them."""

from __future__ import annotations

import asyncio

import pytest

from automailic.mail_catalog import CatalogBuilding, CatalogFilter, MailCatalog, MailCatalogService
from automailic.tool_framework import ToolsetChangedError, ToolValidationError

from tests.support_setup_runtime import seed_setup_runtime
from tests.test_rule_authoring_read_tools import _give_mailbox_credentials, _system_conversation


def _row(uid: int, sender: str, subject: str, date: str, *, read: bool = False, unsub: bool = False, name: str | None = None):
    return {
        "provider_message_id": f"INBOX:{uid}",
        "from_address": sender,
        "from_name": name,
        "subject": subject,
        "date": date,
        "read": read,
        "list_unsubscribe": "<https://u.example/x>" if unsub else None,
        "list_unsubscribe_post": unsub,
        "list_id": "news.shop.example" if unsub else None,
    }


@pytest.fixture
def catalog() -> MailCatalog:
    c = MailCatalog()
    rows = [
        _row(1, "deals@e.shop.example", "50% off", "2026-11-01T10:00:00+00:00", unsub=True, name="Shop"),
        _row(2, "deals@e.shop.example", "Last chance", "2026-12-01T10:00:00+00:00", unsub=True, name="Shop"),
        _row(3, "deals@e.shop.example", "Old deal", "2024-01-01T10:00:00+00:00", read=True, unsub=True, name="Shop"),
        _row(4, "ann@friend.example", "Dinner?", "2026-12-05T10:00:00+00:00", name="Ann"),
        _row(5, "bills@bank.example", "Your statement", "2025-06-01T10:00:00+00:00", read=True),
        _row(6, "a_b@weird.example", "underscore", "2026-12-06T10:00:00+00:00"),
        _row(7, "axb@weird.example", "no underscore", "2026-12-06T11:00:00+00:00"),
    ]
    c.replace_folder("t", "m", "INBOX", rows)
    return c


def test_stats_group_by_sender_ranks_and_samples(catalog) -> None:
    out = catalog.stats("t", "m", CatalogFilter(), group_by="sender")
    assert (out["count"], out["unread"], out["with_unsubscribe"], out["senders"]) == (7, 5, 3, 5)
    top = out["groups"][0]
    assert top["key"] == "deals@e.shop.example" and top["count"] == 3 and top["unread"] == 2
    assert top["name"] == "Shop" and top["recent_subjects"] == ["Last chance", "50% off", "Old deal"]
    assert out["group_count"] == 5 and out["truncated"] is False
    assert catalog.stats("t", "m", CatalogFilter(), group_by="sender", limit=2)["truncated"] is True


def test_filters_combine(catalog) -> None:
    def count(**kw) -> int:
        return catalog.stats("t", "m", CatalogFilter(**kw), group_by="year")["count"]

    assert count(unread=True) == 5
    assert count(domains=["shop.example"]) == 3  # subdomain e.shop.example included
    assert count(senders=["*@friend.example"]) == 1
    assert count(senders=["a_b@weird.example"]) == 1  # '_' is literal, not a LIKE wildcard
    assert count(has_unsubscribe=True, unread=True) == 2
    assert count(subject_contains=["STATEMENT", "dinner"]) == 2
    assert count(since="2026-12-01") == 4
    assert count(until="2025-01-01") == 1
    assert count(exclude_domains=["shop.example", "weird.example"]) == 2
    assert count(folders=["Other"]) == 0
    with pytest.raises(ValueError):
        count(since="last tuesday")


def test_group_by_year_and_unsubscribe(catalog) -> None:
    years = {g["key"]: g["count"] for g in catalog.stats("t", "m", CatalogFilter(), group_by="year")["groups"]}
    assert years == {"2026": 5, "2025": 1, "2024": 1}
    unsub = {g["key"]: g["unread"] for g in catalog.stats("t", "m", CatalogFilter(), group_by="unsubscribe")["groups"]}
    assert unsub == {"yes": 2, "no": 3}


def test_a_selection_is_a_snapshot_that_drops_mail_that_left(catalog) -> None:
    sel = catalog.create_selection("t", "m", CatalogFilter(domains=["shop.example"]), name="shop mailers")
    assert sel["count"] == 3 and sel["top_senders"][0] == {"from": "deals@e.shop.example", "name": "Shop", "count": 3}
    assert [r["subject"] for r in sel["rows"]] == ["Last chance", "50% off", "Old deal"]
    # New matching mail arriving later is NOT added to the snapshot...
    catalog.add_rows("t", "m", "INBOX", [_row(8, "deals@e.shop.example", "New", "2026-12-08T10:00:00+00:00")])
    assert catalog.selection("t", sel["selection_id"])["count"] == 3
    # ...and mail that left the folder (moved elsewhere) drops out.
    catalog.apply_folder_delta("t", "m", "INBOX", clear=False, removed=[2], read_changes={}, uidvalidity=None)
    page = catalog.selection("t", sel["selection_id"], offset=1, limit=1)
    assert page["count"] == 2 and [r["subject"] for r in page["rows"]] == ["Old deal"]


def test_first_use_of_a_folder_builds_in_the_background() -> None:
    class _Driver:
        def __init__(self) -> None:
            self.calls = 0

        async def scan_folder_headers(self, mailbox_id, folder, uids=None):  # type: ignore[no-untyped-def]
            self.calls += 1
            return [_row(1, "x@y.example", "hi", "2026-12-01T00:00:00+00:00")]

    class _Manager:
        driver = _Driver()

        async def get_driver(self, tenant_id, mailbox_id):  # type: ignore[no-untyped-def]
            return self.driver

    service = MailCatalogService(MailCatalog(), _Manager())

    async def scenario():
        with pytest.raises(CatalogBuilding) as building:
            await service.stats("t", "m", CatalogFilter(), group_by="sender")
        assert building.value.folders == ["INBOX"]
        await asyncio.sleep(0.05)  # the background scan finishes
        return await service.stats("t", "m", CatalogFilter(), group_by="sender")

    out = asyncio.run(scenario())
    assert out["count"] == 1 and "INBOX" in out["as_of"]


def _activate(runtime, conversation_id: str) -> set[str]:
    definition = runtime.tool_registry.get_tool("tenant_a", "skills.activate")
    executor = runtime.tool_registry._make_pydantic_ai_executor("tenant_a", conversation_id, "run_a", definition)
    with pytest.raises(ToolsetChangedError) as changed:
        asyncio.run(executor(skill_id="builtin.inbox_triage"))
    return set(changed.value.data["tools_now_available"])


def test_mail_tools_from_the_chat_after_activating_inbox_triage(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    _give_mailbox_credentials(runtime)
    conversation_id = _system_conversation(runtime)
    names = {t.name for t in asyncio.run(runtime.tool_registry.get_tools_for_conversation("tenant_a", conversation_id))}
    assert "mail.stats" not in names  # skill-gated
    assert {"mail.stats", "mail.select", "mail.selection"} <= _activate(runtime, conversation_id)

    def call(name: str, args: dict, run: str):
        outcome = asyncio.run(runtime.tool_registry.invoke_tool(conversation_id, run, name, args))
        assert outcome.result is not None, outcome
        return outcome.result.data

    first = call("mail.stats", {}, "r1")
    assert first["status"] == "building"
    # The background scan (a paged listing: the fake driver has no bulk scan) finishes
    # within the same event loop on the next call's refresh path.
    asyncio.run(runtime.mail_catalog_service.refresh("tenant_a", "mailbox_a"))
    stats = call("mail.stats", {"group_by": "domain"}, "r2")
    assert stats["count"] >= 1 and stats["groups"][0]["key"] == "example.com" and "note" in stats
    selected = call("mail.select", {"name": "client mail", "domains": ["example.com"], "preview": 1}, "r3")
    assert selected["count"] >= 1 and len(selected["rows"]) == 1
    paged = call("mail.selection", {"selection_id": selected["selection_id"]}, "r4")
    assert paged["selection_id"] == selected["selection_id"]
    missing = asyncio.run(
        runtime.tool_registry.invoke_tool(conversation_id, "r5", "mail.selection", {"selection_id": "sel_nope"})
    )
    assert missing.result is None or missing.result.data is None
