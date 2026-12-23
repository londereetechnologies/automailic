"""Moving a workspace between deployments (docs/migration.md).

A migration bundle carries everything the next deployment needs — content, every config scope,
credentials (re-encrypted under the target's own root), and each mailbox's mail-watch cursor —
so the target resumes the provider feed exactly where the source stopped. A handoff marker stops
the source from processing mail, so the two never both act on a message.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from automailic.conversation_manager import ConversationManager
from automailic.delayed_actions import DelayedActionService, DelayedActionStore
from automailic.domain import FileRecord, Mailbox, Tenant, User
from automailic.email import (
    DriverCapabilities,
    EmailDriver,
    EmailWatchEvent,
    MailPollResult,
    RawMessage,
    SubscriptionHandle,
    ensure_async_email_driver,
)
from automailic.ingest import MailWatchSupervisor, WatchState, WatchStateStore
from automailic.ingest.contract import HANDOFF_CONFIG_KEY, get_handoff
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.security import InMemoryKeyProvider, SecretVault
from automailic.security.backup import BackupService, decrypt_portable
from automailic.security.encrypting_persistence import EncryptingPersistenceDriver
from automailic.security.vault import is_envelope

PASSPHRASE = "correct horse battery staple"
CREDS_KEY = "email.credentials.mbx"


def _raw(provider_id: str, subject: str) -> RawMessage:
    return RawMessage(
        provider_message_id=provider_id,
        message_id=f"{provider_id}@example.com",
        raw_headers={
            "Message-ID": f"<{provider_id}@example.com>",
            "From": "Alice <alice@example.com>",
            "To": "Ops <ops@example.com>",
            "Subject": subject,
            "Date": "Sat, 31 May 2026 12:00:00 +0000",
        },
        text_body=f"Body for {subject}",
    )


class _ProviderMailbox(EmailDriver):
    """One provider mailbox both deployments talk to; the cursor is an index into it."""

    def __init__(self) -> None:
        self.messages: list[RawMessage] = []
        self.fetched: list[str] = []

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(watch_mode="poll")

    def poll_changes(self, mailbox_id: str, since_state: str | None = None) -> MailPollResult:
        start = int(since_state or 0)
        events = [
            EmailWatchEvent(event_type="email.received", mailbox_id=mailbox_id, provider_message_id=m.provider_message_id)
            for m in self.messages[start:]
        ]
        return MailPollResult(events=events, cursor=str(len(self.messages)), fully_drained=True)

    def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        self.fetched.append(provider_message_id)
        return next(m for m in self.messages if m.provider_message_id == provider_message_id)

    def get_attachment(self, mailbox_id, provider_message_id, attachment_id) -> bytes:  # pragma: no cover
        return b""


class _Drivers:
    def __init__(self, driver: _ProviderMailbox) -> None:
        self._driver = ensure_async_email_driver(driver)

    async def get_driver(self, tenant_id: str, mailbox_id: str, **_):
        return self._driver


def _deployment(tmp_path, name: str, tenant_id: str, *, with_mailbox: bool = True):
    """A deployment: its own database and its own encryption root."""
    raw = SQLitePersistenceDriver(tmp_path / f"{name}.db")
    raw.upsert_tenant(Tenant(id=tenant_id, name=tenant_id))
    if with_mailbox:
        raw.upsert_user(User(id="local-user", tenant_id=tenant_id, email="ops@example.com"))
        raw.upsert_mailbox(
            Mailbox(id="mbx", tenant_id=tenant_id, user_id="local-user", provider="imap", address="ops@example.com")
        )
    encrypting = EncryptingPersistenceDriver(raw, SecretVault(InMemoryKeyProvider(), raw))
    persistence = ensure_async_persistence(encrypting)
    return SimpleNamespace(
        raw=raw,
        persistence=persistence,
        backup=BackupService(persistence, encrypting.vault, backup_dir=None),
        tenant_id=tenant_id,
    )


def _supervisor(deployment, provider: _ProviderMailbox) -> MailWatchSupervisor:
    runtime = SimpleNamespace(
        persistence=deployment.persistence,
        driver_manager=_Drivers(provider),
        conversation_manager=ConversationManager(deployment.persistence),
    )
    return MailWatchSupervisor(runtime, WatchStateStore(deployment.persistence), poll_interval=0.01, initial_sync_messages=0)


async def _seed_source(source) -> None:
    p = source.persistence
    await p.set_config(source.tenant_id, CREDS_KEY, {"username": "ops", "password": "hunter2-imap"})
    await p.set_config(source.tenant_id, "program.org", "## Step one\nfile quotes\n")
    await p.set_config(source.tenant_id, "mail.remote_images", "block")
    await p.set_config(source.tenant_id, "signature.pref", "v1", scope_type="mailbox", scope_id="mbx")
    # Host-bound state that must not travel.
    await p.set_config(source.tenant_id, "secure_input.request.abc", {"pending": True})
    await p.set_config(source.tenant_id, "appsession.xyz", {"user": "local-user"})
    await p.set_config(source.tenant_id, "mcp.oauth_attempt.abc", {"server_id": "figma", "status": "pending"})
    await WatchStateStore(p).put(
        source.tenant_id,
        WatchState(
            mailbox_id="mbx",
            cursor="7",
            last_polled_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            subscription=SubscriptionHandle(id="sub-old-host"),
            last_error="boom",
            consecutive_failures=3,
            extra={"initial_sync": {"completed_at": "2026-11-01T00:00:00+00:00"}},
        ),
    )


# --------------------------------------------------------------------------- #
# The bundle
# --------------------------------------------------------------------------- #


def test_migration_round_trip_rehomes_and_reencrypts(tmp_path) -> None:
    source = _deployment(tmp_path, "laptop", "laptop-tenant")
    target = _deployment(tmp_path, "cloud", "cloud-tenant", with_mailbox=False)

    async def scenario() -> None:
        provider = _ProviderMailbox()
        provider.messages.append(_raw("p-1", "Quote request"))
        await _supervisor(source, provider).drain(source.tenant_id, "mbx")
        await _seed_source(source)  # replaces the watch state with one carrying host-bound bits
        conversation = (await source.persistence.list_conversations(source.tenant_id))[0]
        blob_ref = await source.persistence.put_blob(source.tenant_id, b"file bytes")
        await source.persistence.create_file(
            FileRecord(
                id="f1", tenant_id=source.tenant_id, conversation_id=conversation.id,
                path="/notes.txt", blob_ref=blob_ref, filename="notes.txt",
                mime_type="text/plain", size_bytes=10,
            )
        )
        state = await WatchStateStore(source.persistence).get(source.tenant_id, "mbx")

        blob, report = await source.backup.export_migration(source.tenant_id, PASSPHRASE)
        assert b"hunter2-imap" not in blob  # encrypted container
        assert report["secrets_included"] == [CREDS_KEY]
        payload = source.backup.deserialize(decrypt_portable(blob, PASSPHRASE))
        keys = {entry["key"] for entry in payload["config"]}
        assert "security.dek.wrapped" not in keys
        assert "secure_input.request.abc" not in keys and "appsession.xyz" not in keys
        assert "mcp.oauth_attempt.abc" not in keys

        result = await target.backup.import_archive(target.tenant_id, blob, PASSPHRASE)
        assert result["kind"] == "migration"
        assert result["mailbox_ids"] == ["mbx"] and result["messages"] == 1 and result["secrets"] == 1

        t = target.persistence
        # Everything is re-homed to the target's tenant.
        assert [m.id for m in await t.list_mailboxes(target.tenant_id)] == ["mbx"]
        assert len(await t.list_conversations(target.tenant_id)) == 1
        assert await t.get_config(target.tenant_id, "program.org") == "## Step one\nfile quotes\n"
        assert await t.get_config(target.tenant_id, "signature.pref", scope_type="mailbox", scope_id="mbx") == "v1"
        assert await t.get_config(target.tenant_id, "secure_input.request.abc") is None
        # Credentials readable on the target, and stored encrypted under the target's root.
        assert (await t.get_config(target.tenant_id, CREDS_KEY))["password"] == "hunter2-imap"
        assert is_envelope(target.raw.get_config(target.tenant_id, CREDS_KEY))
        # Files travel with their bytes.
        restored_conv = (await t.list_conversations(target.tenant_id))[0]
        [restored_file] = await t.list_files_by_conversation(target.tenant_id, restored_conv.id)
        assert await t.get_blob(target.tenant_id, restored_file.blob_ref) == b"file bytes"
        # The feed cursor carries over; the old host's push subscription and errors do not.
        carried = await WatchStateStore(t).get(target.tenant_id, "mbx")
        assert carried.cursor == state.cursor and carried.last_polled_at == state.last_polled_at
        assert carried.subscription is None and carried.last_error is None and carried.consecutive_failures == 0
        assert carried.enabled and carried.extra.get("initial_sync")

        # Re-importing the same bundle is harmless.
        again = await target.backup.import_archive(target.tenant_id, blob, PASSPHRASE)
        assert again["files"] == 0
        assert len(await t.list_conversations(target.tenant_id)) == 1

    asyncio.run(scenario())


def test_migration_without_secrets_names_what_to_reenter(tmp_path) -> None:
    source = _deployment(tmp_path, "laptop", "t1")
    target = _deployment(tmp_path, "cloud", "t1", with_mailbox=False)

    async def scenario() -> None:
        await _seed_source(source)
        blob, report = await source.backup.export_migration(source.tenant_id, PASSPHRASE, include_secrets=False)
        assert report["secrets_included"] == [] and report["secrets_omitted"] == [CREDS_KEY]
        result = await target.backup.import_archive(target.tenant_id, blob, PASSPHRASE)
        assert result["secrets_to_provide"] == [CREDS_KEY]
        assert await target.persistence.get_config(target.tenant_id, CREDS_KEY) is None

    asyncio.run(scenario())


def test_env_owned_secrets_never_enter_the_bundle(tmp_path, monkeypatch) -> None:
    source = _deployment(tmp_path, "laptop", "t1")
    key = "agent.runtime.secret.default.api_key"

    async def scenario() -> None:
        await source.persistence.set_config(source.tenant_id, key, "sk-stored")
        monkeypatch.setenv("AUTOMAILIC_LLM_API_KEY", "sk-from-env")
        blob, report = await source.backup.export_migration(source.tenant_id, PASSPHRASE)
        assert report["secrets_from_env"] == [key]
        text = decrypt_portable(blob, PASSPHRASE)
        payload = source.backup.deserialize(text)
        assert key not in {entry["key"] for entry in payload["config"]}

    asyncio.run(scenario())


def test_import_refuses_a_bundle_from_a_newer_version(tmp_path) -> None:
    target = _deployment(tmp_path, "cloud", "t1")
    with pytest.raises(ValueError, match="newer"):
        asyncio.run(target.backup.restore_migration("t1", {"kind": "migration", "migration_version": 999}))


# --------------------------------------------------------------------------- #
# Handoff: the source stops, the target resumes from the cursor
# --------------------------------------------------------------------------- #


def test_handoff_then_target_processes_mail_that_arrived_in_between(tmp_path) -> None:
    source = _deployment(tmp_path, "laptop", "laptop-tenant")
    target = _deployment(tmp_path, "cloud", "cloud-tenant", with_mailbox=False)
    provider = _ProviderMailbox()

    async def scenario() -> None:
        source_watch = _supervisor(source, provider)
        provider.messages.append(_raw("p-1", "Before the move"))
        await source_watch.drain(source.tenant_id, "mbx")
        assert provider.fetched == ["p-1"]

        # Hand off, then mail keeps arriving while the laptop is shut and nothing runs.
        await source_watch.hand_off(source.tenant_id)
        blob, _ = await source.backup.export_migration(source.tenant_id, PASSPHRASE)
        provider.messages += [_raw("p-2", "During the move"), _raw("p-3", "Also during")]

        # The source no longer acts on mail, even if it is started again.
        await source_watch.drain(source.tenant_id, "mbx")
        await source_watch.ingest_provider_message(source.tenant_id, "mbx", "p-2")  # a stale webhook
        assert provider.fetched == ["p-1"]
        assert len(await source.persistence.list_conversations(source.tenant_id)) == 1

        # The target picks the feed up exactly where the source stopped: p-1 is not
        # re-processed, p-2 and p-3 are ingested as new mail.
        await target.backup.import_archive(target.tenant_id, blob, PASSPHRASE)
        await _supervisor(target, provider).drain(target.tenant_id, "mbx")
        assert provider.fetched == ["p-1", "p-2", "p-3"]
        subjects = sorted(c.subject for c in await target.persistence.list_conversations(target.tenant_id))
        assert subjects == ["Also during", "Before the move", "During the move"]

    asyncio.run(scenario())


def test_resume_after_handoff_takes_the_mail_back(tmp_path) -> None:
    source = _deployment(tmp_path, "laptop", "t1")
    provider = _ProviderMailbox()

    async def scenario() -> None:
        watch = _supervisor(source, provider)
        await watch.hand_off(source.tenant_id)
        assert await get_handoff(source.persistence, source.tenant_id) is not None
        provider.messages.append(_raw("p-1", "While handed off"))
        await watch.drain(source.tenant_id, "mbx")
        assert provider.fetched == []

        await watch.resume_after_handoff(source.tenant_id)
        assert await get_handoff(source.persistence, source.tenant_id) is None
        await watch.drain(source.tenant_id, "mbx")
        assert provider.fetched == ["p-1"]

    asyncio.run(scenario())


def test_handed_off_tenant_is_not_watched_on_start(tmp_path) -> None:
    source = _deployment(tmp_path, "laptop", "t1")
    provider = _ProviderMailbox()

    async def scenario() -> None:
        await source.persistence.set_config(source.tenant_id, HANDOFF_CONFIG_KEY, {"at": "now"})
        watch = _supervisor(source, provider)
        await watch.start()
        try:
            assert watch._tasks == {}
        finally:
            await watch.stop()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# `later:` actions move with the mailbox
# --------------------------------------------------------------------------- #

LONG_AGO = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _Shelf:
    """The mailbox as `later:` sees it: records what was deleted."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def has_message(self, mailbox_id: str, provider_message_id: str) -> bool:
        return True

    async def delete_message(self, mailbox_id: str, provider_message_id: str) -> None:
        self.deleted.append(provider_message_id)


def _later(deployment, shelf: _Shelf) -> DelayedActionService:
    async def get_driver(tenant_id: str, mailbox_id: str):
        return shelf

    async def handed_off(tenant_id: str) -> bool:
        return await get_handoff(deployment.persistence, tenant_id) is not None

    service = DelayedActionService(DelayedActionStore(), SimpleNamespace(get_driver=get_driver), handed_off=handed_off)
    deployment.backup.set_delayed_actions(service.store)
    return service


async def _delete_later(service: DelayedActionService, tenant_id: str, message: str, *, after: int = 60) -> None:
    await service.schedule(
        tenant_id, "mbx", message, after_seconds=after, actions=["delete"], signature="s", step="Codes", now=LONG_AGO
    )


def test_scheduled_actions_stop_at_the_source_and_run_at_the_target(tmp_path) -> None:
    source = _deployment(tmp_path, "laptop", "laptop-tenant")
    target = _deployment(tmp_path, "cloud", "cloud-tenant", with_mailbox=False)
    shelf = _Shelf()
    laptop, cloud = _later(source, shelf), _later(target, shelf)

    async def scenario() -> None:
        await _delete_later(laptop, source.tenant_id, "INBOX:1")
        await source.persistence.set_config(source.tenant_id, HANDOFF_CONFIG_KEY, {"at": "now"})
        blob, _ = await source.backup.export_migration(source.tenant_id, PASSPHRASE)

        # The laptop is started again by mistake: overdue, but no longer its business.
        assert await laptop.run_due() == []
        assert shelf.deleted == []
        waiting = laptop.store.list(source.tenant_id)
        assert [(e["status"], e["attempts"]) for e in waiting] == [("pending", 0)]

        result = await target.backup.import_archive(target.tenant_id, blob, PASSPHRASE)
        assert result["delayed_actions"] == 1
        assert (await target.backup.import_archive(target.tenant_id, blob, PASSPHRASE))["delayed_actions"] == 0
        moved = cloud.store.list(target.tenant_id)[0]
        assert (moved["due_at"], moved["step"], moved["actions"]) == (waiting[0]["due_at"], "Codes", ["delete"])

        assert len(await cloud.run_due()) == 1
        assert shelf.deleted == ["INBOX:1"]
        # Importing the same bundle once more doesn't bring a finished one back.
        await target.backup.import_archive(target.tenant_id, blob, PASSPHRASE)
        assert await cloud.run_due() == []

    asyncio.run(scenario())


def test_moving_back_drops_what_the_other_deployment_already_did(tmp_path) -> None:
    laptop_side = _deployment(tmp_path, "laptop", "t1")
    cloud_side = _deployment(tmp_path, "cloud", "t2", with_mailbox=False)
    shelf = _Shelf()
    laptop, cloud = _later(laptop_side, shelf), _later(cloud_side, shelf)
    far = 60 * 60 * 24 * 365 * 100

    async def scenario() -> None:
        await _delete_later(laptop, "t1", "INBOX:1")
        await _delete_later(laptop, "t1", "INBOX:2", after=far)
        await laptop_side.persistence.set_config("t1", HANDOFF_CONFIG_KEY, {"at": "now"})
        there, _ = await laptop_side.backup.export_migration("t1", PASSPHRASE)
        await cloud_side.backup.import_archive("t2", there, PASSPHRASE)
        await cloud.run_due()
        assert shelf.deleted == ["INBOX:1"]

        await cloud_side.persistence.set_config("t2", HANDOFF_CONFIG_KEY, {"at": "now"})
        back, _ = await cloud_side.backup.export_migration("t2", PASSPHRASE)
        await laptop_side.backup.import_archive("t1", back, PASSPHRASE)
        await laptop_side.persistence.delete_config("t1", HANDOFF_CONFIG_KEY)  # as `migrate import` does
        assert await laptop.run_due() == []
        assert shelf.deleted == ["INBOX:1"]
        assert [e["provider_message_id"] for e in laptop.store.list("t1")] == ["INBOX:2"]

    asyncio.run(scenario())


def test_handing_off_waits_for_the_scheduled_action_in_progress(tmp_path) -> None:
    source = _deployment(tmp_path, "laptop", "t1")

    class SlowShelf(_Shelf):
        def __init__(self) -> None:
            super().__init__()
            self.busy, self.go_on = asyncio.Event(), asyncio.Event()

        async def delete_message(self, mailbox_id: str, provider_message_id: str) -> None:
            self.busy.set()
            await self.go_on.wait()
            await super().delete_message(mailbox_id, provider_message_id)

    async def scenario() -> None:
        shelf = SlowShelf()
        service = _later(source, shelf)
        await _delete_later(service, "t1", "INBOX:1")
        await _delete_later(service, "t1", "INBOX:2")
        runtime = SimpleNamespace(
            persistence=source.persistence,
            driver_manager=_Drivers(_ProviderMailbox()),
            conversation_manager=ConversationManager(source.persistence),
            delayed_action_service=service,
        )
        watch = MailWatchSupervisor(runtime, WatchStateStore(source.persistence))
        running = asyncio.create_task(service.run_due())
        await shelf.busy.wait()
        handing_off = asyncio.create_task(watch.hand_off("t1"))
        await asyncio.sleep(0.05)
        assert not handing_off.done()
        shelf.go_on.set()
        await handing_off
        await running
        # The one under way finished; the next one now belongs to the other deployment.
        assert shelf.deleted == ["INBOX:1"]
        assert [e["provider_message_id"] for e in service.store.list("t1")] == ["INBOX:2"]

    asyncio.run(scenario())


def test_the_servers_own_services_are_wired_for_the_handoff(tmp_path) -> None:
    from tests.support_setup_runtime import seed_setup_runtime

    runtime, _driver, _conversation_id = seed_setup_runtime(tmp_path)
    service = runtime.delayed_action_service

    async def scenario() -> None:
        await service.schedule(
            "tenant_a", "mailbox_a", "INBOX:1", after_seconds=60, actions=["delete"], signature="s", now=LONG_AGO
        )
        await runtime.persistence.set_config("tenant_a", HANDOFF_CONFIG_KEY, {"at": "now"})
        assert await service.run_due() == []
        assert service.store.list("tenant_a")[0]["attempts"] == 0
        payload = await runtime.backup_service.build_migration("tenant_a")
        assert [e["provider_message_id"] for e in payload["delayed_actions"]] == ["INBOX:1"]

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def test_cli_export_with_handoff_refuses_while_the_server_runs(tmp_path, monkeypatch) -> None:
    from automailic import cli

    monkeypatch.setenv("AUTOMAILIC_HOME", str(tmp_path / "home"))
    cli.save_config(cli.resolve_config(None))
    monkeypatch.setattr(cli, "is_server_running", lambda config: True)
    monkeypatch.setenv(cli.MIGRATION_PASSPHRASE_ENV, PASSPHRASE)
    result = CliRunner().invoke(cli.app, ["migrate", "export", "-o", str(tmp_path / "b.acbak")])
    assert result.exit_code != 0
    assert "server is running" in result.output
    assert not (tmp_path / "b.acbak").exists()


def test_cli_export_rejects_a_short_passphrase(tmp_path, monkeypatch) -> None:
    from automailic import cli

    monkeypatch.setenv("AUTOMAILIC_HOME", str(tmp_path / "home"))
    cli.save_config(cli.resolve_config(None))
    monkeypatch.setattr(cli, "is_server_running", lambda config: False)
    monkeypatch.setenv(cli.MIGRATION_PASSPHRASE_ENV, "short")
    result = CliRunner().invoke(cli.app, ["migrate", "export", "-o", str(tmp_path / "b.acbak")])
    assert result.exit_code != 0
    assert "at least" in result.output
