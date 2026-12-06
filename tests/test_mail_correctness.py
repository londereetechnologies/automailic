"""Regression tests for the 2026-12-06 mail-correctness pass (docs/reviews/2026-12-06-fanout-review.md §2).

Approval triggers are never coalesced away; one bad message can't stall a mailbox;
IMAP reads never mark mail read, prime instead of flooding, survive UIDVALIDITY changes
and serialize their single connection; Retry-After is honoured; mailbox ids resolve
inside their own tenant; pathological nesting doesn't crash rendering.
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

from automailic.conversation_manager import ConversationManager, WakeTrigger
from automailic.domain import Mailbox, QueuedTriggerRecord, Tenant, User
from automailic.email import ensure_async_email_driver
from automailic.ingest import MailWatchSupervisor, WatchStateStore
from automailic.persistence import ensure_async_persistence

from tests.test_imap_smtp_driver import make_driver, sample_message_bytes
from tests.test_mail_watch_supervisor import _FakeDriverManager, _FakeWatchDriver, _raw, _seed


# --------------------------------------------------------------------------- trigger queue


def _queued(trigger: WakeTrigger, n: int) -> QueuedTriggerRecord:
    return QueuedTriggerRecord(
        id=f"q{n}", tenant_id="t", conversation_id="c", trigger=trigger.value, event={"n": n}
    )


def test_drained_approvals_all_run_and_ambient_triggers_coalesce() -> None:
    from automailic.agent_runtime.trigger import _plan_drained_triggers

    drained = [
        _queued(WakeTrigger.NEW_EMAIL, 1),
        _queued(WakeTrigger.APPROVAL_RESOLVED, 2),
        _queued(WakeTrigger.USER_VIEW, 3),
        _queued(WakeTrigger.APPROVAL_RESOLVED, 4),
        _queued(WakeTrigger.SECURE_INPUT_PROVIDED, 5),
        _queued(WakeTrigger.USER_CHAT, 6),
    ]
    plan = _plan_drained_triggers(drained)
    assert [record.id for record in plan] == ["q2", "q4", "q5", "q6"]
    assert _plan_drained_triggers([]) == []
    assert [r.id for r in _plan_drained_triggers([_queued(WakeTrigger.USER_VIEW, 1)])] == ["q1"]


# --------------------------------------------------------------------------- poison message


class _PoisonDriver(_FakeWatchDriver):
    def __init__(self, messages, poison: str) -> None:
        super().__init__(messages)
        self.poison = poison

    def get_message(self, mailbox_id, provider_message_id):
        if provider_message_id == self.poison:
            self.get_message_calls.append(provider_message_id)
            raise ValueError("unparseable MIME")
        return super().get_message(mailbox_id, provider_message_id)


def test_a_poison_message_is_dead_lettered_and_the_mailbox_keeps_flowing(tmp_path) -> None:
    persistence = ensure_async_persistence(_seed(tmp_path))
    messages = [
        _raw("p-1", "one@example.com", "First"),
        _raw("p-bad", "bad@example.com", "Bad"),
        _raw("p-3", "three@example.com", "Third"),
    ]
    driver = _PoisonDriver(messages, poison="p-bad")
    runtime = SimpleNamespace(
        persistence=persistence,
        driver_manager=_FakeDriverManager(driver),
        conversation_manager=ConversationManager(persistence),
    )

    async def scenario() -> None:
        store = WatchStateStore(persistence)
        supervisor = MailWatchSupervisor(runtime, store, poll_interval=0.01)
        # The first rounds fail as a whole (it may be transient) and the cursor holds.
        for _ in range(2):
            with pytest.raises(ValueError):
                await supervisor._poll_once("tenant_a", "mailbox_a")
            state = await store.get_or_create("tenant_a", "mailbox_a")
            assert state.cursor is None
        # The third failure dead-letters it; the rest of the batch lands and the cursor moves.
        await supervisor._poll_once("tenant_a", "mailbox_a")
        state = await store.get("tenant_a", "mailbox_a")
        assert state is not None and state.cursor == "3"
        assert [entry["provider_message_id"] for entry in state.extra["dead_letters"]] == ["p-bad"]
        assert "unparseable MIME" in state.extra["dead_letters"][0]["error"]
        subjects = {c.subject for c in await persistence.list_conversations("tenant_a")}
        assert {"First", "Third"} <= subjects

    asyncio.run(scenario())


# --------------------------------------------------------------------------- IMAP


def _imap_with_inbox(count: int):
    driver, fake_imap, _ = make_driver({"INBOX": [], "Drafts": [], "Archive": [], "Trash": [], "Sent": []})
    for uid in range(1, count + 1):
        fake_imap.mailboxes["INBOX"].append(
            {"uid": str(uid), "raw": sample_message_bytes(f"Old {uid}", "history"), "flags": []}
        )
    return driver, fake_imap


def test_imap_reading_mail_never_marks_it_read() -> None:
    driver, fake_imap = _imap_with_inbox(1)
    provider_message_id = driver.list_messages("mailbox_1")[0].provider_message_id
    driver.get_message("mailbox_1", provider_message_id)
    assert fake_imap.mailboxes["INBOX"][0]["flags"] == []


def test_imap_first_poll_primes_instead_of_flooding_the_inbox() -> None:
    driver, fake_imap = _imap_with_inbox(5)
    primed = driver.poll_changes("mailbox_1")
    assert primed.events == [] and primed.cursor == "5"
    fake_imap.mailboxes["INBOX"].append({"uid": "6", "raw": sample_message_bytes("New", "hi"), "flags": []})
    later = driver.poll_changes("mailbox_1", since_state=primed.cursor)
    assert [event.payload["state"] for event in later.events] == ["6"]
    assert later.events[0].message_id  # read from the header-only PEEK
    assert all(r"\Seen" not in entry["flags"] for entry in fake_imap.mailboxes["INBOX"])


def test_imap_uidvalidity_change_rescans_instead_of_skipping_mail() -> None:
    driver, fake_imap = _imap_with_inbox(3)
    validity = {"value": b"100"}
    fake_imap.response = lambda code: ("OK", [validity["value"]])  # type: ignore[attr-defined]
    searches: list[str] = []
    original_uid = fake_imap.uid

    def uid(command, *args):
        if command.upper() == "SEARCH":
            searches.append(str(args[-1]))
        return original_uid(command, *args)

    fake_imap.uid = uid  # type: ignore[method-assign]

    primed = driver.poll_changes("mailbox_1")
    assert primed.cursor == "100:3"
    # Folder rebuilt: UIDs renumbered from 1 under a new UIDVALIDITY.
    validity["value"] = b"200"
    fake_imap.mailboxes["INBOX"] = [
        {"uid": "1", "raw": sample_message_bytes("Renumbered", "x"), "flags": []},
    ]
    after = driver.poll_changes("mailbox_1", since_state=primed.cursor)
    assert any(search.startswith("SINCE ") for search in searches)
    assert [event.payload["state"] for event in after.events] == ["200:1"]
    assert after.cursor == "200:1"
    # A legacy bare-UID cursor is still understood.
    assert driver.poll_changes("mailbox_1", since_state="1").cursor == "200:1"


def test_async_adapter_serializes_calls_on_a_shared_connection_driver() -> None:
    class _Driver:
        def __init__(self) -> None:
            self.serial_lock = threading.RLock()
            self.active = 0
            self.max_active = 0

        def get_capabilities(self):  # pragma: no cover - not exercised
            return None

        def is_connected(self) -> bool:  # pragma: no cover
            return True

        def get_message(self, mailbox_id, provider_message_id):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            time.sleep(0.02)
            self.active -= 1
            return provider_message_id

    sync_driver = _Driver()
    adapter = ensure_async_email_driver(sync_driver)  # type: ignore[arg-type]

    async def scenario() -> None:
        await asyncio.gather(*(adapter.get_message("m", str(i)) for i in range(6)))

    asyncio.run(scenario())
    assert sync_driver.max_active == 1


# --------------------------------------------------------------------------- Retry-After


def test_response_headers_are_case_insensitive() -> None:
    from automailic.drivers.rest import HttpResponse

    response = HttpResponse(status_code=429, headers={"retry-after": "7", "content-type": "application/json"})
    assert response.headers.get("Retry-After") == "7"
    assert "Content-Type" in response.headers


def test_retry_after_parses_seconds_and_http_dates() -> None:
    from automailic.drivers.rest import parse_retry_after

    assert parse_retry_after("12") == 12.0
    assert parse_retry_after(None) is None and parse_retry_after("soon") is None
    assert parse_retry_after("-5") == 0.0
    assert parse_retry_after("999999") == 300.0  # capped
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True)
    assert 25.0 <= parse_retry_after(future) <= 30.0
    past = format_datetime(datetime.now(timezone.utc) - timedelta(hours=1), usegmt=True)
    assert parse_retry_after(past) == 0.0


# --------------------------------------------------------------------------- tenant isolation


def test_mailbox_ids_resolve_inside_their_own_tenant(tmp_path) -> None:
    sync = _seed(tmp_path)
    sync.upsert_tenant(Tenant(id="tenant_b", name="Tenant B"))
    sync.upsert_user(User(id="user_b", tenant_id="tenant_b", email="user_b@example.com"))
    sync.upsert_mailbox(
        Mailbox(id="mailbox_a", tenant_id="tenant_b", user_id="user_b", provider="imap", address="b@example.com")
    )
    persistence = ensure_async_persistence(sync)
    manager = ConversationManager(persistence)

    async def scenario() -> None:
        result = await manager.ingest_message(
            "mailbox_a", _raw("p-1", "iso@example.com", "Tenant B mail"), tenant_id="tenant_b"
        )
        assert result.created
        assert [c.subject for c in await persistence.list_conversations("tenant_b")] == ["Tenant B mail"]
        assert await persistence.list_conversations("tenant_a") == []
        # Without a tenant, an ambiguous id is refused rather than guessed.
        with pytest.raises(ValueError, match="several tenants"):
            await manager.ingest_message("mailbox_a", _raw("p-2", "amb@example.com", "Ambiguous"))

    asyncio.run(scenario())


# --------------------------------------------------------------------------- rendering


def test_pathologically_nested_html_renders_instead_of_crashing() -> None:
    from automailic.email_rendering import to_markdown, to_markdown_keeping_images

    html = "<div>" * 3000 + "still readable" + "</div>" * 3000
    assert "still readable" in to_markdown(html)
    assert "still readable" in to_markdown_keeping_images(html)
