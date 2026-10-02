"""T03.E2 — KeyProvider tiers: get the operational root off the data volume.

Env-injected master key (container / KMS root) and an opt-in OS keychain tier, resolved ahead of
the ``0600`` file floor. The env tier is the US-SEC-02 mitigation for servers: the DB/disk alone
doesn't yield the root.
"""

from __future__ import annotations

import base64

import pytest
from cryptography.exceptions import InvalidTag

from automailic.domain import Tenant
from automailic.persistence import SQLitePersistenceDriver
from automailic.security import (
    EncryptingPersistenceDriver,
    EnvKeyProvider,
    FileKeyProvider,
    InMemoryKeyProvider,
    KeychainKeyProvider,
    SecretVault,
    resolve_key_provider,
)
from automailic.security.keyprovider import KEY_PROVIDER_ENV, MASTER_KEY_ENV

SECRET_KEY = "agent.runtime.secret.default.api_key"


def _b64key() -> str:
    return base64.b64encode(b"\x11" * 32).decode("ascii")


# --- EnvKeyProvider ----------------------------------------------------------------------

def test_env_key_provider_requires_32_bytes() -> None:
    with pytest.raises(ValueError):
        EnvKeyProvider(base64.b64encode(b"too-short").decode("ascii"))
    with pytest.raises(ValueError):
        EnvKeyProvider("not-base64!!")
    assert len(EnvKeyProvider(_b64key()).get_root_key()) == 32


def test_env_master_key_decrypts_but_db_dump_alone_cannot(tmp_path, monkeypatch) -> None:
    # A deployment where the root is injected via env (off the data volume).
    monkeypatch.setenv(MASTER_KEY_ENV, _b64key())
    raw = SQLitePersistenceDriver(tmp_path / "store.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    vault = SecretVault(resolve_key_provider(str(tmp_path / "store.db")), raw)
    enc = EncryptingPersistenceDriver(raw, vault)
    enc.set_config("t1", SECRET_KEY, "sk-env-rooted")
    assert enc.get_config("t1", SECRET_KEY) == "sk-env-rooted"

    # US-SEC-02: with only the DB (no env master key), the root is gone → cannot decrypt.
    monkeypatch.delenv(MASTER_KEY_ENV)
    raw2 = SQLitePersistenceDriver(tmp_path / "store.db")
    vault2 = SecretVault(resolve_key_provider(str(tmp_path / "store.db")), raw2)
    with pytest.raises(InvalidTag):
        EncryptingPersistenceDriver(raw2, vault2).get_config("t1", SECRET_KEY)


# --- resolver precedence -----------------------------------------------------------------

def test_resolver_prefers_env_then_file_then_memory(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(MASTER_KEY_ENV, raising=False)
    monkeypatch.delenv(KEY_PROVIDER_ENV, raising=False)
    # File-backed store → file tier.
    assert isinstance(resolve_key_provider(str(tmp_path / "x.db")), FileKeyProvider)
    # No durable path → in-memory.
    assert isinstance(resolve_key_provider(None), InMemoryKeyProvider)
    assert isinstance(resolve_key_provider(":memory:"), InMemoryKeyProvider)
    # Env master key wins even with a file path present.
    monkeypatch.setenv(MASTER_KEY_ENV, _b64key())
    assert isinstance(resolve_key_provider(str(tmp_path / "x.db")), EnvKeyProvider)


def test_keychain_opt_in_falls_back_when_unavailable(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(MASTER_KEY_ENV, raising=False)
    monkeypatch.setenv(KEY_PROVIDER_ENV, "keychain")
    # No keyring backend in CI → if_available returns None → resolver falls back to the file floor.
    monkeypatch.setattr(KeychainKeyProvider, "if_available", classmethod(lambda cls, account: None))
    assert isinstance(resolve_key_provider(str(tmp_path / "x.db")), FileKeyProvider)


# --- KeychainKeyProvider against a fake backend ------------------------------------------

class _FakeKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str) -> str | None:
        return self.store.get((service, account))

    def set_password(self, service: str, account: str, value: str) -> None:
        self.store[(service, account)] = value


def test_keychain_provider_mints_then_reuses() -> None:
    fake = _FakeKeyring()
    provider = KeychainKeyProvider(fake, account="db-a")
    key = provider.get_root_key()
    assert len(key) == 32
    # A fresh provider over the same backend/account reads the persisted root, not a new one.
    assert KeychainKeyProvider(fake, account="db-a").get_root_key() == key
    # A different account gets a distinct root.
    assert KeychainKeyProvider(fake, account="db-b").get_root_key() != key
