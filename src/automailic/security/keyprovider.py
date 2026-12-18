"""The operational root that wraps the DEK (§3.1).

Tiers, resolved by ``resolve_key_provider`` in this order:

1. **Env-injected master key** (``AUTOMAILIC_MASTER_KEY``) — a base64 32-byte root supplied by the
   orchestrator / KMS, **off the data volume**. The server-deployment mitigation for US-SEC-02:
   stealing the DB/disk doesn't yield the root.
2. **OS keychain** (``AUTOMAILIC_KEY_PROVIDER=keychain``, opt-in) — macOS Keychain / Windows
   Credential Locker / Linux libsecret via the optional ``keyring`` dependency. Opt-in so we never
   surprise a headless box with a keychain prompt.
3. **``0600`` key file** — the dependency-free floor, auto-minted beside a file-backed store and
   read on every start so the daemon self-unlocks unattended.
4. **In-memory** — ephemeral, for ``:memory:`` / Postgres / tests.

Ahead of all four, ``AUTOMAILIC_KEY_PROVIDER=<remote backend>`` (e.g. ``azure-skr``) selects an
attestation-gated remote key release for confidential cells (``security/key_release.py``). It
fails closed and never falls through to the tiers below.

All four satisfy the same ``KeyProvider`` protocol; the DEK and everything above are unchanged.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Protocol

from automailic._legacy import LEGACY_NAME

MASTER_KEY_ENV = "AUTOMAILIC_MASTER_KEY"
KEY_PROVIDER_ENV = "AUTOMAILIC_KEY_PROVIDER"
_KEYCHAIN_SERVICE = "automailic.secret-root"
_LEGACY_KEYCHAIN_SERVICE = f"{LEGACY_NAME}.secret-root"


class KeyProviderRotationError(RuntimeError):
    """Raised when a provider's root can't be rotated in-process (managed externally)."""


class KeyProvider(Protocol):
    def get_root_key(self) -> bytes:
        """Return the 32-byte root key that wraps tenant DEKs."""
        ...

    def rotate(self) -> bytes:
        """Mint and persist a fresh root, returning it (T03.E4 ``rotate_kek``). Providers whose
        root is managed externally (env / KMS) raise ``KeyProviderRotationError``."""
        ...


class InMemoryKeyProvider:
    """Ephemeral root — lives only for the process. For ``:memory:`` stores and tests."""

    def __init__(self, key: bytes | None = None) -> None:
        self._key = key or os.urandom(32)

    def get_root_key(self) -> bytes:
        return self._key

    def rotate(self) -> bytes:
        self._key = os.urandom(32)
        return self._key


class FileKeyProvider:
    """Root key persisted as a ``0600`` file, minted on first use."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._cached: bytes | None = None

    def get_root_key(self) -> bytes:
        if self._cached is not None:
            return self._cached
        if self._path.exists():
            self._cached = base64.b64decode(self._path.read_text().strip())
            return self._cached
        return self._write_key(os.urandom(32))

    def _write_key(self, key: bytes) -> bytes:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Create with 0600 from the start — never world-readable, even transiently.
        fd = os.open(str(self._path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(base64.b64encode(key).decode("ascii"))
        self._cached = key
        return key

    def rotate(self) -> bytes:
        # Overwrite the key file with a fresh root; the old file contents become inert (any copy a
        # departed admin took can no longer unwrap the re-wrapped DEK).
        return self._write_key(os.urandom(32))


class EnvKeyProvider:
    """Root key injected via env (base64, 32 bytes) — the container / KMS-provided root."""

    def __init__(self, encoded: str) -> None:
        try:
            key = base64.b64decode(encoded, validate=True)
        except Exception as exc:  # noqa: BLE001 - normalize to a clear config error
            raise ValueError(f"{MASTER_KEY_ENV} must be base64-encoded") from exc
        if len(key) != 32:
            raise ValueError(f"{MASTER_KEY_ENV} must decode to 32 bytes, got {len(key)}")
        self._key = key

    def get_root_key(self) -> bytes:
        return self._key

    def rotate(self) -> bytes:
        raise KeyProviderRotationError(
            f"the operational root is injected via {MASTER_KEY_ENV}; rotate it at the source "
            "(orchestrator/KMS) and re-wrap with rotate_kek against the new root"
        )


class KeychainKeyProvider:
    """Root key stored in an OS keychain via ``keyring`` (minted on first use)."""

    def __init__(self, keyring_module: object, account: str) -> None:
        self._keyring = keyring_module
        self._account = account
        self._service = _KEYCHAIN_SERVICE
        self._cached: bytes | None = None

    @classmethod
    def if_available(cls, account: str) -> "KeychainKeyProvider | None":
        try:
            import keyring  # type: ignore
        except Exception:  # noqa: BLE001 - optional dependency / no backend
            return None
        return cls(keyring, account)

    def get_root_key(self) -> bytes:
        if self._cached is not None:
            return self._cached
        for service in (_KEYCHAIN_SERVICE, _LEGACY_KEYCHAIN_SERVICE):
            existing = self._keyring.get_password(service, self._account)  # type: ignore[attr-defined]
            if existing:
                # A root minted before the rename stays where it is (and rotates in place).
                self._service = service
                self._cached = base64.b64decode(existing)
                return self._cached
        return self._store(os.urandom(32))

    def _store(self, key: bytes) -> bytes:
        self._keyring.set_password(  # type: ignore[attr-defined]
            self._service, self._account, base64.b64encode(key).decode("ascii")
        )
        self._cached = key
        return key

    def rotate(self) -> bytes:
        return self._store(os.urandom(32))


def resolve_key_provider(db_path: str | None) -> KeyProvider:
    """Pick the operational root tier (see module docstring for the order).

    ``AUTOMAILIC_KEY_PROVIDER`` is read once and stripped of surrounding whitespace. It accepts:

    - unset or empty: the default order (env master key, then the file or memory floor);
    - ``keychain``: the OS keychain, as before (an env master key still wins over it);
    - a registered remote, attestation-gated backend (``azure-skr``, see
      ``security/key_release.py``), which takes precedence over every tier.

    Selection **fails closed**: any other value raises ``KeyReleaseConfigError``, and so does a
    remote backend with missing config or alongside ``AUTOMAILIC_MASTER_KEY``. Otherwise a typo
    such as ``azure_skr`` would quietly fall through to a key file beside the database, a root
    the operator can read.
    """
    selected = (os.environ.get(KEY_PROVIDER_ENV) or "").strip()
    if selected and selected != "keychain":
        from automailic.security.key_release import (
            KeyReleaseConfigError,
            build_remote_key_provider,
            key_release_backends,
        )

        backends = key_release_backends()
        if selected not in backends:
            choices = ", ".join(["keychain", *sorted(backends)])
            raise KeyReleaseConfigError(
                f"{KEY_PROVIDER_ENV}={selected!r} is not a known key provider; "
                f"choose one of: {choices}, or leave it unset."
            )
        if os.environ.get(MASTER_KEY_ENV):
            raise KeyReleaseConfigError(
                f"{KEY_PROVIDER_ENV}={selected} and {MASTER_KEY_ENV} are both set; an attested "
                f"root must not be shadowed by an injected one. Unset {MASTER_KEY_ENV}."
            )
        return build_remote_key_provider(selected)
    encoded = os.environ.get(MASTER_KEY_ENV)
    if encoded:
        return EnvKeyProvider(encoded)
    file_backed = isinstance(db_path, str) and db_path != ":memory:"
    if selected == "keychain":
        provider = KeychainKeyProvider.if_available(db_path or "default")
        if provider is not None:
            return provider
        # Asked for keychain but it isn't usable — fall through to the file/memory floor.
    if file_backed:
        return FileKeyProvider(str(db_path) + ".key")
    return InMemoryKeyProvider()
