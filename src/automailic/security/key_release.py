"""Remote, attestation-gated key release: the operational root for a confidential cell.

In a hosted cell (``docs/hosted-zero-operator-access.md`` §4 C) the root that wraps tenant DEKs
must not be readable by the operator. It lives in a cloud KMS / managed HSM whose release policy
hands it out **only to an attested workload**: the hardware (SEV-SNP / TDX) produces evidence,
an attestation service turns it into a signed token, and the key service releases the key only
when that token matches policy (approved image digest, debug disabled, ...).

This module is the application side of that flow:

- ``AttestationSource`` produces an attestation token (and evidence for clients, §5.6).
- ``KeyReleaseClient`` exchanges an attestation token for the 32-byte root.
- ``RemoteKeyReleaseProvider`` is a ``KeyProvider`` built from the two. It **fails closed**: any
  attestation or release failure raises ``KeyReleaseError``, the vault stays locked, and nothing
  falls back to the file or memory tiers.
- ``AzureSkrSidecar`` implements both halves against the Azure confidential-containers
  Secure Key Release (SKR) sidecar, using only the standard library. The sidecar runs inside the
  same attested container group, gets a Microsoft Azure Attestation (MAA) token for the hardware
  report, and calls Key Vault / Managed HSM ``release`` with it.

Other clouds (GCP Confidential Space, AWS Nitro) plug in with ``register_key_release_backend``.
No live cloud call happens in tests: the HTTP transport is injectable.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from automailic.security.keyprovider import KeyProviderRotationError

ROOT_KEY_BYTES = 32

# ``AUTOMAILIC_KEY_PROVIDER`` value that selects the Azure SKR backend.
AZURE_SKR_BACKEND = "azure-skr"

SKR_URL_ENV = "AUTOMAILIC_SKR_URL"
SKR_MAA_ENDPOINT_ENV = "AUTOMAILIC_SKR_MAA_ENDPOINT"
SKR_AKV_ENDPOINT_ENV = "AUTOMAILIC_SKR_AKV_ENDPOINT"
SKR_KEY_ID_ENV = "AUTOMAILIC_SKR_KEY_ID"
SKR_DEFAULT_URL = "http://localhost:8080"


class KeyReleaseError(RuntimeError):
    """Attestation or key release failed. The vault must stay locked; never fall back."""


class KeyReleaseConfigError(KeyReleaseError):
    """A remote key-release backend was selected but is missing or contradicts its config."""


@dataclass(frozen=True)
class AttestationEvidence:
    """What a client needs to decide whether to trust this cell before sending secrets.

    ``token`` is the attestation service's signed token (a JWT for MAA). ``runtime_data`` is
    caller-chosen data bound into the hardware report (a nonce, or a hash of the TLS key) so a
    client can tell the token is fresh and belongs to the connection it is talking over.
    """

    provider: str
    token: str
    runtime_data: str | None = None
    claims_hint: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "format": "jwt",
            "token": self.token,
            "runtime_data": self.runtime_data,
            "claims_hint": dict(self.claims_hint),
        }


class AttestationSource(Protocol):
    def attest(self, runtime_data: bytes | None = None) -> AttestationEvidence:
        """Produce fresh attestation evidence, binding ``runtime_data`` into the report."""
        ...


class KeyReleaseClient(Protocol):
    def release_root_key(self, evidence: AttestationEvidence) -> bytes:
        """Exchange attestation evidence for the 32-byte root. Raise ``KeyReleaseError`` on refusal."""
        ...


class RemoteKeyReleaseProvider:
    """A ``KeyProvider`` whose root is released by a remote key service to an attested workload.

    The root is fetched once, on first use, and held only in process memory. Every failure path
    raises ``KeyReleaseError``: there is no retry-with-weaker-tier, because a silent fallback to a
    key the operator can read would void the whole guarantee.
    """

    def __init__(self, name: str, attestation: AttestationSource, client: KeyReleaseClient) -> None:
        self.name = name
        self._attestation = attestation
        self._client = client
        self._lock = threading.Lock()
        self._root: bytes | None = None

    @property
    def unlocked(self) -> bool:
        return self._root is not None

    def get_root_key(self) -> bytes:
        if self._root is not None:
            return self._root
        with self._lock:
            if self._root is None:
                self._root = self._release()
            return self._root

    def _release(self) -> bytes:
        try:
            evidence = self._attestation.attest()
        except KeyReleaseError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize every failure to fail-closed
            raise KeyReleaseError(f"{self.name}: attestation failed: {exc}") from exc
        try:
            root = self._client.release_root_key(evidence)
        except KeyReleaseError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise KeyReleaseError(f"{self.name}: key release failed: {exc}") from exc
        if not isinstance(root, (bytes, bytearray)) or len(root) != ROOT_KEY_BYTES:
            raise KeyReleaseError(
                f"{self.name}: released key must be {ROOT_KEY_BYTES} bytes, got "
                f"{len(root) if isinstance(root, (bytes, bytearray)) else type(root).__name__}"
            )
        return bytes(root)

    def attestation_evidence(self, runtime_data: bytes | None = None) -> AttestationEvidence:
        """Fresh evidence for clients (``GET /api/attestation``). Never includes key material."""
        return self._attestation.attest(runtime_data)

    def rotate(self) -> bytes:
        raise KeyProviderRotationError(
            f"the operational root is released by {self.name}; rotate the key in the key service "
            "(and update its release policy), then restart and re-wrap with rotate_kek"
        )


# --- Azure Secure Key Release sidecar ----------------------------------------------------------

# A transport takes (url, json_body) and returns the decoded JSON response. Injected in tests.
Transport = Callable[[str, dict[str, Any]], Any]


def _urllib_transport(url: str, body: dict[str, Any], *, timeout: float = 15.0) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed local sidecar URL
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise KeyReleaseError(f"sidecar returned HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise KeyReleaseError(f"sidecar unreachable at {url}: {exc}") from exc


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class AzureSkrConfig:
    maa_endpoint: str
    akv_endpoint: str
    key_id: str
    sidecar_url: str = SKR_DEFAULT_URL

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "AzureSkrConfig":
        env = os.environ if environ is None else environ
        missing = [
            name
            for name in (SKR_MAA_ENDPOINT_ENV, SKR_AKV_ENDPOINT_ENV, SKR_KEY_ID_ENV)
            if not env.get(name)
        ]
        if missing:
            raise KeyReleaseConfigError(
                f"{AZURE_SKR_BACKEND} key provider needs {', '.join(missing)}; refusing to start "
                "without an attested root"
            )
        return cls(
            maa_endpoint=env[SKR_MAA_ENDPOINT_ENV],
            akv_endpoint=env[SKR_AKV_ENDPOINT_ENV],
            key_id=env[SKR_KEY_ID_ENV],
            sidecar_url=(env.get(SKR_URL_ENV) or SKR_DEFAULT_URL).rstrip("/"),
        )


class AzureSkrSidecar:
    """Both halves of the flow, via the confidential-containers SKR sidecar.

    - ``attest`` → ``POST {sidecar}/attest/maa`` with ``{maa_endpoint, runtime_data}`` → MAA token.
    - ``release_root_key`` → ``POST {sidecar}/key/release`` with ``{maa_endpoint, akv_endpoint, kid}``.
      The sidecar attests, calls Key Vault ``release`` and unwraps the result inside the TEE,
      returning the key as a JWK. The root must be an exportable **symmetric** (``oct-HSM``) key
      of 256 bits whose release policy requires the cell's attested image.

    The release response shape varies across sidecar versions (``{"key": <jwk or jwk-json>}`` or a
    bare JWK); both are accepted. Verify against the deployed sidecar version before go-live.
    """

    def __init__(self, config: AzureSkrConfig, transport: Transport | None = None) -> None:
        self._config = config
        self._transport = transport or _urllib_transport

    def attest(self, runtime_data: bytes | None = None) -> AttestationEvidence:
        body: dict[str, Any] = {"maa_endpoint": self._config.maa_endpoint}
        encoded = base64.b64encode(runtime_data).decode("ascii") if runtime_data else None
        if encoded:
            body["runtime_data"] = encoded
        response = self._transport(f"{self._config.sidecar_url}/attest/maa", body)
        token = response.get("token") if isinstance(response, dict) else None
        if not isinstance(token, str) or not token:
            raise KeyReleaseError("SKR sidecar returned no attestation token")
        return AttestationEvidence(
            provider=AZURE_SKR_BACKEND,
            token=token,
            runtime_data=encoded,
            claims_hint={"maa_endpoint": self._config.maa_endpoint},
        )

    def release_root_key(self, evidence: AttestationEvidence) -> bytes:
        # The sidecar re-attests as part of release (the token must carry its own transfer key),
        # so ``evidence`` is checked for presence only: release without attestation is refused.
        if not evidence.token:
            raise KeyReleaseError("refusing key release without an attestation token")
        response = self._transport(
            f"{self._config.sidecar_url}/key/release",
            {
                "maa_endpoint": self._config.maa_endpoint,
                "akv_endpoint": self._config.akv_endpoint,
                "kid": self._config.key_id,
            },
        )
        jwk = response.get("key", response) if isinstance(response, dict) else response
        if isinstance(jwk, str):
            try:
                jwk = json.loads(jwk)
            except json.JSONDecodeError as exc:
                raise KeyReleaseError("SKR sidecar returned an unreadable key") from exc
        if not isinstance(jwk, dict) or jwk.get("kty") not in {"oct", "oct-HSM"} or not jwk.get("k"):
            raise KeyReleaseError(
                "SKR sidecar did not return a symmetric (oct) key; the root must be a 256-bit "
                "exportable oct-HSM key"
            )
        try:
            return _b64url_decode(str(jwk["k"]))
        except (ValueError, TypeError) as exc:
            raise KeyReleaseError("SKR sidecar returned a malformed key") from exc


def _azure_skr_factory(environ: dict[str, str] | None = None) -> RemoteKeyReleaseProvider:
    sidecar = AzureSkrSidecar(AzureSkrConfig.from_env(environ))
    return RemoteKeyReleaseProvider(AZURE_SKR_BACKEND, sidecar, sidecar)


# --- backend registry --------------------------------------------------------------------------

_BACKENDS: dict[str, Callable[..., RemoteKeyReleaseProvider]] = {AZURE_SKR_BACKEND: _azure_skr_factory}


def register_key_release_backend(name: str, factory: Callable[..., RemoteKeyReleaseProvider]) -> None:
    """Register another attested key-release backend under an ``AUTOMAILIC_KEY_PROVIDER`` value."""
    _BACKENDS[name] = factory


def key_release_backends() -> frozenset[str]:
    return frozenset(_BACKENDS)


_PROCESS_PROVIDERS: dict[str, RemoteKeyReleaseProvider] = {}
_PROCESS_LOCK = threading.Lock()


def build_remote_key_provider(name: str, environ: dict[str, str] | None = None) -> RemoteKeyReleaseProvider:
    """The provider for backend ``name``. From the process environment it is built once and
    shared, so the vault and the store-encryption layer cause a single key release."""
    factory = _BACKENDS.get(name)
    if factory is None:
        raise KeyReleaseConfigError(f"unknown key release backend {name!r}")
    if environ is not None:
        return factory(environ)
    with _PROCESS_LOCK:
        provider = _PROCESS_PROVIDERS.get(name)
        if provider is None:
            provider = factory(None)
            _PROCESS_PROVIDERS[name] = provider
        return provider


def reset_process_providers() -> None:
    """Forget cached providers (tests, or after a deliberate re-configuration)."""
    with _PROCESS_LOCK:
        _PROCESS_PROVIDERS.clear()


# --- attestation for clients (GET /api/attestation) -------------------------------------------

# ``AUTOMAILIC_ATTESTATION=mock`` serves clearly-labelled fake evidence for local development of
# client-side verification. It is never selected implicitly and never unlocks anything.
ATTESTATION_ENV = "AUTOMAILIC_ATTESTATION"
MOCK_ATTESTATION_PROVIDER = "mock-insecure"


class MockAttestationSource:
    """Local stand-in for a TEE. Its token is not signed by anyone; clients must reject it."""

    def attest(self, runtime_data: bytes | None = None) -> AttestationEvidence:
        encoded = base64.b64encode(runtime_data).decode("ascii") if runtime_data else None
        return AttestationEvidence(
            provider=MOCK_ATTESTATION_PROVIDER,
            token="mock.unsigned.attestation",
            runtime_data=encoded,
            claims_hint={"warning": "mock evidence: not produced by trusted hardware"},
        )


def resolve_attestation_source(environ: dict[str, str] | None = None) -> AttestationSource | None:
    """The attestation source this process can show clients, or None when it runs outside a TEE.

    Builds only the attestation half: it never releases a key. A remote key-release backend
    selected by ``AUTOMAILIC_KEY_PROVIDER`` is also the attestation source.
    """
    env = os.environ if environ is None else environ
    if env.get(ATTESTATION_ENV) == "mock":
        return MockAttestationSource()
    # Stripped exactly as keyprovider.resolve_key_provider does, so the vault and this endpoint
    # always agree on which backend is selected.
    selected = (env.get("AUTOMAILIC_KEY_PROVIDER") or "").strip()
    if selected == AZURE_SKR_BACKEND:
        return AzureSkrSidecar(AzureSkrConfig.from_env(dict(env)))
    if selected in _BACKENDS:
        provider = _BACKENDS[selected](dict(env))
        return provider._attestation  # noqa: SLF001 - same module family
    return None
