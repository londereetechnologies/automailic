"""Shared fixtures for the Claude Code bridge tests."""

from __future__ import annotations

import asyncio
from typing import Any

from automailic.agent_runtime import AgentModelResponse
from automailic.authz import stub_owner_roles
from automailic.bootstrap import bootstrap_tenant, build_encrypting_persistence, build_runtime_services
from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox, Tenant, User
from automailic.drivers.manager import PersistedMailboxDriverManager
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence

from tests.support_setup_runtime import FakeSetupDriver, make_raw_message

TENANT = "tenant_a"
USER = "user_a"


class RecordingRunner:
    """A model runner that records every assembled prompt and answers with fixed text."""

    def __init__(self, text: str = "Noted — the itinerary is ready.") -> None:
        self.text = text
        self.assemblies: list[Any] = []

    async def run(self, assembly, *, conversation, run_id, tool_definitions, model_override=None, force_tool=None):
        del conversation, run_id, tool_definitions, model_override, force_tool
        self.assemblies.append(assembly)
        return AgentModelResponse(text=self.text, model_name="recording")


def seed_bridge_runtime(tmp_path, *, model_runner: Any | None = None, extra_tenant: bool = False):
    """tenant_a / user_a (owner) / mailbox_a (fake driver) + __system__, one ingested thread.

    Returns ``(runtime, fake_driver, conversation_id)``.
    """
    persistence = SQLitePersistenceDriver(tmp_path / "bridge.db")
    persistence.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    persistence.upsert_user(User(id=USER, tenant_id=TENANT, email="ops@example.com", roles=stub_owner_roles()))
    persistence.set_config(TENANT, "automation.default_mode", "automated")
    persistence.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id=TENANT,
            user_id=USER,
            provider="fake",
            address="ops@example.com",
            connection_config_ref="email.connection.mailbox_a",
        )
    )
    persistence.set_config(
        TENANT,
        "email.connection.mailbox_a",
        {
            "provider": "fake",
            "driver_config": {"mailbox_id": "mailbox_a", "email_address": "ops@example.com"},
            "credentials": {"kind": "password", "values": {"username": "ops@example.com", "password": "secret"}},
        },
    )
    persistence.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id=TENANT,
            user_id=USER,
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    if extra_tenant:
        persistence.upsert_tenant(Tenant(id="tenant_b", name="Tenant B"))
        persistence.upsert_user(User(id="user_b", tenant_id="tenant_b", email="b@example.com"))
        persistence.upsert_mailbox(
            Mailbox(id="mailbox_b", tenant_id="tenant_b", user_id="user_b", provider="fake", address="b@example.com")
        )
    persistence = build_encrypting_persistence(persistence)
    manager = ConversationManager(ensure_async_persistence(persistence))
    result = asyncio.run(manager.ingest_message("mailbox_a", make_raw_message()))
    fake_driver = FakeSetupDriver()
    fake_driver.messages["provider-msg-1"] = make_raw_message()
    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence,
            provider_builders={"fake": lambda mailbox, connection, credential_provider: fake_driver},
        ),
        model_runner=model_runner,
    )
    asyncio.run(bootstrap_tenant(runtime, TENANT))
    if extra_tenant:
        asyncio.run(bootstrap_tenant(runtime, "tenant_b"))
    # The conversation must be ACTIVE for wakes (ingest may leave it CREATED under some policies).
    conversation = asyncio.run(runtime.persistence.get_conversation(TENANT, result.conversation_id))
    if conversation.state != "active":
        from automailic.domain import ConversationState

        asyncio.run(runtime.persistence.upsert_conversation(conversation.model_copy(update={"state": ConversationState.ACTIVE})))
    runtime.bridge.server_url = "http://testserver"
    return runtime, fake_driver, result.conversation_id


def register_app(runtime, *, scopes: list[str] | None = None, name: str = "Claude Code", spawn: Any = None):
    return asyncio.run(
        runtime.bridge.apps.register(TENANT, name=name, created_by=USER, scopes=scopes, spawn=spawn)
    )


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def mail_attachment_ref(runtime, conversation_id: str) -> str:
    """The VFS ref of the seeded email's ``expenses.csv`` attachment."""

    async def find() -> str:
        for directory in await runtime.vfs.list_dir(TENANT, conversation_id, "/mail"):
            for node in await runtime.vfs.list_dir(TENANT, conversation_id, directory.path):
                if node.filename == "expenses.csv":
                    return node.path
        raise AssertionError("seeded attachment not found")

    return asyncio.run(find())
