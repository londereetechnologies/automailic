"""Mailbox-backed driver construction from persisted configuration."""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Callable, Protocol

from pydantic import BaseModel, ConfigDict, Field

from automailic.domain import Mailbox
from automailic.drivers.gmail import GmailApiDriver, GmailApiDriverConfig
from automailic.drivers.graph import MicrosoftGraphDriver, MicrosoftGraphDriverConfig
from automailic.drivers.imap_smtp import ImapSmtpDriver, ImapSmtpDriverConfig
from automailic.drivers.local import (
    LOCAL_PROVIDER,
    LocalMailDriver,
    LocalMailDriverConfig,
    local_mail_root_for_persistence,
)
from automailic.drivers.message_refs import MessageIdFallbackDriver, MessageRefRecovery
from automailic.email import (
    AsyncEmailDriver,
    AuthenticationError,
    CredentialBundle,
    CredentialProvider,
    EmailDriver,
    ensure_async_email_driver,
)
from automailic.persistence.base import SyncPersistenceDriver

logger = logging.getLogger(__name__)

#: How long to wait for the call in progress on a shared connection.
_BUSY_SECONDS = 5.0


class DriverManagerModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MailboxConnectionConfig(DriverManagerModel):
    provider: str | None = None
    driver_config: dict[str, Any] = Field(default_factory=dict)
    credential_ref: str | None = None
    credentials: CredentialBundle | None = None


class DriverBuilder(Protocol):
    def __call__(
        self,
        mailbox: Mailbox,
        connection: MailboxConnectionConfig,
        credential_provider: CredentialProvider | None,
    ) -> EmailDriver: ...


class PersistedMailboxCredentialProvider(CredentialProvider):
    def __init__(self, persistence: SyncPersistenceDriver, tenant_id: str) -> None:
        self._persistence = persistence
        self._tenant_id = tenant_id

    def get_credentials(self, mailbox_id: str) -> CredentialBundle:
        mailbox = self._persistence.get_mailbox(self._tenant_id, mailbox_id)
        connection = _resolve_connection_config(self._persistence, mailbox)
        if connection.credentials is not None:
            return connection.credentials
        credential_ref = connection.credential_ref or mailbox.settings.get("credential_ref")
        if credential_ref is None:
            raise AuthenticationError(f"no credentials configured for mailbox {mailbox_id!r}")
        raw_credentials = self._persistence.get_config(self._tenant_id, credential_ref)
        if raw_credentials is None:
            raise AuthenticationError(f"credential ref {credential_ref!r} not found")
        return CredentialBundle.model_validate(raw_credentials)

    def write_credentials(self, mailbox_id: str, partial_values: dict[str, Any]) -> None:
        """Merge a partial credential update (e.g. a rotated delegated token) back into
        the stored bundle so it survives restarts and is shared across drivers. A no-op
        when credentials are configured inline rather than via a config ref."""
        mailbox = self._persistence.get_mailbox(self._tenant_id, mailbox_id)
        connection = _resolve_connection_config(self._persistence, mailbox)
        credential_ref = connection.credential_ref or mailbox.settings.get("credential_ref")
        if credential_ref is None:
            return
        raw = self._persistence.get_config(self._tenant_id, credential_ref)
        bundle = CredentialBundle.model_validate(raw) if raw is not None else CredentialBundle(kind="microsoft_graph")
        merged = {**bundle.values, **partial_values}
        self._persistence.set_config(
            self._tenant_id,
            credential_ref,
            bundle.model_copy(update={"values": merged}).model_dump(mode="json"),
        )


class PersistedMailboxDriverManager:
    def __init__(
        self,
        persistence: SyncPersistenceDriver,
        *,
        provider_builders: dict[str, DriverBuilder] | None = None,
        credential_provider_factory: Callable[[str], CredentialProvider] | None = None,
    ) -> None:
        self._persistence = persistence
        self._provider_builders = self._build_provider_builders(provider_builders or {})
        self._credential_provider_factory = credential_provider_factory or (
            lambda tenant_id: PersistedMailboxCredentialProvider(self._persistence, tenant_id)
        )
        self._drivers: dict[tuple[str, str], EmailDriver] = {}

    def get_driver(
        self,
        tenant_id: str,
        mailbox_id: str,
        *,
        force_reconnect: bool = False,
    ) -> EmailDriver:
        cache_key = (tenant_id, mailbox_id)
        if force_reconnect:
            self.close_mailbox(tenant_id, mailbox_id)

        cached = self._drivers.get(cache_key)
        if cached is not None and cached.is_connected():
            return cached

        driver, credentials = self.build_unconnected_driver(tenant_id, mailbox_id)
        # Synchronous connect path — used by sync drivers (IMAP/SMTP). Drivers whose
        # connect() is a coroutine (Gmail and other native-async drivers) are driven
        # through AsyncPersistedMailboxDriverManager, which awaits connect instead.
        driver.connect(credentials)
        self._drivers[cache_key] = driver
        return driver

    def build_unconnected_driver(
        self, tenant_id: str, mailbox_id: str
    ) -> tuple[EmailDriver, CredentialBundle]:
        """Resolve config + build the driver and fetch its credentials, without
        connecting or caching. The connect step is owned by the caller so the async
        manager can ``await`` an async driver's connect while the sync path calls it
        directly."""
        mailbox = self._persistence.get_mailbox(tenant_id, mailbox_id)
        connection = _resolve_connection_config(self._persistence, mailbox)
        provider_key = _normalize_provider(connection.provider or mailbox.provider)
        builder = self._provider_builders.get(provider_key)
        if builder is None:
            raise ValueError(f"unsupported mailbox provider {mailbox.provider!r}")

        credential_provider = self._credential_provider_factory(tenant_id)
        driver = builder(mailbox, connection, credential_provider)
        return driver, credential_provider.get_credentials(mailbox.id)

    def close_mailbox(self, tenant_id: str, mailbox_id: str) -> None:
        driver = self._drivers.pop((tenant_id, mailbox_id), None)
        if driver is not None:
            driver.disconnect()

    def close(self) -> None:
        for tenant_id, mailbox_id in list(self._drivers):
            self.close_mailbox(tenant_id, mailbox_id)

    def get_connection_config(self, tenant_id: str, mailbox_id: str) -> MailboxConnectionConfig:
        mailbox = self._persistence.get_mailbox(tenant_id, mailbox_id)
        return _resolve_connection_config(self._persistence, mailbox)

    def _build_provider_builders(
        self, overrides: dict[str, DriverBuilder]
    ) -> dict[str, DriverBuilder]:
        builders: dict[str, DriverBuilder] = {
            "imap": self._build_imap_smtp_driver,
            "imap_smtp": self._build_imap_smtp_driver,
            "graph": self._build_graph_driver,
            "microsoft_graph": self._build_graph_driver,
            "gmail": self._build_gmail_driver,
            "gmail_api": self._build_gmail_driver,
            # Directory-backed sandbox mailbox for demos/trials/tests (drivers/local.py).
            LOCAL_PROVIDER: self._build_local_driver,
        }
        for provider, builder in overrides.items():
            builders[_normalize_provider(provider)] = builder
        return builders

    def _build_imap_smtp_driver(
        self,
        mailbox: Mailbox,
        connection: MailboxConnectionConfig,
        credential_provider: CredentialProvider | None,
    ) -> EmailDriver:
        config = {**connection.driver_config}
        config.setdefault("mailbox_id", mailbox.id)
        config.setdefault("email_address", mailbox.address)
        config.setdefault("display_name", mailbox.settings.get("display_name"))
        return ImapSmtpDriver(ImapSmtpDriverConfig.model_validate(config))

    def _build_graph_driver(
        self,
        mailbox: Mailbox,
        connection: MailboxConnectionConfig,
        credential_provider: CredentialProvider | None,
    ) -> EmailDriver:
        config = {**connection.driver_config}
        config.setdefault("mailbox_id", mailbox.id)
        config.setdefault("email_address", mailbox.address)
        # Let the driver persist rotated delegated refresh tokens through the provider.
        writeback = None
        if isinstance(credential_provider, PersistedMailboxCredentialProvider):
            provider = credential_provider
            writeback = lambda values, _mailbox_id=mailbox.id: provider.write_credentials(_mailbox_id, values)
        return MicrosoftGraphDriver(
            MicrosoftGraphDriverConfig.model_validate(config),
            credential_provider=credential_provider,
            credential_writeback=writeback,
        )

    def _build_gmail_driver(
        self,
        mailbox: Mailbox,
        connection: MailboxConnectionConfig,
        credential_provider: CredentialProvider | None,
    ) -> EmailDriver:
        config = {**connection.driver_config}
        config.setdefault("mailbox_id", mailbox.id)
        config.setdefault("email_address", mailbox.address)
        # Let the driver persist a refreshed delegated token through the provider.
        writeback = None
        if isinstance(credential_provider, PersistedMailboxCredentialProvider):
            provider = credential_provider
            writeback = lambda values, _mailbox_id=mailbox.id: provider.write_credentials(_mailbox_id, values)
        return GmailApiDriver(
            GmailApiDriverConfig.model_validate(config),
            credential_provider=credential_provider,
            credential_writeback=writeback,
        )

    def _build_local_driver(
        self,
        mailbox: Mailbox,
        connection: MailboxConnectionConfig,
        credential_provider: CredentialProvider | None,
    ) -> EmailDriver:
        config = {**connection.driver_config}
        config.setdefault("mailbox_id", mailbox.id)
        config.setdefault("email_address", mailbox.address)
        config.setdefault("display_name", mailbox.settings.get("display_name"))
        # Provisioning records the sandbox root explicitly; otherwise it lives beside the
        # workspace database (<data_dir>/local-mail, where `automailic mail` delivers).
        if not config.get("root_dir"):
            config["root_dir"] = str(local_mail_root_for_persistence(self._persistence))
        return LocalMailDriver(LocalMailDriverConfig.model_validate(config))  # type: ignore[return-value]


class AsyncPersistedMailboxDriverManager:
    def __init__(self, manager: PersistedMailboxDriverManager) -> None:
        self._manager = manager
        # Set at bootstrap: drivers come back wrapped so a message call whose stored provider
        # id has gone stale is retried with the id found by its Message-ID (message_refs.py).
        self._message_ref_recovery: MessageRefRecovery | None = None

    @property
    def sync_manager(self) -> PersistedMailboxDriverManager:
        return self._manager

    def set_message_ref_recovery(self, recovery: MessageRefRecovery | None) -> None:
        self._message_ref_recovery = recovery

    def _with_fallback(self, tenant_id: str, driver: AsyncEmailDriver) -> AsyncEmailDriver:
        if self._message_ref_recovery is None:
            return driver
        return MessageIdFallbackDriver(  # type: ignore[return-value]
            driver, tenant_id=tenant_id, recovery=self._message_ref_recovery
        )

    async def get_driver(
        self,
        tenant_id: str,
        mailbox_id: str,
        *,
        force_reconnect: bool = False,
    ) -> AsyncEmailDriver:
        cache_key = (tenant_id, mailbox_id)
        if force_reconnect:
            await self.close_mailbox(tenant_id, mailbox_id)

        cached = self._manager._drivers.get(cache_key)
        if cached is not None and cached.is_connected():
            return self._with_fallback(tenant_id, ensure_async_email_driver(cached))
        async with self._connect_lock(cache_key):
            cached = self._manager._drivers.get(cache_key)
            if cached is not None and cached.is_connected():
                return self._with_fallback(tenant_id, ensure_async_email_driver(cached))
            return await self._connect_driver(tenant_id, mailbox_id, cache_key)

    def _connect_lock(self, cache_key: tuple[str, str]) -> asyncio.Lock:
        """One connect per mailbox at a time: requests arriving together at startup must
        share one connection, not each open (and orphan) their own."""
        locks = self._manager.__dict__.setdefault("_connect_locks", {})
        return locks.setdefault((id(asyncio.get_running_loop()), cache_key), asyncio.Lock())

    async def check_connection(self, tenant_id: str, mailbox_id: str) -> None:
        """Prove the stored settings and credentials work by signing in with them; raises
        what the sign-in raised.

        The sign-in happens on a connection of its own. The shared one may be in the middle
        of a mail catch-up or an agent's tool call, and dropping it for a check breaks that
        work. It is replaced only when it needs to be: the stored login changed since it
        connected, or it no longer answers."""
        cache_key = (tenant_id, mailbox_id)
        async with self._connect_lock(cache_key):
            shared = self._manager._drivers.get(cache_key)
            if shared is None or not shared.is_connected():
                await self._connect_driver(tenant_id, mailbox_id, cache_key)
                return
            probe, credentials = await asyncio.to_thread(
                self._manager.build_unconnected_driver, tenant_id, mailbox_id
            )
            try:
                await _connect(probe, credentials)
            except BaseException:
                if probe is not shared:
                    await _release(probe)
                raise
            if probe is shared:  # a builder that hands out one driver object
                return
            if _same_login(probe, shared) and await _still_usable(shared):
                await _release(probe)
                return
            self._manager._drivers[cache_key] = probe
            replaced = [shared, self._bulk.pop(cache_key, None)]
        for driver in replaced:
            if driver is not None:
                await _release(driver)

    async def _connect_driver(self, tenant_id: str, mailbox_id: str, cache_key: tuple[str, str]) -> AsyncEmailDriver:
        # Build off the event loop (config + credential reads hit sync persistence),
        # then drive connect natively: await it for async drivers (Gmail), or run a
        # sync driver's connect in a worker thread (IMAP/SMTP).
        driver, credentials = await asyncio.to_thread(
            self._manager.build_unconnected_driver, tenant_id, mailbox_id
        )
        await _connect(driver, credentials)
        self._manager._drivers[cache_key] = driver
        return self._with_fallback(tenant_id, ensure_async_email_driver(driver))

    async def get_bulk_driver(self, tenant_id: str, mailbox_id: str) -> AsyncEmailDriver:
        """A second connection to the mailbox for long bulk work (catalog scans, batch
        moves), so it doesn't hold the connection the mail watcher, the agent's mail tools
        and the inbox UI share. Only connection-bound drivers (IMAP) get one: an API driver
        (Gmail API, Graph) has no single connection to hold, so the usual one is returned."""
        primary = await self.get_driver(tenant_id, mailbox_id)
        cached = self._bulk.get((tenant_id, mailbox_id))
        if cached is not None:
            # A bulk connection sits idle between batches, and one that timed out mid-command
            # still reports itself connected; check it answers before handing it out.
            if cached.is_connected() and await _answers(cached):
                return ensure_async_email_driver(cached)
            self._bulk.pop((tenant_id, mailbox_id), None)
            await asyncio.to_thread(_quietly_disconnect, cached)
        driver, credentials = await asyncio.to_thread(
            self._manager.build_unconnected_driver, tenant_id, mailbox_id
        )
        if not hasattr(driver, "serial_lock") or inspect.iscoroutinefunction(driver.connect):
            return primary
        await asyncio.to_thread(driver.connect, credentials)
        self._bulk[(tenant_id, mailbox_id)] = driver
        return ensure_async_email_driver(driver)

    @property
    def _bulk(self) -> dict[tuple[str, str], Any]:
        bulk = getattr(self._manager, "_bulk_drivers", None)
        if bulk is None:
            bulk = {}
            self._manager._bulk_drivers = bulk  # type: ignore[attr-defined]
        return bulk

    async def close_mailbox(self, tenant_id: str, mailbox_id: str) -> None:
        for driver in (
            self._manager._drivers.pop((tenant_id, mailbox_id), None),
            self._bulk.pop((tenant_id, mailbox_id), None),
        ):
            if driver is None:
                continue
            if inspect.iscoroutinefunction(driver.disconnect):
                await driver.disconnect()
            else:
                await asyncio.to_thread(_disconnect_between_calls, driver)

    async def close(self) -> None:
        for tenant_id, mailbox_id in {*self._manager._drivers, *self._bulk}:
            await self.close_mailbox(tenant_id, mailbox_id)

    async def get_connection_config(self, tenant_id: str, mailbox_id: str) -> MailboxConnectionConfig:
        return await asyncio.to_thread(self._manager.get_connection_config, tenant_id, mailbox_id)


def ensure_async_driver_manager(
    manager: PersistedMailboxDriverManager | AsyncPersistedMailboxDriverManager,
) -> AsyncPersistedMailboxDriverManager:
    if isinstance(manager, AsyncPersistedMailboxDriverManager):
        return manager
    return AsyncPersistedMailboxDriverManager(manager)


def _resolve_connection_config(
    persistence: SyncPersistenceDriver,
    mailbox: Mailbox,
) -> MailboxConnectionConfig:
    raw_connection: Any | None = None
    if mailbox.connection_config_ref is not None:
        raw_connection = persistence.get_config(mailbox.tenant_id, mailbox.connection_config_ref)
    elif "connection" in mailbox.settings:
        raw_connection = mailbox.settings["connection"]

    if raw_connection is None:
        return MailboxConnectionConfig(provider=mailbox.provider)
    if isinstance(raw_connection, MailboxConnectionConfig):
        normalized = raw_connection
    elif isinstance(raw_connection, dict) and (
        "driver_config" in raw_connection
        or "credential_ref" in raw_connection
        or "credentials" in raw_connection
        or "provider" in raw_connection
    ):
        normalized = MailboxConnectionConfig.model_validate(raw_connection)
    else:
        normalized = MailboxConnectionConfig(provider=mailbox.provider, driver_config=dict(raw_connection))
    if normalized.provider is None:
        return normalized.model_copy(update={"provider": mailbox.provider})
    return normalized


def _normalize_provider(provider: str) -> str:
    return provider.strip().lower()


async def _answers(driver: Any) -> bool:
    """Whether a cached connection still answers (IMAP NOOP). Drivers without a health check
    are taken at their word."""
    if not callable(getattr(driver, "health_check", None)):
        return True
    try:
        await ensure_async_email_driver(driver).health_check()
    except Exception:  # noqa: BLE001 - any failure means: reconnect
        logger.warning("mail connection stopped answering; reconnecting", exc_info=True)
        return False
    return True


def _quietly_disconnect(driver: Any) -> None:
    try:
        _disconnect_between_calls(driver)
    except Exception:  # noqa: BLE001 - the connection is already broken
        pass


async def _connect(driver: Any, credentials: CredentialBundle) -> None:
    if inspect.iscoroutinefunction(driver.connect):
        await driver.connect(credentials)
    else:
        await asyncio.to_thread(driver.connect, credentials)


def _same_login(one: Any, other: Any) -> bool:
    """Whether two drivers were connected with the same settings and credentials."""
    return all(
        getattr(one, name, None) == getattr(other, name, None) for name in ("_config", "_credentials")
    )


async def _still_usable(shared: Any) -> bool:
    """Whether to keep the shared connection. Only a connection-bound driver (IMAP) can go
    dead while it says it is connected. One too busy to answer in time is in use: keep it."""
    if not hasattr(shared, "serial_lock"):
        return True
    try:
        return await asyncio.wait_for(_answers(shared), timeout=_BUSY_SECONDS)
    except TimeoutError:
        return True


async def _release(driver: Any) -> None:
    """Let go of a driver that is no longer handed out. An API driver (Gmail API, Graph)
    holds no connection, and disconnecting it would fail the calls still using it."""
    if not inspect.iscoroutinefunction(driver.disconnect):
        await asyncio.to_thread(_quietly_disconnect, driver)


def _disconnect_between_calls(driver: Any) -> None:
    """Disconnect once the call in progress on this connection is done. Logging out in the
    middle of one mixes the two replies up. A call that hangs doesn't hold this up for long."""
    lock = getattr(driver, "serial_lock", None)
    held = lock is not None and lock.acquire(timeout=_BUSY_SECONDS)
    try:
        driver.disconnect()
    finally:
        if held:
            lock.release()
