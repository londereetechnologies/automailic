"""One way to open a SQLite file, so a cell can encrypt every store it writes.

docs/hosted-zero-operator-access.md §5.2 and §10. In a hosted cell the whole tenant store —
messages, events, files, config (including non-secret rows such as ``arrival_pending:*``),
the RAG index, the mail catalog, delayed actions and the audit log — must be ciphertext on disk,
so disks, snapshots and the operator's backups reveal nothing.

``AUTOMAILIC_STORE_ENCRYPTION=sqlcipher`` (opt-in) opens every file-backed store through
SQLCipher (page-level AES-256, covering tables, indexes, FTS5, WAL and journal files). The store
key is derived from the operational root with HKDF, so it is exactly as protected as the root:
attested key release in a cell, an injected master key elsewhere.

It fails closed: an unknown mode, a missing ``sqlcipher3`` module, a root that would not survive a
restart, or a file that doesn't open under the key all raise ``StoreEncryptionError``. Nothing
silently opens a plaintext store. ``:memory:`` databases never touch disk and stay on ``sqlite3``.

``sqlcipher3`` is an optional dependency (``pip install 'automailic[cell]'``); the stdlib path
is unchanged when encryption is off.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

STORE_ENCRYPTION_ENV = "AUTOMAILIC_STORE_ENCRYPTION"
SQLCIPHER = "sqlcipher"
_HKDF_INFO = b"automailic.store.v1"


class StoreEncryptionError(RuntimeError):
    """The store can't be opened encrypted. Never retried as plaintext."""


def store_encryption_mode() -> str | None:
    """``"sqlcipher"`` when whole-store encryption is on, else None. Unknown values raise."""
    raw = os.environ.get(STORE_ENCRYPTION_ENV, "").strip().lower()
    if not raw or raw in {"off", "none", "0", "false"}:
        return None
    if raw == SQLCIPHER:
        return SQLCIPHER
    raise StoreEncryptionError(f"unknown {STORE_ENCRYPTION_ENV}={raw!r}; expected {SQLCIPHER!r} or unset")


def _cipher_module() -> Any:
    try:
        from sqlcipher3 import dbapi2  # type: ignore[import-not-found]
    except ImportError as exc:
        raise StoreEncryptionError(
            f"{STORE_ENCRYPTION_ENV}={SQLCIPHER} needs the sqlcipher3 module "
            "(pip install 'automailic[cell]'); refusing to open the store unencrypted"
        ) from exc
    return dbapi2


# Exceptions callers catch around SQL: stdlib's, plus SQLCipher's when it is installed. The
# sqlcipher3 driver is a separate build of the same module, so its classes are distinct.
def _error_classes(name: str) -> tuple[type[BaseException], ...]:
    classes: list[type[BaseException]] = [getattr(sqlite3, name)]
    try:
        from sqlcipher3 import dbapi2  # type: ignore[import-not-found]

        classes.append(getattr(dbapi2, name))
    except ImportError:
        pass
    return tuple(classes)


OPERATIONAL_ERRORS = _error_classes("OperationalError")
INTEGRITY_ERRORS = _error_classes("IntegrityError")
DATABASE_ERRORS = _error_classes("DatabaseError")

_key_lock = threading.Lock()
_key_provider_override: Any = None
_cached_store_key: bytes | None = None


def set_store_key_provider(provider: Any) -> None:
    """Use ``provider`` (a ``KeyProvider``) for the store key instead of resolving from env."""
    global _key_provider_override, _cached_store_key
    with _key_lock:
        _key_provider_override = provider
        _cached_store_key = None


def _store_key() -> bytes:
    global _cached_store_key
    with _key_lock:
        if _cached_store_key is not None:
            return _cached_store_key
        provider = _key_provider_override
        if provider is None:
            from automailic.security.keyprovider import InMemoryKeyProvider, resolve_key_provider

            # No db path: only off-volume roots qualify (remote release, env, keychain). A key
            # file beside the database would defeat encrypting the database.
            provider = resolve_key_provider(None)
            if isinstance(provider, InMemoryKeyProvider):
                raise StoreEncryptionError(
                    "whole-store encryption needs a durable root that is not on the data volume: "
                    "set AUTOMAILIC_KEY_PROVIDER to an attested backend, or AUTOMAILIC_MASTER_KEY"
                )
        root = provider.get_root_key()
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        _cached_store_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(root)
        return _cached_store_key


def _keyed(conn: Any, key: bytes) -> None:
    # Raw-key form: skips SQLCipher's PBKDF2 (the key is already a uniform 256-bit secret).
    conn.execute(f"PRAGMA key = \"x'{key.hex()}'\"")
    conn.execute("PRAGMA cipher_memory_security = ON")


def _is_memory(path: str) -> bool:
    return path == ":memory:" or path.startswith("file::memory:") or "mode=memory" in path


def connect_sqlite(path: str | Path, *, row_factory: bool = True) -> Any:
    """Open ``path`` for a store: stdlib ``sqlite3``, or SQLCipher when encryption is on.

    Returns a DB-API connection opened with ``check_same_thread=False`` and, by default, a
    ``Row`` row factory from the matching module.
    """
    db_path = str(path)
    mode = store_encryption_mode()
    if mode is None or _is_memory(db_path):
        conn = sqlite3.connect(db_path, check_same_thread=False)
        if row_factory:
            conn.row_factory = sqlite3.Row
        return conn
    cipher = _cipher_module()
    key = _store_key()
    conn = cipher.connect(db_path, check_same_thread=False)
    try:
        _keyed(conn, key)
        # Touch the schema: a wrong key, or a plaintext file, fails here rather than mid-request.
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except cipher.DatabaseError as exc:
        conn.close()
        raise StoreEncryptionError(
            f"{db_path} does not open under the store key: it is plaintext (run "
            "encrypt_existing_store) or encrypted under a different root"
        ) from exc
    if row_factory:
        conn.row_factory = cipher.Row
    return conn


def encrypt_existing_store(path: str | Path) -> None:
    """Convert a plaintext SQLite file to SQLCipher in place, under the store key.

    Run once, with the service stopped, when moving an existing workspace into a cell. The
    plaintext original is unlinked afterwards, but on SSDs and snapshots old blocks may survive:
    treat any pre-conversion disk or snapshot as plaintext and destroy it.
    """
    cipher = _cipher_module()
    db_path = Path(path)
    key = _store_key()
    staged = db_path.with_name(db_path.name + ".encrypting")
    if staged.exists():
        staged.unlink()
    plain = cipher.connect(str(db_path))
    try:
        plain.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        plain.execute(f"ATTACH DATABASE ? AS encrypted KEY \"x'{key.hex()}'\"", (str(staged),))
        plain.execute("SELECT sqlcipher_export('encrypted')")
        version = plain.execute("PRAGMA user_version").fetchone()[0]
        plain.execute(f"PRAGMA encrypted.user_version = {int(version)}")
        plain.execute("DETACH DATABASE encrypted")
    finally:
        plain.close()
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            side.unlink()
    os.replace(staged, db_path)


def _reset_for_tests() -> None:
    global _key_provider_override, _cached_store_key
    with _key_lock:
        _key_provider_override = None
        _cached_store_key = None
