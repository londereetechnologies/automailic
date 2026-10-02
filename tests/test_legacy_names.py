"""Installs made before the autocomms → automailic rename keep working (automailic._legacy)."""

from __future__ import annotations

import base64
import gzip
import json
from pathlib import Path

import pytest

from automailic import cli
from automailic._legacy import alias_legacy_env, prefer_existing
from automailic.bridge import client as bridge_client
from automailic.security.backup import BackupService
from automailic.security.keyprovider import KeychainKeyProvider
from automailic.signatures import Signature, apply_signature
from automailic import tls


def test_legacy_env_vars_alias_to_new_names_without_overriding() -> None:
    env = {"AUTOCOMMS_HOME": "/old", "AUTOCOMMS_URL": "https://old", "AUTOMAILIC_URL": "https://new", "PATH": "/bin"}
    copied = alias_legacy_env(env)
    assert copied == ["AUTOCOMMS_HOME"]
    assert env["AUTOMAILIC_HOME"] == "/old"
    assert env["AUTOMAILIC_URL"] == "https://new"  # the new name wins when both are set


def test_prefer_existing_only_falls_back_when_new_is_absent(tmp_path: Path) -> None:
    new, legacy = tmp_path / "new", tmp_path / "legacy"
    assert prefer_existing(new, legacy) == new  # neither exists: fresh installs get the new name
    legacy.mkdir()
    assert prefer_existing(new, legacy) == legacy
    new.mkdir()
    assert prefer_existing(new, legacy) == new


def test_pre_rename_workspace_home_is_used_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.default_root_dir() == tmp_path / ".automailic"
    (tmp_path / ".autocomms").mkdir()
    assert cli.default_root_dir() == tmp_path / ".autocomms"
    assert bridge_client.automailic_home() == tmp_path / ".autocomms"


def test_pre_rename_database_and_managed_cert_are_found(tmp_path: Path) -> None:
    config = cli.LocalCliConfig.model_construct(data_dir=str(tmp_path))
    assert config.db_path == tmp_path / "automailic.db"
    (tmp_path / "autocomms.db").write_bytes(b"")
    assert config.db_path == tmp_path / "autocomms.db"

    tls_dir = tmp_path / "tls"
    tls_dir.mkdir()
    assert cli.managed_cert_paths(config) == (tls_dir / "automailic-local-cert.pem", tls_dir / "automailic-local-key.pem")
    (tls_dir / "autocomms-local-cert.pem").write_text("x")
    assert cli.managed_cert_paths(config) == (tls_dir / "autocomms-local-cert.pem", tls_dir / "autocomms-local-key.pem")


def test_pre_rename_local_ca_is_reused_not_reminted(tmp_path: Path) -> None:
    legacy = tls.ensure_local_ca(tmp_path)
    fingerprint = legacy.fingerprint()
    for path in (legacy.cert_path, legacy.key_path):
        path.rename(path.with_name(path.name.replace("automailic", "autocomms")))
    reused = tls.ensure_local_ca(tmp_path)
    assert reused.cert_path.name == "autocomms-local-ca.pem"
    assert reused.fingerprint() == fingerprint
    assert not (tmp_path / "automailic-local-ca.pem").exists()


class _FakeKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str) -> str | None:
        return self.store.get((service, account))

    def set_password(self, service: str, account: str, value: str) -> None:
        self.store[(service, account)] = value


def test_keychain_root_minted_before_the_rename_still_unlocks() -> None:
    fake = _FakeKeyring()
    old_root = bytes(range(32))
    fake.store[("autocomms.secret-root", "db")] = base64.b64encode(old_root).decode()
    provider = KeychainKeyProvider(fake, account="db")
    assert provider.get_root_key() == old_root
    # Rotation stays with the entry the root was found in.
    rotated = provider.rotate()
    assert fake.store[("autocomms.secret-root", "db")] == base64.b64encode(rotated).decode()
    assert ("automailic.secret-root", "db") not in fake.store


def test_pre_rename_backup_archive_is_still_accepted() -> None:
    raw = gzip.compress(json.dumps({"magic": "autocomms-backup", "kind": "program"}).encode())
    assert BackupService.deserialize(raw)["kind"] == "program"
    with pytest.raises(ValueError):
        BackupService.deserialize(gzip.compress(json.dumps({"magic": "something-else"}).encode()))


def test_draft_signed_before_the_rename_is_not_signed_twice() -> None:
    signature = Signature(text="Ana", html="<p>Ana</p>")
    html = '<p>Hi</p><div data-autocomms-signature="1"><p>Ana</p></div>'
    _, signed = apply_signature("Hi\n\n-- \nAna", html, signature)
    assert signed == html
