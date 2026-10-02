"""Tests for the metadata message-class classifier (Domain 10, T-A.1).

Covers:
- classify_message_class decision tree
- apply_metadata_classifier caching / idempotency
- cached_message_class helper
- orchestration mode wiring in ConversationManager.ingest_message
"""

from __future__ import annotations

import asyncio

import pytest

from automailic.domain import MessageClass, OrchestrationMode, Tenant, User, Mailbox
from automailic.identity import (
    METADATA_CLASSIFIER_VERSION,
    apply_metadata_classifier,
    cached_message_class,
    classify_message_class,
)
from automailic.conversation_manager import ConversationManager
from automailic.email import RawMessage
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_OWNED = frozenset(["example.com", "acme.org"])


def _classify(
    *,
    from_address: str,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    headers: dict | None = None,
    owned: frozenset[str] = _OWNED,
    dl_addresses: frozenset[str] | None = None,
    in_reply_to: str | None = None,
    sent_message_ids: frozenset[str] | None = None,
) -> MessageClass:
    return classify_message_class(
        from_address=from_address,
        to=to or [],
        cc=cc or [],
        headers=headers or {},
        owned_domains=owned,
        dl_addresses=dl_addresses,
        in_reply_to=in_reply_to,
        sent_message_ids=sent_message_ids,
    )


# ---------------------------------------------------------------------------
# classify_message_class — basic decision tree
# ---------------------------------------------------------------------------


def test_inbound_external_sender() -> None:
    mc = _classify(
        from_address="customer@external.com",
        to=["sales@example.com"],
    )
    assert mc == MessageClass.INBOUND


def test_outbound_owned_sender_external_recipient() -> None:
    mc = _classify(
        from_address="rep@example.com",
        to=["customer@external.com"],
    )
    assert mc == MessageClass.OUTBOUND


def test_internal_all_owned() -> None:
    mc = _classify(
        from_address="alice@example.com",
        to=["bob@acme.org"],
    )
    assert mc == MessageClass.INTERNAL


def test_internal_no_recipients_defaults_internal() -> None:
    # No explicit To/CC — sender is owned, all-recipients condition trivially true.
    mc = _classify(from_address="alice@example.com", to=[], cc=[])
    assert mc == MessageClass.INTERNAL


def test_outbound_mixed_recipients() -> None:
    # Owned sender + one owned + one external recipient → OUTBOUND (has external).
    mc = _classify(
        from_address="alice@example.com",
        to=["bob@acme.org", "customer@external.com"],
    )
    assert mc == MessageClass.OUTBOUND


def test_system_auto_submitted_header() -> None:
    mc = _classify(
        from_address="server@example.com",
        to=["user@example.com"],
        headers={"Auto-Submitted": "auto-generated"},
    )
    assert mc == MessageClass.SYSTEM


def test_system_auto_submitted_no_is_not_system() -> None:
    # "Auto-Submitted: no" means a human sent it.
    mc = _classify(
        from_address="customer@external.com",
        to=["sales@example.com"],
        headers={"Auto-Submitted": "no"},
    )
    assert mc == MessageClass.INBOUND


def test_internal_bulk_sender_is_system() -> None:
    # An internal automated/bulk sender to internal recipients → SYSTEM.
    mc = _classify(
        from_address="newsletter@example.com",
        to=["alice@example.com"],
        headers={"Precedence": "bulk"},
    )
    assert mc == MessageClass.SYSTEM


def test_external_bulk_sender_is_inbound() -> None:
    # An EXTERNAL automated/bulk sender is still INBOUND — suppression is a rules
    # decision (user blacklist), not classification. SYSTEM means *internal*.
    mc = _classify(
        from_address="newsletter@external.com",
        to=["alice@example.com"],
        headers={"Precedence": "bulk"},
    )
    assert mc == MessageClass.INBOUND


def test_internal_noreply_address_is_system() -> None:
    mc = _classify(
        from_address="noreply@example.com",
        to=["alice@example.com"],
    )
    assert mc == MessageClass.SYSTEM


def test_internal_service_account_external_recipient_is_system_outbound() -> None:
    mc = _classify(
        from_address="noreply@example.com",
        to=["customer@external.com"],
    )
    assert mc == MessageClass.SYSTEM_OUTBOUND


def test_external_noreply_address_is_inbound() -> None:
    # External service notification (e.g. github) is INBOUND, not SYSTEM.
    mc = _classify(
        from_address="notifications@github.com",
        to=["alice@example.com"],
    )
    assert mc == MessageClass.INBOUND


def test_system_inbound_auto_reply_to_our_sent() -> None:
    # An automated reply (noreply sender) echoing one of OUR sent messages → SYSTEM_INBOUND.
    sent_ids = frozenset(["abc123@example.com"])
    mc = _classify(
        from_address="noreply@external.com",
        to=["alice@example.com"],
        in_reply_to="<abc123@example.com>",
        sent_message_ids=sent_ids,
    )
    assert mc == MessageClass.SYSTEM_INBOUND


def test_system_inbound_not_triggered_without_sent_match() -> None:
    # auto-reply sender but In-Reply-To is not one of our sent messages, external →
    # INBOUND (not our echo; SYSTEM requires an internal sender).
    mc = _classify(
        from_address="noreply@external.com",
        to=["alice@example.com"],
        in_reply_to="<unknown@external.com>",
        sent_message_ids=frozenset(["abc123@example.com"]),
    )
    assert mc == MessageClass.INBOUND


# ---------------------------------------------------------------------------
# apply_metadata_classifier — caching
# ---------------------------------------------------------------------------


def test_apply_stores_class_in_metadata() -> None:
    mc, meta = apply_metadata_classifier(
        from_address="customer@external.com",
        to=["sales@example.com"],
        cc=[],
        headers={},
        owned_domains=_OWNED,
        existing_metadata={},
    )
    assert mc == MessageClass.INBOUND
    assert METADATA_CLASSIFIER_VERSION in meta["classifiers_run"]
    assert meta["message_class_tags"] == ["inbound"]


def test_apply_is_idempotent_on_cached_metadata() -> None:
    _, meta_first = apply_metadata_classifier(
        from_address="customer@external.com",
        to=["sales@example.com"],
        cc=[],
        headers={},
        owned_domains=_OWNED,
        existing_metadata={},
    )
    # Second call with the already-updated metadata — should return same class,
    # same metadata dict object (unchanged).
    mc2, meta_second = apply_metadata_classifier(
        from_address="customer@external.com",
        to=["sales@example.com"],
        cc=[],
        headers={},
        owned_domains=_OWNED,
        existing_metadata=meta_first,
    )
    assert mc2 == MessageClass.INBOUND
    assert meta_second is meta_first  # object identity — not re-computed


def test_cached_message_class_returns_none_when_not_run() -> None:
    assert cached_message_class({}) is None
    assert cached_message_class({"classifiers_run": []}) is None


def test_cached_message_class_extracts_stored_value() -> None:
    _, meta = apply_metadata_classifier(
        from_address="rep@example.com",
        to=["customer@external.com"],
        cc=[],
        headers={},
        owned_domains=_OWNED,
        existing_metadata={},
    )
    assert cached_message_class(meta) == MessageClass.OUTBOUND


def test_apply_preserves_existing_metadata_keys() -> None:
    _, meta = apply_metadata_classifier(
        from_address="customer@external.com",
        to=["sales@example.com"],
        cc=[],
        headers={},
        owned_domains=_OWNED,
        existing_metadata={"existing_key": "existing_value"},
    )
    assert meta["existing_key"] == "existing_value"


def test_apply_extends_existing_classifiers_run() -> None:
    initial_meta = {"classifiers_run": ["some_other_v1"]}
    _, meta = apply_metadata_classifier(
        from_address="customer@external.com",
        to=["sales@example.com"],
        cc=[],
        headers={},
        owned_domains=_OWNED,
        existing_metadata=initial_meta,
    )
    assert "some_other_v1" in meta["classifiers_run"]
    assert METADATA_CLASSIFIER_VERSION in meta["classifiers_run"]


# ---------------------------------------------------------------------------
# Orchestration mode wiring via ConversationManager.ingest_message
# ---------------------------------------------------------------------------


def _make_driver_with_mailbox(tmp_path) -> SQLitePersistenceDriver:
    driver = SQLitePersistenceDriver(tmp_path / "test.db")
    driver.upsert_tenant(Tenant(id="t1", name="Tenant 1"))
    driver.upsert_user(User(id="u1", tenant_id="t1", email="alice@example.com"))
    driver.upsert_mailbox(
        Mailbox(
            id="mbx1",
            tenant_id="t1",
            user_id="u1",
            provider="imap",
            address="alice@example.com",
        )
    )
    return driver


def _raw_inbound(from_addr: str = "customer@external.com", to: str = "alice@example.com") -> RawMessage:
    msg_id = f"<msg-{from_addr.replace('@', '_').replace('.', '_')}@test>"
    return RawMessage(
        message_id=msg_id.strip("<>"),
        provider_message_id="prov-001",
        raw_headers={
            "Message-ID": msg_id,
            "From": from_addr,
            "To": to,
            "Subject": "Test subject",
        },
        text_body="Hello from external",
    )


def test_ingest_wires_orchestration_mode_inbox_only(tmp_path) -> None:
    """An INBOUND message with org orchestration OFF → INBOX_ONLY mode."""
    driver = _make_driver_with_mailbox(tmp_path)
    # No org_orchestration_enabled config → default False.
    manager = ConversationManager(ensure_async_persistence(driver))

    raw = _raw_inbound()
    result = asyncio.run(manager.ingest_message("mbx1", raw))
    assert result.created

    conversation = driver.get_conversation("t1", result.conversation_id)
    assert conversation.orchestration_mode == OrchestrationMode.INBOX_ONLY


def test_ingest_wires_orchestration_mode_org_shared(tmp_path) -> None:
    """An INBOUND message with org orchestration ON → ORG_SHARED mode."""
    driver = _make_driver_with_mailbox(tmp_path)
    driver.set_config("t1", "org_orchestration_enabled", True)
    # Also set owned_domains so the classifier can see alice@example.com is owned.
    driver.set_config("t1", "owned_domains", ["example.com"])
    manager = ConversationManager(ensure_async_persistence(driver))

    raw = _raw_inbound()
    result = asyncio.run(manager.ingest_message("mbx1", raw))
    assert result.created

    conversation = driver.get_conversation("t1", result.conversation_id)
    assert conversation.orchestration_mode == OrchestrationMode.ORG_SHARED


def test_ingest_classifies_internal_as_inbox_only(tmp_path) -> None:
    """An INTERNAL message never promotes to ORG_SHARED, even when org enabled."""
    driver = _make_driver_with_mailbox(tmp_path)
    driver.set_config("t1", "org_orchestration_enabled", True)
    driver.set_config("t1", "owned_domains", ["example.com"])
    manager = ConversationManager(ensure_async_persistence(driver))

    # Both sender and recipient are @example.com → INTERNAL.
    raw = _raw_inbound(from_addr="bob@example.com", to="alice@example.com")
    result = asyncio.run(manager.ingest_message("mbx1", raw))
    assert result.created

    conversation = driver.get_conversation("t1", result.conversation_id)
    # INTERNAL does not promote to ORG_SHARED.
    assert conversation.orchestration_mode == OrchestrationMode.INBOX_ONLY


def test_ingest_caches_message_class_in_metadata(tmp_path) -> None:
    """The metadata classifier result is persisted in message.metadata."""
    driver = _make_driver_with_mailbox(tmp_path)
    driver.set_config("t1", "owned_domains", ["example.com"])
    manager = ConversationManager(ensure_async_persistence(driver))

    raw = _raw_inbound()
    result = asyncio.run(manager.ingest_message("mbx1", raw))

    from automailic.identity import normalize_message_id
    threading_msg_id = normalize_message_id(raw.raw_headers["Message-ID"])
    message = driver.get_message("t1", threading_msg_id)
    assert METADATA_CLASSIFIER_VERSION in message.metadata.get("classifiers_run", [])
    assert message.metadata.get("message_class_tags") == ["inbound"]


def test_orchestration_mode_sticky_across_messages(tmp_path) -> None:
    """Once ORG_SHARED, a subsequent INTERNAL message does not demote it."""
    driver = _make_driver_with_mailbox(tmp_path)
    driver.set_config("t1", "org_orchestration_enabled", True)
    driver.set_config("t1", "owned_domains", ["example.com"])

    # Also need a second unique mailbox to avoid DL fan-out detection; for this test
    # we just send two distinct messages with different Message-IDs.
    manager = ConversationManager(ensure_async_persistence(driver))

    # First: inbound from external → promotes to ORG_SHARED.
    raw1 = RawMessage(
        message_id="msg001@test",
        provider_message_id="prov-001",
        raw_headers={
            "Message-ID": "<msg001@test>",
            "From": "customer@external.com",
            "To": "alice@example.com",
            "Subject": "Quote request",
        },
        text_body="Please quote me.",
    )
    result1 = asyncio.run(manager.ingest_message("mbx1", raw1))
    conv_id = result1.conversation_id

    # Second: internal reply on the same thread.
    raw2 = RawMessage(
        message_id="msg002@test",
        provider_message_id="prov-002",
        raw_headers={
            "Message-ID": "<msg002@test>",
            "In-Reply-To": "<msg001@test>",
            "From": "bob@example.com",
            "To": "alice@example.com",
            "Subject": "Re: Quote request",
        },
        text_body="Internal reply.",
    )
    asyncio.run(manager.ingest_message("mbx1", raw2))

    conversation = driver.get_conversation("t1", conv_id)
    # ORG_SHARED must be sticky — the INTERNAL reply must not demote it.
    assert conversation.orchestration_mode == OrchestrationMode.ORG_SHARED
