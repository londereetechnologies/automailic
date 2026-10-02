from __future__ import annotations

import asyncio

from datetime import datetime, timedelta, timezone

import pytest

from automailic.drivers.graph_auth import GraphTokenSource
from automailic.drivers.rest import HttpResponse
from automailic.email import AuthenticationError


class FakeTokenHttpClient:
    """Records token-endpoint POSTs and returns queued responses."""

    def __init__(self, responses: list[HttpResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, str]] = []

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        from urllib.parse import parse_qs

        parsed = {key: value[0] for key, value in parse_qs(data.decode("utf-8")).items()} if data else {}
        self.calls.append({"url": url, **parsed})
        return self._responses.pop(0)


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _token_response(access_token: str, *, expires_in: int = 3600, refresh_token: str | None = None) -> HttpResponse:
    body = {"access_token": access_token, "expires_in": expires_in, "token_type": "Bearer"}
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    return HttpResponse(200, json_body=body)


def test_application_token_is_acquired_and_cached() -> None:
    http = FakeTokenHttpClient([_token_response("app-token-1")])
    clock = Clock(datetime(2026, 6, 18, tzinfo=timezone.utc))
    source = GraphTokenSource(
        {"application": {"tenant_id": "tid", "client_id": "cid", "client_secret": "secret"}},
        http_client=http,
        clock=clock,
    )

    assert source.mode == "application"
    first = asyncio.run(source.get_token())
    assert first.access_token == "app-token-1"
    assert first.mode == "application"
    # Second call within the validity window must not hit the token endpoint again.
    assert asyncio.run(source.get_token()).access_token == "app-token-1"
    assert len(http.calls) == 1
    assert http.calls[0]["grant_type"] == "client_credentials"
    assert "login.microsoftonline.com/tid/" in http.calls[0]["url"]


def test_application_token_refreshes_after_expiry() -> None:
    http = FakeTokenHttpClient([_token_response("app-token-1", expires_in=3600), _token_response("app-token-2")])
    clock = Clock(datetime(2026, 6, 18, tzinfo=timezone.utc))
    source = GraphTokenSource(
        {"application": {"tenant_id": "tid", "client_id": "cid", "client_secret": "secret"}},
        http_client=http,
        clock=clock,
    )
    assert asyncio.run(source.get_token()).access_token == "app-token-1"
    clock.advance(3601)
    assert asyncio.run(source.get_token()).access_token == "app-token-2"
    assert len(http.calls) == 2


def test_delegated_static_token_is_returned_without_refresh() -> None:
    http = FakeTokenHttpClient([])
    source = GraphTokenSource({"access_token": "static-token"}, http_client=http)
    assert source.mode == "delegated"
    assert asyncio.run(source.get_token()).access_token == "static-token"
    assert http.calls == []


def test_delegated_token_refreshes_and_writes_back_rotated_token() -> None:
    http = FakeTokenHttpClient([_token_response("fresh-access", refresh_token="rotated-refresh")])
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    written: list[dict] = []
    source = GraphTokenSource(
        {
            "delegated": {
                "access_token": "stale-access",
                "refresh_token": "old-refresh",
                "expires_at": "2026-06-18T11:00:00+00:00",  # already expired
                "tenant_id": "tid",
                "client_id": "cid",
            }
        },
        http_client=http,
        writeback=written.append,
        clock=clock,
    )

    token = asyncio.run(source.get_token())
    assert token.access_token == "fresh-access"
    assert token.mode == "delegated"
    assert http.calls[0]["grant_type"] == "refresh_token"
    assert http.calls[0]["refresh_token"] == "old-refresh"
    # Rotated refresh token is persisted via writeback.
    assert written and written[0]["delegated"]["refresh_token"] == "rotated-refresh"
    # A subsequent call uses the now-valid cached token, no second network call.
    assert asyncio.run(source.get_token()).access_token == "fresh-access"
    assert len(http.calls) == 1


def test_delegated_expired_without_refresh_raises() -> None:
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    source = GraphTokenSource(
        {"delegated": {"access_token": "stale", "expires_at": "2026-06-18T11:00:00+00:00"}},
        http_client=FakeTokenHttpClient([]),
        clock=clock,
    )
    with pytest.raises(AuthenticationError):
        asyncio.run(source.get_token())


def test_valid_delegated_token_wins_over_application_credentials() -> None:
    # A bundle carrying BOTH a usable delegated token and an application secret must
    # use the delegated identity (so requests stay on /me and match what the user
    # signed in for) — app-only mail access needs an extra Exchange access policy.
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    http = FakeTokenHttpClient([])  # no token endpoint call: static delegated token
    source = GraphTokenSource(
        {
            "application": {"tenant_id": "tid", "client_id": "cid", "client_secret": "secret"},
            "delegated": {"access_token": "user-token", "expires_at": "2026-06-18T13:00:00+00:00"},
        },
        http_client=http,
        clock=clock,
    )
    assert source.mode == "delegated"
    token = asyncio.run(source.get_token())
    assert token.mode == "delegated"
    assert token.access_token == "user-token"
    assert http.calls == []


def test_expired_delegated_token_falls_back_to_application() -> None:
    # Once the delegated token expires with no refresh token, unattended access falls
    # back to the application (client-credentials) token rather than failing.
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    http = FakeTokenHttpClient([_token_response("app-token")])
    source = GraphTokenSource(
        {
            "application": {"tenant_id": "tid", "client_id": "cid", "client_secret": "secret"},
            "delegated": {"access_token": "stale", "expires_at": "2026-06-18T11:00:00+00:00"},
        },
        http_client=http,
        clock=clock,
    )
    assert source.mode == "application"
    token = asyncio.run(source.get_token())
    assert token.mode == "application"
    assert token.access_token == "app-token"


def test_token_error_maps_to_authentication_error() -> None:
    http = FakeTokenHttpClient([HttpResponse(400, json_body={"error": "invalid_client", "error_description": "bad secret"})])
    source = GraphTokenSource(
        {"application": {"tenant_id": "tid", "client_id": "cid", "client_secret": "secret"}},
        http_client=http,
    )
    with pytest.raises(AuthenticationError, match="bad secret"):
        asyncio.run(source.get_token())
