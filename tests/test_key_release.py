"""Attestation-gated remote key release (confidential cells, docs/hosted-zero-operator-access.md §10)."""

from __future__ import annotations

import base64
import json
import os

import pytest

from automailic.persistence import SQLitePersistenceDriver
from automailic.security import SecretVault
from automailic.security.key_release import (
    AZURE_SKR_BACKEND,
    AttestationEvidence,
    AzureSkrConfig,
    AzureSkrSidecar,
    KeyReleaseConfigError,
    KeyReleaseError,
    RemoteKeyReleaseProvider,
    SKR_AKV_ENDPOINT_ENV,
    SKR_KEY_ID_ENV,
    SKR_MAA_ENDPOINT_ENV,
    SKR_URL_ENV,
    register_key_release_backend,
    reset_process_providers,
    resolve_attestation_source,
)
from automailic.security.keyprovider import (
    KEY_PROVIDER_ENV,
    MASTER_KEY_ENV,
    KeyProviderRotationError,
    resolve_key_provider,
)

ROOT = os.urandom(32)


def _jwk(key: bytes, kty: str = "oct-HSM") -> dict:
    return {"kty": kty, "k": base64.urlsafe_b64encode(key).rstrip(b"=").decode("ascii")}


class FakeSidecar:
    """Stands in for the SKR sidecar's HTTP API; records every call."""

    def __init__(self, *, release=None, attest=None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._release = release if release is not None else {"key": json.dumps(_jwk(ROOT))}
        self._attest = attest if attest is not None else {"token": "maa.jwt.token"}

    def __call__(self, url: str, body: dict):
        self.calls.append((url, body))
        if url.endswith("/attest/maa"):
            result = self._attest
        elif url.endswith("/key/release"):
            result = self._release
        else:  # pragma: no cover - guard against typos in the client
            raise AssertionError(url)
        if isinstance(result, Exception):
            raise result
        return result


CONFIG = AzureSkrConfig(
    maa_endpoint="sharedeus.eus.attest.azure.net",
    akv_endpoint="cell-hsm.managedhsm.azure.net",
    key_id="automailic-root",
    sidecar_url="http://localhost:8080",
)


def _provider(transport) -> RemoteKeyReleaseProvider:
    sidecar = AzureSkrSidecar(CONFIG, transport)
    return RemoteKeyReleaseProvider(AZURE_SKR_BACKEND, sidecar, sidecar)


@pytest.fixture
def clean_env(monkeypatch):
    for name in (KEY_PROVIDER_ENV, MASTER_KEY_ENV, SKR_URL_ENV, SKR_MAA_ENDPOINT_ENV, SKR_AKV_ENDPOINT_ENV, SKR_KEY_ID_ENV):
        monkeypatch.delenv(name, raising=False)
    reset_process_providers()
    yield monkeypatch
    reset_process_providers()


def test_release_returns_root_and_caches_it():
    sidecar = FakeSidecar()
    provider = _provider(sidecar)
    assert not provider.unlocked
    assert provider.get_root_key() == ROOT
    assert provider.get_root_key() == ROOT
    assert provider.unlocked
    release_calls = [c for c in sidecar.calls if c[0].endswith("/key/release")]
    assert len(release_calls) == 1  # released once, then held in memory only
    assert release_calls[0][1] == {
        "maa_endpoint": CONFIG.maa_endpoint,
        "akv_endpoint": CONFIG.akv_endpoint,
        "kid": CONFIG.key_id,
    }


def test_bare_jwk_response_is_accepted():
    provider = _provider(FakeSidecar(release=_jwk(ROOT, kty="oct")))
    assert provider.get_root_key() == ROOT


@pytest.mark.parametrize(
    "release",
    [
        KeyReleaseError("sidecar returned HTTP 403: policy mismatch"),
        ConnectionError("refused"),
        {"key": json.dumps({"kty": "RSA-HSM", "n": "abc", "e": "AQAB"})},  # wrong key type
        {"key": json.dumps(_jwk(os.urandom(16)))},  # wrong length
        {"key": "not json"},
        {},
    ],
)
def test_release_failures_fail_closed(release):
    provider = _provider(FakeSidecar(release=release))
    with pytest.raises(KeyReleaseError):
        provider.get_root_key()
    assert not provider.unlocked


@pytest.mark.parametrize("attest", [{"token": ""}, {}, TimeoutError("slow")])
def test_attestation_failure_blocks_release(attest):
    sidecar = FakeSidecar(attest=attest)
    provider = _provider(sidecar)
    with pytest.raises(KeyReleaseError):
        provider.get_root_key()
    assert not [c for c in sidecar.calls if c[0].endswith("/key/release")]


def test_vault_stays_locked_when_release_fails():
    store = SQLitePersistenceDriver(":memory:")
    vault = SecretVault(_provider(FakeSidecar(release=KeyReleaseError("denied"))), store)
    with pytest.raises(KeyReleaseError):
        vault.encrypt("t1", "llm.secret.api_key", "sk-live")


def test_vault_round_trip_under_released_root():
    store = SQLitePersistenceDriver(":memory:")
    vault = SecretVault(_provider(FakeSidecar()), store)
    envelope = vault.encrypt("t1", "llm.secret.api_key", "sk-live")
    assert vault.decrypt("t1", "llm.secret.api_key", envelope) == "sk-live"


def test_rotation_is_refused_in_process():
    with pytest.raises(KeyProviderRotationError):
        _provider(FakeSidecar()).rotate()


def test_attestation_evidence_binds_runtime_data_and_never_carries_key():
    sidecar = FakeSidecar()
    evidence = _provider(sidecar).attestation_evidence(b"nonce-123")
    assert evidence.token == "maa.jwt.token"
    assert evidence.runtime_data == base64.b64encode(b"nonce-123").decode()
    assert sidecar.calls[-1][1]["runtime_data"] == evidence.runtime_data
    assert set(evidence.as_dict()) == {"provider", "format", "token", "runtime_data", "claims_hint"}
    assert not [c for c in sidecar.calls if c[0].endswith("/key/release")]


# --- resolve_key_provider wiring -------------------------------------------------------------


def _skr_env(monkeypatch):
    monkeypatch.setenv(KEY_PROVIDER_ENV, AZURE_SKR_BACKEND)
    monkeypatch.setenv(SKR_MAA_ENDPOINT_ENV, CONFIG.maa_endpoint)
    monkeypatch.setenv(SKR_AKV_ENDPOINT_ENV, CONFIG.akv_endpoint)
    monkeypatch.setenv(SKR_KEY_ID_ENV, CONFIG.key_id)


def test_resolve_selects_azure_skr(clean_env, tmp_path):
    _skr_env(clean_env)
    provider = resolve_key_provider(str(tmp_path / "data.db"))
    assert isinstance(provider, RemoteKeyReleaseProvider)
    assert not (tmp_path / "data.db.key").exists()  # the file tier was never touched


def test_resolve_skr_missing_config_fails_closed(clean_env, tmp_path):
    clean_env.setenv(KEY_PROVIDER_ENV, AZURE_SKR_BACKEND)
    with pytest.raises(KeyReleaseConfigError):
        resolve_key_provider(str(tmp_path / "data.db"))
    assert not (tmp_path / "data.db.key").exists()


@pytest.mark.parametrize("value", ["azure_skr", "azure-SKR", "azure skr", "keyvault", "file"])
def test_resolve_unknown_provider_fails_closed(clean_env, tmp_path, value):
    """A typo must not fall through to a key file beside the database."""
    clean_env.setenv(KEY_PROVIDER_ENV, value)
    db = tmp_path / "data.db"
    with pytest.raises(KeyReleaseConfigError) as raised:
        resolve_key_provider(str(db))
    assert repr(value) in str(raised.value) and AZURE_SKR_BACKEND in str(raised.value)
    assert not (tmp_path / "data.db.key").exists()
    assert list(tmp_path.iterdir()) == []


def test_resolve_unknown_provider_fails_closed_even_with_master_key(clean_env, tmp_path):
    clean_env.setenv(KEY_PROVIDER_ENV, "azure_skr")
    clean_env.setenv(MASTER_KEY_ENV, base64.b64encode(os.urandom(32)).decode())
    with pytest.raises(KeyReleaseConfigError):
        resolve_key_provider(str(tmp_path / "data.db"))


def test_resolve_padded_backend_name_selects_it(clean_env, tmp_path):
    _skr_env(clean_env)
    clean_env.setenv(KEY_PROVIDER_ENV, f"  {AZURE_SKR_BACKEND} \n")
    assert isinstance(resolve_key_provider(str(tmp_path / "data.db")), RemoteKeyReleaseProvider)
    assert not (tmp_path / "data.db.key").exists()
    assert isinstance(resolve_attestation_source(), AzureSkrSidecar)  # attestation endpoint agrees


def test_resolve_keychain_unchanged(clean_env, tmp_path, monkeypatch):
    from automailic.security import FileKeyProvider
    from automailic.security.keyprovider import EnvKeyProvider, KeychainKeyProvider

    sentinel = object()
    monkeypatch.setattr(KeychainKeyProvider, "if_available", classmethod(lambda cls, account: sentinel))
    clean_env.setenv(KEY_PROVIDER_ENV, "keychain")
    assert resolve_key_provider(str(tmp_path / "x.db")) is sentinel
    # Unavailable keychain still falls back to the file floor, as before.
    monkeypatch.setattr(KeychainKeyProvider, "if_available", classmethod(lambda cls, account: None))
    assert isinstance(resolve_key_provider(str(tmp_path / "x.db")), FileKeyProvider)
    # An env master key still wins over keychain.
    clean_env.setenv(MASTER_KEY_ENV, base64.b64encode(os.urandom(32)).decode())
    assert isinstance(resolve_key_provider(str(tmp_path / "x.db")), EnvKeyProvider)


def test_resolve_empty_provider_is_unset(clean_env, tmp_path):
    from automailic.security import FileKeyProvider

    clean_env.setenv(KEY_PROVIDER_ENV, "  ")
    assert isinstance(resolve_key_provider(str(tmp_path / "x.db")), FileKeyProvider)


def test_resolve_skr_refuses_to_be_shadowed_by_master_key(clean_env, tmp_path):
    _skr_env(clean_env)
    clean_env.setenv(MASTER_KEY_ENV, base64.b64encode(os.urandom(32)).decode())
    with pytest.raises(KeyReleaseConfigError):
        resolve_key_provider(str(tmp_path / "data.db"))


def test_resolve_unchanged_without_remote_backend(clean_env, tmp_path):
    from automailic.security import FileKeyProvider, InMemoryKeyProvider

    assert isinstance(resolve_key_provider(str(tmp_path / "data.db")), FileKeyProvider)
    assert isinstance(resolve_key_provider(None), InMemoryKeyProvider)


def test_custom_backend_registration(clean_env):
    from automailic.security import key_release

    clean_env.setattr(key_release, "_BACKENDS", dict(key_release._BACKENDS))
    class StaticSource:
        def attest(self, runtime_data=None):
            return AttestationEvidence(provider="test-tee", token="t")

        def release_root_key(self, evidence):
            return ROOT

    register_key_release_backend("test-tee", lambda environ=None: RemoteKeyReleaseProvider("test-tee", StaticSource(), StaticSource()))
    clean_env.setenv(KEY_PROVIDER_ENV, "test-tee")
    assert resolve_key_provider(None).get_root_key() == ROOT


def test_process_provider_is_shared(clean_env):
    _skr_env(clean_env)
    assert resolve_key_provider(None) is resolve_key_provider("/data/data.db")  # one release per process


def test_unreachable_sidecar_via_default_transport_fails_closed():
    # Real urllib transport against a port nothing listens on: a clean KeyReleaseError, no hang.
    config = AzureSkrConfig(CONFIG.maa_endpoint, CONFIG.akv_endpoint, CONFIG.key_id, sidecar_url="http://127.0.0.1:9")
    sidecar = AzureSkrSidecar(config)
    with pytest.raises(KeyReleaseError):
        RemoteKeyReleaseProvider(AZURE_SKR_BACKEND, sidecar, sidecar).get_root_key()
