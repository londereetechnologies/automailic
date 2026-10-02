"""The ``SecretVault`` — the only component that holds plaintext (§3).

Per-tenant DEK (AES-256-GCM), wrapped under the ``KeyProvider`` root and stored at
``security.dek.wrapped``. Secret values are stored as an *envelope* dict so encryption is
transparent at the persistence boundary (no schema change). AAD binds every ciphertext to its
``tenant_id‖ref`` so a blob can't be replayed into another tenant or key.
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from automailic.security.classification import is_secret_key
from automailic.security.keyprovider import KeyProvider

DEK_CONFIG_KEY = "security.dek.wrapped"
_ENVELOPE_MARKER = "__enc__"
_KEY_ID = "v1"


def is_envelope(value: Any) -> bool:
    """True when a stored config value is an encryption envelope (vs legacy plaintext)."""
    return isinstance(value, dict) and value.get(_ENVELOPE_MARKER) == 1


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text)


def _aad(tenant_id: str, ref: str) -> bytes:
    return f"{tenant_id}\x00{ref}".encode("utf-8")


class SecretVault:
    def __init__(self, key_provider: KeyProvider, raw_persistence: Any) -> None:
        # ``raw_persistence`` is the *unwrapped* driver: the vault reads/writes the wrapped DEK
        # directly through it, below the encrypting layer, so it never recurses on itself.
        self._key_provider = key_provider
        self._raw = raw_persistence
        self._dek_cache: dict[str, bytes] = {}

    # --- DEK lifecycle -------------------------------------------------------------------

    def _dek_for(self, tenant_id: str) -> bytes:
        cached = self._dek_cache.get(tenant_id)
        if cached is not None:
            return cached
        root = self._key_provider.get_root_key()
        wrapped = self._raw.get_config(tenant_id, DEK_CONFIG_KEY)
        if wrapped:
            dek = AESGCM(root).decrypt(_unb64(wrapped["n"]), _unb64(wrapped["ct"]), tenant_id.encode())
        else:
            dek = os.urandom(32)
            nonce = os.urandom(12)
            ct = AESGCM(root).encrypt(nonce, dek, tenant_id.encode())
            self._raw.set_config(tenant_id, DEK_CONFIG_KEY, {"n": _b64(nonce), "ct": _b64(ct)})
        self._dek_cache[tenant_id] = dek
        return dek

    # --- value encryption ----------------------------------------------------------------

    def encrypt(self, tenant_id: str, ref: str, value: Any) -> dict[str, Any]:
        dek = self._dek_for(tenant_id)
        nonce = os.urandom(12)
        plaintext = json.dumps(value).encode("utf-8")
        ct = AESGCM(dek).encrypt(nonce, plaintext, _aad(tenant_id, ref))
        return {_ENVELOPE_MARKER: 1, "k": _KEY_ID, "n": _b64(nonce), "ct": _b64(ct)}

    def decrypt(self, tenant_id: str, ref: str, envelope: dict[str, Any]) -> Any:
        dek = self._dek_for(tenant_id)
        plaintext = AESGCM(dek).decrypt(_unb64(envelope["n"]), _unb64(envelope["ct"]), _aad(tenant_id, ref))
        return json.loads(plaintext)

    # --- migration -----------------------------------------------------------------------

    def migrate_tenant(self, tenant_id: str) -> int:
        """Encrypt any pre-existing plaintext secrets in place. Idempotent. Returns count migrated."""
        migrated = 0
        for key in self._raw.list_config_keys(tenant_id):
            if not is_secret_key(key):
                continue
            value = self._raw.get_config(tenant_id, key)
            if value is None or is_envelope(value):
                continue
            self._raw.set_config(tenant_id, key, self.encrypt(tenant_id, key, value))
            migrated += 1
        return migrated

    # --- rotation (T03.E4) ---------------------------------------------------------------

    def _wrap_dek(self, tenant_id: str, dek: bytes, root: bytes, *, generation: int | None = None) -> None:
        nonce = os.urandom(12)
        ct = AESGCM(root).encrypt(nonce, dek, tenant_id.encode())
        record: dict[str, Any] = {"n": _b64(nonce), "ct": _b64(ct)}
        if generation is not None:
            record["g"] = generation
        self._raw.set_config(tenant_id, DEK_CONFIG_KEY, record)

    def rotate_kek(self) -> int:
        """Re-wrap every tenant DEK under a freshly minted operational root — the departed-admin /
        host-key-compromise response (US-SEC-06). O(#tenants), O(1) crypto each: the **DEK is
        unchanged**, only its wrapping, so no secret value is touched. The old root becomes inert.

        The root and the wrapped-DEK rows live in different stores, so run this as a deliberate
        maintenance step on a healthy process: the running vault keeps working from its in-memory
        DEK cache, but a crash *between* the root swap and the re-wrap leaves at-rest unreadable
        until restored from backup. Returns the number of tenant DEKs re-wrapped.

        Raises ``KeyProviderRotationError`` if the root is managed externally (env/KMS) — rotate it
        at the source there. Returns the count of tenants re-wrapped.
        """
        old_root = self._key_provider.get_root_key()
        deks: dict[str, bytes] = {}
        for tenant in self._raw.list_tenants():
            wrapped = self._raw.get_config(tenant.id, DEK_CONFIG_KEY)
            if not wrapped:
                continue  # tenant has no secrets yet → no DEK to re-wrap
            deks[tenant.id] = AESGCM(old_root).decrypt(_unb64(wrapped["n"]), _unb64(wrapped["ct"]), tenant.id.encode())
        new_root = self._key_provider.rotate()
        for tenant_id, dek in deks.items():
            self._wrap_dek(tenant_id, dek, new_root)
            self._dek_cache[tenant_id] = dek
        return len(deks)

    def rotate_dek(self, tenant_id: str) -> int:
        """Mint a fresh DEK for one tenant and re-encrypt all of its enveloped secrets under it —
        the suspected-DEK-exposure response. Eager (every envelope re-encrypted in one pass, so
        there is no mixed-generation state); the new DEK is then wrapped under the current root with
        a bumped generation for audit. Returns the number of secrets re-encrypted.
        """
        old_dek = self._dek_for(tenant_id)
        new_dek = os.urandom(32)
        count = 0
        for key in self._raw.list_config_keys(tenant_id):
            if not is_secret_key(key):
                continue
            value = self._raw.get_config(tenant_id, key)
            if not is_envelope(value):
                continue
            plaintext = AESGCM(old_dek).decrypt(_unb64(value["n"]), _unb64(value["ct"]), _aad(tenant_id, key))
            nonce = os.urandom(12)
            ct = AESGCM(new_dek).encrypt(nonce, plaintext, _aad(tenant_id, key))
            self._raw.set_config(tenant_id, key, {_ENVELOPE_MARKER: 1, "k": _KEY_ID, "n": _b64(nonce), "ct": _b64(ct)})
            count += 1
        generation = int((self._raw.get_config(tenant_id, DEK_CONFIG_KEY) or {}).get("g", 1)) + 1
        self._dek_cache[tenant_id] = new_dek
        self._wrap_dek(tenant_id, new_dek, self._key_provider.get_root_key(), generation=generation)
        return count
