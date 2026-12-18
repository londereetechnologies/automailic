"""Secret confidentiality at rest (Domain 03, task group E).

P1: envelope encryption of secret-classified config values under a per-tenant DEK, wrapped by an
operational root from a ``KeyProvider``, with env-first resolution. See ``docs/secret-security.md``.
"""

from automailic.security.classification import is_secret_key, secret_env_value
from automailic.security.encrypting_persistence import AsyncEncryptingPersistenceDriver, EncryptingPersistenceDriver
from automailic.security.keyprovider import (
    EnvKeyProvider,
    FileKeyProvider,
    InMemoryKeyProvider,
    KeychainKeyProvider,
    KeyProvider,
    KeyProviderRotationError,
    resolve_key_provider,
)
from automailic.security.key_release import (
    KeyReleaseConfigError,
    KeyReleaseError,
    RemoteKeyReleaseProvider,
    register_key_release_backend,
)
from automailic.security.vault import SecretVault, is_envelope

__all__ = [
    "AsyncEncryptingPersistenceDriver",
    "EncryptingPersistenceDriver",
    "EnvKeyProvider",
    "FileKeyProvider",
    "InMemoryKeyProvider",
    "KeychainKeyProvider",
    "KeyProvider",
    "KeyProviderRotationError",
    "KeyReleaseConfigError",
    "KeyReleaseError",
    "RemoteKeyReleaseProvider",
    "SecretVault",
    "is_envelope",
    "register_key_release_backend",
    "is_secret_key",
    "resolve_key_provider",
    "secret_env_value",
]
