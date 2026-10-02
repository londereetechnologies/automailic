"""The inbox's "Sync now" (docs/mail-push.md): the supervisor's wake-and-wait sync, its rate
limit and failure statuses, the POST /api/mail/{mailbox_id}/sync route (visibility, 404s, the
listing's last_synced_at), the webhook-mode poll cadence, and the mail-watch config plumbing
(config.json keys, env overrides, `serve` flags)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
import typer
from fastapi.testclient import TestClient

from automailic import cli
from automailic.api import ApiSettings, create_app
from automailic.auth import AppSessionService
from automailic.bootstrap import bootstrap_tenant, build_encrypting_persistence, build_runtime_services
from automailic.cli import LocalCliConfig, close_runtime, ensure_local_runtime
from automailic.conversation_manager import ConversationManager
from automailic.domain import Mailbox, Tenant, User
from automailic.drivers.local import compose_local_message, deliver_local_message, provision_local_mailbox
from automailic.drivers.manager import PersistedMailboxDriverManager
from automailic.email import (
    AuthenticationError,
    DriverCapabilities,
    EmailWatchEvent,
    MailPollResult,
    RawMessage,
    SubscriptionHandle,
    utc_now,
)
from automailic.ingest import MailWatchSupervisor, WatchStateStore
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from tests.support_setup_runtime import seed_setup_runtime

TENANT = "tenant_a"
KEY = (TENANT, "mailbox_a")


def _raw(provider_id: str, subject: str) -> RawMessage:
    return RawMessage(
        provider_message_id=provider_id,
        message_id=f"{provider_id}@example.com",
        raw_headers={
            "Message-ID": f"<{provider_id}@example.com>",
            "From": "Alice <alice@example.com>",
            "To": "User <user_a@example.com>",
            "Subject": subject,
            "Date": "Sat, 26 Sep 2026 12:00:00 +0000",
        },
        text_body=f"Body for {subject}",
    )


class _Feed:
    """An async mail feed: each poll is counted, can be held at a gate, and can fail."""

    def __init__(self, *, watch_mode: str = "poll") -> None:
        self.messages: list[RawMessage] = []
        self.watch_mode = watch_mode
        self.polls = 0
        self.gate: asyncio.Event | None = None
        self.fail_with: Exception | None = None
        self.subscribe_error: Exception | None = None
        self.subscriptions = 0

    def get_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(watch_mode=self.watch_mode)

    def is_connected(self) -> bool:
        return True

    async def connect(self, credentials) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def poll_changes(self, mailbox_id: str, since_state: str | None = None) -> MailPollResult:
        self.polls += 1
        # Like a provider: the poll sees the mailbox as it was when the request went out.
        new = self.messages[int(since_state or 0):]
        cursor = str(len(self.messages))
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_with is not None:
            raise self.fail_with
        events = [
            EmailWatchEvent(event_type="email.received", mailbox_id=mailbox_id, provider_message_id=m.provider_message_id)
            for m in new
        ]
        return MailPollResult(events=events, cursor=cursor, fully_drained=True)

    async def get_message(self, mailbox_id: str, provider_message_id: str) -> RawMessage:
        return next(m for m in self.messages if m.provider_message_id == provider_message_id)

    async def get_attachment(self, mailbox_id, provider_message_id, attachment_id) -> bytes:  # pragma: no cover
        return b""

    async def create_subscription(self, mailbox_id: str, notification_url: str, *, client_state: str) -> SubscriptionHandle:
        self.subscriptions += 1
        if self.subscribe_error is not None:
            raise self.subscribe_error
        return SubscriptionHandle(id="sub-1", expires_at=utc_now() + timedelta(days=2), client_state=client_state)


class _Manager:
    def __init__(self, feed: _Feed) -> None:
        self.feed = feed

    async def get_driver(self, tenant_id: str, mailbox_id: str) -> _Feed:
        return self.feed


def _persistence(tmp_path):
    driver = SQLitePersistenceDriver(tmp_path / "sync.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    driver.upsert_user(User(id="user_a", tenant_id=TENANT, email="user_a@example.com"))
    driver.upsert_mailbox(
        Mailbox(id="mailbox_a", tenant_id=TENANT, user_id="user_a", provider="imap", address="user_a@example.com")
    )
    return ensure_async_persistence(driver)


def _supervisor(tmp_path, feed: _Feed, **kwargs) -> tuple[MailWatchSupervisor, SimpleNamespace]:
    persistence = _persistence(tmp_path)
    runtime = SimpleNamespace(
        persistence=persistence,
        driver_manager=_Manager(feed),
        conversation_manager=ConversationManager(persistence),
    )
    kwargs.setdefault("initial_sync_messages", 0)
    return MailWatchSupervisor(runtime, WatchStateStore(persistence), **kwargs), runtime


async def _until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- the supervisor


def test_sync_now_cuts_the_wait_short_for_exactly_one_poll(tmp_path) -> None:
    feed = _Feed()
    supervisor, runtime = _supervisor(tmp_path, feed, poll_interval=60.0)

    async def scenario() -> None:
        await supervisor.start()
        try:
            await _until(lambda: feed.polls == 1)  # the first round; now a 60 s wait
            feed.messages.append(_raw("p-1", "Hello"))
            started = time.monotonic()
            result = await supervisor.sync_now(TENANT, "mailbox_a", timeout=5)
            assert time.monotonic() - started < 2, "the poke must cut the 60 s wait short"
            assert result["status"] == "ok" and result["new_messages"] == 1 and result["synced_at"]
            assert result["coalesced"] is False
            assert feed.polls == 2  # one poll, run by the loop itself (no second poller)
            await asyncio.sleep(0.2)
            assert feed.polls == 2  # ...and the loop went back to its long wait
            assert len(await runtime.persistence.list_conversations(TENANT)) == 1
            summary = await supervisor.sync_summary(TENANT, "mailbox_a")
            assert summary["sync_status"] == "ok" and summary["last_synced_at"]
        finally:
            await supervisor.stop()
            await runtime.conversation_manager.drain_background_wakes()

    asyncio.run(scenario())


def test_concurrent_syncs_share_one_round_and_repeats_are_rate_limited(tmp_path) -> None:
    feed = _Feed()
    supervisor, runtime = _supervisor(tmp_path, feed, poll_interval=60.0, min_sync_interval=5.0)

    async def scenario() -> None:
        await supervisor.start()
        try:
            await _until(lambda: feed.polls == 1)
            feed.messages.append(_raw("p-1", "Hello"))
            # A button mash: five syncs at once share one round (one poll).
            results = await asyncio.gather(*(supervisor.sync_now(TENANT, "mailbox_a") for _ in range(5)))
            assert feed.polls == 2
            assert {r["status"] for r in results} == {"ok"} and {r["new_messages"] for r in results} == {1}
            assert sorted(r["coalesced"] for r in results) == [False, True, True, True, True]
            # Again within the rate-limit window: answered from that round, no new poll.
            again = await supervisor.sync_now(TENANT, "mailbox_a")
            assert again["coalesced"] is True and again["new_messages"] == 1 and feed.polls == 2
        finally:
            await supervisor.stop()
            await runtime.conversation_manager.drain_background_wakes()

    asyncio.run(scenario())


def test_syncs_landing_mid_round_wait_for_the_next_fresh_round(tmp_path) -> None:
    feed = _Feed()
    supervisor, runtime = _supervisor(tmp_path, feed, poll_interval=60.0, min_sync_interval=0.0)

    async def scenario() -> None:
        await supervisor.start()
        try:
            await _until(lambda: feed.polls == 1)
            feed.gate = asyncio.Event()
            first = asyncio.create_task(supervisor.sync_now(TENANT, "mailbox_a"))
            await _until(lambda: feed.polls == 2)  # round 2 is running, held at the gate
            feed.messages.append(_raw("p-1", "Arrived mid-round"))
            later = [asyncio.create_task(supervisor.sync_now(TENANT, "mailbox_a")) for _ in range(3)]
            await asyncio.sleep(0.05)
            assert feed.polls == 2  # never a second, concurrent poll
            feed.gate.set()
            results = await asyncio.gather(first, *later)
            assert feed.polls == 3  # the three late syncs shared one more round
            # The round already in flight predates p-1; the late syncs' fresh round has it.
            assert [(r["status"], r["new_messages"]) for r in results] == [("ok", 0)] + [("ok", 1)] * 3
        finally:
            await supervisor.stop()
            await runtime.conversation_manager.drain_background_wakes()

    asyncio.run(scenario())


def test_a_sign_in_error_answers_needs_sign_in_instead_of_hanging(tmp_path) -> None:
    feed = _Feed()
    supervisor, runtime = _supervisor(tmp_path, feed, poll_interval=60.0, min_sync_interval=0.0)

    async def scenario() -> None:
        await supervisor.start()
        try:
            await _until(lambda: feed.polls == 1)
            feed.fail_with = AuthenticationError("token expired")
            result = await asyncio.wait_for(supervisor.sync_now(TENANT, "mailbox_a", timeout=5), 3)
            assert result["status"] == "needs_sign_in" and "token expired" in result["error"]
            assert result["synced_at"]  # when it last did sync
            await _until(lambda: supervisor._tasks[KEY].done())  # the watch stopped
            # With the watch stopped, the answer is immediate and nothing polls.
            again = await asyncio.wait_for(supervisor.sync_now(TENANT, "mailbox_a", timeout=5), 1)
            assert again["status"] == "needs_sign_in" and feed.polls == 2
            assert (await supervisor.sync_summary(TENANT, "mailbox_a"))["sync_status"] == "needs_sign_in"
        finally:
            await supervisor.stop()

    asyncio.run(scenario())


def test_a_failing_watch_answers_error_and_a_sync_cuts_its_backoff_short(tmp_path) -> None:
    feed = _Feed()
    feed.fail_with = RuntimeError("provider unavailable")
    supervisor, runtime = _supervisor(tmp_path, feed, poll_interval=30.0, min_sync_interval=0.0)

    async def scenario() -> None:
        await supervisor.start()
        try:
            await _until(lambda: feed.polls == 1)  # failed; now backing off 60 s
            started = time.monotonic()
            result = await supervisor.sync_now(TENANT, "mailbox_a", timeout=5)
            assert time.monotonic() - started < 2 and feed.polls == 2
            assert result["status"] == "error" and result["error"] == "provider unavailable"
            assert (await supervisor.sync_summary(TENANT, "mailbox_a"))["sync_status"] == "error"
            feed.fail_with = None  # the provider recovers; the next sync says so
            recovered = await supervisor.sync_now(TENANT, "mailbox_a", timeout=5)
            assert recovered["status"] == "ok" and feed.polls == 3
        finally:
            await supervisor.stop()

    asyncio.run(scenario())


def test_without_a_running_watch_a_sync_polls_inline_once(tmp_path) -> None:
    feed = _Feed()
    feed.messages.append(_raw("p-1", "Hello"))
    supervisor, runtime = _supervisor(tmp_path, feed, min_sync_interval=0.0)

    async def scenario() -> None:
        # Mail watch turned off (never started): the sync polls in a task of its own, shared.
        results = await asyncio.gather(*(supervisor.sync_now(TENANT, "mailbox_a") for _ in range(3)))
        assert feed.polls == 1 and supervisor._tasks == {}
        assert [r["status"] for r in results] == ["ok"] * 3 and results[0]["new_messages"] == 1
        await runtime.conversation_manager.drain_background_wakes()
        feed.watch_mode = "none"
        unwatched = await supervisor.sync_now(TENANT, "mailbox_a")
        assert unwatched["status"] == "unsupported"

    asyncio.run(scenario())


def test_webhook_mailboxes_poll_at_the_normal_cadence_unless_push_is_live(tmp_path) -> None:
    async def polls_within(name: str, feed: _Feed, seconds: float, **kwargs) -> int:
        (tmp_path / name).mkdir()
        supervisor, runtime = _supervisor(tmp_path / name, feed, **kwargs)
        await supervisor.start()
        try:
            await asyncio.sleep(seconds)
            return feed.polls
        finally:
            await supervisor.stop()

    async def scenario() -> None:
        cadence = dict(poll_interval=0.05, webhook_safety_interval=60.0)
        # No public notification URL: polling is the only way mail arrives, so no 60 s safety net.
        assert await polls_within("no-url", _Feed(watch_mode="webhook"), 0.5, **cadence) >= 3
        # Graph refused the subscription: logged, and the poll still runs at the normal cadence.
        refused = _Feed(watch_mode="webhook")
        refused.subscribe_error = RuntimeError("notification URL validation failed")
        url = "https://hooks.example.com/api/mail/webhooks/graph"
        assert await polls_within("refused", refused, 0.5, notification_url=url, **cadence) >= 3
        assert refused.subscriptions == 1
        # A live subscription: push delivers, the poll drops to the safety-net cadence.
        live = _Feed(watch_mode="webhook")
        assert await polls_within("live", live, 0.5, notification_url=url, **cadence) == 1
        assert live.subscriptions == 1

    asyncio.run(scenario())


# --------------------------------------------------------------------------- the HTTP route

ROUTE_TENANT = "tenant_v"


def _route_runtime(tmp_path) -> tuple[object, dict[str, _Feed]]:
    """Two users, each owning a mailbox backed by a _Feed, plus the system mailbox."""
    persistence = SQLitePersistenceDriver(tmp_path / "route.db")
    persistence.upsert_tenant(Tenant(id=ROUTE_TENANT, name="Sync"))
    feeds: dict[str, _Feed] = {}
    for mailbox_id, user_id in (("mailbox_a", "user_a"), ("mailbox_b", "user_b")):
        address = f"{user_id}@example.com"
        persistence.upsert_user(User(id=user_id, tenant_id=ROUTE_TENANT, email=address))
        persistence.set_config(
            ROUTE_TENANT,
            f"email.connection.{mailbox_id}",
            {
                "provider": "fake",
                "driver_config": {"mailbox_id": mailbox_id, "email_address": address},
                "credentials": {"kind": "password", "values": {"username": address, "password": "secret"}},
            },
        )
        persistence.upsert_mailbox(
            Mailbox(
                id=mailbox_id,
                tenant_id=ROUTE_TENANT,
                user_id=user_id,
                provider="fake",
                address=address,
                connection_config_ref=f"email.connection.{mailbox_id}",
            )
        )
        feeds[mailbox_id] = _Feed()
    persistence.upsert_mailbox(
        Mailbox(
            id="__system__",
            tenant_id=ROUTE_TENANT,
            user_id="user_a",
            provider="system",
            address="system@automailic.local",
            settings={"system_mailbox": True},
        )
    )
    persistence = build_encrypting_persistence(persistence)
    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence,
            provider_builders={"fake": lambda mailbox, connection, credential_provider: feeds[mailbox.id]},
        ),
    )
    asyncio.run(bootstrap_tenant(runtime, ROUTE_TENANT))
    return runtime, feeds


def _login(runtime, user_id: str) -> dict[str, str]:
    async def mint() -> str:
        persistence = ensure_async_persistence(runtime.persistence)
        mailbox_ids = [m.id for m in await persistence.list_mailboxes(ROUTE_TENANT, user_id=user_id)]
        token, _ = await AppSessionService(persistence).mint(
            tenant_id=ROUTE_TENANT,
            user_id=user_id,
            email=f"{user_id}@example.com",
            mailbox_ids=mailbox_ids,
            auth_source="microsoft",
        )
        return token

    return {"Authorization": f"Bearer {asyncio.run(mint())}"}


def test_sync_route_is_visibility_checked_and_reports_the_sync(tmp_path) -> None:
    runtime, feeds = _route_runtime(tmp_path)
    feeds["mailbox_a"].messages.append(_raw("p-1", "For A"))
    as_a, as_b = _login(runtime, "user_a"), _login(runtime, "user_b")
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as client:
        # Another user's mailbox: refused before anything polls it.
        refused = client.post("/api/mail/mailbox_a/sync", headers=as_b)
        assert refused.status_code == 403 and "accessible" in refused.json()["detail"]
        assert feeds["mailbox_a"].polls == 0

        own = client.post("/api/mail/mailbox_a/sync", headers=as_a)
        assert own.status_code == 200, own.text
        body = own.json()
        assert body["status"] == "ok" and body["new_messages"] == 1 and body["synced_at"]
        assert set(body) == {"mailbox_id", "status", "new_messages", "synced_at", "error", "coalesced"}

        # The inbox's mailbox listing now says when it last synced (only the caller's own).
        rows = client.get("/api/mail/mailboxes", headers=as_a).json()["mailboxes"]
        mine = next(row for row in rows if row["mailbox_id"] == "mailbox_a")
        assert mine["last_synced_at"] and mine["sync_status"] == "ok"
        assert "mailbox_b" not in {row["mailbox_id"] for row in rows}

        # The trusted host (no session): an unknown mailbox is 404, the system mailbox has no mail.
        trusted = {"X-Tenant-Id": ROUTE_TENANT}
        assert client.post("/api/mail/nope/sync", headers=trusted).status_code == 404
        assert client.post("/api/mail/__system__/sync", headers=trusted).status_code == 404

        # A failing provider is a clear status (scrubbed), not an HTTP error.
        feeds["mailbox_b"].fail_with = AuthenticationError("Bearer eyJhbGciOiJIUzI1NiJ9.abcdefghijklmnopqrstuvwxyz0123 rejected")
        failed = client.post("/api/mail/mailbox_b/sync", headers=as_b)
        assert failed.status_code == 200
        assert failed.json()["status"] == "needs_sign_in"
        assert "eyJhbGci" not in failed.json()["error"]
        row_b = next(r for r in client.get("/api/mail/mailboxes", headers=as_b).json()["mailboxes"] if r["mailbox_id"] == "mailbox_b")
        assert row_b["sync_status"] == "needs_sign_in"


# --------------------------------------------------------------------------- the sandbox mailbox


def test_sync_route_brings_sandbox_mail_in_now(tmp_path) -> None:
    """End to end with the local sandbox driver and the app's own watch: once the sync
    returns, the delivered message is stored — whichever round took it in."""
    config = LocalCliConfig(
        data_dir=str(tmp_path / "data"),
        sensitive_config_path=str(tmp_path / "sensitive-config.json"),
        tenant_id="castle",
        tenant_name="Castle",
        user_id="operator",
        user_email="ops@castle.example",
    )
    runtime = ensure_local_runtime(config)
    root = config.data_path / "local-mail"
    address = "quotes@castle.example"
    asyncio.run(provision_local_mailbox(runtime, "castle", address=address, root=root))
    headers = {"X-Tenant-Id": "castle"}
    try:
        app = create_app(runtime, ApiSettings(docs_enabled=False, mail_watch_enabled=True, mail_watch_poll_seconds=600))
        with TestClient(app) as client:
            assert app.state.mail_watch_supervisor._poll_interval == 600
            deliver_local_message(
                root, address, compose_local_message(sender="Jane <jane@example.com>", to=address, subject="Quote please", text="Hi")
            )
            result = client.post("/api/mail/primary/sync", headers=headers)
            assert result.status_code == 200 and result.json()["status"] == "ok", result.text
            stored = client.get("/api/conversations", params={"kind": "mail", "mailbox_id": "primary"}, headers=headers)
            assert [c["subject"] for c in stored.json()["conversations"]] == ["Quote please"]
            row = next(r for r in client.get("/api/mail/mailboxes", headers=headers).json()["mailboxes"] if r["mailbox_id"] == "primary")
            assert row["last_synced_at"] and row["sync_status"] == "ok"
    finally:
        close_runtime(runtime)


# --------------------------------------------------------------------------- config plumbing


def test_mail_watch_settings_resolve_flag_over_env_over_config(monkeypatch) -> None:
    monkeypatch.delenv(cli.MAIL_WATCH_NOTIFICATION_URL_ENV, raising=False)
    monkeypatch.delenv(cli.MAIL_WATCH_POLL_SECONDS_ENV, raising=False)
    config = LocalCliConfig(mail_watch_notification_url="https://file.example.com", mail_watch_poll_seconds=45)
    # config.json; a bare origin points at the Graph receiver.
    assert cli.resolve_mail_watch_settings(config) == {
        "mail_watch_notification_url": "https://file.example.com/api/mail/webhooks/graph",
        "mail_watch_poll_seconds": 45,
    }
    monkeypatch.setenv(cli.MAIL_WATCH_NOTIFICATION_URL_ENV, "https://env.example.com/hooks/graph")
    monkeypatch.setenv(cli.MAIL_WATCH_POLL_SECONDS_ENV, "20")
    assert cli.resolve_mail_watch_settings(config) == {
        "mail_watch_notification_url": "https://env.example.com/hooks/graph",
        "mail_watch_poll_seconds": 20.0,
    }
    flagged = cli.resolve_mail_watch_settings(config, notification_url="https://flag.example.com/x", poll_seconds=15)
    assert flagged == {"mail_watch_notification_url": "https://flag.example.com/x", "mail_watch_poll_seconds": 15}
    # An empty flag turns push off for the run.
    assert cli.resolve_mail_watch_settings(config, notification_url="")["mail_watch_notification_url"] is None

    for bad_env in ("5", "soon"):
        monkeypatch.setenv(cli.MAIL_WATCH_POLL_SECONDS_ENV, bad_env)
        with pytest.raises(typer.BadParameter):
            cli.resolve_mail_watch_settings(config)
    monkeypatch.delenv(cli.MAIL_WATCH_POLL_SECONDS_ENV)
    monkeypatch.setenv(cli.MAIL_WATCH_NOTIFICATION_URL_ENV, "http://plain.example.com")
    with pytest.raises(typer.BadParameter, match="https"):
        cli.resolve_mail_watch_settings(config)
    with pytest.raises(typer.BadParameter):
        cli.resolve_mail_watch_settings(LocalCliConfig(), notification_url="https://x.example.com", poll_seconds=9)


def test_config_json_keeps_the_mail_watch_keys(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(cli.AUTOMAILIC_HOME_ENV, str(tmp_path / "home"))
    saved = LocalCliConfig(mail_watch_notification_url="https://hooks.example.com/", mail_watch_poll_seconds=20)
    cli.save_config(saved)
    raw = json.loads(cli.config_path().read_text())
    assert raw["mail_watch_notification_url"] == "https://hooks.example.com/api/mail/webhooks/graph"
    assert raw["mail_watch_poll_seconds"] == 20
    loaded = cli.load_config()
    assert loaded.mail_watch_poll_seconds == 20
    # Re-resolving the config (bare `automailic`, quickstart) must not drop them.
    again = cli.resolve_config(loaded, port=3291)
    assert (again.mail_watch_notification_url, again.mail_watch_poll_seconds) == (
        "https://hooks.example.com/api/mail/webhooks/graph",
        20,
    )
    for bad in ({"mail_watch_poll_seconds": 3}, {"mail_watch_notification_url": "http://hooks.example.com"}):
        cli.config_path().write_text(json.dumps({**raw, **bad}))
        with pytest.raises(typer.BadParameter, match="invalid CLI config"):
            cli.load_config()


def test_launch_server_passes_the_mail_watch_settings_to_the_app(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(cli.MAIL_WATCH_NOTIFICATION_URL_ENV, raising=False)
    monkeypatch.delenv(cli.MAIL_WATCH_POLL_SECONDS_ENV, raising=False)
    captured: list[ApiSettings] = []
    monkeypatch.setattr(cli, "renew_managed_cert", lambda c: None)
    monkeypatch.setattr(cli, "ensure_https", lambda c: c)
    monkeypatch.setattr(cli, "ensure_local_runtime", lambda c: object())
    monkeypatch.setattr(cli, "close_runtime", lambda r: None)
    monkeypatch.setattr(cli, "create_app", lambda runtime, settings: captured.append(settings) or object())
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: None)

    config = LocalCliConfig(mail_watch_notification_url="https://hooks.example.com", mail_watch_poll_seconds=25)
    cli.launch_server(config, open_browser=False, log_level="info")
    cli.launch_server(
        config,
        open_browser=False,
        log_level="info",
        mail_watch_notification_url="https://tunnel.example.com/api/mail/webhooks/graph",
        mail_watch_poll_seconds=12,
    )
    first, flagged = captured
    assert first.mail_watch_notification_url == "https://hooks.example.com/api/mail/webhooks/graph"
    assert first.mail_watch_poll_seconds == 25
    assert flagged.mail_watch_notification_url == "https://tunnel.example.com/api/mail/webhooks/graph"
    assert flagged.mail_watch_poll_seconds == 12


def test_create_app_hands_the_settings_to_the_supervisor(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    url = "https://hooks.example.com/api/mail/webhooks/graph"
    app = create_app(runtime, ApiSettings(docs_enabled=False, mail_watch_notification_url=url, mail_watch_poll_seconds=12))
    supervisor = app.state.mail_watch_supervisor
    assert (supervisor._poll_interval, supervisor._notification_url) == (12, url)
    assert create_app(runtime, ApiSettings(docs_enabled=False)).state.mail_watch_supervisor._poll_interval == 30.0
    with pytest.raises(ValueError):
        ApiSettings(mail_watch_poll_seconds=5)
