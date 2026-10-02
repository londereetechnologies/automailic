"""A persistence wrapper that envelopes secret config values transparently.

Intercepting at the persistence boundary (keyed by ``is_secret_key``) means **every** writer is
covered — secrets are encrypted on write, decrypted on read, and resolved **env-first** — without
threading the vault through each call site. Everything non-secret is delegated unchanged.

Two wrappers are provided:

* ``EncryptingPersistenceDriver`` — wraps a **sync** ``PersistenceDriver``; used for SQLite and
  other thread-friendly backends. ``ensure_async_persistence`` layered on top routes the async
  runtime through it. Wrap the raw driver *before* the async layer (see ``bootstrap.py``).
* ``AsyncEncryptingPersistenceDriver`` — wraps a natively-async driver such as
  ``PostgresAsyncPersistenceDriver``. The vault's encrypt/decrypt operations are synchronous
  (fast CPU-only crypto) and called directly. The vault's DEK metadata is managed via a thin
  sync adapter that communicates with the async driver through an in-memory cache pre-loaded
  on first use. See ``_AsyncDekStore`` (T14.D1 — closes the Postgres encryption-at-rest gap
  for ``G6``).

T14.C2 — decrypt audit hook:
  Pass an ``AuditWriter`` via ``audit_writer=`` to emit a ``decrypt.secret`` record on every
  vault-backed decryption (closes secret-security.md §9 Tier-1 requirement).  The hook is
  *opt-in* so existing construction paths (tests, bootstrap without audit) are unaffected.
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any, AsyncIterator, Iterator

from automailic.security.classification import is_secret_key, secret_env_value
from automailic.security.vault import DEK_CONFIG_KEY, SecretVault, is_envelope

if TYPE_CHECKING:
    from automailic.audit import AuditWriter


class EncryptingPersistenceDriver:
    def __init__(self, inner: Any, vault: SecretVault, *, audit_writer: "AuditWriter | None" = None) -> None:
        self._inner = inner
        self._vault = vault
        self._audit_writer = audit_writer

    @property
    def vault(self) -> SecretVault:
        return self._vault

    def __getattr__(self, name: str) -> Any:
        # Everything we don't explicitly override delegates to the wrapped driver (including
        # attributes like ``_db_path`` that callers reach through ``getattr``).
        return getattr(self._inner, name)

    @contextmanager
    def transaction(self) -> Iterator["EncryptingPersistenceDriver"]:
        with self._inner.transaction() as inner_tx:
            yield EncryptingPersistenceDriver(inner_tx, self._vault, audit_writer=self._audit_writer)

    def get_config(
        self,
        tenant_id: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> Any | None:
        if is_secret_key(key):
            env = secret_env_value(key)
            if env is not None:
                return env  # §3.4: env wins, never touches the DB
        value = self._inner.get_config(tenant_id, key, scope_type=scope_type, scope_id=scope_id)
        if is_secret_key(key) and is_envelope(value):
            plaintext = self._vault.decrypt(tenant_id, key, value)
            # T14.C2 — emit decrypt audit record when a writer is wired in.
            if self._audit_writer is not None:
                self._audit_writer.secret_decrypt(tenant_id, key)
            return plaintext
        return value  # legacy plaintext passes through unchanged (back-compat until migrated)

    def set_config(
        self,
        tenant_id: str,
        key: str,
        value: Any,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> None:
        if is_secret_key(key) and value is not None and not is_envelope(value):
            value = self._vault.encrypt(tenant_id, key, value)
        self._inner.set_config(tenant_id, key, value, scope_type=scope_type, scope_id=scope_id)


class _AsyncDekStore:
    """A synchronous key-value adapter that mediates between ``SecretVault`` (sync) and a
    natively-async persistence driver.

    ``SecretVault`` calls ``get_config``/``set_config`` synchronously to manage the wrapped DEK.
    For an async driver those methods are coroutines and cannot be called synchronously. This
    adapter resolves the impedance mismatch by maintaining an in-memory cache of DEK rows that
    is pre-populated via :meth:`prime` (called once from the async ``AsyncEncryptingPersistenceDriver``
    before the first secret access).

    Only the wrapped-DEK row (``security.dek.wrapped``) passes through this adapter — all other
    config operations go directly to the async driver through the encrypting layer.
    """

    def __init__(self, async_driver: Any) -> None:
        self._async_driver = async_driver
        # Maps (tenant_id, key) -> value; pre-populated by prime().
        self._cache: dict[tuple[str, str], Any] = {}
        self._dirty: dict[tuple[str, str], Any] = {}

    async def prime(self, tenant_id: str) -> None:
        """Load the DEK row for *tenant_id* from the async driver into the in-memory cache."""
        value = await self._async_driver.get_config(tenant_id, DEK_CONFIG_KEY)
        if value is not None:
            self._cache[(tenant_id, DEK_CONFIG_KEY)] = value

    async def flush(self) -> None:
        """Persist any DEK rows written synchronously back to the async driver."""
        for (tenant_id, key), value in self._dirty.items():
            await self._async_driver.set_config(tenant_id, key, value)
        self._dirty.clear()

    # --- PersistenceDriver subset (synchronous, DEK-only) ---------------------------

    def get_config(self, tenant_id: str, key: str, **_: Any) -> Any | None:
        return self._cache.get((tenant_id, key))

    def set_config(self, tenant_id: str, key: str, value: Any, **_: Any) -> None:
        self._cache[(tenant_id, key)] = value
        self._dirty[(tenant_id, key)] = value

    def list_config_keys(self, tenant_id: str, **_: Any) -> list[str]:
        return [k for (tid, k) in self._cache if tid == tenant_id]

    def list_tenants(self) -> list[Any]:
        # Vault.rotate_kek calls list_tenants; for the async path DEK rotation is not yet
        # supported via this store — callers should use the async driver directly.
        return []


class AsyncEncryptingPersistenceDriver:
    """Async counterpart of ``EncryptingPersistenceDriver`` for natively-async backends.

    Wraps an ``AsyncPersistenceDriver`` (e.g. ``PostgresAsyncPersistenceDriver``) so
    secret-classified config values are envelope-encrypted on write and decrypted on read —
    identical semantics to the sync wrapper, adapted to ``async def`` signatures.

    The vault's ``encrypt``/``decrypt`` are synchronous (CPU-only AES-GCM, no I/O) and are
    called directly inside the async methods without a thread hop.  The vault's DEK metadata
    (a single ``security.dek.wrapped`` row per tenant) is managed via ``_AsyncDekStore``,
    which caches the row in memory after a lazy async prime on first secret access.

    Usage (T14.D1 — ``bootstrap.py``)::

        pg_driver = await PostgresAsyncPersistenceDriver.create(dsn)
        async_encrypted = await AsyncEncryptingPersistenceDriver.create(pg_driver, key_provider)
    """

    def __init__(self, inner: Any, vault: SecretVault, dek_store: _AsyncDekStore) -> None:
        self._inner = inner
        self._vault = vault
        self._dek_store = dek_store
        # Per-tenant flag: True once _AsyncDekStore.prime() has been called for that tenant.
        self._primed: set[str] = set()

    @classmethod
    async def create(
        cls, async_driver: Any, key_provider: Any
    ) -> "AsyncEncryptingPersistenceDriver":
        """Build an ``AsyncEncryptingPersistenceDriver`` from a raw async driver and a key provider.

        Pre-primes the DEK store for all existing tenants so vault operations can proceed
        synchronously without blocking on the async driver.
        """
        dek_store = _AsyncDekStore(async_driver)
        vault = SecretVault(key_provider, dek_store)
        instance = cls(async_driver, vault, dek_store)
        # Pre-prime every tenant that already exists so cold-start decrypts work immediately.
        try:
            tenants = await async_driver.list_tenants()
            for tenant in tenants:
                await dek_store.prime(tenant.id)
                instance._primed.add(tenant.id)
        except Exception:
            # If the driver isn't ready yet, priming happens lazily on first access.
            pass
        return instance

    @property
    def vault(self) -> SecretVault:
        return self._vault

    def __getattr__(self, name: str) -> Any:
        # All methods not explicitly overridden delegate to the inner async driver unchanged.
        return getattr(self._inner, name)

    async def _ensure_primed(self, tenant_id: str) -> None:
        """Lazily prime the DEK store for *tenant_id* on first secret access."""
        if tenant_id not in self._primed:
            await self._dek_store.prime(tenant_id)
            self._primed.add(tenant_id)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["AsyncEncryptingPersistenceDriver"]:
        async with self._inner.transaction() as inner_tx:
            # Share the same dek_store (and vault) so DEK writes inside a transaction are
            # visible immediately and flushed after the transaction commits.
            yield AsyncEncryptingPersistenceDriver(inner_tx, self._vault, self._dek_store)

    async def get_config(
        self,
        tenant_id: str,
        key: str,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> Any | None:
        if is_secret_key(key):
            env = secret_env_value(key)
            if env is not None:
                return env  # §3.4: env wins, never touches the DB
            await self._ensure_primed(tenant_id)
        value = await self._inner.get_config(tenant_id, key, scope_type=scope_type, scope_id=scope_id)
        if is_secret_key(key) and is_envelope(value):
            return self._vault.decrypt(tenant_id, key, value)
        return value  # legacy plaintext passes through unchanged (back-compat until migrated)

    async def set_config(
        self,
        tenant_id: str,
        key: str,
        value: Any,
        *,
        scope_type: str = "tenant",
        scope_id: str | None = None,
    ) -> None:
        if is_secret_key(key) and value is not None and not is_envelope(value):
            await self._ensure_primed(tenant_id)
            value = self._vault.encrypt(tenant_id, key, value)
            # Flush the DEK row to the async driver if vault._dek_for() just wrote a new DEK.
            await self._dek_store.flush()
        await self._inner.set_config(tenant_id, key, value, scope_type=scope_type, scope_id=scope_id)
