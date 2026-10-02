"""T14.D1 — Postgres-at-rest encryption tests.

Verifies that ``AsyncEncryptingPersistenceDriver`` provides the same encryption-at-rest
guarantees for natively-async drivers (e.g. Postgres) that ``EncryptingPersistenceDriver``
provides for the sync (SQLite) path. Tests run without a live Postgres — they use a
minimal in-memory async stub that records raw config values as written to the store.

The invariant under test (G6): a secret-classified config value written through the async
encrypting layer arrives at the underlying driver as an opaque encrypted envelope, not
as plaintext. A read through the same layer decrypts it transparently.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import pytest

from automailic.security import InMemoryKeyProvider
from automailic.security.encrypting_persistence import (
    AsyncEncryptingPersistenceDriver,
    _AsyncDekStore,
)
from automailic.security.vault import DEK_CONFIG_KEY, SecretVault, is_envelope


# ---------------------------------------------------------------------------
# Minimal async driver stub — records raw values exactly as the encrypting
# layer passes them down, so tests can inspect what would land in Postgres.
# ---------------------------------------------------------------------------

class _AsyncStub:
    """Minimal async persistence stub for at-rest encryption testing."""

    def __init__(self) -> None:
        # Raw storage: (tenant_id, scope_type, scope_id, key) -> value
        self._store: dict[tuple[str, str, str, str], Any] = {}
        self._tenants: list[Any] = []

    async def list_tenants(self) -> list[Any]:
        return list(self._tenants)

    async def upsert_tenant(self, tenant: Any) -> Any:
        self._tenants.append(tenant)
        return tenant

    async def get_config(
        self, tenant_id: str, key: str, *, scope_type: str = "tenant", scope_id: str | None = None
    ) -> Any | None:
        scope_id = scope_id or tenant_id
        return self._store.get((tenant_id, scope_type, scope_id, key))

    async def set_config(
        self, tenant_id: str, key: str, value: Any, *, scope_type: str = "tenant", scope_id: str | None = None
    ) -> None:
        scope_id = scope_id or tenant_id
        self._store[(tenant_id, scope_type, scope_id, key)] = value

    async def delete_config(
        self, tenant_id: str, key: str, *, scope_type: str = "tenant", scope_id: str | None = None
    ) -> bool:
        scope_id = scope_id or tenant_id
        return self._store.pop((tenant_id, scope_type, scope_id, key), None) is not None

    async def list_config_keys(
        self, tenant_id: str, *, scope_type: str = "tenant", scope_id: str | None = None, prefix: str | None = None
    ) -> list[str]:
        scope_id = scope_id or tenant_id
        keys = [k for (tid, st, si, k) in self._store if tid == tenant_id and st == scope_type and si == scope_id]
        if prefix:
            keys = [k for k in keys if k.startswith(prefix)]
        return keys

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["_AsyncStub"]:
        yield self

    def raw_value(self, tenant_id: str, key: str) -> Any:
        """Return the raw value stored at *key* for *tenant_id* (what Postgres would see)."""
        return self._store.get((tenant_id, "tenant", tenant_id, key))


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

async def _make_driver(stub: _AsyncStub) -> AsyncEncryptingPersistenceDriver:
    """Build an ``AsyncEncryptingPersistenceDriver`` backed by *stub*."""
    key_provider = InMemoryKeyProvider()
    return await AsyncEncryptingPersistenceDriver.create(stub, key_provider)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_async_encrypting_driver_wraps_secret_at_rest() -> None:
    """A secret-classified key written through the async layer is stored as an envelope."""
    stub = _AsyncStub()
    secret_key = "agent.runtime.secret.default.api_key"
    secret_value = "sk-super-secret-key-abc123"

    async def scenario() -> None:
        driver = await _make_driver(stub)
        await driver.set_config("t1", secret_key, secret_value)

        # The raw value in the underlying store must be an opaque envelope, NOT plaintext.
        raw = stub.raw_value("t1", secret_key)
        assert raw is not None, "No value was written to the underlying store"
        assert is_envelope(raw), f"Expected an encryption envelope, got: {raw!r}"

        # The plaintext must NOT appear in the serialised envelope.
        serialised = json.dumps(raw)
        assert secret_value not in serialised, (
            "Secret value leaked into the raw stored value — encryption is broken"
        )

    asyncio.run(scenario())


def test_async_encrypting_driver_round_trips_secret() -> None:
    """A secret written through the async layer is correctly decrypted on read."""
    stub = _AsyncStub()
    secret_key = "agent.runtime.secret.default.api_key"
    secret_value = "sk-round-trip-value-xyz789"

    async def scenario() -> None:
        driver = await _make_driver(stub)
        await driver.set_config("t1", secret_key, secret_value)

        # Read back through the same driver — must decrypt transparently.
        recovered = await driver.get_config("t1", secret_key)
        assert recovered == secret_value, f"Expected {secret_value!r}, got {recovered!r}"

    asyncio.run(scenario())


def test_async_encrypting_driver_non_secret_passthrough() -> None:
    """Non-secret config values are stored and retrieved unchanged (no encryption)."""
    stub = _AsyncStub()

    async def scenario() -> None:
        driver = await _make_driver(stub)
        await driver.set_config("t1", "automation.default_mode", "automated")

        # Non-secret: raw store holds the value directly (the stub stores what it's given).
        raw = stub.raw_value("t1", "automation.default_mode")
        assert raw == "automated"

        recovered = await driver.get_config("t1", "automation.default_mode")
        assert recovered == "automated"

    asyncio.run(scenario())


def test_async_encrypting_driver_env_wins_over_db() -> None:
    """When an env var is set for a secret key, the env value is returned without touching the DB."""
    import os
    from automailic.security.classification import env_name_for

    stub = _AsyncStub()
    # Use the canonical alias for this well-known key.
    secret_key = "agent.runtime.secret.default.api_key"
    env_key = "AUTOMAILIC_LLM_API_KEY"  # canonical alias (see classification._CANONICAL_ALIASES)
    env_value = "env-injected-key-000"

    async def scenario() -> None:
        driver = await _make_driver(stub)
        # Write a "stale" DB value (simulating a previously stored secret).
        await driver.set_config("t1", secret_key, "stale-db-value")
        os.environ[env_key] = env_value
        try:
            recovered = await driver.get_config("t1", secret_key)
            assert recovered == env_value, (
                f"Expected env value {env_value!r} to win over DB, got {recovered!r}"
            )
        finally:
            os.environ.pop(env_key, None)

    asyncio.run(scenario())


def test_async_dek_store_prime_and_flush() -> None:
    """_AsyncDekStore.prime loads a DEK row; flush writes dirty rows back to the async driver."""
    stub = _AsyncStub()

    async def scenario() -> None:
        # Pre-seed a DEK row in the stub (simulating an existing Postgres row).
        await stub.set_config("t1", DEK_CONFIG_KEY, {"n": "abc", "ct": "def"})

        dek_store = _AsyncDekStore(stub)
        assert dek_store.get_config("t1", DEK_CONFIG_KEY) is None, "Should be empty before prime"

        await dek_store.prime("t1")
        assert dek_store.get_config("t1", DEK_CONFIG_KEY) == {"n": "abc", "ct": "def"}

        # Write a new DEK row via the sync interface.
        dek_store.set_config("t1", DEK_CONFIG_KEY, {"n": "new_n", "ct": "new_ct"})
        # Before flush, the async driver should still have the old value.
        assert await stub.get_config("t1", DEK_CONFIG_KEY) == {"n": "abc", "ct": "def"}
        # After flush, the async driver should have the new value.
        await dek_store.flush()
        assert await stub.get_config("t1", DEK_CONFIG_KEY) == {"n": "new_n", "ct": "new_ct"}

    asyncio.run(scenario())


def test_async_encrypting_driver_per_tenant_isolation() -> None:
    """Secrets for different tenants are encrypted under different DEKs (tenant AAD bound)."""
    stub = _AsyncStub()
    secret_key = "agent.runtime.secret.default.api_key"

    async def scenario() -> None:
        driver = await _make_driver(stub)

        await driver.set_config("tenant_a", secret_key, "secret-for-a")
        await driver.set_config("tenant_b", secret_key, "secret-for-b")

        raw_a = stub.raw_value("tenant_a", secret_key)
        raw_b = stub.raw_value("tenant_b", secret_key)

        # Both stored as envelopes.
        assert is_envelope(raw_a)
        assert is_envelope(raw_b)

        # The ciphertexts are different (different DEK / nonce / AAD).
        assert raw_a["ct"] != raw_b["ct"], "Tenant ciphertexts should differ (different DEK/AAD)"

        # Each tenant's value decrypts correctly.
        assert await driver.get_config("tenant_a", secret_key) == "secret-for-a"
        assert await driver.get_config("tenant_b", secret_key) == "secret-for-b"

    asyncio.run(scenario())


def test_async_encrypting_driver_build_async_encrypting_persistence() -> None:
    """build_async_encrypting_persistence (bootstrap helper) produces a working driver."""
    from automailic.bootstrap import build_async_encrypting_persistence

    stub = _AsyncStub()
    secret_key = "agent.runtime.secret.default.api_key"
    secret_value = "sk-bootstrap-helper-test"

    async def scenario() -> None:
        driver = await build_async_encrypting_persistence(stub)
        assert isinstance(driver, AsyncEncryptingPersistenceDriver)

        await driver.set_config("t1", secret_key, secret_value)
        raw = stub.raw_value("t1", secret_key)
        assert is_envelope(raw), "Secret not encrypted by build_async_encrypting_persistence"

        recovered = await driver.get_config("t1", secret_key)
        assert recovered == secret_value

    asyncio.run(scenario())
