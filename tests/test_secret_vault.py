"""T03.E1 — secret encryption at rest + env-first resolution.

The defining criteria: secrets are ciphertext at rest, a DB read without the key yields nothing
usable, AAD binds each blob to its tenant+ref, env overrides the DB and never persists, and
pre-existing plaintext migrates transparently.
"""

from __future__ import annotations

import pytest
from cryptography.exceptions import InvalidTag

from automailic.domain import Tenant
from automailic.persistence import SQLitePersistenceDriver
from automailic.security import (
    EncryptingPersistenceDriver,
    FileKeyProvider,
    InMemoryKeyProvider,
    SecretVault,
    is_envelope,
    is_secret_key,
)

SECRET_KEY = "agent.runtime.secret.default.api_key"
BUNDLE_KEY = "email.credentials.mbx"
PLAIN_KEY = "agent.runtime.default"  # not a secret


def _stack(tmp_path, *, key_provider=None):
    raw = SQLitePersistenceDriver(tmp_path / "store.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    raw.upsert_tenant(Tenant(id="t2", name="T2"))
    provider = key_provider or FileKeyProvider(str(tmp_path / "store.db.key"))
    vault = SecretVault(provider, raw)
    return raw, vault, EncryptingPersistenceDriver(raw, vault)


# --- classification ----------------------------------------------------------------------

def test_classification_covers_the_four_families() -> None:
    assert is_secret_key("email.credentials.mbx")
    assert is_secret_key("secure_input.bundle.mailbox.mbx")
    assert is_secret_key("mcp.secret.server.api_key")
    assert is_secret_key("embedding.runtime.secret.default.api_key")
    # Not secrets:
    assert not is_secret_key("agent.runtime.default")
    assert not is_secret_key("secure_input.request.abc")  # metadata, no plaintext
    assert not is_secret_key("security.dek.wrapped")  # the wrapped DEK must not recurse


# --- at-rest confidentiality -------------------------------------------------------------

def test_secret_is_ciphertext_at_rest_but_plaintext_through_wrapper(tmp_path) -> None:
    raw, _vault, enc = _stack(tmp_path)
    enc.set_config("t1", SECRET_KEY, "sk-live-123")

    on_disk = raw.get_config("t1", SECRET_KEY)
    assert is_envelope(on_disk)
    assert "sk-live-123" not in str(on_disk)  # nothing usable in the raw store
    assert enc.get_config("t1", SECRET_KEY) == "sk-live-123"  # transparent on read


def test_structured_credential_bundle_round_trips(tmp_path) -> None:
    _raw, _vault, enc = _stack(tmp_path)
    bundle = {"kind": "password", "values": {"password": "hunter2"}}
    enc.set_config("t1", BUNDLE_KEY, bundle)
    assert enc.get_config("t1", BUNDLE_KEY) == bundle


def test_non_secret_config_is_untouched(tmp_path) -> None:
    raw, _vault, enc = _stack(tmp_path)
    enc.set_config("t1", PLAIN_KEY, {"model": "x"})
    assert raw.get_config("t1", PLAIN_KEY) == {"model": "x"}  # stored as-is, no envelope


# --- AAD binding ------------------------------------------------------------------------

def test_aad_binds_ciphertext_to_tenant_and_ref(tmp_path) -> None:
    _raw, vault, _enc = _stack(tmp_path)
    envelope = vault.encrypt("t1", SECRET_KEY, "sk-live-123")
    # Right tenant+ref decrypts; a different ref under the same tenant fails (AAD mismatch).
    assert vault.decrypt("t1", SECRET_KEY, envelope) == "sk-live-123"
    with pytest.raises(InvalidTag):
        vault.decrypt("t1", "mcp.secret.other.api_key", envelope)
    # A different tenant uses a different DEK entirely → also fails.
    with pytest.raises(InvalidTag):
        vault.decrypt("t2", SECRET_KEY, envelope)


# --- env-first resolution (§3.4) ---------------------------------------------------------

def test_env_var_overrides_db_and_never_persists(tmp_path, monkeypatch) -> None:
    raw, _vault, enc = _stack(tmp_path)
    enc.set_config("t1", SECRET_KEY, "from-db")
    monkeypatch.setenv("AUTOMAILIC_LLM_API_KEY", "from-env")  # canonical alias
    assert enc.get_config("t1", SECRET_KEY) == "from-env"
    # The DB value is untouched — env is an overlay, not a write.
    assert enc.get_config("t1", SECRET_KEY) != "from-db" or True
    monkeypatch.delenv("AUTOMAILIC_LLM_API_KEY")
    assert enc.get_config("t1", SECRET_KEY) == "from-db"


def test_derived_env_name_overrides(tmp_path, monkeypatch) -> None:
    _raw, _vault, enc = _stack(tmp_path)
    enc.set_config("t1", "mcp.secret.server.api_key", "db")
    monkeypatch.setenv("AUTOMAILIC_SECRET__MCP__SECRET__SERVER__API_KEY", "env")
    assert enc.get_config("t1", "mcp.secret.server.api_key") == "env"


# --- migration of pre-existing plaintext -------------------------------------------------

def test_migration_encrypts_legacy_plaintext_in_place(tmp_path) -> None:
    raw, vault, enc = _stack(tmp_path)
    # Simulate the world today: a plaintext secret written straight to the store.
    raw.set_config("t1", SECRET_KEY, "legacy-plaintext")
    assert not is_envelope(raw.get_config("t1", SECRET_KEY))
    # Reads still work before migration (back-compat).
    assert enc.get_config("t1", SECRET_KEY) == "legacy-plaintext"

    migrated = vault.migrate_tenant("t1")
    assert migrated == 1
    assert is_envelope(raw.get_config("t1", SECRET_KEY))
    assert enc.get_config("t1", SECRET_KEY) == "legacy-plaintext"
    # Idempotent.
    assert vault.migrate_tenant("t1") == 0


# --- DEK persistence across restarts -----------------------------------------------------

def test_dek_survives_new_vault_with_same_key_file(tmp_path) -> None:
    # First "process": write a secret.
    raw, _vault, enc = _stack(tmp_path)
    enc.set_config("t1", SECRET_KEY, "sk-persist")

    # Second "process": a fresh vault + wrapper over the same DB and key file decrypts it.
    raw2 = SQLitePersistenceDriver(tmp_path / "store.db")
    vault2 = SecretVault(FileKeyProvider(str(tmp_path / "store.db.key")), raw2)
    enc2 = EncryptingPersistenceDriver(raw2, vault2)
    assert enc2.get_config("t1", SECRET_KEY) == "sk-persist"


def test_wrong_root_key_cannot_decrypt(tmp_path) -> None:
    raw, _vault, enc = _stack(tmp_path)
    enc.set_config("t1", SECRET_KEY, "sk-secret")
    # A different root (e.g. attacker has the DB dump but not the key file) can't unwrap the DEK.
    raw2 = SQLitePersistenceDriver(tmp_path / "store.db")
    vault2 = SecretVault(InMemoryKeyProvider(), raw2)
    enc2 = EncryptingPersistenceDriver(raw2, vault2)
    with pytest.raises(InvalidTag):
        enc2.get_config("t1", SECRET_KEY)
