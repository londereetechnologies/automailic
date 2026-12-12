"""Remembered devices (automailic.devices; docs/hosted-deploy-plan.md §4.4).

Covers the device session's lifetime (30 days idle, sliding on use, 90 days at most), the
device list / rename / revoke routes, and the desktop app's one-time sign-in code: single
use, 60 seconds, dead once the device is revoked, and never usable across workspaces.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from automailic import auth as auth_module
from automailic import devices as devices_module
from automailic.api import ApiSettings, create_app
from automailic.auth import AppAuthError, VerifiedIdentity
from automailic.domain import utc_now
from automailic.persistence import ensure_async_persistence

from tests.support_bridge import bearer, register_app, seed_bridge_runtime
from tests.support_setup_runtime import seed_setup_runtime


class _Verifier:
    """Maps a fake provider token to the identity it signs in as."""

    def __init__(self, identities: dict[str, str]) -> None:
        self._identities = identities

    async def verify(self, access_token: str) -> VerifiedIdentity:
        email = self._identities.get(access_token)
        if email is None:
            raise AppAuthError("provider did not accept the sign-in token")
        return VerifiedIdentity(email=email, provider="microsoft")


class _Clock:
    """Moves ``utc_now`` for the session and device code paths."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.offset = timedelta()
        real = utc_now
        monkeypatch.setattr(auth_module, "utc_now", lambda: real() + self.offset)
        monkeypatch.setattr(devices_module, "utc_now", lambda: real() + self.offset)

    def advance(self, delta: timedelta) -> None:
        self.offset += delta


def _app(runtime, identities: dict[str, str] | None = None):
    verifier = _Verifier(identities or {"tok-a": "ops@example.com"})
    return create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})


def _sign_in(client: TestClient, *, tenant: str = "tenant_a", access_token: str = "tok-a", **extra) -> dict:
    response = client.post(
        "/api/auth/oauth/microsoft",
        headers={"X-Tenant-Id": tenant},
        json={"access_token": access_token, **extra},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _desktop_sign_in(client: TestClient, **extra) -> tuple[str, dict]:
    """What the desktop shell does: remember the device and keep the token (no cookie jar)."""
    body = _sign_in(
        client, remember_device=True, device_platform="desktop", device_name="Work laptop", return_token=True, **extra
    )
    client.cookies.clear()
    return body["token"], body["session"]


DESKTOP = {"User-Agent": "Mozilla/5.0 AutomailicDesktop/0.4.0"}


def _csrf(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies.get("ac_csrf") or ""}


def _code(client: TestClient, token: str) -> str:
    response = client.post("/api/auth/devices/exchange-code", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["path"].startswith("/auth/device-exchange?code=")
    return body["code"]


# --------------------------------------------------------------------------- #
# Sign-in and lifetime
# --------------------------------------------------------------------------- #

def test_ordinary_sign_in_is_unchanged(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    with TestClient(_app(runtime)) as client:
        session = _sign_in(client)["session"]
        assert session["device_id"] is None
        assert client.get("/api/auth/me").status_code == 200
        assert client.get("/api/auth/devices").json() == {"devices": []}


def test_remembered_phone_gets_a_long_session_and_lists_as_current(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    with TestClient(_app(runtime)) as client:
        login = client.post(
            "/api/auth/oauth/microsoft",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"access_token": "tok-a", "remember_device": True, "device_platform": "pwa", "device_name": "  Pixel  "},
        )
        assert login.status_code == 200
        session = login.json()["session"]
        assert session["device_id"]
        # The cookie lives to the 90-day cap; the server enforces the 30-day idle window.
        assert "Max-Age=7775" in login.headers["set-cookie"] or "Max-Age=7776" in login.headers["set-cookie"]

        devices = client.get("/api/auth/devices").json()["devices"]
        assert [(d["name"], d["platform"], d["current"]) for d in devices] == [("Pixel", "pwa", True)]
        assert devices[0]["id"] == session["device_id"]


def test_device_session_slides_on_use_and_ends_when_idle(tmp_path, monkeypatch) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    clock = _Clock(monkeypatch)
    with TestClient(_app(runtime)) as client:
        _sign_in(client, remember_device=True, device_platform="pwa")
        # Used every 25 days: each use pushes the 30-day idle window forward.
        for _ in range(3):
            clock.advance(timedelta(days=25))
            assert client.get("/api/auth/me").status_code == 200
        # Then left alone for 31 days: signed out.
        clock.advance(timedelta(days=31))
        assert client.get("/api/auth/me").status_code == 401


def test_device_session_ends_at_ninety_days_however_often_it_is_used(tmp_path, monkeypatch) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    clock = _Clock(monkeypatch)
    with TestClient(_app(runtime)) as client:
        _sign_in(client, remember_device=True, device_platform="pwa")
        for _ in range(8):  # 80 days of daily-ish use
            clock.advance(timedelta(days=10))
            assert client.get("/api/auth/me").status_code == 200
        clock.advance(timedelta(days=10, minutes=1))  # past day 90
        assert client.get("/api/auth/me").status_code == 401


def test_web_session_still_ends_after_twelve_hours(tmp_path, monkeypatch) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    clock = _Clock(monkeypatch)
    with TestClient(_app(runtime)) as client:
        _sign_in(client)
        clock.advance(timedelta(hours=11))
        assert client.get("/api/auth/me").status_code == 200
        clock.advance(timedelta(hours=2))  # no sliding for ordinary sessions
        assert client.get("/api/auth/me").status_code == 401


def test_browser_cannot_ask_for_the_token_in_the_body(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    with TestClient(_app(runtime)) as client:
        response = client.post(
            "/api/auth/oauth/microsoft",
            headers={"X-Tenant-Id": "tenant_a", "Origin": "http://testserver"},
            json={"access_token": "tok-a", "remember_device": True, "return_token": True},
        )
        assert response.status_code == 400
        # And a plain web sign-in can't either.
        response = client.post(
            "/api/auth/oauth/microsoft",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"access_token": "tok-a", "return_token": True},
        )
        assert response.status_code == 400


# --------------------------------------------------------------------------- #
# Rename / revoke
# --------------------------------------------------------------------------- #

def test_rename_and_revoke_a_device(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = _app(runtime)
    with TestClient(app) as phone, TestClient(app) as laptop:
        phone_device = _sign_in(phone, remember_device=True, device_platform="pwa")["session"]["device_id"]
        _sign_in(laptop, remember_device=True, device_platform="browser", device_name="Laptop")

        renamed = laptop.patch(f"/api/auth/devices/{phone_device}", json={"name": "Old phone"}, headers=_csrf(laptop))
        assert renamed.status_code == 200
        assert renamed.json()["device"]["name"] == "Old phone"

        # The laptop signs the phone out: every phone session ends, the laptop's doesn't.
        revoked = laptop.post(f"/api/auth/devices/{phone_device}/revoke", headers=_csrf(laptop))
        assert revoked.json() == {"ok": True, "signed_out": False}
        assert phone.get("/api/auth/me").status_code == 401
        assert laptop.get("/api/auth/me").status_code == 200
        names = [d["name"] for d in laptop.get("/api/auth/devices").json()["devices"]]
        assert names == ["Laptop"]

        # Revoking twice, or renaming a revoked device, is a 404.
        assert laptop.post(f"/api/auth/devices/{phone_device}/revoke", headers=_csrf(laptop)).status_code == 404
        assert laptop.patch(f"/api/auth/devices/{phone_device}", json={"name": "x"}, headers=_csrf(laptop)).status_code == 404


def test_revoking_this_device_signs_it_out(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    with TestClient(_app(runtime)) as client:
        device = _sign_in(client, remember_device=True, device_platform="pwa")["session"]["device_id"]
        response = client.post(f"/api/auth/devices/{device}/revoke", headers=_csrf(client))
        assert response.json() == {"ok": True, "signed_out": True}
        assert client.get("/api/auth/me").status_code == 401


def test_signing_out_on_a_remembered_device_forgets_it(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = _app(runtime)
    with TestClient(app) as shell, TestClient(app) as window, TestClient(app) as other:
        token, _ = _desktop_sign_in(shell)
        assert window.get(f"/auth/device-exchange?code={_code(shell, token)}", headers=DESKTOP, follow_redirects=False).status_code == 303
        _sign_in(other)
        # Sign out from the desktop window: the shell's keychain token ends with it.
        assert window.post("/api/auth/logout", headers=_csrf(window)).status_code == 200
        assert shell.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
        assert other.get("/api/auth/devices").json() == {"devices": []}


def test_device_routes_need_a_signed_in_person(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    with TestClient(_app(runtime)) as client:
        assert client.get("/api/auth/devices").status_code == 401
        assert client.post("/api/auth/devices/whatever/revoke").status_code == 401


def test_app_tokens_cannot_manage_devices(tmp_path) -> None:
    runtime, *_ = seed_bridge_runtime(tmp_path)
    _, app_token = register_app(runtime)
    with TestClient(_app(runtime)) as client:
        for method, path in (
            ("GET", "/api/auth/devices"),
            ("POST", "/api/auth/devices/x/revoke"),
            ("POST", "/api/auth/devices/exchange-code"),
        ):
            response = client.request(method, path, headers=bearer(app_token))
            assert response.status_code in (401, 403), (path, response.status_code)


# --------------------------------------------------------------------------- #
# Desktop sign-in handoff
# --------------------------------------------------------------------------- #

def test_exchange_code_signs_the_window_in_once(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = _app(runtime)
    with TestClient(app) as shell, TestClient(app) as window, TestClient(app) as thief:
        token, session = _desktop_sign_in(shell)
        code = _code(shell, token)

        response = window.get(f"/auth/device-exchange?code={code}", headers=DESKTOP, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/ui?tenantId=tenant_a"
        assert response.headers["cache-control"] == "no-store"
        assert window.cookies.get("ac_session") and window.cookies.get("ac_csrf")
        me = window.get("/api/auth/me")
        assert me.status_code == 200 and me.json()["user_id"] == "user_a"

        # The window's session belongs to the same device: one row in the list.
        devices = window.get("/api/auth/devices").json()["devices"]
        assert [(d["id"], d["platform"], d["current"]) for d in devices] == [(session["device_id"], "desktop", True)]

        # Used twice: refused, and no cookie is set.
        again = thief.get(f"/auth/device-exchange?code={code}", headers=DESKTOP, follow_redirects=False)
        assert again.status_code == 400
        assert "ac_session" not in again.cookies
        assert thief.get("/api/auth/me").status_code == 401


def test_expired_exchange_code_is_refused(tmp_path, monkeypatch) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    clock = _Clock(monkeypatch)
    app = _app(runtime)
    with TestClient(app) as shell, TestClient(app) as window:
        token, _ = _desktop_sign_in(shell)
        code = _code(shell, token)
        clock.advance(timedelta(seconds=61))
        response = window.get(f"/auth/device-exchange?code={code}", headers=DESKTOP, follow_redirects=False)
        assert response.status_code == 400
        assert "expired" in response.text
        assert window.get("/api/auth/me").status_code == 401


def test_exchange_after_revoke_is_refused_and_window_sessions_end(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = _app(runtime)
    with TestClient(app) as shell, TestClient(app) as window, TestClient(app) as phone:
        token, session = _desktop_sign_in(shell)
        assert window.get(f"/auth/device-exchange?code={_code(shell, token)}", headers=DESKTOP, follow_redirects=False).status_code == 303
        pending = _code(shell, token)

        _sign_in(phone, remember_device=True, device_platform="pwa")
        assert phone.post(f"/api/auth/devices/{session['device_id']}/revoke", headers=_csrf(phone)).status_code == 200

        # The window, the shell's token and the unspent code all die with the device.
        assert window.get("/api/auth/me").status_code == 401
        assert shell.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
        assert window.get(f"/auth/device-exchange?code={pending}", headers=DESKTOP, follow_redirects=False).status_code == 400
        assert shell.post("/api/auth/devices/exchange-code", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_only_the_desktop_shell_can_ask_for_a_code(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    with TestClient(_app(runtime)) as client:
        # A web page (cookie session) can't mint codes, even a remembered one.
        _sign_in(client, remember_device=True, device_platform="pwa")
        assert client.post("/api/auth/devices/exchange-code", headers=_csrf(client)).status_code == 403
        client.cookies.clear()
        # No token at all.
        assert client.post("/api/auth/devices/exchange-code").status_code == 401
        # Nor can a browser sending Origin, even with a device token.
        device_token, _ = _desktop_sign_in(client)
        response = client.post(
            "/api/auth/devices/exchange-code",
            headers={"Authorization": f"Bearer {device_token}", "Origin": "http://testserver"},
        )
        assert response.status_code == 403


def test_bad_exchange_codes_are_refused(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    with TestClient(_app(runtime)) as client:
        for code in ("", "nodot", "tenant_a.not-a-real-code", "<script>.x"):
            response = client.get("/auth/device-exchange", params={"code": code}, follow_redirects=False)
            assert response.status_code == 400
            assert "<script>" not in response.text


# --------------------------------------------------------------------------- #
# Workspaces stay apart
# --------------------------------------------------------------------------- #

def test_devices_and_codes_do_not_cross_workspaces(tmp_path) -> None:
    runtime, *_ = seed_bridge_runtime(tmp_path, extra_tenant=True)
    app = _app(runtime, {"tok-a": "ops@example.com", "tok-b": "b@example.com"})
    with TestClient(app) as a_shell, TestClient(app) as a, TestClient(app) as b, TestClient(app) as b_window:
        a_token, a_session = _desktop_sign_in(a_shell)
        _sign_in(a, remember_device=True, device_platform="pwa")
        _sign_in(b, tenant="tenant_b", access_token="tok-b", remember_device=True, device_platform="pwa")

        # B sees only B's device and can't touch A's.
        b_devices = b.get("/api/auth/devices").json()["devices"]
        assert len(b_devices) == 1 and b_devices[0]["id"] != a_session["device_id"]
        assert b.post(f"/api/auth/devices/{a_session['device_id']}/revoke", headers=_csrf(b)).status_code == 404
        assert b.patch(f"/api/auth/devices/{a_session['device_id']}", json={"name": "mine"}, headers=_csrf(b)).status_code == 404
        assert a_shell.get("/api/auth/me", headers={"Authorization": f"Bearer {a_token}"}).status_code == 200

        # A's code re-labelled for B's workspace finds nothing there.
        code = _code(a_shell, a_token)
        forged = "tenant_b." + code.split(".", 1)[1]
        assert b_window.get(f"/auth/device-exchange?code={forged}", headers=DESKTOP, follow_redirects=False).status_code == 400
        # And the real code still signs in A, in A's workspace.
        response = b_window.get(f"/auth/device-exchange?code={code}", headers=DESKTOP, follow_redirects=False)
        assert response.status_code == 303
        assert b_window.get("/api/auth/me").json()["tenant_id"] == "tenant_a"


def test_a_browser_must_confirm_who_it_signs_in_as(tmp_path) -> None:
    """Login CSRF: a code minted by one person and sent as a link to someone else must not
    silently sign their browser into the sender's account."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = _app(runtime)
    with TestClient(app) as shell, TestClient(app) as browser:
        token, _ = _desktop_sign_in(shell)
        code = _code(shell, token)

        page = browser.get(f"/auth/device-exchange?code={code}", follow_redirects=False)
        assert page.status_code == 200
        assert "ops@example.com" in page.text and "method=post" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "ac_session" not in page.cookies
        assert browser.get("/api/auth/me").status_code == 401

        # A cross-site page can't submit the confirm form for them.
        forged = browser.post(
            "/auth/device-exchange",
            content=f"code={code}",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://evil.example"},
            follow_redirects=False,
        )
        assert forged.status_code == 403
        assert browser.get("/api/auth/me").status_code == 401

        # Their own click (same origin) does, once.
        confirmed = browser.post(
            "/auth/device-exchange",
            data={"code": code},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert confirmed.status_code == 303
        assert browser.get("/api/auth/me").json()["user_id"] == "user_a"
        again = browser.post("/auth/device-exchange", data={"code": code}, follow_redirects=False)
        assert again.status_code == 400


def test_the_confirm_page_does_not_spend_or_outlive_the_code(tmp_path, monkeypatch) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    clock = _Clock(monkeypatch)
    app = _app(runtime)
    with TestClient(app) as shell, TestClient(app) as browser:
        token, _ = _desktop_sign_in(shell)
        code = _code(shell, token)
        assert browser.get(f"/auth/device-exchange?code={code}").status_code == 200
        assert browser.get(f"/auth/device-exchange?code={code}").status_code == 200  # only looked at
        clock.advance(timedelta(seconds=61))
        assert browser.get(f"/auth/device-exchange?code={code}").status_code == 400
        assert browser.post("/auth/device-exchange", data={"code": code}, follow_redirects=False).status_code == 400


def test_is_live_follows_revoke_and_expiry(tmp_path, monkeypatch) -> None:
    import asyncio

    runtime, _, _ = seed_setup_runtime(tmp_path)
    clock = _Clock(monkeypatch)
    app = _app(runtime)
    with TestClient(app) as phone, TestClient(app) as laptop:
        idle = _sign_in(phone, remember_device=True, device_platform="pwa")["session"]["device_id"]
        revoked = _sign_in(laptop, remember_device=True, device_platform="browser")["session"]["device_id"]
        persistence = ensure_async_persistence(runtime.persistence)
        devices = devices_module.DeviceService(persistence, auth_module.AppSessionService(persistence))
        live = lambda device_id: asyncio.run(devices.is_live("tenant_a", device_id))  # noqa: E731
        assert live(idle) and live(revoked)
        assert not live("no-such-device")

        laptop.post(f"/api/auth/devices/{revoked}/revoke", headers=_csrf(laptop))
        assert not live(revoked)

        clock.advance(timedelta(days=31))  # never revoked, just left idle
        assert not live(idle)


def test_revoke_hooks_run_after_the_device_is_signed_out(tmp_path) -> None:
    import asyncio

    runtime, _, _ = seed_setup_runtime(tmp_path)
    persistence = ensure_async_persistence(runtime.persistence)
    sessions = auth_module.AppSessionService(persistence)
    seen: list[tuple[str, str]] = []

    async def record(tenant_id: str, device_id: str) -> None:
        seen.append((tenant_id, device_id))

    async def broken(tenant_id: str, device_id: str) -> None:
        raise RuntimeError("push store down")

    devices = devices_module.DeviceService(persistence, sessions, on_revoke=[broken, record])

    async def scenario() -> None:
        token, session = await sessions.mint(
            tenant_id="tenant_a", user_id="user_a", email="ops@example.com", mailbox_ids=[], auth_source="microsoft"
        )
        device, _ = await devices.remember(token, session, name="Phone", platform="pwa")
        await devices.revoke("tenant_a", "user_a", device.id)
        assert seen == [("tenant_a", device.id)]  # a failing hook doesn't stop the next one
        assert not await devices.is_live("tenant_a", device.id)
        with pytest.raises(AppAuthError):
            await sessions.validate(token)

    asyncio.run(scenario())


def test_signed_out_devices_stop_getting_alert_pushes(tmp_path) -> None:
    # The app wires DeviceService's revoke hook to the push service: a phone signed out from
    # the laptop forgets its push subscription; the laptop's plain browser tab keeps its own.
    import asyncio

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from automailic.push.webpush import b64url_encode

    def subscription(token: str) -> dict:
        key = ec.generate_private_key(ec.SECP256R1()).public_key()
        raw = key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return {
            "endpoint": f"https://fcm.googleapis.com/fcm/send/{token}",
            "keys": {"p256dh": b64url_encode(raw), "auth": b64url_encode(b"0123456789abcdef")},
            "label": token,
        }

    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = _app(runtime)
    with TestClient(app) as phone, TestClient(app) as laptop:
        phone_device = _sign_in(phone, remember_device=True, device_platform="pwa")["session"]["device_id"]
        _sign_in(laptop)
        for client, token in ((phone, "phone"), (laptop, "laptop")):
            response = client.post("/api/push/subscriptions", json=subscription(token), headers=_csrf(client))
            assert response.status_code == 200, response.text
        # Same person on both: the listing shows both, linked to the device they came from.
        listed = {s["label"]: s["device_id"] for s in phone.get("/api/push/subscriptions").json()["subscriptions"]}
        assert listed == {"phone": phone_device, "laptop": None}

        assert laptop.post(f"/api/auth/devices/{phone_device}/revoke", headers=_csrf(laptop)).status_code == 200

        remaining = asyncio.run(app.state.push_service.list("tenant_a"))
        assert [s.label for s in remaining] == ["laptop"]
