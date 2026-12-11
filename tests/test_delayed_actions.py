"""Pipeline building blocks for programs: `copy` (in both places), `later: {after, do}`
(wait, then act on that message) and `remove` (out of this folder only, never lost).

A step like
    - copy: Alerts
    - later: {after: 4h, do: [remove]}
keeps an alert in the Inbox for four hours and in Alerts for good. The waits are durable
(a SQLite table), skip messages the user already moved, and retry when the mailbox fails.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from automailic.conversation_manager import ConversationManager
from automailic.delayed_actions import MAX_ATTEMPTS, DelayedActionService, DelayedActionStore
from automailic.domain import Mailbox, RuleScope, Tenant, User
from automailic.email import RawMessage
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.program.model import ProgramError, actions_to_effects, effects_to_actions
from automailic.rules import RulesEngine

from tests.test_batch_tools import ALL_MAIL, UidPlusImap, _Async, _driver, _mailbox, _resolved

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


# --------------------------------------------------------------------------- the language


def test_copy_and_later_parse_and_render_back() -> None:
    effects = actions_to_effects([{"copy": "Alerts"}, {"later": {"after": "4h", "do": ["mark_read", "remove"]}}])
    assert effects.copy_to == ["Alerts"]
    assert effects.later == [{"after": 14400, "do": ["mark_read", "remove"]}]
    assert effects_to_actions(effects) == [{"copy": "Alerts"}, {"later": {"after": "4h", "do": ["mark_read", "remove"]}}]
    # A step may wait more than once.
    two = actions_to_effects([{"later": {"after": "30m", "do": ["mark_read"]}}, {"later": {"after": "2d", "do": ["archive"]}}])
    assert [entry["after"] for entry in two.later] == [1800, 172800]
    assert actions_to_effects([{"later": {"after": "1d", "do": [{"move": "Old"}]}}]).later[0]["do"] == [{"move": "Old"}]


@pytest.mark.parametrize(
    ("action", "fragment"),
    [
        ({"copy": ""}, "copy needs a folder"),
        ({"later": "4h"}, "later needs {after"),
        ({"later": {"after": "soon", "do": ["remove"]}}, "a wait like 30m"),
        ({"later": {"after": "10s", "do": ["remove"]}}, "between 1m and 90d"),
        ({"later": {"after": "4h", "do": []}}, "at least one action"),
        ({"later": {"after": "4h", "do": ["email.send"]}}, "later can't 'email.send'"),
        ({"later": {"after": "4h", "do": ["remove", "mark_read"]}}, "must be the last"),
        ({"later": {"after": "4h", "do": ["move"]}}, "needs a folder"),
        ({"later": {"after": "4h", "do": ["remove"], "if": "x"}}, "only 'after' and 'do'"),
    ],
)
def test_bad_pipelines_are_refused_with_the_fix(action, fragment) -> None:
    with pytest.raises(ProgramError) as error:
        actions_to_effects([action])
    assert fragment in str(error.value)


# --------------------------------------------------------------------------- the driver


class HeaderSearchImap(UidPlusImap):
    """Answers `UID SEARCH HEADER Message-ID "<id>"` like a real server."""

    def uid(self, command, *args):
        if command.upper() == "SEARCH" and len(args) == 2 and str(args[1]).startswith("HEADER Message-ID"):
            needle = str(args[1]).split(" ", 2)[2].strip('"').lower()
            hits = [e["uid"] for e in self.mailboxes[self.selected_folder] if needle in e["raw"].decode(errors="ignore").lower()]
            return "OK", [" ".join(hits).encode()]
        return super().uid(command, *args)


def _with_ids(boxes: dict) -> dict:
    """Real mail carries a Message-ID; the batch fixture's doesn't."""
    for entry in boxes["INBOX"]:
        entry["raw"] = f"Message-ID: <m{entry['uid']}@shop.example>\r\n".encode() + entry["raw"]
    return boxes


def test_copy_keeps_the_original_and_says_where_the_copy_is() -> None:
    client = UidPlusImap(_mailbox(3) | {"Alerts": []})
    driver = _driver(client)
    new_id = driver.copy_message("primary", "INBOX:1", "Alerts")
    assert new_id == "Alerts:1001"
    assert [e["uid"] for e in client.mailboxes["INBOX"]] == ["1", "2", "3"]
    assert len(client.mailboxes["Alerts"]) == 1
    assert driver.has_message("primary", "INBOX:1") and not driver.has_message("primary", "INBOX:99")


def test_remove_on_gmail_archives_so_the_labels_stay() -> None:
    client = UidPlusImap(_mailbox(3) | {"Alerts": []})
    client.capabilities = (*client.capabilities, "X-GM-EXT-1")
    driver = _driver(client)
    driver.copy_message("primary", "INBOX:1", "Alerts")
    assert driver.remove_from_folder("primary", "INBOX:1") == "archived"
    assert "1" not in {e["uid"] for e in client.mailboxes["INBOX"]}
    assert len(client.mailboxes[ALL_MAIL]) == 1 and len(client.mailboxes["Alerts"]) == 1
    assert not client.mailboxes.get("Trash")


def test_remove_elsewhere_trashes_a_copied_message_and_archives_an_uncopied_one() -> None:
    client = HeaderSearchImap(_with_ids(_mailbox(3) | {"Alerts": [], "Trash": []}))
    driver = _driver(client)
    driver._config.trash_folder = "Trash"
    driver.copy_message("primary", "INBOX:1", "Alerts")
    assert driver.remove_from_folder("primary", "INBOX:1") == "deleted"
    assert len(client.mailboxes["Trash"]) == 1 and len(client.mailboxes["Alerts"]) == 1
    # No copy anywhere: remove never loses the message, it archives it.
    assert driver.remove_from_folder("primary", "INBOX:2") == "archived"
    assert len(client.mailboxes[ALL_MAIL]) == 1


# --------------------------------------------------------------------------- the scheduler


def _scheduler(client: UidPlusImap):
    driver = _Async(_driver(client))
    manager = SimpleNamespace(get_driver=lambda t, m: _resolved(driver))
    return DelayedActionService(DelayedActionStore(), manager)


def _schedule(service, message: str, *, after=3600, actions=("remove",), signature="s1"):
    return asyncio.run(
        service.schedule("t", "primary", message, after_seconds=after, actions=list(actions), signature=signature, step="Alerts", now=NOW)
    )


def test_due_actions_run_once_in_order_and_only_when_due() -> None:
    client = UidPlusImap(_mailbox(3) | {"Alerts": [], "Trash": []})
    service = _scheduler(client)
    due = _schedule(service, "INBOX:1", actions=[{"copy": "Alerts"}, "mark_read", "remove"])
    assert due == NOW + timedelta(hours=1)
    _schedule(service, "INBOX:1", actions=[{"copy": "Alerts"}, "mark_read", "remove"])  # same step again: no duplicate
    assert len(service.store.list("t")) == 1

    assert asyncio.run(service.run_due(NOW + timedelta(minutes=59))) == []
    done = asyncio.run(service.run_due(NOW + timedelta(hours=1)))
    assert len(done) == 1 and done[0]["result"].startswith("copied to Alerts; marked read; removed from its folder")
    assert "1" not in {e["uid"] for e in client.mailboxes["INBOX"]}
    assert len(client.mailboxes["Alerts"]) == 1
    assert asyncio.run(service.run_due(NOW + timedelta(hours=2))) == []  # never twice
    assert service.store.list("t", status="done")[0]["step"] == "Alerts"


def test_a_message_the_user_already_moved_is_left_alone() -> None:
    client = UidPlusImap(_mailbox(3) | {"Alerts": []})
    service = _scheduler(client)
    _schedule(service, "INBOX:2", actions=["delete"])
    _driver(client).move_message("primary", "INBOX:2", "Alerts")  # the user filed it themselves
    done = asyncio.run(service.run_due(NOW + timedelta(hours=1)))
    assert done[0]["result"].startswith("skipped")
    assert len(client.mailboxes["Alerts"]) == 1


def test_failures_retry_with_backoff_then_give_up() -> None:
    class Broken:
        async def has_message(self, *_args):
            raise ConnectionError("mailbox offline")

    service = DelayedActionService(DelayedActionStore(), SimpleNamespace(get_driver=lambda t, m: _resolved(Broken())))
    _schedule(service, "INBOX:1")
    when = NOW + timedelta(hours=1)
    for _attempt in range(MAX_ATTEMPTS):
        assert asyncio.run(service.run_due(when + timedelta(days=1))) == []
        when += timedelta(days=1)
    failed = service.store.list("t", status="failed")
    assert len(failed) == 1 and "mailbox offline" in failed[0]["result"]


# --------------------------------------------------------------------------- on arrival

PROGRAM = """# Mailbox program

## Alerts
```yaml
when: {subject: 'security alert'}
do:
  - copy: Alerts
  - later: {after: 4h, do: [remove]}
  - set: {assistant: off}
```

## Old receipts
```yaml
when: {subject: receipt}
do:
  - move: Receipts
  - later: {after: 30d, do: [archive]}
```
"""


def _arrival(tmp_path):
    driver = SQLitePersistenceDriver(tmp_path / "c.db")
    driver.upsert_tenant(Tenant(id="t", name="T"))
    driver.upsert_user(User(id="u", tenant_id="t", email="me@example.com"))
    driver.upsert_mailbox(Mailbox(id="primary", tenant_id="t", user_id="u", provider="imap", address="me@example.com"))
    persistence = ensure_async_persistence(driver)
    rules = RulesEngine(persistence)
    asyncio.run(rules.put_program_text("t", RuleScope.mailbox("primary"), PROGRAM))
    manager = ConversationManager(persistence, rules_engine=rules)
    calls: list[tuple[str, str, str]] = []

    async def route(tenant_id, mailbox_id, provider_message_id, folder):
        calls.append(("move", provider_message_id, folder))
        return f"{folder}:77"

    async def copy(tenant_id, mailbox_id, provider_message_id, folder):
        calls.append(("copy", provider_message_id, folder))
        return f"{folder}:5"

    later = DelayedActionService(DelayedActionStore(), SimpleNamespace())
    manager.set_router(route)
    manager.set_copier(copy)
    manager.set_delayed_actions(later)
    return manager, calls, later


def _raw(uid: int, subject: str) -> RawMessage:
    return RawMessage(
        provider_message_id=f"INBOX:{uid}",
        message_id=f"m{uid}@example.com",
        raw_headers={"Message-ID": f"<m{uid}@example.com>", "From": "bank@example.com", "To": "me@example.com",
                     "Subject": subject, "Date": "Wed, 9 Dec 2026 12:00:00 +0000"},
        text_body="hello",
        folders=["INBOX"],
    )


def test_arrival_copies_now_and_queues_the_wait_against_where_the_message_is(tmp_path) -> None:
    manager, calls, later = _arrival(tmp_path)
    asyncio.run(manager.ingest_message("primary", _raw(1, "Security alert: new sign-in")))
    assert calls == [("copy", "INBOX:1", "Alerts")]  # copied, not moved
    [entry] = later.store.list("t")
    assert (entry["provider_message_id"], entry["actions"], entry["step"]) == ("INBOX:1", ["remove"], "Alerts")
    due = datetime.fromisoformat(entry["due_at"])
    assert timedelta(hours=3, minutes=59) < due - datetime.now(UTC) <= timedelta(hours=4)

    # After a move, the wait follows the message to its new id.
    asyncio.run(manager.ingest_message("primary", _raw(2, "Your receipt")))
    assert calls[-1] == ("move", "INBOX:2", "Receipts")
    receipt = [e for e in later.store.list("t") if e["step"] == "Old receipts"][0]
    assert receipt["provider_message_id"] == "Receipts:77" and receipt["actions"] == ["archive"]

    # Mail no step waits on queues nothing.
    asyncio.run(manager.ingest_message("primary", _raw(3, "Lunch?")))
    assert len(later.store.list("t")) == 2


def test_arrival_marks_before_it_moves(tmp_path) -> None:
    manager, calls, _later = _arrival(tmp_path)
    asyncio.run(
        manager._rules_engine.put_program_text(  # noqa: SLF001
            "t",
            RuleScope.mailbox("primary"),
            PROGRAM.replace("  - move: Receipts\n", "  - mark: [read, flagged]\n  - move: Receipts\n"),
        )
    )

    async def mark(tenant_id, mailbox_id, provider_message_id, flags):
        calls.append(("mark", provider_message_id, flags))

    manager.set_marker(mark)
    asyncio.run(manager.ingest_message("primary", _raw(4, "Your receipt")))
    assert calls[-2:] == [("mark", "INBOX:4", {"read": True, "starred": True}), ("move", "INBOX:4", "Receipts")]
