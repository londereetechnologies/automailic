"""Unit tests for T03.S3 — timing-safe plugin session token verification.

These tests assert:
1. ``validate_session_token`` does NOT make an extra get_tenant() call that would
   reveal whether a tenant prefix is valid via timing or error type.
2. An unknown tenant prefix produces the same error as an invalid/missing session.
3. An expired session is cleaned up and raises the same error class.
4. A valid token works correctly end-to-end.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch, call

import pytest

from automailic.domain import utc_now
from automailic.persistence.base import PersistenceNotFoundError
from automailic.plugin_api import (
    PluginAuthenticationError,
    PluginApiService,
    PluginSessionRecord,
    PluginProvider,
    PluginAuthMethod,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _session_key(token: str) -> str:
    """Mirror of PluginApiService._session_key for test assertions."""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"plugin.session.{digest}"


def _make_record(tenant_id: str = "acme", *, expired: bool = False) -> PluginSessionRecord:
    expires_at = utc_now() + (timedelta(seconds=-1) if expired else timedelta(hours=1))
    return PluginSessionRecord(
        id="sess-001",
        tenant_id=tenant_id,
        user_id="u1",
        provider=PluginProvider.MICROSOFT,
        auth_method=PluginAuthMethod.OFFICE_JS,
        email="user@acme.example",
        expires_at=expires_at,
    )


def _make_service(persistence: MagicMock) -> PluginApiService:
    return PluginApiService(
        persistence=persistence,
        conversation_manager=MagicMock(),
        driver_manager=MagicMock(),
        server_version="test",
    )


# ---------------------------------------------------------------------------
# T03.S3 — timing-safe verification: no get_tenant() before session lookup
# ---------------------------------------------------------------------------


class TestTimingSafeTokenVerification:
    def test_valid_token_does_not_call_get_tenant(self) -> None:
        """validate_session_token must NOT call get_tenant() — that leaks tenant existence."""
        token = "acme.abc123"
        record = _make_record("acme")
        persistence = MagicMock()
        persistence.get_config = AsyncMock(return_value=record.model_dump(mode="json"))
        persistence.set_config = AsyncMock()
        persistence.get_tenant = AsyncMock()  # should NOT be called

        service = _make_service(persistence)
        asyncio.run(service.validate_session_token(token))

        persistence.get_tenant.assert_not_called()

    def test_unknown_tenant_does_not_call_get_tenant(self) -> None:
        """Unknown tenant prefix must not trigger get_tenant() — avoids timing branch."""
        token = "unknown-tenant.badtoken"
        persistence = MagicMock()
        # get_config raises PersistenceNotFoundError (unknown tenant/key)
        persistence.get_config = AsyncMock(side_effect=PersistenceNotFoundError("not found"))
        persistence.get_tenant = AsyncMock()

        service = _make_service(persistence)
        with pytest.raises(PluginAuthenticationError):
            asyncio.run(service.validate_session_token(token))

        persistence.get_tenant.assert_not_called()

    def test_unknown_tenant_same_error_as_missing_session(self) -> None:
        """Unknown tenant and missing session must raise the same error class and message."""
        token_unknown_tenant = "ghost-corp.validtoken"
        token_valid_tenant_missing_session = "acme.nonexistenttoken"

        persistence_unknown = MagicMock()
        persistence_unknown.get_config = AsyncMock(side_effect=PersistenceNotFoundError("no tenant"))
        svc_unknown = _make_service(persistence_unknown)

        persistence_missing = MagicMock()
        persistence_missing.get_config = AsyncMock(return_value=None)
        svc_missing = _make_service(persistence_missing)

        with pytest.raises(PluginAuthenticationError) as exc_unknown:
            asyncio.run(svc_unknown.validate_session_token(token_unknown_tenant))
        with pytest.raises(PluginAuthenticationError) as exc_missing:
            asyncio.run(svc_missing.validate_session_token(token_valid_tenant_missing_session))

        # Both error messages must be identical — no distinguishing signal.
        assert str(exc_unknown.value) == str(exc_missing.value)

    def test_malformed_token_no_dot_raises_auth_error(self) -> None:
        """Token with no '.' separator is rejected without a persistence call."""
        token = "nodothere"
        persistence = MagicMock()
        persistence.get_config = AsyncMock()
        persistence.get_tenant = AsyncMock()

        service = _make_service(persistence)
        with pytest.raises(PluginAuthenticationError):
            asyncio.run(service.validate_session_token(token))

        persistence.get_config.assert_not_called()
        persistence.get_tenant.assert_not_called()

    def test_valid_token_returns_session_record(self) -> None:
        """Happy path: valid non-expired token returns the session record."""
        token = "acme.mysecrettoken"
        record = _make_record("acme", expired=False)
        persistence = MagicMock()
        persistence.get_config = AsyncMock(return_value=record.model_dump(mode="json"))
        persistence.set_config = AsyncMock()

        service = _make_service(persistence)
        result = asyncio.run(service.validate_session_token(token))

        assert isinstance(result, PluginSessionRecord)
        assert result.tenant_id == "acme"
        assert result.last_validated_at is not None

    def test_expired_token_raises_auth_error(self) -> None:
        """Expired session is deleted and raises PluginAuthenticationError."""
        token = "acme.expiredtoken"
        record = _make_record("acme", expired=True)
        persistence = MagicMock()
        persistence.get_config = AsyncMock(return_value=record.model_dump(mode="json"))
        persistence.delete_config = AsyncMock()

        service = _make_service(persistence)
        with pytest.raises(PluginAuthenticationError):
            asyncio.run(service.validate_session_token(token))

        # Expired session must be cleaned up
        persistence.delete_config.assert_awaited_once()

    def test_expired_error_message_matches_missing_session_message(self) -> None:
        """Expired and missing session errors should not distinguish themselves."""
        token_expired = "acme.expiredtoken"
        token_missing = "acme.missingtoken"

        record = _make_record("acme", expired=True)
        persistence_expired = MagicMock()
        persistence_expired.get_config = AsyncMock(return_value=record.model_dump(mode="json"))
        persistence_expired.delete_config = AsyncMock()
        svc_expired = _make_service(persistence_expired)

        persistence_missing = MagicMock()
        persistence_missing.get_config = AsyncMock(return_value=None)
        svc_missing = _make_service(persistence_missing)

        with pytest.raises(PluginAuthenticationError) as exc_expired:
            asyncio.run(svc_expired.validate_session_token(token_expired))
        with pytest.raises(PluginAuthenticationError) as exc_missing:
            asyncio.run(svc_missing.validate_session_token(token_missing))

        # Both say "not found" — expiry should not leak extra info.
        assert str(exc_expired.value) == str(exc_missing.value)

    def test_session_key_is_hash_of_full_token(self) -> None:
        """Session lookup uses SHA-256 of full token, not plaintext tenant or suffix."""
        token = "acme.randomsuffix"
        expected_key = _session_key(token)

        record = _make_record("acme")
        persistence = MagicMock()

        captured_keys: list[str] = []

        async def get_config_spy(tenant_id: str, key: str) -> dict:
            captured_keys.append(key)
            return record.model_dump(mode="json")

        persistence.get_config = get_config_spy
        persistence.set_config = AsyncMock()

        service = _make_service(persistence)
        asyncio.run(service.validate_session_token(token))

        assert len(captured_keys) >= 1
        assert captured_keys[0] == expected_key, (
            f"Expected get_config to be called with {expected_key!r} "
            f"(SHA-256 of full token), got {captured_keys[0]!r}"
        )
