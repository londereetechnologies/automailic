from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from automailic.drivers.gmail_auth import GmailTokenSource
from automailic.drivers.rest import HttpResponse
from automailic.email import AuthenticationError


class FakeTokenHttpClient:
    """Records token-endpoint POSTs and returns queued responses."""

    def __init__(self, responses: list[HttpResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, str]] = []

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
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
    body: dict[str, object] = {"access_token": access_token, "expires_in": expires_in, "token_type": "Bearer"}
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    return HttpResponse(200, json_body=body)


def _b64url_decode(segment: str) -> bytes:
    padding_chars = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding_chars)


# -- delegated (single-user) --------------------------------------------------


def test_delegated_static_token_is_returned_without_refresh() -> None:
    http = FakeTokenHttpClient([])
    source = GmailTokenSource({"access_token": "static-token"}, http_client=http)
    assert source.mode == "delegated"
    assert asyncio.run(source.get_token()).access_token == "static-token"
    assert http.calls == []


def test_delegated_token_refreshes_and_writes_back() -> None:
    http = FakeTokenHttpClient([_token_response("fresh-access")])
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    written: list[dict] = []
    source = GmailTokenSource(
        {
            "delegated": {
                "refresh_token": "refresh-1",
                "client_id": "cid.apps.googleusercontent.com",
                "client_secret": "secret",
                # No access_token stored yet — the common Google case.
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
    assert http.calls[0]["refresh_token"] == "refresh-1"
    assert http.calls[0]["client_secret"] == "secret"
    assert "oauth2.googleapis.com/token" in http.calls[0]["url"]
    # Access token + (preserved) refresh token persisted via writeback.
    assert written and written[0]["delegated"]["access_token"] == "fresh-access"
    assert written[0]["delegated"]["refresh_token"] == "refresh-1"
    # A subsequent call uses the now-valid cached token, no second network call.
    assert asyncio.run(source.get_token()).access_token == "fresh-access"
    assert len(http.calls) == 1


def test_flat_delegated_refresh_from_top_level_fields() -> None:
    # The secure-input setup flow writes each secret at the TOP level of the bundle
    # (no nested "delegated" group) — the token source must treat that as delegated.
    http = FakeTokenHttpClient([_token_response("fresh-access")])
    source = GmailTokenSource(
        {
            "refresh_token": "refresh-flat",
            "client_id": "cid.apps.googleusercontent.com",
            "client_secret": "secret",
        },
        http_client=http,
    )
    assert source.mode == "delegated"
    assert asyncio.run(source.get_token()).access_token == "fresh-access"
    assert http.calls[0]["grant_type"] == "refresh_token"
    assert http.calls[0]["refresh_token"] == "refresh-flat"


def test_delegated_refresh_after_access_token_expiry() -> None:
    http = FakeTokenHttpClient([_token_response("rotated-access")])
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    source = GmailTokenSource(
        {
            "delegated": {
                "access_token": "stale-access",
                "expires_at": "2026-06-18T11:00:00+00:00",  # already expired
                "refresh_token": "refresh-1",
                "client_id": "cid",
                "client_secret": "secret",
            }
        },
        http_client=http,
        clock=clock,
    )
    assert asyncio.run(source.get_token()).access_token == "rotated-access"
    assert http.calls[0]["grant_type"] == "refresh_token"


def test_delegated_expired_without_refresh_credentials_raises() -> None:
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    source = GmailTokenSource(
        {"delegated": {"access_token": "stale", "expires_at": "2026-06-18T11:00:00+00:00"}},
        http_client=FakeTokenHttpClient([]),
        clock=clock,
    )
    with pytest.raises(AuthenticationError):
        asyncio.run(source.get_token())


def test_token_error_maps_to_authentication_error() -> None:
    # Google returns 400 invalid_grant for a revoked/expired refresh token.
    http = FakeTokenHttpClient(
        [HttpResponse(400, json_body={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})]
    )
    source = GmailTokenSource(
        {
            "delegated": {
                "refresh_token": "dead",
                "client_id": "cid",
                "client_secret": "secret",
            }
        },
        http_client=http,
    )
    with pytest.raises(AuthenticationError, match="revoked"):
        asyncio.run(source.get_token())


# -- service account (organization-wide / domain-wide delegation) -------------


def _service_account_bundle(private_key_pem: str, *, subject: str | None = "user@corp.example") -> dict:
    group = {
        "client_email": "svc@project.iam.gserviceaccount.com",
        "private_key": private_key_pem,
        "private_key_id": "key-123",
    }
    if subject is not None:
        group["subject"] = subject
    return {"service_account": group}


def test_service_account_mints_impersonated_token_and_caches() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")

    http = FakeTokenHttpClient([_token_response("sa-access-token")])
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    source = GmailTokenSource(_service_account_bundle(pem), http_client=http, clock=clock)

    assert source.mode == "service_account"
    token = asyncio.run(source.get_token())
    assert token.access_token == "sa-access-token"
    assert token.mode == "service_account"

    call = http.calls[0]
    assert call["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert "oauth2.googleapis.com/token" in call["url"]

    header_seg, claims_seg, signature_seg = call["assertion"].split(".")
    header = json.loads(_b64url_decode(header_seg))
    claims = json.loads(_b64url_decode(claims_seg))
    assert header == {"alg": "RS256", "typ": "JWT", "kid": "key-123"}
    assert claims["iss"] == "svc@project.iam.gserviceaccount.com"
    assert claims["sub"] == "user@corp.example"  # the impersonated mailbox
    assert claims["aud"].endswith("oauth2.googleapis.com/token")
    assert claims["scope"] == "https://www.googleapis.com/auth/gmail.modify"
    assert claims["exp"] - claims["iat"] == 3600

    # The signature verifies against the service account's public key (RS256).
    signing_input = f"{header_seg}.{claims_seg}".encode("ascii")
    private_key.public_key().verify(
        _b64url_decode(signature_seg), signing_input, padding.PKCS1v15(), hashes.SHA256()
    )

    # Cached until expiry — a second call does not hit the token endpoint again.
    assert asyncio.run(source.get_token()).access_token == "sa-access-token"
    assert len(http.calls) == 1


def test_flat_service_account_is_recognized() -> None:
    # Service-account fields at the top level (secure-input setup flow) resolve to
    # the service_account mode just like the nested {"service_account": {...}} shape.
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    http = FakeTokenHttpClient([_token_response("sa-flat-token")])
    source = GmailTokenSource(
        {
            "client_email": "svc@project.iam.gserviceaccount.com",
            "private_key": pem,
            "subject": "user@corp.example",
        },
        http_client=http,
    )
    assert source.mode == "service_account"
    token = asyncio.run(source.get_token())
    assert token.access_token == "sa-flat-token"
    assert token.mode == "service_account"
    assert http.calls[0]["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"


def test_service_account_without_subject_raises() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    source = GmailTokenSource(
        _service_account_bundle(pem, subject=None), http_client=FakeTokenHttpClient([])
    )
    assert source.mode == "service_account"
    with pytest.raises(AuthenticationError, match="subject"):
        asyncio.run(source.get_token())


# -- mode precedence ----------------------------------------------------------


def test_usable_delegated_token_wins_over_service_account() -> None:
    # A bundle carrying BOTH a usable delegated token and service-account creds must
    # act as the signed-in user, not impersonate via the service account.
    clock = Clock(datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc))
    http = FakeTokenHttpClient([])  # no token call: static delegated token
    source = GmailTokenSource(
        {
            "delegated": {"access_token": "user-token", "expires_at": "2026-06-18T13:00:00+00:00"},
            "service_account": {
                "client_email": "svc@project.iam.gserviceaccount.com",
                "private_key": "unused",
                "subject": "user@corp.example",
            },
        },
        http_client=http,
        clock=clock,
    )
    assert source.mode == "delegated"
    token = asyncio.run(source.get_token())
    assert token.mode == "delegated"
    assert token.access_token == "user-token"
    assert http.calls == []


def test_no_credentials_raises() -> None:
    with pytest.raises(AuthenticationError, match="no Google credentials"):
        asyncio.run(GmailTokenSource({}, http_client=FakeTokenHttpClient([])).get_token())
