"""WS-A: persistence.search_messages over the SQLite corpus (US-AIS-F06/F07)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from automailic.domain import (
    AutomationMode,
    ConversationRecord,
    ConversationState,
    Mailbox,
    MessageRecord,
    Tenant,
    User,
)
from automailic.persistence import SQLitePersistenceDriver


def _now() -> datetime:
    return datetime(2026, 6, 19, 12, 0, 0, tzinfo=timezone.utc)


def make_driver(tmp_path) -> SQLitePersistenceDriver:
    return SQLitePersistenceDriver(tmp_path / "search.db")


def seed(driver: SQLitePersistenceDriver) -> None:
    driver.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    driver.upsert_tenant(Tenant(id="tenant_b", name="Tenant B"))
    driver.upsert_user(User(id="user_a", tenant_id="tenant_a", email="a@example.com"))
    driver.upsert_user(User(id="user_b", tenant_id="tenant_b", email="b@example.com"))
    for mailbox_id, tenant_id, user_id, addr in [
        ("mbox_a1", "tenant_a", "user_a", "a1@example.com"),
        ("mbox_a2", "tenant_a", "user_a", "a2@example.com"),
        ("mbox_b1", "tenant_b", "user_b", "b1@example.com"),
    ]:
        driver.upsert_mailbox(
            Mailbox(
                id=mailbox_id,
                tenant_id=tenant_id,
                user_id=user_id,
                provider="imap",
                address=addr,
            )
        )


def add_conversation(driver: SQLitePersistenceDriver, *, tenant_id: str, mailbox_id: str, conv_id: str) -> None:
    driver.upsert_conversation(
        ConversationRecord(
            id=conv_id,
            tenant_id=tenant_id,
            mailbox_id=mailbox_id,
            state=ConversationState.ACTIVE,
            automation_mode=AutomationMode.MANUAL,
            root_message_id=f"root-{conv_id}@example.com",
            subject="seed",
        )
    )


def add_message(
    driver: SQLitePersistenceDriver,
    *,
    tenant_id: str,
    mailbox_id: str,
    conv_id: str,
    message_id: str,
    subject: str,
    body: str = "",
    date: datetime | None = None,
    tags: list[str] | None = None,
    folders: list[str] | None = None,
    from_address: str = "sender@example.com",
) -> MessageRecord:
    metadata: dict = {}
    if tags is not None:
        metadata["tags"] = tags
    if folders is not None:
        metadata["folders"] = folders
    record = MessageRecord(
        tenant_id=tenant_id,
        message_id=message_id,
        conversation_id=conv_id,
        mailbox_id=mailbox_id,
        subject=subject,
        from_address=from_address,
        date=date or _now(),
        unique_body=body,
        snippet=body[:200],
        metadata=metadata,
    )
    return driver.upsert_message(record)


def test_text_substring_match_over_subject_and_body(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed(driver)
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1")
    add_message(
        driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
        message_id="m1@x", subject="Need a quote for widgets", body="please send pricing",
    )
    add_message(
        driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
        message_id="m2@x", subject="Lunch tomorrow?", body="want to grab lunch",
    )
    add_message(
        driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
        message_id="m3@x", subject="Re: order", body="estimate attached for your quote",
    )

    quote_hits = {m.message_id for m in driver.search_messages("tenant_a", text="quote")}
    assert quote_hits == {"m1@x", "m3@x"}


def test_boolean_or_and_semantics(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed(driver)
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m1@x", subject="quote", body="")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m2@x", subject="estimate", body="")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m3@x", subject="newsletter", body="")

    or_hits = {m.message_id for m in driver.search_messages("tenant_a", text="quote OR estimate")}
    assert or_hits == {"m1@x", "m2@x"}

    # AND (implicit): both terms must be present.
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m4@x", subject="urgent quote", body="")
    and_hits = {m.message_id for m in driver.search_messages("tenant_a", text="urgent quote")}
    assert and_hits == {"m4@x"}


def test_tenant_isolation(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed(driver)
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="ca")
    add_conversation(driver, tenant_id="tenant_b", mailbox_id="mbox_b1", conv_id="cb")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="ca",
                message_id="ma@x", subject="quote please", body="")
    add_message(driver, tenant_id="tenant_b", mailbox_id="mbox_b1", conv_id="cb",
                message_id="mb@x", subject="quote please", body="")

    a_hits = {m.message_id for m in driver.search_messages("tenant_a", text="quote")}
    assert a_hits == {"ma@x"}


def test_mailbox_and_conversation_filters(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed(driver)
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1")
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a2", conv_id="c2")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m1@x", subject="hello")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a2", conv_id="c2",
                message_id="m2@x", subject="hello")

    by_mbox = {m.message_id for m in driver.search_messages("tenant_a", mailbox_ids=["mbox_a1"])}
    assert by_mbox == {"m1@x"}

    by_conv = {m.message_id for m in driver.search_messages("tenant_a", conversation_ids=["c2"])}
    assert by_conv == {"m2@x"}


def test_date_range_filter(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed(driver)
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1")
    old = _now() - timedelta(days=10)
    recent = _now() - timedelta(hours=2)
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="old@x", subject="old", date=old)
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="new@x", subject="new", date=recent)

    since = _now() - timedelta(days=1)
    hits = {m.message_id for m in driver.search_messages("tenant_a", since=since)}
    assert hits == {"new@x"}

    until = _now() - timedelta(days=5)
    hits = {m.message_id for m in driver.search_messages("tenant_a", until=until)}
    assert hits == {"old@x"}


def test_tag_and_folder_any_of_filters(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed(driver)
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m1@x", subject="a", tags=["quotes", "vip"], folders=["Inbox"])
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m2@x", subject="b", tags=["newsletter"], folders=["Archive"])

    tag_hits = {m.message_id for m in driver.search_messages("tenant_a", tags=["vip"])}
    assert tag_hits == {"m1@x"}

    folder_hits = {m.message_id for m in driver.search_messages("tenant_a", folders=["Archive"])}
    assert folder_hits == {"m2@x"}


def test_limit_applies_after_filters_newest_first(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed(driver)
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1")
    for i in range(5):
        add_message(
            driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
            message_id=f"m{i}@x", subject=f"quote {i}",
            date=_now() - timedelta(days=i),
        )
    results = driver.search_messages("tenant_a", text="quote", limit=2)
    assert len(results) == 2
    # Newest first: m0 (today) then m1 (yesterday).
    assert [m.message_id for m in results] == ["m0@x", "m1@x"]


def test_empty_filters_return_all_for_tenant(tmp_path) -> None:
    driver = make_driver(tmp_path)
    seed(driver)
    add_conversation(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m1@x", subject="anything")
    add_message(driver, tenant_id="tenant_a", mailbox_id="mbox_a1", conv_id="c1",
                message_id="m2@x", subject="something")
    assert len(driver.search_messages("tenant_a")) == 2
