"""Whole-store encryption for a cell (docs/hosted-zero-operator-access.md §5.2, §10).

Every file-backed store (persistence, RAG index, mail catalog, delayed actions, audit) opens
through ``persistence.connect.connect_sqlite``. With ``AUTOMAILIC_STORE_ENCRYPTION=sqlcipher`` the
on-disk bytes must hold no recoverable plaintext, and every failure must refuse rather than open
the store unencrypted.
"""

from __future__ import annotations

import asyncio
import base64
import os
import sqlite3
from pathlib import Path

import pytest

from automailic.persistence import connect as store_connect
from automailic.persistence.connect import (
    STORE_ENCRYPTION_ENV,
    StoreEncryptionError,
    connect_sqlite,
    encrypt_existing_store,
    set_store_key_provider,
    store_encryption_mode,
)
from automailic.security import InMemoryKeyProvider
from automailic.security.keyprovider import KEY_PROVIDER_ENV, MASTER_KEY_ENV

try:
    import sqlcipher3  # type: ignore[import-not-found]  # noqa: F401

    HAVE_SQLCIPHER = True
except ImportError:
    HAVE_SQLCIPHER = False

needs_sqlcipher = pytest.mark.skipif(not HAVE_SQLCIPHER, reason="sqlcipher3 not installed (pip install 'automailic[cell]')")

SUBJECT = "Merger term sheet — Project Bluebird"
ADDRESS = "cfo@bluebird-secret.example"
BODY = "Offer price 41.20 per share, exclusivity through March"
FOLDER = "Deals/Bluebird-Confidential"
SENSITIVE = (SUBJECT, ADDRESS, BODY, FOLDER, "Bluebird", "bluebird-secret")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for name in (STORE_ENCRYPTION_ENV, KEY_PROVIDER_ENV, MASTER_KEY_ENV):
        monkeypatch.delenv(name, raising=False)
    store_connect._reset_for_tests()
    yield
    store_connect._reset_for_tests()


@pytest.fixture
def encrypted(monkeypatch):
    monkeypatch.setenv(STORE_ENCRYPTION_ENV, "sqlcipher")
    set_store_key_provider(InMemoryKeyProvider(os.urandom(32)))
    return monkeypatch


def _all_bytes(directory: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(directory.rglob("*")) if p.is_file())


def _assert_no_plaintext(directory: Path) -> None:
    blob = _all_bytes(directory)
    assert blob, "nothing was written"
    for needle in SENSITIVE:
        for encoded in (needle.encode("utf-8"), needle.encode("utf-16-le")):
            assert encoded not in blob, f"plaintext {needle!r} found on disk"
    assert b"SQLite format 3" not in blob  # not even the stdlib header survives


# --- mode selection and fail-closed paths (no sqlcipher needed) ---------------------------------


def test_mode_off_by_default_uses_stdlib(tmp_path):
    assert store_encryption_mode() is None
    conn = connect_sqlite(tmp_path / "plain.db")
    assert isinstance(conn, sqlite3.Connection)
    assert conn.row_factory is sqlite3.Row


@pytest.mark.parametrize("value", ["aes", "SQLCipher-ish", "on"])
def test_unknown_mode_fails_closed(monkeypatch, tmp_path, value):
    monkeypatch.setenv(STORE_ENCRYPTION_ENV, value)
    with pytest.raises(StoreEncryptionError):
        connect_sqlite(tmp_path / "x.db")
    assert not (tmp_path / "x.db").exists()


def test_memory_stores_never_need_a_key(encrypted):
    conn = connect_sqlite(":memory:")
    assert isinstance(conn, sqlite3.Connection)


def test_missing_sqlcipher_fails_closed(encrypted, tmp_path):
    if HAVE_SQLCIPHER:
        encrypted.setattr(store_connect, "_cipher_module", lambda: (_ for _ in ()).throw(StoreEncryptionError("missing")))
    with pytest.raises(StoreEncryptionError):
        connect_sqlite(tmp_path / "x.db")
    assert not (tmp_path / "x.db").exists()


@needs_sqlcipher
def test_ephemeral_root_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv(STORE_ENCRYPTION_ENV, "sqlcipher")
    # No override, no env root: resolve_key_provider(None) is in-memory, which would make the
    # store unreadable after a restart.
    with pytest.raises(StoreEncryptionError, match="durable root"):
        connect_sqlite(tmp_path / "x.db")


@needs_sqlcipher
def test_key_release_failure_keeps_store_closed(monkeypatch, tmp_path):
    from automailic.security.key_release import KeyReleaseError

    class Locked:
        def get_root_key(self):
            raise KeyReleaseError("attestation refused")

    monkeypatch.setenv(STORE_ENCRYPTION_ENV, "sqlcipher")
    set_store_key_provider(Locked())
    with pytest.raises(KeyReleaseError):
        connect_sqlite(tmp_path / "x.db")


# --- the proof: no plaintext on disk ------------------------------------------------------------


def _populate_cell(directory: Path) -> None:
    """Write sensitive content through every store a cell has."""
    from automailic.audit import AuditRecord
    from automailic.delayed_actions import DelayedActionStore
    from automailic.domain import Mailbox, Tenant, User
    from automailic.mail_catalog import MailCatalog
    from automailic.persistence import SQLitePersistenceDriver
    from automailic.persistence.audit_store import SQLiteAuditStore
    from automailic.rag.index import IndexItem, SqliteVectorIndex

    store = SQLitePersistenceDriver(directory / "data.db")
    store.upsert_tenant(Tenant(id="t1", name="Bluebird Holdings"))
    store.upsert_user(User(id="u1", tenant_id="t1", email=ADDRESS))
    store.upsert_mailbox(Mailbox(id="m1", tenant_id="t1", user_id="u1", provider="fake", address=ADDRESS))
    # A non-secret config row, like the mail-downtime session's arrival_pending:* entries.
    store.set_config("t1", "arrival_pending:c1:<id@x>", {"folders": [FOLDER], "subject_hint": SUBJECT})
    store.set_config("t1", "notes", {"body": BODY})
    store.close()

    index = SqliteVectorIndex(directory / "data.db.rag")
    asyncio.run(
        index.upsert(
            [
                IndexItem(
                    tenant_id="t1",
                    doc_id="d1",
                    chunk_id="d1#0",
                    kind="message",
                    source_type="email",
                    model_id="test-embed",
                    embedding=[0.1, 0.2, 0.3],
                    text=f"{SUBJECT} {BODY}",
                )
            ]
        )
    )
    index.close()

    audit = SQLiteAuditStore(directory / "audit.db")
    audit.append(
        AuditRecord(id="a1", tenant_id="t1", actor=ADDRESS, action="agent.send", target=SUBJECT, metadata={"body": BODY})
    )

    DelayedActionStore(directory / "delayed.db")
    MailCatalog(directory / "catalog.db")


@needs_sqlcipher
def test_cell_stores_hold_no_plaintext(encrypted, tmp_path):
    cell = tmp_path / "cell"
    _populate_cell(cell)
    _assert_no_plaintext(cell)


@needs_sqlcipher
def test_control_plaintext_is_visible_without_encryption(tmp_path):
    """The same writes without encryption leave plaintext: proves the check above can fail."""
    cell = tmp_path / "cell"
    _populate_cell(cell)
    with pytest.raises(AssertionError):
        _assert_no_plaintext(cell)


@needs_sqlcipher
def test_encrypted_store_round_trips_and_searches(encrypted, tmp_path):
    from automailic.persistence import SQLitePersistenceDriver

    path = tmp_path / "data.db"
    _populate_cell(tmp_path)
    reopened = SQLitePersistenceDriver(path)
    assert reopened.get_config("t1", "notes") == {"body": BODY}
    assert reopened.get_config("t1", "arrival_pending:c1:<id@x>")["folders"] == [FOLDER]
    reopened.close()


@needs_sqlcipher
def test_wrong_root_cannot_open(encrypted, tmp_path):
    from automailic.persistence import SQLitePersistenceDriver

    SQLitePersistenceDriver(tmp_path / "data.db").close()
    set_store_key_provider(InMemoryKeyProvider(os.urandom(32)))
    with pytest.raises(StoreEncryptionError, match="does not open"):
        connect_sqlite(tmp_path / "data.db")


@needs_sqlcipher
def test_plaintext_file_is_refused_not_opened(encrypted, tmp_path):
    plain = sqlite3.connect(tmp_path / "old.db")
    plain.execute("CREATE TABLE t (x)")
    plain.commit()
    plain.close()
    with pytest.raises(StoreEncryptionError, match="plaintext"):
        connect_sqlite(tmp_path / "old.db")


@needs_sqlcipher
def test_encrypt_existing_store_migrates_in_place(monkeypatch, tmp_path):
    from automailic.persistence import SQLitePersistenceDriver

    cell = tmp_path / "cell"
    store = SQLitePersistenceDriver(cell / "data.db")  # plaintext, encryption off
    store.set_config("t1", "notes", {"body": BODY})
    store.close()
    assert BODY.encode() in _all_bytes(cell)

    monkeypatch.setenv(STORE_ENCRYPTION_ENV, "sqlcipher")
    set_store_key_provider(InMemoryKeyProvider(os.urandom(32)))
    encrypt_existing_store(cell / "data.db")
    assert BODY.encode() not in _all_bytes(cell)
    reopened = SQLitePersistenceDriver(cell / "data.db")
    assert reopened.get_config("t1", "notes") == {"body": BODY}
    reopened.close()


@needs_sqlcipher
def test_store_key_comes_from_env_master_key(monkeypatch, tmp_path):
    monkeypatch.setenv(STORE_ENCRYPTION_ENV, "sqlcipher")
    monkeypatch.setenv(MASTER_KEY_ENV, base64.b64encode(os.urandom(32)).decode())
    conn = connect_sqlite(tmp_path / "data.db")
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (?)", (BODY,))
    conn.commit()
    conn.close()
    assert BODY.encode() not in (tmp_path / "data.db").read_bytes()
    assert not (tmp_path / "data.db.key").exists()  # the file tier was not used


def test_every_store_opens_through_connect_sqlite():
    """A direct sqlite3.connect would open a file the cell's encryption never sees."""
    src = Path(__file__).resolve().parents[1] / "src" / "automailic"
    offenders = [
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if path.name != "connect.py" and "sqlite3.connect(" in path.read_text(encoding="utf-8")
    ]
    assert offenders == [], f"open SQLite through persistence.connect.connect_sqlite: {offenders}"
