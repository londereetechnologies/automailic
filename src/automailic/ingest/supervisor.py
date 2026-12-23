"""WS-MW Component 2: the background MailWatchSupervisor.

Turns provider change-feeds into ``ConversationManager.ingest_message`` calls so
rule-targeted folders actually receive automation. The supervisor owns the
durable cursor (via :class:`WatchStateStore`) — drivers stay stateless across
restarts.

The supervisor depends only on the stable Component 1 contract
(``poll_for_changes``/``watch_mode_for``/``WatchState``) and the existing runtime
seams (persistence enumeration, driver manager, conversation manager). It is
fully testable with a fake driver + real SQLite persistence — no network.
"""

from __future__ import annotations

import asyncio
import imaplib
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from automailic.email import (
    AuthenticationError,
    AuthorizationError,
    CursorExpiredError,
    EmailConnectionError,
    EmailNotFoundError,
    SubscriptionHandle,
    utc_now,
)
from automailic.ingest.contract import (
    HANDOFF_CONFIG_KEY,
    WatchState,
    WatchStateStore,
    get_handoff,
    poll_for_changes,
    watch_mode_for,
    watch_poll_interval_for,
)

logger = logging.getLogger(__name__)


def _lost_connection(exc: BaseException) -> bool:
    """Whether ``exc`` (or what it wraps) says the mail connection itself broke: a
    dropped socket, an aborted IMAP stream, or the driver's connection error."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (EmailConnectionError, imaplib.IMAP4.abort, ConnectionError, TimeoutError, OSError)):
            return True
        current = current.__cause__ or current.__context__
    return False

#: Rounds a single message may fail before it is dead-lettered and skipped.
_MAX_INGEST_ATTEMPTS = 3
#: Dead letters kept per mailbox (newest last).
_MAX_DEAD_LETTERS = 100


# When a provider has dropped the stored cursor (the server was off longer than the
# provider keeps its change history), the watch starts a fresh feed and catches up from
# the inbox listing: every message received since the last good poll, less this margin
# for clock skew between us and the provider. Ingest de-duplicates the overlap.
_CATCH_UP_MARGIN = timedelta(hours=1)
#: Newest inbox messages listed for that catch-up (providers cap a page near here).
_CATCH_UP_LIMIT = 500
#: Pages walked to prime a fresh feed (a Graph delta re-sync can page).
_REPRIME_MAX_PAGES = 200

# How close to a subscription's expiry we proactively renew it inside the loop.
_SUBSCRIPTION_RENEW_MARGIN = timedelta(minutes=10)

# How many recent inbox messages to pull into the local store the first time a mailbox is
# watched. Provider delta feeds are forward-only (the priming poll returns nothing), so
# without this the local corpus — and therefore search, RAG and thread history — starts
# empty and only ever fills with mail that arrives after install.
_INITIAL_SYNC_ENV = "AUTOMAILIC_BACKFILL_MESSAGES"
_DEFAULT_INITIAL_SYNC_MESSAGES = 300
_INITIAL_SYNC_STATE_KEY = "initial_sync"

# "Sync now" (docs/mail-push.md): a sync pokes the mailbox's own poll loop and waits for that
# round — never a second, concurrent poll. Syncs that land together share one round, and a
# sync-triggered round that finished less than _SYNC_MIN_INTERVAL ago answers instead of
# polling again, so a button (or window refocus) can't hammer the provider.
_SYNC_MIN_INTERVAL_SECONDS = 5.0
_SYNC_TIMEOUT_SECONDS = 15.0


def _initial_sync_limit() -> int:
    raw = os.environ.get(_INITIAL_SYNC_ENV)
    if raw is None or not raw.strip():
        return _DEFAULT_INITIAL_SYNC_MESSAGES
    try:
        return max(0, int(raw))
    except ValueError:
        return _DEFAULT_INITIAL_SYNC_MESSAGES


def _error_text(error: object) -> str | None:
    """A sync report's problem as text (the HTTP route scrubs it before it leaves)."""
    if error is None:
        return None
    if isinstance(error, BaseException):
        return str(error) or type(error).__name__
    return str(error) or None


def _as_utc(value: datetime) -> datetime:
    """A listing date, compared as UTC (a naive one is taken to be UTC)."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class MailWatchSupervisor:
    """Background ingester: one poll loop per watchable mailbox.

    Construction takes the runtime services it needs (persistence enumeration,
    driver manager, conversation manager) plus a :class:`WatchStateStore` and a
    couple of tunables. ``start`` enumerates tenants × mailboxes and launches a
    task per watchable mailbox; ``stop`` cancels them. Webhook drivers also get a
    slow safety-net poll loop, and the webhook route drives them on-demand via
    :meth:`ingest_provider_message` / :meth:`drain`.
    """

    def __init__(
        self,
        runtime: object,
        watch_store: WatchStateStore,
        *,
        poll_interval: float = 30.0,
        webhook_safety_interval: float = 300.0,
        max_backoff: float = 300.0,
        notification_url: str | None = None,
        initial_sync_messages: int | None = None,
        min_sync_interval: float = _SYNC_MIN_INTERVAL_SECONDS,
    ) -> None:
        # ``runtime`` is a RuntimeServices; pull only the seams we need so the
        # supervisor stays loosely coupled and easy to fake in tests.
        self._persistence = runtime.persistence
        self._driver_manager = runtime.driver_manager
        self._conversation_manager = runtime.conversation_manager
        self._mail_index = getattr(runtime, "mail_catalog_service", None)
        self._delayed_actions = getattr(runtime, "delayed_action_service", None)
        self._store = watch_store
        self._poll_interval = poll_interval
        self._webhook_safety_interval = webhook_safety_interval
        self._max_backoff = max_backoff
        self._notification_url = notification_url
        self._initial_sync_messages = (
            _initial_sync_limit() if initial_sync_messages is None else max(0, initial_sync_messages)
        )
        self._tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._stopping = False
        # "Sync now", per mailbox: the event a poke sets to cut the loop's wait short, the
        # ticket the next round settles for the syncs waiting on it, the last sync-triggered
        # round (the rate limit), the lock that keeps polls strictly one at a time, and
        # whether a push subscription is live (the loop slows to the safety net only then).
        self._min_sync_interval = max(0.0, min_sync_interval)
        self._wakes: dict[tuple[str, str], asyncio.Event] = {}
        self._next_round: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = {}
        self._last_sync: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._inline_syncs: dict[tuple[str, str], asyncio.Task[dict[str, Any]]] = {}
        self._poll_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._push_live: dict[tuple[str, str], bool] = {}
        # Mailboxes whose last poll lost its connection. The cached driver can still say it
        # is connected (imaplib leaves a session whose socket broke in its old state), so
        # the next poll asks for a fresh connection instead of retrying the dead one.
        self._reconnect: set[tuple[str, str]] = set()
        # Consecutive ingest failures per (tenant, mailbox, provider message id). A message
        # that keeps failing is dead-lettered so the cursor can move past it.
        self._ingest_failures: dict[tuple[str, str, str], int] = {}
        self._started = False

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """Enumerate every watchable mailbox and launch its poll loop."""
        self._stopping = False
        self._started = True
        for tenant in await self._persistence.list_tenants():
            if await self._handed_off(tenant.id):
                # Another deployment owns this tenant's mail now (docs/migration.md): replaying
                # orphaned turns or polling here would act on mail twice.
                logger.info(
                    "mail-watch: tenant %s was handed off to another deployment; not watching its mail "
                    "(undo with 'automailic migrate resume')",
                    tenant.id,
                )
                continue
            # Durable-wake reconciliation (T01.7): replay any agent turns orphaned by
            # a crash. They run in the background (a few at a time) so startup and live
            # polling don't wait on them. Best-effort per tenant.
            reconciled: list[str] = []
            try:
                reconciled = await self._conversation_manager.reconcile_pending_wakes(
                    tenant.id, background=True
                )
                if reconciled:
                    logger.info(
                        "mail-watch: reconciled %d orphaned wake(s) for tenant %s",
                        len(reconciled),
                        tenant.id,
                    )
            except Exception:  # noqa: BLE001 - reconciliation must not block startup
                logger.exception("mail-watch: wake reconciliation failed for tenant %s", tenant.id)
            # The program's arrival work (copy, mark, move, `later:`) a stop cut off. The
            # conversations just re-run get theirs after their turn, so skip them here.
            try:
                await self._conversation_manager.resume_pending_arrivals(
                    tenant.id, exclude=set(reconciled)
                )
            except Exception:  # noqa: BLE001 - must not block startup
                logger.exception("mail-watch: resuming arrival work failed for tenant %s", tenant.id)
            # Reap orphaned RUNNING runs (T01.8): a crash mid-turn (e.g. during an
            # approval resume) leaves a run RUNNING with no executor, pinning the
            # conversation. Mark such runs FAILED — never re-execute — so the
            # conversation can move on. Best-effort per tenant.
            try:
                reaped = await self._conversation_manager.reap_stale_runs(tenant.id)
                if reaped:
                    logger.info(
                        "mail-watch: reaped %d orphaned run(s) for tenant %s",
                        len(reaped),
                        tenant.id,
                    )
            except Exception:  # noqa: BLE001 - reaping must not block startup
                logger.exception("mail-watch: run reaping failed for tenant %s", tenant.id)
            for mailbox in await self._persistence.list_mailboxes(tenant.id):
                # The internal system mailbox (chat/config surface) has no provider feed.
                if mailbox.provider == "system" or mailbox.settings.get("system_mailbox"):
                    continue
                try:
                    await self._start_mailbox(tenant.id, mailbox.id)
                except (AuthenticationError, AuthorizationError) as exc:
                    # Record it: tool readiness reads this to hide mailbox tools that
                    # cannot work until the user signs in again (restart_mailbox clears it).
                    await self._record_failure(tenant.id, mailbox.id, exc, fatal=True)
                    logger.warning(
                        "mail-watch: mailbox %s/%s needs re-authentication: %s", tenant.id, mailbox.id, exc
                    )
                except Exception:  # noqa: BLE001 - one bad mailbox must not stop the rest
                    logger.exception(
                        "mail-watch: failed to start mailbox %s/%s", tenant.id, mailbox.id
                    )

    async def _handed_off(self, tenant_id: str) -> bool:
        return await get_handoff(self._persistence, tenant_id) is not None

    async def _start_mailbox(self, tenant_id: str, mailbox_id: str) -> None:
        key = (tenant_id, mailbox_id)
        if key in self._tasks or await self._handed_off(tenant_id):
            return
        driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
        mode = watch_mode_for(driver.get_capabilities())
        if mode == "none":
            return
        interval = self._poll_interval
        # A driver may ask for a tighter cadence, never a looser one (e.g. the local
        # sandbox mailbox wants ~1 s so injected mail shows up promptly).
        preferred = watch_poll_interval_for(driver)
        if preferred is not None:
            interval = min(interval, preferred)
        if mode == "webhook":
            # Push is the fast path, not the only one: the loop drops to the slow safety-net
            # cadence only while a subscription is live (_round_interval). With no public
            # notification URL, or a subscription Graph refused, polling is how mail arrives,
            # so it keeps the normal cadence — and a refused subscription never stops it.
            try:
                await self._ensure_subscription(tenant_id, mailbox_id, driver)
            except (AuthenticationError, AuthorizationError):
                raise
            except Exception as exc:  # noqa: BLE001 - push is an optimisation over the poll
                logger.warning(
                    "mail-watch: push subscription failed for %s/%s; polling instead: %s",
                    tenant_id,
                    mailbox_id,
                    exc,
                )
        self._wakes[key] = asyncio.Event()
        self._tasks[key] = asyncio.create_task(
            self._poll_loop(tenant_id, mailbox_id, interval),
            name=f"mail-watch:{tenant_id}:{mailbox_id}",
        )

    async def restart_mailbox(self, tenant_id: str, mailbox_id: str) -> bool:
        """(Re)start one mailbox's watch after its credentials were (re)established.

        A watch that died on an auth error disabled its state and stopped its task; a
        fresh sign-in must bring it back without a server restart. Returns True when a
        watch task is running afterwards. Best-effort: never raises.
        """
        key = (tenant_id, mailbox_id)
        task = self._tasks.pop(key, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        try:
            state = await self._store.get_or_create(tenant_id, mailbox_id)
            if not state.enabled or state.last_error:
                state.enabled = True
                state.last_error = None
                state.consecutive_failures = 0
                await self._store.put(tenant_id, state)
            await self._start_mailbox(tenant_id, mailbox_id)
        except Exception:  # noqa: BLE001
            logger.exception("mail-watch: restart failed for %s/%s", tenant_id, mailbox_id)
            return False
        return key in self._tasks

    async def hand_off(self, tenant_id: str, *, note: str | None = None) -> dict[str, Any]:
        """Stop acting on ``tenant_id``'s mail because another deployment takes it over.

        Sets the durable handoff marker, then waits out any poll round already running for
        each mailbox: every round checks the marker under the mailbox's poll lock, so once
        this returns no round here will ingest (or advance a cursor) again, and a migration
        bundle built afterwards holds the final cursors. Persists across restarts until
        :meth:`resume_after_handoff` (``automailic migrate resume``)."""
        marker = {"at": utc_now().isoformat(), "note": note or "handed off to another deployment"}
        await self._persistence.set_config(tenant_id, HANDOFF_CONFIG_KEY, marker)
        for tenant_key, mailbox_id in list(self._tasks):
            if tenant_key != tenant_id:
                continue
            async with self._poll_lock((tenant_key, mailbox_id)):
                pass
        # Programs' `later:` actions check the marker too, before each one.
        if self._delayed_actions is not None:
            await self._delayed_actions.wait_for_entry_in_progress()
        for key in [key for key in self._tasks if key[0] == tenant_id]:
            task = self._tasks.pop(key)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        return marker

    async def resume_after_handoff(self, tenant_id: str) -> list[str]:
        """Undo :meth:`hand_off`: this deployment owns the tenant's mail again. Restarts the
        watches (they resume from their cursors). Returns the mailboxes now watched."""
        await self._persistence.delete_config(tenant_id, HANDOFF_CONFIG_KEY)
        started: list[str] = []
        if not self._started:
            return started
        for mailbox in await self._persistence.list_mailboxes(tenant_id):
            if mailbox.provider == "system" or mailbox.settings.get("system_mailbox"):
                continue
            if await self.restart_mailbox(tenant_id, mailbox.id):
                started.append(mailbox.id)
        return started

    async def stop(self) -> None:
        """Cancel all local tasks; leave provider subscriptions intact.

        Subscriptions must survive a restart, so we never tear them down on a
        normal shutdown — only the in-process tasks are cancelled.
        """
        self._stopping = True
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._started = False
        # No loop will run the rounds these syncs were waiting for: answer them now.
        for (_, mailbox_id), ticket in list(self._next_round.items()):
            if not ticket.done():
                ticket.set_result(self._pending_report(mailbox_id))
        self._next_round.clear()
        self._wakes.clear()

    # ------------------------------------------------------------------ #
    # Poll loop
    # ------------------------------------------------------------------ #

    async def _poll_loop(self, tenant_id: str, mailbox_id: str, interval: float) -> None:
        key = (tenant_id, mailbox_id)
        # The "Sync now" ticket this round answers (taken when the round starts, so a sync
        # that arrives mid-round waits for the next, fresh one), and what the round found.
        ticket: asyncio.Future[dict[str, Any]] | None = None
        new_messages = 0
        try:
            try:
                await self._maybe_initial_sync(tenant_id, mailbox_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a failed backfill must not stop live polling
                logger.exception("mail-watch: initial sync failed for %s/%s", tenant_id, mailbox_id)
            round_open = False
            while not self._stopping:
                if not round_open:
                    # Re-arm the wake before polling: a poke that lands during this round
                    # starts the next one straight away instead of being lost.
                    self._wake_event(key).clear()
                    ticket = self._next_round.pop(key, None)
                    new_messages = 0
                    round_open = True
                try:
                    drained, found = await self._poll_once(tenant_id, mailbox_id)
                except (AuthenticationError, AuthorizationError) as exc:
                    # Credentials are bad/expired: retrying is pointless and noisy —
                    # stop this mailbox's task and record why.
                    await self._record_failure(tenant_id, mailbox_id, exc, fatal=True)
                    logger.warning(
                        "mail-watch: stopping mailbox %s/%s after auth error: %s",
                        tenant_id,
                        mailbox_id,
                        exc,
                    )
                    report = await self._report(tenant_id, mailbox_id, "needs_sign_in", error=exc)
                    self._finish_round(key, ticket, report)
                    ticket = None
                    # Nothing polls this mailbox again until a new sign-in restarts it.
                    self._finish_round(key, self._next_round.pop(key, None), report)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    failures = await self._record_failure(tenant_id, mailbox_id, exc)
                    backoff = min(interval * (2 ** failures), self._max_backoff)
                    logger.warning(
                        "mail-watch: poll error for %s/%s (failure %d), backing off %.0fs: %s",
                        tenant_id,
                        mailbox_id,
                        failures,
                        backoff,
                        exc,
                    )
                    self._finish_round(key, ticket, await self._report(tenant_id, mailbox_id, "error", error=exc))
                    ticket = None
                    round_open = False
                    # A "Sync now" cuts the backoff short too: the user is asking to retry.
                    await self._between_rounds(key, backoff)
                    continue

                new_messages += found
                # Provider still has buffered pages: drain immediately rather than
                # waiting out the interval.
                if drained:
                    self._finish_round(key, ticket, self._ok_report(mailbox_id, new_messages))
                    ticket = None
                    round_open = False
                    await self._between_rounds(key, self._round_interval(key, interval))
        finally:
            # Cancelled mid-round (stop, restart): the sync waiting on it must not hang. It
            # hears "still syncing"; a restarted loop serves any sync queued for the next round.
            if ticket is not None and not ticket.done():
                ticket.set_result(self._pending_report(mailbox_id))

    def _round_interval(self, key: tuple[str, str], interval: float) -> float:
        """The wait until the next round: the normal cadence, or — only while a push
        subscription is live — the slower safety-net cadence (push delivers the rest)."""
        if self._push_live.get(key):
            return max(interval, self._webhook_safety_interval)
        return interval

    async def _between_rounds(self, key: tuple[str, str], seconds: float) -> None:
        """Wait between rounds; a "Sync now" poke (the mailbox's wake event) cuts it short."""
        wake = self._wakes.get(key)
        if wake is None:
            await asyncio.sleep(seconds)
            return
        try:
            await asyncio.wait_for(wake.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _wake_event(self, key: tuple[str, str]) -> asyncio.Event:
        wake = self._wakes.get(key)
        if wake is None:
            wake = self._wakes[key] = asyncio.Event()
        return wake

    def _poll_lock(self, key: tuple[str, str]) -> asyncio.Lock:
        lock = self._poll_locks.get(key)
        if lock is None:
            lock = self._poll_locks[key] = asyncio.Lock()
        return lock

    async def _poll_once(self, tenant_id: str, mailbox_id: str) -> tuple[bool, int]:
        """One poll pass: ``(fully_drained, new_messages)``. The feed is drained when the
        provider has no more buffered pages; new messages are the ones not stored before.
        Passes over one mailbox never overlap (loop, webhook drain, inline sync)."""
        key = (tenant_id, mailbox_id)
        async with self._poll_lock(key):
            if key in self._reconnect:
                logger.info("mail-watch: reconnecting %s/%s after a lost connection", tenant_id, mailbox_id)
                driver = await self._driver_manager.get_driver(tenant_id, mailbox_id, force_reconnect=True)
                self._reconnect.discard(key)
            else:
                driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
            try:
                return await self._poll_with(driver, tenant_id, mailbox_id)
            except Exception as exc:
                if _lost_connection(exc):
                    self._reconnect.add(key)
                raise

    async def _poll_with(self, driver: Any, tenant_id: str, mailbox_id: str) -> tuple[bool, int]:
        key = (tenant_id, mailbox_id)
        if await self._handed_off(tenant_id):
            return True, 0  # checked under the poll lock: see hand_off()
        state = await self._store.get_or_create(tenant_id, mailbox_id)
        if not state.enabled:
            return True, 0

        # Renew a near-expiry webhook subscription opportunistically.
        if state.subscription is not None:
            await self._maybe_renew_subscription(tenant_id, mailbox_id, driver, state)
        self._push_live[key] = self._subscription_live(state.subscription)

        try:
            result = await poll_for_changes(driver, mailbox_id, state.cursor)
        except CursorExpiredError as exc:
            return await self._recover_expired_cursor(driver, tenant_id, mailbox_id, state, exc)
        new_messages = await self._ingest_events(
            driver,
            tenant_id,
            mailbox_id,
            state,
            [event.provider_message_id for event in result.events if event.provider_message_id is not None],
        )

        if result.cursor is not None:
            state.cursor = result.cursor
        state.last_polled_at = utc_now()
        state.last_error = None
        state.consecutive_failures = 0
        await self._store.put(tenant_id, state)
        return result.fully_drained, new_messages

    async def _ingest_events(
        self,
        driver: Any,
        tenant_id: str,
        mailbox_id: str,
        state: WatchState,
        message_ids: list[str],
    ) -> int:
        """Ingest each changed message as live mail; returns how many were new. A message
        that keeps failing is dead-lettered; any other failure raises, so the round retries
        and the cursor stays put."""
        key = (tenant_id, mailbox_id)
        new_messages = 0
        for message_id in message_ids:
            try:
                ingested = await self._ingest_one(tenant_id, mailbox_id, message_id, driver=driver)
            except (AuthenticationError, AuthorizationError):
                raise  # mailbox-wide: stop and surface "needs sign-in", cursor untouched
            except EmailNotFoundError:
                # Gone between the change feed and the fetch (deleted/moved): nothing to ingest.
                logger.info("mail-watch: %s/%s vanished before fetch; skipping", mailbox_id, message_id)
                continue
            except Exception as exc:  # noqa: BLE001 - one bad message must not stall the mailbox
                if _lost_connection(exc):
                    raise  # the connection broke, not this message: reconnect, retry the round
                if not self._record_ingest_failure(key, state, message_id, exc):
                    raise  # retry the whole round (transient errors usually clear)
                continue
            self._ingest_failures.pop((*key, message_id), None)
            if not getattr(ingested, "deduplicated", False):
                new_messages += 1
        return new_messages

    async def _recover_expired_cursor(
        self,
        driver: Any,
        tenant_id: str,
        mailbox_id: str,
        state: WatchState,
        error: CursorExpiredError,
    ) -> tuple[bool, int]:
        """The provider no longer keeps the changes since our cursor (the server was off
        longer than its history lasts). Retrying that cursor can never work, so: start a
        fresh feed, then ingest, as live mail, every inbox message received since the last
        good poll. The fresh baseline comes first, so mail landing meanwhile is in both and
        ingest de-duplicates it. If anything fails, nothing is saved and the next round
        starts the recovery over (already-ingested mail is de-duplicated)."""
        logger.warning(
            "mail-watch: the change cursor for %s/%s has expired (%s); starting a fresh feed "
            "and catching up on mail received since %s",
            tenant_id, mailbox_id, error, state.last_polled_at.isoformat() if state.last_polled_at else "never",
        )
        cursor: str | None = None
        for _ in range(_REPRIME_MAX_PAGES):
            # Priming rounds report the feed's starting point, not new mail: their events
            # (a Graph re-sync lists the whole folder) are not ingested.
            primed = await poll_for_changes(driver, mailbox_id, cursor)
            cursor = primed.cursor or cursor
            if primed.fully_drained:
                break

        caught_up = listed = 0
        if state.last_polled_at is not None:
            since = state.last_polled_at - _CATCH_UP_MARGIN
            items = await driver.list_messages(mailbox_id, page_size=_CATCH_UP_LIMIT)
            listed = len(items)
            missed = sorted(
                (item for item in items if _as_utc(item.date) >= since),
                key=lambda item: _as_utc(item.date),
            )
            if missed and len(missed) == listed and listed >= _CATCH_UP_LIMIT:
                logger.warning(
                    "mail-watch: catch-up for %s/%s listed %d messages, all since %s; older "
                    "missed mail may remain unprocessed",
                    tenant_id, mailbox_id, listed, since.isoformat(),
                )
            caught_up = await self._ingest_events(
                driver, tenant_id, mailbox_id, state, [item.provider_message_id for item in missed]
            )

        state.cursor = cursor
        state.last_polled_at = utc_now()
        state.last_error = None
        state.consecutive_failures = 0
        state.extra["cursor_reset"] = {
            "at": state.last_polled_at.isoformat(),
            "reason": _error_text(error),
            "listed": listed,
            "caught_up": caught_up,
        }
        await self._store.put(tenant_id, state)
        logger.info(
            "mail-watch: recovered %s/%s from an expired cursor; %d missed message(s) ingested",
            tenant_id, mailbox_id, caught_up,
        )
        return True, caught_up

    def _record_ingest_failure(
        self, key: tuple[str, str], state: WatchState, message_id: str, exc: Exception
    ) -> bool:
        """Count a failed ingest of one message. Returns True once it has failed
        ``_MAX_INGEST_ATTEMPTS`` rounds in a row: the message is then dead-lettered (kept
        in ``state.extra["dead_letters"]`` for the operator) and the poll moves past it.
        Before that, False — the caller re-raises so the whole round retries with backoff
        and the cursor stays put."""
        failure_key = (*key, message_id)
        attempts = self._ingest_failures.get(failure_key, 0) + 1
        if attempts < _MAX_INGEST_ATTEMPTS:
            self._ingest_failures[failure_key] = attempts
            logger.warning(
                "mail-watch: ingest of %s/%s failed (attempt %d/%d): %s",
                key[1], message_id, attempts, _MAX_INGEST_ATTEMPTS, exc,
            )
            return False
        self._ingest_failures.pop(failure_key, None)
        logger.error(
            "mail-watch: dead-lettering %s/%s after %d failed attempts: %s",
            key[1], message_id, attempts, exc, exc_info=exc,
        )
        dead = [entry for entry in state.extra.get("dead_letters", []) if entry.get("provider_message_id") != message_id]
        dead.append(
            {
                "provider_message_id": message_id,
                "error": f"{type(exc).__name__}: {exc}"[:500],
                "at": utc_now().isoformat(),
            }
        )
        state.extra["dead_letters"] = dead[-_MAX_DEAD_LETTERS:]
        return True

    # ------------------------------------------------------------------ #
    # "Sync now" (docs/mail-push.md)
    # ------------------------------------------------------------------ #

    async def sync_now(
        self, tenant_id: str, mailbox_id: str, *, timeout: float = _SYNC_TIMEOUT_SECONDS
    ) -> dict[str, Any]:
        """Check one mailbox for new mail now — the inbox's Sync button.

        Pokes the mailbox's poll loop so its current wait (or error backoff) ends at once, then
        waits up to ``timeout`` for that round; never a second, concurrent poll. Syncs that
        land together share one round, and a sync-triggered round that finished less than
        ``min_sync_interval`` ago answers instead of polling again (``coalesced``). Never
        raises for the mailbox's own problems: returns ``{mailbox_id, status, new_messages,
        synced_at, error, coalesced}`` where ``status`` is ``ok``, ``pending`` (still running
        at the timeout), ``needs_sign_in`` (the watch stopped on a sign-in error; a new
        sign-in restarts it), ``error`` (the poll failed) or ``unsupported`` (no change feed).
        """
        key = (tenant_id, mailbox_id)
        recent = self._last_sync.get(key)
        if recent is not None and time.monotonic() - recent[0] < self._min_sync_interval:
            return {**recent[1], "coalesced": True}
        task = self._tasks.get(key)
        if task is None or task.done():
            state = await self._store.get(tenant_id, mailbox_id)
            if state is not None and not state.enabled:
                # Stopped on a sign-in error: polling again can't work until someone signs in.
                return await self._report(tenant_id, mailbox_id, "needs_sign_in", error=state.last_error)
            if not self._started:
                # No background watch in this process (mail watch turned off): poll inline.
                return await self._sync_inline(tenant_id, mailbox_id, timeout)
            problem = await self._start_for_sync(tenant_id, mailbox_id)
            if problem is not None:
                return problem
        ticket = self._next_round.get(key)
        coalesced = ticket is not None and not ticket.done()
        if ticket is None or ticket.done():
            ticket = asyncio.get_running_loop().create_future()
            self._next_round[key] = ticket
        self._wake_event(key).set()
        try:
            report = await asyncio.wait_for(asyncio.shield(ticket), timeout)
        except asyncio.TimeoutError:
            report = self._pending_report(mailbox_id)
        if report.get("status") == "pending":
            # The round is still running (a first-time backfill, a slow provider): say when
            # the mailbox last synced; the new mail arrives once the round completes.
            report = await self._report(tenant_id, mailbox_id, "pending")
        return {**report, "coalesced": coalesced}

    async def sync_summary(self, tenant_id: str, mailbox_id: str) -> dict[str, Any]:
        """What the inbox shows beside its Sync button, from the durable watch state alone
        (no provider call): ``{last_synced_at, sync_status}`` — when the mailbox last synced
        and ``ok`` / ``error`` / ``needs_sign_in`` (``None`` before its first sync)."""
        try:
            state = await self._store.get(tenant_id, mailbox_id)
        except Exception:  # noqa: BLE001 - an unreadable state reads as "never synced"
            state = None
        if state is None:
            return {"last_synced_at": None, "sync_status": None}
        if not state.enabled and state.last_error:
            status: str | None = "needs_sign_in"
        elif state.consecutive_failures and state.last_error:
            status = "error"
        else:
            status = "ok" if state.last_polled_at is not None else None
        synced = state.last_polled_at.isoformat() if state.last_polled_at is not None else None
        return {"last_synced_at": synced, "sync_status": status}

    async def _start_for_sync(self, tenant_id: str, mailbox_id: str) -> dict[str, Any] | None:
        """No watch loop runs for this mailbox (connected after start-up, or its start
        failed): start one so the sync has a round to wait on. Returns the report when
        that isn't possible, else None."""
        key = (tenant_id, mailbox_id)
        stale = self._tasks.get(key)
        if stale is not None and stale.done():
            self._tasks.pop(key, None)
        try:
            await self._start_mailbox(tenant_id, mailbox_id)
        except (AuthenticationError, AuthorizationError) as exc:
            await self._record_failure(tenant_id, mailbox_id, exc, fatal=True)
            return await self._report(tenant_id, mailbox_id, "needs_sign_in", error=exc)
        except Exception as exc:  # noqa: BLE001
            await self._record_failure(tenant_id, mailbox_id, exc)
            return await self._report(tenant_id, mailbox_id, "error", error=exc)
        if key not in self._tasks:
            return await self._report(tenant_id, mailbox_id, "unsupported")
        return None

    async def _sync_inline(self, tenant_id: str, mailbox_id: str, timeout: float) -> dict[str, Any]:
        """A sync with no background loop to poke: run one round in a task of its own
        (under the poll lock, like ``drain``); concurrent syncs share it."""
        key = (tenant_id, mailbox_id)
        running = self._inline_syncs.get(key)
        coalesced = running is not None and not running.done()
        if running is None or running.done():
            running = asyncio.create_task(
                self._inline_round(tenant_id, mailbox_id), name=f"mail-sync:{tenant_id}:{mailbox_id}"
            )
            self._inline_syncs[key] = running
        try:
            report = await asyncio.wait_for(asyncio.shield(running), timeout)
        except asyncio.TimeoutError:
            report = await self._report(tenant_id, mailbox_id, "pending")
        return {**report, "coalesced": coalesced}

    async def _inline_round(self, tenant_id: str, mailbox_id: str) -> dict[str, Any]:
        key = (tenant_id, mailbox_id)
        try:
            driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
            if watch_mode_for(driver.get_capabilities()) == "none":
                return await self._report(tenant_id, mailbox_id, "unsupported")
            new_messages = 0
            while True:
                drained, found = await self._poll_once(tenant_id, mailbox_id)
                new_messages += found
                if drained:
                    break
        except (AuthenticationError, AuthorizationError) as exc:
            await self._record_failure(tenant_id, mailbox_id, exc, fatal=True)
            report = await self._report(tenant_id, mailbox_id, "needs_sign_in", error=exc)
        except Exception as exc:  # noqa: BLE001
            await self._record_failure(tenant_id, mailbox_id, exc)
            report = await self._report(tenant_id, mailbox_id, "error", error=exc)
        else:
            report = self._ok_report(mailbox_id, new_messages)
        self._last_sync[key] = (time.monotonic(), report)
        return report

    def _finish_round(
        self,
        key: tuple[str, str],
        ticket: asyncio.Future[dict[str, Any]] | None,
        report: dict[str, Any],
    ) -> None:
        """Answer the syncs that waited on this round. Only sync-triggered rounds feed the
        rate limit: the loop's own rounds are already paced by its interval."""
        if ticket is None:
            return
        self._last_sync[key] = (time.monotonic(), report)
        if not ticket.done():
            ticket.set_result(report)

    async def _report(
        self, tenant_id: str, mailbox_id: str, status: str, *, error: object = None
    ) -> dict[str, Any]:
        """A sync outcome that did not (yet) poll successfully: ``synced_at`` is when the
        mailbox last did, from the watch state."""
        synced_at = (await self.sync_summary(tenant_id, mailbox_id))["last_synced_at"]
        return {
            "mailbox_id": mailbox_id,
            "status": status,
            "new_messages": 0,
            "synced_at": synced_at,
            "error": _error_text(error),
        }

    @staticmethod
    def _ok_report(mailbox_id: str, new_messages: int) -> dict[str, Any]:
        return {
            "mailbox_id": mailbox_id,
            "status": "ok",
            "new_messages": new_messages,
            "synced_at": utc_now().isoformat(),
            "error": None,
        }

    @staticmethod
    def _pending_report(mailbox_id: str) -> dict[str, Any]:
        return {"mailbox_id": mailbox_id, "status": "pending", "new_messages": 0, "synced_at": None, "error": None}

    # ------------------------------------------------------------------ #
    # Public helpers used by the webhook routes
    # ------------------------------------------------------------------ #

    async def ingest_provider_message(
        self, tenant_id: str, mailbox_id: str, provider_message_id: str
    ) -> None:
        """Ingest a single changed message id (webhook fan-out)."""
        if await self._handed_off(tenant_id):
            return  # the old subscription still points here; the new deployment has the mail
        await self._ingest_one(tenant_id, mailbox_id, provider_message_id)

    async def drain(self, tenant_id: str, mailbox_id: str) -> None:
        """Run one poll pass and ingest its changes (webhook "something changed").

        Keeps draining while the provider reports more buffered pages.
        """
        while True:
            drained, _ = await self._poll_once(tenant_id, mailbox_id)
            if drained:
                break

    async def find_mailbox_by_subscription(
        self, subscription_id: str
    ) -> tuple[str, str] | None:
        """Resolve ``(tenant_id, mailbox_id)`` from a provider subscription id."""
        return await self._store.find_by_subscription(subscription_id)

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    async def _ingest_one(
        self,
        tenant_id: str,
        mailbox_id: str,
        provider_message_id: str,
        *,
        driver: object | None = None,
    ) -> object:
        # Local import avoids a circular dependency (api.app imports the supervisor).
        from automailic.api.app import _make_attachment_fetcher

        if driver is None:
            driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
        message = await driver.get_message(mailbox_id, provider_message_id)
        # The agent turn runs in the background: the next message (or the webhook's reply
        # to the provider) must not wait minutes for it.
        result = await self._conversation_manager.ingest_message(
            mailbox_id,
            message,
            attachment_fetcher=_make_attachment_fetcher(
                driver, mailbox_id, message.provider_message_id
            ),
            background_wake=True,
            tenant_id=tenant_id,
        )
        if self._mail_index is not None:
            # New mail: bring the folder index up to date now (and so every open list),
            # including whatever the program did with it on arrival.
            folder, _, uid = provider_message_id.rpartition(":")
            self._mail_index.request_sync(tenant_id, mailbox_id, folder if folder and uid.isdigit() else "INBOX")
        return result

    async def _maybe_initial_sync(self, tenant_id: str, mailbox_id: str) -> None:
        """One-time historical pull of the most recent inbox mail into the local store.

        Runs only once per mailbox (recorded in the watch state) and only when the
        mailbox has never been polled (no cursor). Messages are ingested in *backfill*
        mode: stored, threaded and indexed, but no rules, classifiers or agent wakes —
        automation applies to mail that arrives from now on, not to history.
        """
        if self._initial_sync_messages <= 0:
            return
        state = await self._store.get_or_create(tenant_id, mailbox_id)
        # Keyed on the completion marker only: the live poll may already have advanced the
        # cursor (it does so on the priming round) before the first successful backfill.
        if not state.enabled or state.extra.get(_INITIAL_SYNC_STATE_KEY):
            return
        stats = await self.initial_sync(tenant_id, mailbox_id, limit=self._initial_sync_messages)
        # "What did we already tell them" lives in Sent: pull it too, so local search and
        # thread history cover both directions (the live watch covers the inbox only).
        sent_folder = await self._sent_folder_for(tenant_id, mailbox_id)
        if sent_folder:
            try:
                sent_stats = await self.initial_sync(
                    tenant_id, mailbox_id, limit=self._initial_sync_messages, folder=sent_folder
                )
                stats = {**stats, **{f"sent_{k}": v for k, v in sent_stats.items()}}
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("mail-watch: sent-folder backfill failed for %s/%s: %s", tenant_id, mailbox_id, exc)
        if stats.get("listed", 0) and stats.get("ingested", 0) + stats.get("skipped", 0) == 0:
            # Nothing landed (e.g. the connection dropped mid-sync): leave the marker unset so
            # the next start retries instead of recording a "done" that indexed nothing.
            logger.warning(
                "mail-watch: initial sync for %s/%s stored nothing (%s); will retry on next start",
                tenant_id, mailbox_id, stats,
            )
            return
        state = await self._store.get_or_create(tenant_id, mailbox_id)
        state.extra[_INITIAL_SYNC_STATE_KEY] = {"completed_at": utc_now().isoformat(), **stats}
        await self._store.put(tenant_id, state)

    _SENT_FOLDER_NAMES = ("sent items", "sent", "sent mail", "[gmail]/sent mail", "sentitems")

    async def _sent_folder_for(self, tenant_id: str, mailbox_id: str) -> str | None:
        """The provider's sent folder id/name, or None if it can't be identified."""
        try:
            driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
            folders = await driver.list_folders(mailbox_id)
        except Exception:  # noqa: BLE001
            return None
        for entry in folders or []:
            name = entry if isinstance(entry, str) else getattr(entry, "name", None)
            ident = None if isinstance(entry, str) else getattr(entry, "id", None)
            if isinstance(name, str) and name.strip().lower() in self._SENT_FOLDER_NAMES:
                return ident or name
        return None

    async def initial_sync(
        self, tenant_id: str, mailbox_id: str, *, limit: int, folder: str | None = None
    ) -> dict[str, int]:
        """Pull up to ``limit`` recent messages from ``folder`` (default inbox) into the
        local store in backfill mode. Returns ``{"listed", "ingested", "skipped", "failed"}``.
        Also exposed so an operator/agent can widen the window later."""
        driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
        listed = ingested = skipped = failed = 0
        # ``list_messages`` returns one page and no continuation token, so ask for the
        # whole window in one page (providers cap it; that cap becomes the window).
        items = await driver.list_messages(mailbox_id, folder=folder, page_size=limit)
        seen: set[str] = set()
        for item in items:
            if listed >= limit:
                break
            provider_message_id = getattr(item, "provider_message_id", None)
            if not provider_message_id or provider_message_id in seen:
                continue
            seen.add(provider_message_id)
            listed += 1
            try:
                # Re-resolve per message: the UI's connection heartbeat may force a
                # reconnect (closing the instance we were holding) while this runs.
                driver = await self._driver_manager.get_driver(tenant_id, mailbox_id)
                message = await driver.get_message(mailbox_id, provider_message_id)
                result = await self._conversation_manager.ingest_message(
                    mailbox_id, message, backfill=True, tenant_id=tenant_id
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad message must not abort the sync
                failed += 1
                logger.warning(
                    "mail-watch: backfill skipped %s/%s message %s: %s",
                    tenant_id, mailbox_id, provider_message_id, exc,
                )
                continue
            if getattr(result, "deduplicated", False):
                skipped += 1
            else:
                ingested += 1
        logger.info(
            "mail-watch: initial sync for %s/%s listed=%d ingested=%d skipped=%d failed=%d",
            tenant_id, mailbox_id, listed, ingested, skipped, failed,
        )
        return {"listed": listed, "ingested": ingested, "skipped": skipped, "failed": failed}

    async def _ensure_subscription(
        self, tenant_id: str, mailbox_id: str, driver: object
    ) -> None:
        state = await self._store.get_or_create(tenant_id, mailbox_id)
        if state.subscription is not None and not self._subscription_expiring(state.subscription):
            return
        if not self._notification_url:
            logger.warning(
                "mail-watch: no notification_url configured; skipping subscription for %s/%s",
                tenant_id,
                mailbox_id,
            )
            return
        client_state = secrets.token_urlsafe(24)
        try:
            handle = await driver.create_subscription(
                mailbox_id, self._notification_url, client_state=client_state
            )
        except NotImplementedError:
            return
        state.subscription = handle
        await self._store.put(tenant_id, state)

    async def _maybe_renew_subscription(
        self, tenant_id: str, mailbox_id: str, driver: object, state: WatchState
    ) -> None:
        if state.subscription is None or not self._subscription_expiring(state.subscription):
            return
        try:
            renewed = await driver.renew_subscription(mailbox_id, state.subscription)
        except NotImplementedError:
            return
        except (AuthenticationError, AuthorizationError):
            raise
        except Exception:  # noqa: BLE001 - renewal failure must not break the poll
            logger.exception(
                "mail-watch: subscription renewal failed for %s/%s", tenant_id, mailbox_id
            )
            return
        state.subscription = renewed
        # Persisted by the caller (_poll_once) after the poll completes.

    @staticmethod
    def _subscription_expiring(handle: SubscriptionHandle) -> bool:
        if handle.expires_at is None:
            return False
        return handle.expires_at - utc_now() <= _SUBSCRIPTION_RENEW_MARGIN

    @staticmethod
    def _subscription_live(handle: SubscriptionHandle | None) -> bool:
        """A subscription the provider should still be pushing through (not yet expired)."""
        if handle is None:
            return False
        return handle.expires_at is None or handle.expires_at > utc_now()

    async def _record_failure(
        self, tenant_id: str, mailbox_id: str, exc: Exception, *, fatal: bool = False
    ) -> int:
        try:
            state = await self._store.get_or_create(tenant_id, mailbox_id)
            state.consecutive_failures += 1
            state.last_error = f"{type(exc).__name__}: {exc}"
            if fatal:
                state.enabled = False
            await self._store.put(tenant_id, state)
            return state.consecutive_failures
        except Exception:  # noqa: BLE001
            logger.exception("mail-watch: failed to record failure for %s/%s", tenant_id, mailbox_id)
            return 1
