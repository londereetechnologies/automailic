"""T03.E4 — key rotation.

rotate_kek re-wraps every tenant DEK under a fresh root (the old root becomes inert) without
touching any secret; rotate_dek re-encrypts a tenant's secrets under a fresh DEK so the old DEK can
no longer read them. Both are forward-only (US-SEC-06).
"""

from __future__ import annotations

import asyncio

import pytest
from cryptography.exceptions import InvalidTag

from automailic.domain import Tenant
from automailic.persistence import SQLitePersistenceDriver
from automailic.security import (
    EncryptingPersistenceDriver,
    EnvKeyProvider,
    FileKeyProvider,
    KeyProviderRotationError,
    SecretVault,
    is_envelope,
)
from automailic.security.vault import DEK_CONFIG_KEY

SECRET_KEY = "agent.runtime.secret.default.api_key"
MCP_KEY = "mcp.secret.server.api_key"


def _stack(tmp_path, *, key_path=None):
    raw = SQLitePersistenceDriver(tmp_path / "store.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    raw.upsert_tenant(Tenant(id="t2", name="T2"))
    provider = FileKeyProvider(str(key_path or (tmp_path / "store.db.key")))
    vault = SecretVault(provider, raw)
    return raw, provider, vault, EncryptingPersistenceDriver(raw, vault)


# --- rotate_kek --------------------------------------------------------------------------

def test_rotate_kek_rewraps_all_tenants_and_keeps_secrets_readable(tmp_path) -> None:
    key_path = tmp_path / "store.db.key"
    raw, provider, vault, enc = _stack(tmp_path, key_path=key_path)
    enc.set_config("t1", SECRET_KEY, "sk-t1")
    enc.set_config("t2", SECRET_KEY, "sk-t2")
    old_key_bytes = key_path.read_bytes()
    old_wrapped_t1 = raw.get_config("t1", DEK_CONFIG_KEY)

    rewrapped = vault.rotate_kek()
    assert rewrapped == 2  # both tenants had a DEK

    # The key file changed (old root inert) and the wrapped DEK was re-wrapped...
    assert key_path.read_bytes() != old_key_bytes
    assert raw.get_config("t1", DEK_CONFIG_KEY) != old_wrapped_t1
    # ...but the secrets themselves are untouched and still decrypt.
    assert enc.get_config("t1", SECRET_KEY) == "sk-t1"
    assert enc.get_config("t2", SECRET_KEY) == "sk-t2"


def test_after_rotate_kek_old_root_cannot_unwrap(tmp_path) -> None:
    key_path = tmp_path / "store.db.key"
    raw, provider, vault, enc = _stack(tmp_path, key_path=key_path)
    enc.set_config("t1", SECRET_KEY, "sk-secret")
    old_key_bytes = key_path.read_bytes()

    vault.rotate_kek()

    # Simulate a departed admin who kept a copy of the OLD key file: restore it and try a fresh
    # vault. The re-wrapped DEK no longer opens under the old root.
    key_path.write_bytes(old_key_bytes)
    stale_vault = SecretVault(FileKeyProvider(str(key_path)), SQLitePersistenceDriver(tmp_path / "store.db"))
    stale_enc = EncryptingPersistenceDriver(SQLitePersistenceDriver(tmp_path / "store.db"), stale_vault)
    with pytest.raises(InvalidTag):
        stale_enc.get_config("t1", SECRET_KEY)


def test_rotate_kek_unsupported_for_env_root(tmp_path) -> None:
    import base64

    raw = SQLitePersistenceDriver(tmp_path / "store.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    vault = SecretVault(EnvKeyProvider(base64.b64encode(b"\x01" * 32).decode()), raw)
    EncryptingPersistenceDriver(raw, vault)  # write a secret so a DEK exists
    EncryptingPersistenceDriver(raw, vault).set_config("t1", SECRET_KEY, "x")
    with pytest.raises(KeyProviderRotationError):
        vault.rotate_kek()


# --- rotate_dek --------------------------------------------------------------------------

def test_rotate_dek_reencrypts_under_new_dek(tmp_path) -> None:
    raw, provider, vault, enc = _stack(tmp_path)
    enc.set_config("t1", SECRET_KEY, "sk-1")
    enc.set_config("t1", MCP_KEY, "sk-2")
    enc.set_config("t2", SECRET_KEY, "other")  # a different tenant, untouched by t1 rotation

    envelope_before = raw.get_config("t1", SECRET_KEY)
    count = vault.rotate_dek("t1")
    assert count == 2  # both t1 secrets re-encrypted

    # The stored ciphertext changed, the plaintext did not, and the generation bumped.
    envelope_after = raw.get_config("t1", SECRET_KEY)
    assert is_envelope(envelope_after) and envelope_after["ct"] != envelope_before["ct"]
    assert enc.get_config("t1", SECRET_KEY) == "sk-1"
    assert enc.get_config("t1", MCP_KEY) == "sk-2"
    assert int(raw.get_config("t1", DEK_CONFIG_KEY)["g"]) == 2
    # The other tenant is unaffected.
    assert enc.get_config("t2", SECRET_KEY) == "other"


def test_rotate_dek_old_dek_cannot_read_new_envelopes(tmp_path) -> None:
    raw, provider, vault, enc = _stack(tmp_path)
    enc.set_config("t1", SECRET_KEY, "sk-secret")
    old_dek = vault._dek_for("t1")  # capture the pre-rotation DEK

    vault.rotate_dek("t1")

    # The post-rotation envelope must not decrypt under the old DEK (it's a fresh key).
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from automailic.security.vault import _aad, _unb64

    envelope = raw.get_config("t1", SECRET_KEY)
    with pytest.raises(InvalidTag):
        AESGCM(old_dek).decrypt(_unb64(envelope["n"]), _unb64(envelope["ct"]), _aad("t1", SECRET_KEY))


# --- the admin tools + ops helpers -------------------------------------------------------

def test_rotation_tools_registered_admin_gated(tmp_path) -> None:
    from automailic.bootstrap import bootstrap_tenant, build_runtime_services, rotate_tenant_dek
    from automailic.domain import Mailbox, User
    from automailic.tool_framework import ADMIN_TOOL_TAG

    raw = SQLitePersistenceDriver(tmp_path / "rt.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    raw.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    raw.upsert_mailbox(Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="fake", address="ops@example.com"))
    raw.set_config("t1", "automation.default_mode", "automated")
    runtime = build_runtime_services(raw)
    asyncio.run(bootstrap_tenant(runtime, "t1"))

    tools = {t.name: t for t in runtime.tool_registry.list_tools("t1")}
    assert "security.rotate_dek" in tools and "security.rotate_kek" in tools
    assert ADMIN_TOOL_TAG in tools["security.rotate_dek"].tags
    assert ADMIN_TOOL_TAG in tools["security.rotate_kek"].tags

    # The ops helper drives the same engine.
    runtime.persistence  # noqa: B018 - touch to ensure runtime built
    assert asyncio.run(rotate_tenant_dek(runtime, "t1")) >= 0
