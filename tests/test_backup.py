"""T03.E3 — program backup & restore.

The program (automation programs + non-secret program config) round-trips through an export and a local
operational-root-encrypted snapshot; the portable export is passphrase-encrypted and fails closed
on the wrong passphrase; the rate-limited snapshotter coalesces a burst of changes into one write.
"""

from __future__ import annotations

import asyncio
import itertools

import pytest

from automailic.bootstrap import bootstrap_tenant, build_runtime_services
from automailic.domain import Mailbox, Tenant, User
from automailic.rules import RuleDefinition, RuleEffects, RuleMatchConditions, RuleScope
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.security import InMemoryKeyProvider, SecretVault
from automailic.security.backup import (
    BackupService,
    RateLimitedSnapshotter,
    decrypt_portable,
    encrypt_portable,
)


def _seed(tmp_path):
    raw = SQLitePersistenceDriver(tmp_path / "store.db")
    raw.upsert_tenant(Tenant(id="t1", name="T1"))
    raw.upsert_user(User(id="u1", tenant_id="t1", email="ops@example.com"))
    raw.upsert_mailbox(Mailbox(id="mbx", tenant_id="t1", user_id="u1", provider="fake", address="ops@example.com"))
    return raw


async def _step_ids(persistence) -> set[str]:
    from automailic.rules import RulesEngine

    return {r.id for r in await RulesEngine(persistence).list_rules("t1")}


async def _add_rule(persistence, rule_id: str) -> None:
    from automailic.rules import RulesEngine

    await RulesEngine(persistence).create_rule(
        RuleDefinition(
            id=rule_id,
            tenant_id="t1",
            name=f"rule {rule_id}",
            scope=RuleScope.global_(),
            match=RuleMatchConditions(subject="x"),
            effects=RuleEffects(enable_tools=["search"]),
        )
    )


def _service(tmp_path, *, backup_dir=None):
    raw = _seed(tmp_path)
    async_p = ensure_async_persistence(raw)
    vault = SecretVault(InMemoryKeyProvider(), raw)
    return BackupService(async_p, vault, backup_dir=backup_dir), async_p


# --- portable container ------------------------------------------------------------------

def test_portable_encrypt_round_trip_and_wrong_passphrase() -> None:
    blob = encrypt_portable(b"program-bytes", "correct horse")
    assert blob != b"program-bytes"
    assert decrypt_portable(blob, "correct horse") == b"program-bytes"
    with pytest.raises(Exception):
        decrypt_portable(blob, "wrong passphrase")


# --- program export / restore ------------------------------------------------------------

def test_program_export_restore_round_trip(tmp_path) -> None:
    service, async_p = _service(tmp_path)

    async def scenario():
        await _add_rule(async_p, "r1")
        await _add_rule(async_p, "r2")
        await async_p.set_config("t1", "automation.default_mode", "automated")
        await async_p.set_config("t1", "branding.product_name", "Acme")

        exported_text = await async_p.get_config("t1", "program.org")
        assert "r1" in exported_text and "r2" in exported_text
        blob = await service.export_program("t1", "pw-123")

        # Wipe the program: delete the org program document and the config.
        await async_p.delete_config("t1", "program.org")
        await async_p.delete_config("t1", "automation.default_mode")
        await async_p.delete_config("t1", "branding.product_name")
        assert await _step_ids(async_p) == set()

        counts = await service.import_program("t1", blob, "pw-123")
        assert counts["rules"] == 0  # no legacy rule rows travel any more
        assert counts["steps"] == 2
        # The program text round-trips verbatim and the steps read back in order.
        assert await async_p.get_config("t1", "program.org") == exported_text
        assert await _step_ids(async_p) == {"rule-r1", "rule-r2"}  # ids derive from names
        assert await async_p.get_config("t1", "automation.default_mode") == "automated"
        assert await async_p.get_config("t1", "branding.product_name") == "Acme"

    asyncio.run(scenario())


def test_program_export_excludes_secrets(tmp_path) -> None:
    service, async_p = _service(tmp_path)

    async def scenario():
        await _add_rule(async_p, "r1")
        # A secret-classified key must NOT appear in the program archive.
        await async_p.set_config("t1", "agent.runtime.secret.default.api_key", "sk-should-not-leak")
        payload = await service.build_program("t1")
        assert "sk-should-not-leak" not in str(payload)
        assert all("secret" not in key for key in payload["config"])
        # The automation program itself does travel, as a program.* config key.
        assert payload["rules"] == []
        assert "r1" in payload["config"]["program.org"]

    asyncio.run(scenario())


# --- local snapshot (operational root) ---------------------------------------------------

def test_local_snapshot_writes_and_reads_back(tmp_path) -> None:
    backup_dir = tmp_path / "backups"
    service, async_p = _service(tmp_path, backup_dir=backup_dir)

    async def scenario():
        await _add_rule(async_p, "rule-sentinel-unique-9f3a")
        path = await service.write_snapshot("t1")
        assert path is not None and path.exists()
        # Structural confidentiality check (T14.D2): the on-disk file is an encrypted envelope.
        # We assert that a long, structurally unique plaintext sentinel — which would appear in
        # the unencrypted JSON inside the `program.org` document (`id: rule-sentinel-unique-9f3a`)
        # — is absent from the *raw bytes* of the file.  Reading raw bytes (not text) avoids the
        # fragile base64 collision that plagued the original `"r1" not in path.read_text()`
        # assertion: a 2-char substring has a ~1/64 chance of appearing by coincidence in a
        # random base64 stream; a 26-char sentinel reduces that probability to astronomically
        # below 1/2^156.
        sentinel = b"rule-sentinel-unique-9f3a"
        raw = path.read_bytes()
        assert sentinel not in raw, (
            "Snapshot on disk contains plaintext sentinel — encryption-at-rest is broken"
        )
        # Confirm the file is a valid encrypted envelope (not plain JSON of the archive).
        import json as _json
        envelope = _json.loads(path.read_text())
        assert envelope.get("__enc__") == 1, "Snapshot is not an encrypted envelope"
        # Round-trip decrypts correctly.
        snapshot = await service.read_snapshot("t1")
        assert snapshot["kind"] == "program"
        assert snapshot["rules"] == []
        assert "rule-sentinel-unique-9f3a" in snapshot["config"]["program.org"]

    asyncio.run(scenario())


def test_snapshot_noop_without_backup_dir(tmp_path) -> None:
    service, async_p = _service(tmp_path, backup_dir=None)
    assert asyncio.run(service.write_snapshot("t1")) is None


# --- rate-limited snapshotter ------------------------------------------------------------

def test_rate_limiter_coalesces_a_burst(tmp_path) -> None:
    calls: list[str] = []

    async def _write(tenant_id: str) -> None:
        calls.append(tenant_id)

    async def scenario():
        # A fake monotonic clock that doesn't advance → the interval never elapses, so a burst
        # after the first immediate write collapses to a single trailing write.
        clock = itertools.repeat(1000.0).__next__
        snap = RateLimitedSnapshotter(_write, interval=0.01, clock=clock)
        for _ in range(20):
            snap.request("t1")  # all but the first/trailing are coalesced
        # Drain pending tasks.
        await asyncio.sleep(0.05)
        assert len(calls) <= 2  # one immediate + at most one trailing

    asyncio.run(scenario())


def test_rate_limiter_request_is_safe_without_event_loop(tmp_path) -> None:
    # request() from a sync context (no running loop) must not raise.
    snap = RateLimitedSnapshotter(lambda t: asyncio.sleep(0))
    snap.request("t1")  # no loop → silently skipped


# --- end-to-end wiring: a rule change triggers a snapshot --------------------------------

def test_rule_change_triggers_snapshot_via_runtime(tmp_path) -> None:
    raw = _seed(tmp_path)
    raw.set_config("t1", "automation.default_mode", "automated")
    runtime = build_runtime_services(raw)
    asyncio.run(bootstrap_tenant(runtime, "t1"))

    async def scenario():
        await runtime.rules_engine.create_rule(
            RuleDefinition(
                id="r1", tenant_id="t1", name="r1",
                scope=RuleScope.global_(), match=RuleMatchConditions(subject="x"), effects=RuleEffects(enable_tools=["search"]),
            )
        )
        # Let the rate-limited snapshot task run.
        await asyncio.sleep(0.05)
        snapshot = await runtime.backup_service.read_snapshot("t1")
        assert snapshot is not None
        assert snapshot["config"]["program.org"] == await runtime.persistence.get_config("t1", "program.org")
        assert "r1" in snapshot["config"]["program.org"]

    asyncio.run(scenario())
