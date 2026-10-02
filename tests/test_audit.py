"""Tests for T14.C1 (audit substrate) and T14.C2 (decrypt audit).

Covers:
  1. AuditRecord creation and field validation.
  2. AuditWriter.emit() produces a correct record in the store.
  3. AuditWriter convenience methods (config_write, agent_send,
     approval_decision, secret_decrypt).
  4. AuditWriter.export() returns JSON-safe, ordered dicts.
  5. SQLiteAuditStore append-only persistence and ordered read-back.
  6. EncryptingPersistenceDriver decrypt-audit hook (T14.C2).
  7. process-level get_writer / set_writer / init_audit.
  8. Multiple tenants are isolated in the same store.
"""

from __future__ import annotations

import pytest

from automailic.audit import (
    AuditRecord,
    AuditStore,
    AuditWriter,
    get_writer,
    init_audit,
    set_writer,
)
from automailic.persistence.audit_store import SQLiteAuditStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fresh_writer() -> AuditWriter:
    return AuditWriter(AuditStore())


# ---------------------------------------------------------------------------
# 1. AuditRecord validation
# ---------------------------------------------------------------------------


def test_audit_record_required_fields():
    record = AuditRecord(
        id="abc",
        tenant_id="t1",
        actor="user:u1",
        action="config.set",
    )
    assert record.id == "abc"
    assert record.tenant_id == "t1"
    assert record.actor == "user:u1"
    assert record.action == "config.set"
    assert record.target is None
    assert record.metadata == {}
    assert record.ts is not None


def test_audit_record_with_target_and_metadata():
    record = AuditRecord(
        id="x",
        tenant_id="t1",
        actor="system",
        action="decrypt.secret",
        target="email.credentials.mbx1",
        metadata={"caller": "bootstrap"},
    )
    assert record.target == "email.credentials.mbx1"
    assert record.metadata["caller"] == "bootstrap"


# ---------------------------------------------------------------------------
# 2. AuditWriter.emit
# ---------------------------------------------------------------------------


def test_emit_stores_record():
    writer = _fresh_writer()
    writer.emit("t1", "user:u1", "config.set", target="branding")
    records = writer.export("t1")
    assert len(records) == 1
    assert records[0]["action"] == "config.set"
    assert records[0]["target"] == "branding"
    assert records[0]["actor"] == "user:u1"


def test_emit_includes_id_and_ts():
    writer = _fresh_writer()
    r = writer.emit("t1", "system", "agent.send", target="conv1")
    assert r.id  # non-empty
    assert r.ts is not None


# ---------------------------------------------------------------------------
# 3. Convenience wrappers
# ---------------------------------------------------------------------------


def test_config_write_emit():
    writer = _fresh_writer()
    writer.config_write("t1", "api", "branding.config")
    records = writer.export("t1")
    assert records[0]["action"] == "config.set"
    assert records[0]["target"] == "branding.config"
    assert records[0]["metadata"]["scope_type"] == "tenant"


def test_agent_send_emit():
    writer = _fresh_writer()
    writer.agent_send("t1", "run-abc", "email.reply", conversation_id="conv1")
    records = writer.export("t1")
    assert records[0]["action"] == "agent.send"
    assert records[0]["actor"] == "agent:run-abc"
    assert records[0]["metadata"]["tool_name"] == "email.reply"
    assert records[0]["metadata"]["conversation_id"] == "conv1"


def test_approval_decision_granted():
    writer = _fresh_writer()
    writer.approval_decision(
        "t1", "user:op1", "granted",
        conversation_id="conv1", request_id="req-1"
    )
    records = writer.export("t1")
    assert records[0]["action"] == "approval.granted"
    assert records[0]["metadata"]["request_id"] == "req-1"


def test_approval_decision_denied():
    writer = _fresh_writer()
    writer.approval_decision(
        "t1", "user:op1", "denied",
        conversation_id="conv1", request_id="req-2"
    )
    records = writer.export("t1")
    assert records[0]["action"] == "approval.denied"


def test_secret_decrypt_emit():
    writer = _fresh_writer()
    writer.secret_decrypt("t1", "email.credentials.mbx1")
    records = writer.export("t1")
    assert records[0]["action"] == "decrypt.secret"
    assert records[0]["target"] == "email.credentials.mbx1"
    assert records[0]["actor"] == "system"


def test_secret_decrypt_emit_with_caller():
    writer = _fresh_writer()
    writer.secret_decrypt("t1", "llm.secret.key", caller="bootstrap")
    records = writer.export("t1")
    assert records[0]["actor"] == "bootstrap"


# ---------------------------------------------------------------------------
# 4. Export ordering and JSON-safety
# ---------------------------------------------------------------------------


def test_export_returns_oldest_first():
    writer = _fresh_writer()
    writer.emit("t1", "a", "config.set", target="k1")
    writer.emit("t1", "b", "config.set", target="k2")
    writer.emit("t1", "c", "config.set", target="k3")
    records = writer.export("t1")
    assert [r["target"] for r in records] == ["k1", "k2", "k3"]


def test_export_is_json_safe():
    import json

    writer = _fresh_writer()
    writer.config_write("t1", "api", "some.key")
    records = writer.export("t1")
    # Should not raise
    json.dumps(records)


# ---------------------------------------------------------------------------
# 5. SQLiteAuditStore persistence
# ---------------------------------------------------------------------------


def test_sqlite_audit_store_append_and_read(tmp_path):
    store = SQLiteAuditStore(tmp_path / "audit.db")
    writer = AuditWriter(store)
    writer.config_write("t1", "user1", "key.a")
    writer.config_write("t1", "user2", "key.b")
    records = writer.export("t1")
    assert len(records) == 2
    assert records[0]["target"] == "key.a"
    assert records[1]["target"] == "key.b"
    store.close()


def test_sqlite_audit_store_survives_reopen(tmp_path):
    db_path = tmp_path / "audit.db"
    store = SQLiteAuditStore(db_path)
    writer = AuditWriter(store)
    writer.emit("t1", "sys", "config.set", target="x")
    store.close()

    # Reopen
    store2 = SQLiteAuditStore(db_path)
    writer2 = AuditWriter(store2)
    records = writer2.export("t1")
    assert len(records) == 1
    assert records[0]["target"] == "x"
    store2.close()


def test_sqlite_audit_store_limit(tmp_path):
    store = SQLiteAuditStore(tmp_path / "audit.db")
    writer = AuditWriter(store)
    for i in range(5):
        writer.emit("t1", "a", "config.set", target=f"k{i}")
    # list_records with limit
    recent = store.list_records("t1", limit=2)
    assert len(recent) == 2
    # Should be the two most-recent, still in oldest-first order
    assert recent[0].target == "k3"
    assert recent[1].target == "k4"
    store.close()


# ---------------------------------------------------------------------------
# 6. T14.C2 — EncryptingPersistenceDriver decrypt audit hook
# ---------------------------------------------------------------------------


def test_decrypt_emits_audit_record():
    """Each vault decrypt through the encrypting driver must emit a decrypt.secret record."""
    from automailic.persistence.sqlite import SQLitePersistenceDriver
    from automailic.security.vault import SecretVault
    from automailic.security.keyprovider import InMemoryKeyProvider
    from automailic.security.encrypting_persistence import EncryptingPersistenceDriver

    raw = SQLitePersistenceDriver(":memory:")
    kp = InMemoryKeyProvider()
    vault = SecretVault(kp, raw)
    audit_writer = _fresh_writer()
    driver = EncryptingPersistenceDriver(raw, vault, audit_writer=audit_writer)

    # Write a secret through the driver so it gets enveloped.
    driver.set_config("t1", "email.credentials.mbx1", {"password": "s3cret"})

    # Read it back — should trigger a decrypt and emit an audit record.
    value = driver.get_config("t1", "email.credentials.mbx1")
    assert value == {"password": "s3cret"}

    records = audit_writer.export("t1")
    assert len(records) == 1
    assert records[0]["action"] == "decrypt.secret"
    assert records[0]["target"] == "email.credentials.mbx1"


def test_no_decrypt_audit_without_writer():
    """When no audit_writer is supplied, decrypt silently succeeds with no side effects."""
    from automailic.persistence.sqlite import SQLitePersistenceDriver
    from automailic.security.vault import SecretVault
    from automailic.security.keyprovider import InMemoryKeyProvider
    from automailic.security.encrypting_persistence import EncryptingPersistenceDriver

    raw = SQLitePersistenceDriver(":memory:")
    kp = InMemoryKeyProvider()
    vault = SecretVault(kp, raw)
    driver = EncryptingPersistenceDriver(raw, vault)  # no audit_writer

    driver.set_config("t1", "email.credentials.mbx1", {"token": "abc"})
    value = driver.get_config("t1", "email.credentials.mbx1")
    assert value == {"token": "abc"}  # no exception, no audit side-effect


def test_non_secret_config_does_not_emit():
    """Reads of non-secret keys must NOT emit decrypt records."""
    from automailic.persistence.sqlite import SQLitePersistenceDriver
    from automailic.security.vault import SecretVault
    from automailic.security.keyprovider import InMemoryKeyProvider
    from automailic.security.encrypting_persistence import EncryptingPersistenceDriver

    raw = SQLitePersistenceDriver(":memory:")
    kp = InMemoryKeyProvider()
    vault = SecretVault(kp, raw)
    audit_writer = _fresh_writer()
    driver = EncryptingPersistenceDriver(raw, vault, audit_writer=audit_writer)

    # Write and read a non-secret key.
    driver.set_config("t1", "branding.config", {"logo": "x"})
    driver.get_config("t1", "branding.config")

    records = audit_writer.export("t1")
    assert records == []


# ---------------------------------------------------------------------------
# 7. Process-level get_writer / set_writer / init_audit
# ---------------------------------------------------------------------------


def test_init_audit_replaces_writer():
    original = get_writer()
    new_writer = init_audit()
    assert get_writer() is new_writer
    # Restore original so other tests are unaffected
    set_writer(original)


def test_set_writer_roundtrip():
    original = get_writer()
    fresh = _fresh_writer()
    set_writer(fresh)
    assert get_writer() is fresh
    set_writer(original)


# ---------------------------------------------------------------------------
# 8. Tenant isolation
# ---------------------------------------------------------------------------


def test_tenant_isolation():
    writer = _fresh_writer()
    writer.emit("t1", "a", "config.set", target="k1")
    writer.emit("t2", "b", "approval.granted", target="k2")

    t1_records = writer.export("t1")
    t2_records = writer.export("t2")

    assert len(t1_records) == 1
    assert t1_records[0]["tenant_id"] == "t1"
    assert len(t2_records) == 1
    assert t2_records[0]["tenant_id"] == "t2"


def test_empty_tenant_export():
    writer = _fresh_writer()
    assert writer.export("nonexistent") == []
