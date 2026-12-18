"""Stable contract for the mail-watch ingestion subsystem (WS-MW Component 1).

Everything the MailWatchSupervisor (Component 2) and the per-driver feature work
(Component 4) code against lives here. Keep this module additive — it is the
serialization point the rest of the workstream depends on.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import Field

from automailic.email import (
    AsyncEmailDriver,
    DriverCapabilities,
    EmailModel,
    MailPollResult,
    SubscriptionHandle,
)
from automailic.persistence.base import AsyncPersistenceDriver

# Config key (scoped to ``scope_type="mailbox"``, ``scope_id=mailbox_id``) under
# which the durable watch state for a mailbox is stored.
WATCH_STATE_KEY = "mail_watch_state"
WATCH_STATE_SCOPE = "mailbox"


# Tenant-scoped config key set when this deployment has handed its mail off to another one
# (``automailic migrate export``, docs/migration.md). While it is set the supervisor polls no
# mailbox, so two deployments never act on the same mail. Value: ``{"at": iso, "note": str}``.
HANDOFF_CONFIG_KEY = "deployment.handoff"


async def get_handoff(persistence: AsyncPersistenceDriver, tenant_id: str) -> dict[str, Any] | None:
    """The handoff marker for ``tenant_id``, or None while this deployment owns its mail."""
    value = await persistence.get_config(tenant_id, HANDOFF_CONFIG_KEY)
    return value if isinstance(value, dict) else None


class WatchState(EmailModel):
    """Durable, per-mailbox ingest state owned by the supervisor.

    Persisted between polls (and across restarts) so the supervisor never
    re-ingests the whole mailbox and resumes the provider feed exactly where it
    left off. This is the fix for the in-memory cursors the driver ``watch``
    threads hold today.
    """

    mailbox_id: str
    enabled: bool = True
    # Opaque provider resume token (Graph deltaLink, IMAP UID high-water mark,
    # Gmail historyId). ``None`` until the first successful poll.
    cursor: str | None = None
    # Present only for ``watch_mode == "webhook"`` providers.
    subscription: SubscriptionHandle | None = None
    last_polled_at: datetime | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    extra: dict[str, Any] = Field(default_factory=dict)


class WatchStateStore:
    """Persistence-backed CRUD for :class:`WatchState`.

    Thin wrapper over the config table (``get_config``/``set_config``/
    ``delete_config``) keyed per mailbox. No enumeration here — the supervisor
    enumerates mailboxes via ``persistence.list_mailboxes`` and asks for each.
    """

    def __init__(self, persistence: AsyncPersistenceDriver) -> None:
        self._persistence = persistence

    async def get(self, tenant_id: str, mailbox_id: str) -> WatchState | None:
        raw = await self._persistence.get_config(
            tenant_id,
            WATCH_STATE_KEY,
            scope_type=WATCH_STATE_SCOPE,
            scope_id=mailbox_id,
        )
        if raw is None:
            return None
        return WatchState.model_validate(raw)

    async def get_or_create(self, tenant_id: str, mailbox_id: str) -> WatchState:
        existing = await self.get(tenant_id, mailbox_id)
        if existing is not None:
            return existing
        state = WatchState(mailbox_id=mailbox_id)
        await self.put(tenant_id, state)
        return state

    async def put(self, tenant_id: str, state: WatchState) -> WatchState:
        await self._persistence.set_config(
            tenant_id,
            WATCH_STATE_KEY,
            state.model_dump(mode="json"),
            scope_type=WATCH_STATE_SCOPE,
            scope_id=state.mailbox_id,
        )
        return state

    async def delete(self, tenant_id: str, mailbox_id: str) -> bool:
        return await self._persistence.delete_config(
            tenant_id,
            WATCH_STATE_KEY,
            scope_type=WATCH_STATE_SCOPE,
            scope_id=mailbox_id,
        )

    async def find_by_subscription(self, subscription_id: str) -> tuple[str, str] | None:
        """Resolve ``(tenant_id, mailbox_id)`` from a provider subscription id.

        Scans persisted watch states across tenants × mailboxes. Fine at the
        single-user / small-fleet scale this runs at; a reverse index can replace
        it if a deployment ever grows enough mailboxes to care.
        """
        for tenant in await self._persistence.list_tenants():
            for mailbox in await self._persistence.list_mailboxes(tenant.id):
                state = await self.get(tenant.id, mailbox.id)
                if (
                    state is not None
                    and state.subscription is not None
                    and state.subscription.id == subscription_id
                ):
                    return (tenant.id, mailbox.id)
        return None


def watch_mode_for(capabilities: DriverCapabilities) -> str:
    """The effective watch mode for a driver.

    ``watch_mode`` is the single source of truth: a driver opts into supervisor
    ingestion by setting it (and implementing the matching seam methods). A
    driver left at the default ``"none"`` is skipped even if it advertises
    ``push_notifications``/``delta_sync`` for the on-demand mail surface — those
    flags describe the live mailbox API, not the watch seam.
    """
    return capabilities.watch_mode


def watch_poll_interval_for(driver: object) -> float | None:
    """A driver's preferred poll cadence in seconds, or ``None`` for the supervisor default.

    A driver opts in with a numeric ``watch_poll_interval_seconds`` attribute. The
    supervisor's default interval exists to spare remote providers' rate limits; a source
    that is free to poll — the local sandbox mailbox is a directory on disk — can ask to be
    polled every second or so, so injected mail is picked up promptly.
    """
    value = getattr(driver, "watch_poll_interval_seconds", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


async def poll_for_changes(
    driver: AsyncEmailDriver,
    mailbox_id: str,
    since_state: str | None,
) -> MailPollResult:
    """Driver-agnostic poll the supervisor calls every tick.

    Every driver inherits a working ``poll_changes`` from the driver protocol
    (the default wraps legacy ``poll`` and recovers its cursor); delta/webhook
    drivers override it to report an authoritative cursor. This indirection is
    the single entry point the supervisor depends on.
    """
    return await driver.poll_changes(mailbox_id, since_state)
