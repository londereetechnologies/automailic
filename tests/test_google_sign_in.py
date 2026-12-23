"""Signing in to a server-mode deployment with Google.

The login accepts a Google sign-in only when it was issued to one of this deployment's own
OAuth clients, the Google counterpart of the Entra issuer pin: the web UI's ID token
(AUTOMAILIC_GOOGLE_CLIENT_ID) or the desktop app's access token
(AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID). A Google token minted for any other app must never
open a session."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timezone
from urllib.parse import parse_qs

import pytest
import typer
from fastapi.testclient import TestClient

from automailic import cli
from automailic.api import ApiSettings, create_app
from automailic.api import app as app_module
from automailic.api.models import DesktopOAuthClient
from automailic.auth import AppAuthError, GoogleSignInVerifier
from automailic.drivers.rest import HttpResponse

from tests.support_setup_runtime import seed_setup_runtime

CLIENT_ID = "1234567890-abc.apps.googleusercontent.com"
OTHER_CLIENT = "999-other.apps.googleusercontent.com"
DESKTOP_CLIENT = "555-desktop.apps.googleusercontent.com"
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def _id_token(claims: dict[str, object] | None = None) -> str:
    def part(obj: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part(claims or {'sub': '1'})}.c2ln"


def _tokeninfo(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "exp": str(int(NOW.timestamp()) + 600),
        "email": "ops@example.com",
        "email_verified": "true",
        "name": "Ops",
    }
    body.update(overrides)
    return body


class _FakeHttp:
    def __init__(self, status: int, body: object) -> None:
        self._status, self._body = status, body
        self.calls: list[dict[str, object]] = []

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        self.calls.append({"method": method, "url": url, "params": params, "data": data})
        return HttpResponse(status_code=self._status, json_body=self._body)


def _verify(body: object, token: str | None = None, status: int = 200):
    http = _FakeHttp(status, body)
    verifier = GoogleSignInVerifier(http, [CLIENT_ID, DESKTOP_CLIENT], clock=lambda: NOW)
    return asyncio.run(verifier.verify(token or _id_token())), http


def test_accepts_an_id_token_for_our_client_and_keeps_it_out_of_the_url() -> None:
    identity, http = _verify(_tokeninfo())
    assert (identity.email, identity.provider, identity.display_name) == ("ops@example.com", "google", "Ops")
    (call,) = http.calls
    assert call["method"] == "POST" and call["params"] is None
    assert "id_token" not in str(call["url"])
    assert parse_qs(call["data"].decode())["id_token"] == [_id_token()]


@pytest.mark.parametrize(
    "body",
    [
        _tokeninfo(aud=OTHER_CLIENT),  # issued to some other app: a replayed sign-in
        _tokeninfo(iss="https://evil.example"),
        _tokeninfo(exp=str(int(NOW.timestamp()) - 1)),
        _tokeninfo(exp="soon"),
        _tokeninfo(email_verified="false"),
        _tokeninfo(email="no-at-sign"),
    ],
)
def test_refuses_tokens_that_are_not_ours_or_not_valid(body) -> None:
    with pytest.raises(AppAuthError):
        _verify(body)


def test_refuses_what_google_rejects() -> None:
    with pytest.raises(AppAuthError):
        _verify({"error": "invalid_token"}, status=400)


def _access_tokeninfo(**overrides: object) -> dict[str, object]:
    # tokeninfo for an access token: the client is `azp`; there is no `iss`.
    body = _tokeninfo(azp=DESKTOP_CLIENT, aud=DESKTOP_CLIENT)
    body.pop("iss")
    body.update(overrides)
    return body


def test_access_tokens_are_pinned_to_a_trusted_client_by_azp() -> None:
    identity, http = _verify(_access_tokeninfo(), token="ya29.desktop-access-token")
    assert identity.email == "ops@example.com" and identity.client_id == DESKTOP_CLIENT
    assert parse_qs(http.calls[0]["data"].decode()) == {"access_token": ["ya29.desktop-access-token"]}
    # Some other app's access token (the replay this pin exists for) is refused...
    with pytest.raises(AppAuthError):
        _verify(_access_tokeninfo(azp=OTHER_CLIENT, aud=OTHER_CLIENT), token="ya29.other")
    # ...even when its audience names us: only the client that holds the token counts.
    with pytest.raises(AppAuthError):
        _verify(_access_tokeninfo(azp=OTHER_CLIENT, aud=DESKTOP_CLIENT), token="ya29.other")
    with pytest.raises(AppAuthError):
        _verify(_access_tokeninfo(email_verified="false"), token="ya29.desktop-access-token")


def test_needs_at_least_one_client_id() -> None:
    with pytest.raises(ValueError):
        GoogleSignInVerifier(_FakeHttp(200, {}), ["", "  "])


def _app(tmp_path, monkeypatch, body: object, **settings):
    runtime, _, _ = seed_setup_runtime(tmp_path)
    monkeypatch.setattr(app_module, "HttpxAsyncClient", lambda: _FakeHttp(200, body))
    return create_app(runtime, ApiSettings(docs_enabled=False, require_session=True, **settings))


def _login(client: TestClient, token: str | None = None):
    return client.post(
        "/api/auth/oauth/google", headers={"X-Tenant-Id": "tenant_a"}, json={"access_token": token or _id_token()}
    )


def test_login_with_configured_client_end_to_end(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path, monkeypatch, _tokeninfo(exp="9999999999"), google_sign_in_client_id=CLIENT_ID)
    with TestClient(app) as client:
        descriptor = client.get("/api/auth/descriptor").json()
        assert descriptor["providers"]["google"] == {
            "client_id": CLIENT_ID,
            "authority": "https://accounts.google.com",
            "scopes": ["openid", "email", "profile"],
        }
        login = _login(client)
        assert login.status_code == 200, login.text
        assert login.json()["session"]["email"] == "ops@example.com"
        assert client.get("/api/auth/me").json()["email"] == "ops@example.com"


def test_desktop_app_signs_in_with_its_own_client_and_nothing_else(tmp_path, monkeypatch) -> None:
    desktop = {"google": DesktopOAuthClient(client_id=DESKTOP_CLIENT, scopes=["openid", "email"])}
    app = _app(tmp_path / "ok", monkeypatch, _access_tokeninfo(exp="9999999999"), desktop_oauth=desktop)
    with TestClient(app) as client:
        # No web client configured: the web UI is offered no Google button...
        assert "google" not in client.get("/api/auth/descriptor").json()["providers"]
        # ...but the desktop app's access token is accepted.
        login = _login(client, "ya29.desktop-access-token")
        assert login.status_code == 200, login.text
    foreign = _access_tokeninfo(exp="9999999999", azp=OTHER_CLIENT, aud=OTHER_CLIENT)
    app = _app(tmp_path / "foreign", monkeypatch, foreign, desktop_oauth=desktop)
    with TestClient(app) as client:
        assert _login(client, "ya29.other-app-token").status_code == 401


def test_login_refuses_a_google_account_with_no_workspace_user(tmp_path, monkeypatch) -> None:
    body = _tokeninfo(exp="9999999999", email="stranger@gmail.com")
    app = _app(tmp_path, monkeypatch, body, google_sign_in_client_id=CLIENT_ID)
    with TestClient(app) as client:
        assert _login(client).status_code == 401


def test_without_a_client_id_google_login_is_refused(tmp_path, monkeypatch) -> None:
    # The userinfo body would satisfy the old access-token verifier; it must not be used.
    app = _app(tmp_path, monkeypatch, {"email": "ops@example.com", "email_verified": True}, desktop_oauth={})
    with TestClient(app) as client:
        assert "google" not in client.get("/api/auth/descriptor").json()["providers"]
        assert _login(client).status_code == 401


def test_env_client_id_is_validated(monkeypatch) -> None:
    assert cli.google_sign_in_from_env() is None
    monkeypatch.setenv("AUTOMAILIC_GOOGLE_CLIENT_ID", "not-a-client-id")
    with pytest.raises(typer.BadParameter):
        cli.google_sign_in_from_env()
    monkeypatch.setenv("AUTOMAILIC_GOOGLE_CLIENT_ID", f"  {CLIENT_ID} ")
    assert cli.google_sign_in_from_env() == CLIENT_ID
