"""State-aware tool hiding (``ToolDefinition.requires`` + the bootstrap readiness probe).

A tool that logically cannot work in the current state — mailbox tools with no mailbox
connected, provider-capability tools the driver lacks, embedding tools with no embedding
model — is not offered to the agent at all.
"""

from __future__ import annotations

import asyncio

from automailic.bootstrap import invalidate_tool_readiness
from automailic.domain import AutomationMode, ConversationRecord, ConversationState, Mailbox

from tests.support_setup_runtime import seed_setup_runtime


def _system_conversation(runtime, conversation_id: str = "conv_system") -> str:
    persistence = runtime.persistence.sync_driver
    persistence.upsert_mailbox(
        Mailbox(
            id="__system__", tenant_id="tenant_a", user_id="user_a", provider="system",
            address="system@automailic.local", settings={"system_mailbox": True},
        )
    )
    persistence.upsert_conversation(
        ConversationRecord(
            id=conversation_id, tenant_id="tenant_a", mailbox_id="__system__",
            state=ConversationState.ACTIVE, automation_mode=AutomationMode.ASSISTED,
            root_message_id="seed", subject="Setup",
        )
    )
    return conversation_id


def _names(runtime, conversation_id: str) -> set[str]:
    invalidate_tool_readiness()
    return {t.name for t in asyncio.run(runtime.tool_registry.get_tools_for_conversation("tenant_a", conversation_id))}


def test_mailbox_tools_hidden_when_no_real_mailbox_exists(tmp_path) -> None:
    from tests.test_setup_tools import _system_only_runtime

    from automailic.bootstrap import bootstrap_all_tenants

    runtime, persistence = _system_only_runtime(tmp_path)
    asyncio.run(bootstrap_all_tenants(runtime))
    persistence.upsert_conversation(
        ConversationRecord(
            id="conv_system", tenant_id="tenant_a", mailbox_id="__system__",
            state=ConversationState.ACTIVE, automation_mode=AutomationMode.ASSISTED,
            root_message_id="seed", subject="Setup",
        )
    )
    names = _names(runtime, "conv_system")
    assert "email.list_folders" not in names  # nothing to list folders of
    assert "drivers.configure_mailbox" in names  # the way out is still offered


def test_mailbox_tools_visible_once_a_mailbox_is_configured(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    names = _names(runtime, _system_conversation(runtime))
    assert "email.list_folders" in names


def test_mailbox_tools_hidden_when_the_watch_died_on_auth(tmp_path) -> None:
    from automailic.ingest.contract import WATCH_STATE_KEY, WATCH_STATE_SCOPE

    runtime, _, thread_conversation = seed_setup_runtime(tmp_path, admin_mode=False)
    before = _names(runtime, thread_conversation)
    assert "email.archive" in before and "message.get_metadata" in before

    runtime.persistence.sync_driver.set_config(
        "tenant_a", WATCH_STATE_KEY,
        {"mailbox_id": "mailbox_a", "enabled": False, "cursor": None, "subscription": None,
         "last_polled_at": None, "last_error": "AuthenticationError: token expired",
         "consecutive_failures": 1, "extra": {}},
        scope_type=WATCH_STATE_SCOPE, scope_id="mailbox_a",
    )
    after = _names(runtime, thread_conversation)
    assert "email.archive" not in after and "email.list_folders" not in after
    # Stored-content tools still work without a live mailbox.
    assert "message.get_metadata" in after


def test_embedding_tools_hidden_without_an_embedding_model(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path, admin_mode=False)
    conversation_id = _system_conversation(runtime)
    # Unlock the embedding skill's gated tools, then check readiness still hides them.
    asyncio.run(runtime.setup_service.activate_skill("tenant_a", conversation_id, "builtin.connect_embedding_model", actor="test"))
    names = _names(runtime, conversation_id)
    # The configure/diagnose tools stay (they are how the state gets fixed); the tool that
    # needs a working embedder does not.
    assert "embedding.configure" in names and "embedding.healthcheck" in names
    assert "rag.reindex" not in names
