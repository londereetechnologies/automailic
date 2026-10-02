"""Tests for Domain 10 Lane B — Inbox plane (T-B.1, T-B.2).

Covers:
- T-B.1: apply_inbox_pass materialises folder/labels/flags from program steps.
- T-B.1: a mailbox step (later in the run) overwrites an org step's route.
- T-B.1: handed-in tags are absorbed into view labels.
- T-B.1: no rules engine → view returned unchanged.
- T-B.2: fan_out_inbox_pass fans handed-in tags to all N MailboxViews.
- T-B.2: viewer_message_class refines INBOUND → PERSONAL_INBOUND when viewer named in To/Cc.
- T-B.2: list_conversations_for_mailbox UNIONs origin + view-membership conversations.
- T-B.2: list_conversations_for_mailbox deduplicates origin/view overlap.
"""

from __future__ import annotations

import asyncio

from automailic.domain import (
    ConversationRecord,
    ConversationState,
    Mailbox,
    MailboxView,
    MessageClass,
    MessageRecord,
    RuleScope,
    Tenant,
    User,
    utc_now,
)
from automailic.conversation_manager import ConversationManager, ConversationFilters
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.rules import (
    RoutingAction,
    RoutingPolicy,
    RuleDefinition,
    RuleEffects,
    RuleMatchConditions,
    RulesEngine,
)


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_driver(tmp_path) -> SQLitePersistenceDriver:
    """Sync driver pre-seeded with one tenant + two mailboxes."""
    driver = SQLitePersistenceDriver(tmp_path / "lane_b.db")
    driver.upsert_tenant(Tenant(id="t1", name="Test Tenant"))
    driver.upsert_user(User(id="u1", tenant_id="t1", email="alice@example.com"))
    driver.upsert_user(User(id="u2", tenant_id="t1", email="bob@example.com"))
    driver.upsert_mailbox(Mailbox(id="mbx1", tenant_id="t1", user_id="u1", provider="test", address="alice@example.com"))
    driver.upsert_mailbox(Mailbox(id="mbx2", tenant_id="t1", user_id="u2", provider="test", address="bob@example.com"))
    return driver


def _make_manager(driver: SQLitePersistenceDriver, *, rules_engine: RulesEngine | None = None) -> ConversationManager:
    return ConversationManager(
        ensure_async_persistence(driver),
        rules_engine=rules_engine,
    )


def _make_engine(driver: SQLitePersistenceDriver) -> RulesEngine:
    return RulesEngine(ensure_async_persistence(driver))


def _make_message(*, tenant_id: str = "t1", mailbox_id: str = "mbx1") -> MessageRecord:
    return MessageRecord(
        tenant_id=tenant_id,
        message_id="<msg001@example.com>",
        conversation_id="conv001",
        mailbox_id=mailbox_id,
        subject="Quote request",
        from_address="vendor@acme.com",
        to=["alice@example.com"],
        cc=[],
    )


def _make_view(*, mailbox_id: str = "mbx1", folder: str | None = None, labels: list[str] | None = None) -> MailboxView:
    return MailboxView(
        tenant_id="t1",
        conversation_id="conv001",
        mailbox_id=mailbox_id,
        folder=folder,
        labels=labels or [],
    )


def _seed_conversation(driver: SQLitePersistenceDriver, conversation_id: str = "conv001") -> ConversationRecord:
    conv = ConversationRecord(
        id=conversation_id,
        tenant_id="t1",
        mailbox_id="mbx1",
        state=ConversationState.ACTIVE,
        root_message_id="<msg001@example.com>",
        subject="Quote request",
    )
    driver.upsert_conversation(conv)
    return conv


# ---------------------------------------------------------------------------
# T-B.1: apply_inbox_pass — basic materialisation
# ---------------------------------------------------------------------------


def test_apply_inbox_pass_no_rules_engine(tmp_path) -> None:
    """Without a rules engine the view is returned (persisted) unchanged."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)
    view = _make_view()
    driver.upsert_mailbox_view(view)

    manager = _make_manager(driver)
    msg = _make_message()
    updated = asyncio.run(manager.apply_inbox_pass(view, msg))

    assert updated.folder is None
    assert updated.labels == []


def test_apply_inbox_pass_materialises_folder(tmp_path) -> None:
    """An inbox rule's route.folder is written to the view."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)
    engine = _make_engine(driver)
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r1",
            tenant_id="t1",
            name="route to Quotes",
            scope=RuleScope.global_(),
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Quotes")),
        )
    ))

    view = _make_view()
    driver.upsert_mailbox_view(view)
    manager = _make_manager(driver, rules_engine=engine)
    msg = _make_message()

    updated = asyncio.run(manager.apply_inbox_pass(view, msg))

    assert updated.folder == "Quotes"
    # Persisted view should also have the folder.
    persisted = driver.get_mailbox_view("t1", "conv001", "mbx1")
    assert persisted is not None
    assert persisted.folder == "Quotes"


def test_apply_inbox_pass_materialises_labels(tmp_path) -> None:
    """An inbox rule's set_label is merged into view.labels."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)
    engine = _make_engine(driver)
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_lbl",
            tenant_id="t1",
            name="label quote",
            scope=RuleScope.global_(),
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(set_label=["needs-reply"]),
        )
    ))

    view = _make_view(labels=["existing-label"])
    driver.upsert_mailbox_view(view)
    manager = _make_manager(driver, rules_engine=engine)
    msg = _make_message()

    updated = asyncio.run(manager.apply_inbox_pass(view, msg))

    assert "needs-reply" in updated.labels
    assert "existing-label" in updated.labels


def test_apply_inbox_pass_materialises_priority_flag(tmp_path) -> None:
    """An inbox rule's set_priority is written as a priority:<value> flag."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)
    engine = _make_engine(driver)
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_prio",
            tenant_id="t1",
            name="prioritise",
            scope=RuleScope.global_(),
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(set_priority="high"),
        )
    ))

    view = _make_view()
    driver.upsert_mailbox_view(view)
    manager = _make_manager(driver, rules_engine=engine)
    msg = _make_message()

    updated = asyncio.run(manager.apply_inbox_pass(view, msg))

    assert "priority:high" in updated.flags


def test_apply_inbox_pass_handed_in_tags_absorbed(tmp_path) -> None:
    """Tags handed to the inbox pass are absorbed into view labels (no rules needed)."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)

    view = _make_view()
    driver.upsert_mailbox_view(view)
    manager = _make_manager(driver)  # no rules engine
    msg = _make_message()

    updated = asyncio.run(manager.apply_inbox_pass(view, msg, tags=["org-tag-1", "org-tag-2"]))

    assert "org-tag-1" in updated.labels
    assert "org-tag-2" in updated.labels


def test_apply_inbox_pass_handed_in_tags_drive_tag_steps(tmp_path) -> None:
    """Handed-in tags are facts for the run: a ``tag`` step reads them."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)
    engine = _make_engine(driver)
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_rfq",
            tenant_id="t1",
            name="route rfq",
            scope=RuleScope.global_(),
            match=RuleMatchConditions(tag="rfq"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Quotes")),
        )
    ))

    view = _make_view()
    driver.upsert_mailbox_view(view)
    manager = _make_manager(driver, rules_engine=engine)

    updated = asyncio.run(manager.apply_inbox_pass(view, _make_message(), tags=["rfq"]))
    assert updated.folder == "Quotes"
    assert "rfq" in updated.labels


def test_apply_inbox_pass_mailbox_step_overwrites_org_route(tmp_path) -> None:
    """The mailbox program runs after the org program, so the owner's step wins.
    A USER-scope step is filed in that user's mailbox program."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)
    engine = _make_engine(driver)
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="org_route",
            tenant_id="t1",
            name="org routes quotes",
            scope=RuleScope.global_(),
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Quotes")),
        )
    ))
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="user_remap",
            tenant_id="t1",
            name="remap quotes",
            scope=RuleScope.user("u1"),
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="MyQuotes")),
        )
    ))
    manager = _make_manager(driver, rules_engine=engine)
    msg = _make_message()

    # Alice's view (mbx1, owned by u1): her mailbox step overwrites the org route.
    alice = _make_view()
    driver.upsert_mailbox_view(alice)
    assert asyncio.run(manager.apply_inbox_pass(alice, msg)).folder == "MyQuotes"

    # Bob's view (mbx2): only the org program applies.
    bob = _make_view(mailbox_id="mbx2")
    driver.upsert_mailbox_view(bob)
    assert asyncio.run(manager.apply_inbox_pass(bob, msg)).folder == "Quotes"


def test_apply_inbox_pass_shared_mailbox_no_user(tmp_path) -> None:
    """A shared mailbox (user_id=__shared__) triggers inbox pass without a user context."""
    from automailic.domain import SHARED_MAILBOX_OWNER_ID, User
    driver = _make_driver(tmp_path)
    # The shared-mailbox sentinel owner needs a backing user row (upsert_mailbox
    # enforces the user FK); register_shared_mailbox provisions this in production.
    driver.upsert_user(User(id=SHARED_MAILBOX_OWNER_ID, tenant_id="t1", email="shared@example.com"))
    driver.upsert_mailbox(Mailbox(
        id="mbx_shared", tenant_id="t1", user_id=SHARED_MAILBOX_OWNER_ID, provider="test", address="sales@example.com"
    ))
    _seed_conversation(driver)
    engine = _make_engine(driver)
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="global_route",
            tenant_id="t1",
            name="route all quotes",
            scope=RuleScope.global_(),
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="SalesQuotes")),
        )
    ))

    view = MailboxView(tenant_id="t1", conversation_id="conv001", mailbox_id="mbx_shared")
    driver.upsert_mailbox_view(view)
    manager = _make_manager(driver, rules_engine=engine)
    msg = _make_message()

    updated = asyncio.run(manager.apply_inbox_pass(view, msg))

    assert updated.folder == "SalesQuotes"


# ---------------------------------------------------------------------------
# T-B.2: fan_out_inbox_pass
# ---------------------------------------------------------------------------


def test_fan_out_inbox_pass_updates_all_views(tmp_path) -> None:
    """fan_out_inbox_pass runs apply_inbox_pass on every view for the conversation."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)
    engine = _make_engine(driver)
    asyncio.run(engine.create_rule(
        RuleDefinition(
            id="r_route",
            tenant_id="t1",
            name="route",
            scope=RuleScope.global_(),
            match=RuleMatchConditions(subject="quote"),
            effects=RuleEffects(route=RoutingPolicy(action=RoutingAction.MOVE_TO_FOLDER, folder="Quotes")),
        )
    ))

    view1 = MailboxView(tenant_id="t1", conversation_id="conv001", mailbox_id="mbx1")
    view2 = MailboxView(tenant_id="t1", conversation_id="conv001", mailbox_id="mbx2")
    driver.upsert_mailbox_view(view1)
    driver.upsert_mailbox_view(view2)

    manager = _make_manager(driver, rules_engine=engine)
    msg = _make_message()

    updated_views = asyncio.run(manager.fan_out_inbox_pass("t1", "conv001", msg, tags=["orch-tag"]))

    assert len(updated_views) == 2
    for v in updated_views:
        assert v.folder == "Quotes"
        assert "orch-tag" in v.labels


def test_fan_out_inbox_pass_empty_when_no_views(tmp_path) -> None:
    """fan_out_inbox_pass returns [] when no views exist."""
    driver = _make_driver(tmp_path)
    _seed_conversation(driver)

    manager = _make_manager(driver)
    msg = _make_message()

    updated = asyncio.run(manager.fan_out_inbox_pass("t1", "conv001", msg))
    assert updated == []


# ---------------------------------------------------------------------------
# T-B.2: viewer_message_class — PERSONAL_INBOUND refinement
# ---------------------------------------------------------------------------


def _inbound_metadata() -> dict:
    """Metadata dict as produced by apply_metadata_classifier for an INBOUND message."""
    from automailic.identity import METADATA_CLASSIFIER_VERSION
    return {
        "classifiers_run": [METADATA_CLASSIFIER_VERSION],
        "message_class_tags": ["inbound"],
    }


def _class_metadata(mc: MessageClass) -> dict:
    """Metadata dict for any MessageClass."""
    from automailic.identity import METADATA_CLASSIFIER_VERSION
    return {
        "classifiers_run": [METADATA_CLASSIFIER_VERSION],
        "message_class_tags": [mc.value],
    }


def test_viewer_message_class_personal_inbound(tmp_path) -> None:
    """INBOUND message addressed to the viewer → PERSONAL_INBOUND."""
    driver = _make_driver(tmp_path)
    # alice@example.com is the mailbox address for mbx1.
    # The message is addressed to alice@example.com → she's a named recipient.
    msg = MessageRecord(
        tenant_id="t1",
        message_id="<m2>",
        conversation_id="conv002",
        mailbox_id="mbx1",
        subject="Hello",
        from_address="external@vendor.com",
        to=["alice@example.com"],
        cc=[],
        metadata=_inbound_metadata(),
    )
    manager = _make_manager(driver)
    cls = asyncio.run(manager.viewer_message_class(msg, "mbx1"))
    assert cls == MessageClass.PERSONAL_INBOUND


def test_viewer_message_class_inbound_not_named(tmp_path) -> None:
    """INBOUND message NOT addressed to the viewer → still INBOUND (not personal)."""
    driver = _make_driver(tmp_path)
    msg = MessageRecord(
        tenant_id="t1",
        message_id="<m3>",
        conversation_id="conv003",
        mailbox_id="mbx1",
        subject="Hello",
        from_address="external@vendor.com",
        to=["someone-else@example.com"],
        cc=[],
        # Viewer mbx2 = bob@example.com, not in To/Cc.
        metadata=_inbound_metadata(),
    )
    manager = _make_manager(driver)
    cls = asyncio.run(manager.viewer_message_class(msg, "mbx2"))
    assert cls == MessageClass.INBOUND


def test_viewer_message_class_non_inbound_unchanged(tmp_path) -> None:
    """INTERNAL/OUTBOUND/SYSTEM classes are not refined to PERSONAL_INBOUND."""
    driver = _make_driver(tmp_path)
    for mc in (MessageClass.INTERNAL, MessageClass.OUTBOUND, MessageClass.SYSTEM):
        msg = MessageRecord(
            tenant_id="t1",
            message_id="<m-internal>",
            conversation_id="conv-internal",
            mailbox_id="mbx1",
            subject="Internal note",
            from_address="alice@example.com",
            to=["alice@example.com"],
            cc=[],
            metadata=_class_metadata(mc),
        )
        manager = _make_manager(driver)
        cls = asyncio.run(manager.viewer_message_class(msg, "mbx1"))
        assert cls == mc, f"Expected {mc} to remain {mc}, got {cls}"


def test_viewer_message_class_in_cc(tmp_path) -> None:
    """Viewer in Cc also counts as PERSONAL_INBOUND."""
    driver = _make_driver(tmp_path)
    msg = MessageRecord(
        tenant_id="t1",
        message_id="<m4>",
        conversation_id="conv004",
        mailbox_id="mbx1",
        subject="FYI",
        from_address="external@vendor.com",
        to=["team@example.com"],
        cc=["alice@example.com"],
        metadata=_inbound_metadata(),
    )
    manager = _make_manager(driver)
    cls = asyncio.run(manager.viewer_message_class(msg, "mbx1"))
    assert cls == MessageClass.PERSONAL_INBOUND


def test_viewer_message_class_no_cache(tmp_path) -> None:
    """When no cached class exists (no classifier run), returns INBOUND as default."""
    driver = _make_driver(tmp_path)
    msg = MessageRecord(
        tenant_id="t1",
        message_id="<m-nocache>",
        conversation_id="conv-nocache",
        mailbox_id="mbx1",
        subject="No cache",
        from_address="external@vendor.com",
        to=["alice@example.com"],
        cc=[],
        metadata={},  # no classifier has run
    )
    manager = _make_manager(driver)
    cls = asyncio.run(manager.viewer_message_class(msg, "mbx1"))
    # Without a cached class, we cannot determine PERSONAL_INBOUND.
    assert cls == MessageClass.INBOUND


# ---------------------------------------------------------------------------
# T-B.2: list_conversations_for_mailbox — view-based listing
# ---------------------------------------------------------------------------


def test_list_conversations_for_mailbox_origin_only(tmp_path) -> None:
    """Without extra views, returns the same conversations as origin mailbox."""
    driver = _make_driver(tmp_path)
    conv = _seed_conversation(driver)
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id=conv.id, mailbox_id="mbx1"))

    manager = _make_manager(driver)
    results = asyncio.run(manager.list_conversations_for_mailbox("t1", "mbx1"))

    assert len(results) == 1
    assert results[0].id == conv.id


def test_list_conversations_for_mailbox_includes_view_membership(tmp_path) -> None:
    """A DL fan-out recipient sees the conversation even if they aren't the origin mailbox."""
    driver = _make_driver(tmp_path)
    # Conversation's origin is mbx1 (alice), but mbx2 (bob) also got a view.
    conv = _seed_conversation(driver)
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id=conv.id, mailbox_id="mbx1"))
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id=conv.id, mailbox_id="mbx2"))

    manager = _make_manager(driver)
    results_bob = asyncio.run(manager.list_conversations_for_mailbox("t1", "mbx2"))

    assert any(r.id == conv.id for r in results_bob)


def test_list_conversations_for_mailbox_no_duplicates(tmp_path) -> None:
    """A conversation that is both origin and view-member appears only once."""
    driver = _make_driver(tmp_path)
    conv = _seed_conversation(driver)
    # mbx1 is both the origin mailbox AND has a view.
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id=conv.id, mailbox_id="mbx1"))

    manager = _make_manager(driver)
    results = asyncio.run(manager.list_conversations_for_mailbox("t1", "mbx1"))

    conv_ids = [r.id for r in results]
    assert conv_ids.count(conv.id) == 1


def test_list_conversations_for_mailbox_multiple_conversations(tmp_path) -> None:
    """Multiple conversations, some origin, some view-only, all appear once."""
    driver = _make_driver(tmp_path)

    # conv1: origin = mbx1
    conv1 = ConversationRecord(
        id="conv001", tenant_id="t1", mailbox_id="mbx1",
        state=ConversationState.ACTIVE, root_message_id="<r1>", subject="C1",
    )
    driver.upsert_conversation(conv1)
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id="conv001", mailbox_id="mbx1"))

    # conv2: origin = mbx2, but mbx1 has a view (DL fan-out)
    conv2 = ConversationRecord(
        id="conv002", tenant_id="t1", mailbox_id="mbx2",
        state=ConversationState.ACTIVE, root_message_id="<r2>", subject="C2",
    )
    driver.upsert_conversation(conv2)
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id="conv002", mailbox_id="mbx2"))
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id="conv002", mailbox_id="mbx1"))

    manager = _make_manager(driver)
    results = asyncio.run(manager.list_conversations_for_mailbox("t1", "mbx1"))

    result_ids = {r.id for r in results}
    assert "conv001" in result_ids
    assert "conv002" in result_ids
    assert len(results) == 2


def test_list_conversations_for_mailbox_respects_limit(tmp_path) -> None:
    """limit filter is applied to the UNION result."""
    driver = _make_driver(tmp_path)

    for i in range(5):
        conv = ConversationRecord(
            id=f"conv{i:03d}", tenant_id="t1", mailbox_id="mbx2",
            state=ConversationState.ACTIVE, root_message_id=f"<r{i}>", subject=f"Subject {i}",
        )
        driver.upsert_conversation(conv)
        driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id=f"conv{i:03d}", mailbox_id="mbx1"))

    manager = _make_manager(driver)
    results = asyncio.run(
        manager.list_conversations_for_mailbox("t1", "mbx1", ConversationFilters(limit=3))
    )
    assert len(results) <= 3


def test_list_conversations_for_mailbox_filters_state(tmp_path) -> None:
    """State filter works for view-membership conversations."""
    driver = _make_driver(tmp_path)

    active = ConversationRecord(
        id="active", tenant_id="t1", mailbox_id="mbx2",
        state=ConversationState.ACTIVE, root_message_id="<ra>", subject="Active",
    )
    paused = ConversationRecord(
        id="paused", tenant_id="t1", mailbox_id="mbx2",
        state=ConversationState.PAUSED, root_message_id="<rp>", subject="Paused",
        paused_at=utc_now(),
    )
    driver.upsert_conversation(active)
    driver.upsert_conversation(paused)
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id="active", mailbox_id="mbx1"))
    driver.upsert_mailbox_view(MailboxView(tenant_id="t1", conversation_id="paused", mailbox_id="mbx1"))

    manager = _make_manager(driver)
    results = asyncio.run(
        manager.list_conversations_for_mailbox("t1", "mbx1", ConversationFilters(state=ConversationState.ACTIVE))
    )
    result_ids = {r.id for r in results}
    assert "active" in result_ids
    assert "paused" not in result_ids
