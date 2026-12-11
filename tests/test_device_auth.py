"""Device sign-in for remote clients (bridge/device_auth.py, api/routes/device_auth.py) and the
client side: profiles and ``automailic remote …`` (bridge/client.py, bridge/cli.py).

A client with no session asks for a code; a signed-in person types it at /device and picks the
scopes; the client's next poll gets a token bound to *that person*. The token is minted at poll
time and never stored, never printed by the CLI, and can sign itself out.
"""

from __future__ import annotations

import asyncio
import json
import re
import stat
from datetime import timedelta
from functools import partial
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from automailic.api import ApiSettings, create_app
from automailic.api.rate_limit import _endpoint_group
from automailic.bridge import cli as bridge_cli
from automailic.bridge.client import (
    BridgeClient,
    BridgeClientError,
    ProfileError,
    check_remote_url,
    current_profile_name,
    device_login,
    list_profiles,
    read_profile,
    resolve_client_config,
    set_current_profile,
    write_profile,
)
from automailic.bridge.device_auth import DeviceAuthError, DeviceAuthStore, normalize_user_code
from automailic.domain import utc_now
from automailic.persistence import ensure_async_persistence

from tests.support_bridge import TENANT, USER, bearer, register_app, seed_bridge_runtime
from tests.test_bridge_admin_console import _seed_other_user
from tests.test_route_authority import _login

FORM = {"Content-Type": "application/x-www-form-urlencoded"}
runner = CliRunner()


@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("AUTOMAILIC_HOME", str(home_dir))
    for name in (
        "AUTOMAILIC_URL",
        "AUTOMAILIC_TOKEN",
        "AUTOMAILIC_CA_FILE",
        "AUTOMAILIC_PROFILE",
        "CLAUDE_PLUGIN_OPTION_AUTOMAILIC_URL",
        "CLAUDE_PLUGIN_OPTION_AUTOMAILIC_TOKEN",
        "AUTOMAILIC_INSECURE_TLS",
    ):
        monkeypatch.delenv(name, raising=False)
    return home_dir


def _store(runtime) -> DeviceAuthStore:
    return DeviceAuthStore(ensure_async_persistence(runtime.persistence))


def _start(client: TestClient, **body) -> dict:
    response = client.post("/api/auth/device/start", json={"client_name": "Laptop CLI", "client_kind": "cli", **body})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def _csrf(page: httpx.Response) -> str:
    match = re.search(r"name='csrf' value='([^']+)'", page.text)
    assert match, page.text
    return match.group(1)


def _approve(client: TestClient, user_code: str, *, headers: dict | None = None, scopes=("conversations:read",)) -> httpx.Response:
    page = client.get("/device", headers=headers)
    assert page.status_code == 200, page.text
    csrf = _csrf(page)
    confirm = client.post("/device", content=f"csrf={csrf}&user_code={user_code}", headers={**FORM, **(headers or {})})
    assert confirm.status_code == 200, confirm.text
    assert "Laptop CLI" in confirm.text and "Approve this device?" in confirm.text
    body = "&".join([f"csrf={_csrf(confirm)}", f"user_code={normalize_user_code(user_code)}", "decision=approve"] + [f"scope={s}" for s in scopes])
    return client.post("/device/decide", content=body, headers={**FORM, **(headers or {})})


# --------------------------------------------------------------------------------------- store


def test_store_lifecycle_pending_slow_down_approve_redeem_once(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    store = _store(runtime)
    now = utc_now()

    async def run() -> None:
        started = await store.start(client_name="  My   CLI ", client_kind="CLI", scopes=None, requester_ip="10.0.0.9", now=now)
        assert len(started.user_code) == 8 and started.interval == 5 and started.expires_in == 600
        with pytest.raises(DeviceAuthError) as pending:
            await store.poll(started.device_code, now=now)
        assert pending.value.code == "authorization_pending"
        with pytest.raises(DeviceAuthError) as slow:
            await store.poll(started.device_code, now=now + timedelta(seconds=1))
        assert slow.value.code == "slow_down"

        record = await store.find_by_user_code(started.user_code.lower()[:4] + "-" + started.user_code[4:], now=now)
        assert record is not None and record["client_name"] == "My CLI" and record["client_kind"] == "cli"
        assert "token" not in json.dumps(record)  # nothing secret is ever stored
        with pytest.raises(ValueError):
            await store.decide(started.user_code, approve=True, tenant_id=TENANT, user_id=USER, scopes=[], now=now)
        decided = await store.decide(
            started.user_code, approve=True, tenant_id=TENANT, user_id=USER, scopes=["files:read", "tasks:work@task:t1"], now=now
        )
        assert decided["granted_scopes"] == ["files:read"]  # qualified scopes can't be granted here
        assert await store.find_by_user_code(started.user_code, now=now) is None  # the user code is spent
        redeemed = await store.poll(started.device_code, now=now + timedelta(seconds=30))
        assert redeemed["tenant_id"] == TENANT and redeemed["user_id"] == USER
        with pytest.raises(DeviceAuthError) as again:
            await store.poll(started.device_code, now=now + timedelta(seconds=40))
        assert again.value.code == "expired_token"

    asyncio.run(run())


def test_store_deny_expiry_and_bad_input(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    store = _store(runtime)
    now = utc_now()

    async def run() -> None:
        denied = await store.start(client_name="x", client_kind="cli", scopes=None, requester_ip=None, now=now)
        await store.decide(denied.user_code, approve=False, now=now)
        with pytest.raises(DeviceAuthError) as refused:
            await store.poll(denied.device_code, now=now)
        assert refused.value.code == "access_denied"

        late = await store.start(client_name="x", client_kind="cli", scopes=None, requester_ip=None, now=now)
        assert await store.find_by_user_code(late.user_code, now=now + timedelta(minutes=11)) is None
        with pytest.raises(DeviceAuthError) as expired:
            await store.poll(late.device_code, now=now + timedelta(minutes=11))
        assert expired.value.code == "expired_token"

        with pytest.raises(DeviceAuthError) as unnamed:
            await store.start(client_name="   ", client_kind="cli", scopes=None, requester_ip=None)
        assert unnamed.value.code == "invalid_request"
        with pytest.raises(DeviceAuthError) as bad_scope:
            await store.start(client_name="x", client_kind="cli", scopes=["root:everything"], requester_ip=None)
        assert bad_scope.value.code == "invalid_scope"
        assert await store.find_by_user_code("nope") is None

    asyncio.run(run())


def test_device_poll_has_its_own_rate_limit_bucket() -> None:
    assert _endpoint_group("/api/auth/device/token") == "device_poll"
    assert _endpoint_group("/api/auth/device/start") == "auth"
    assert _endpoint_group("/device") == "auth" and _endpoint_group("/device/decide") == "auth"


# ------------------------------------------------------------------------------------- routes


def test_local_operator_approves_and_the_token_works_once(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    grant = _start(client, scopes=["conversations:read", "mail:search"])
    assert grant["verification_uri"] == "http://testserver/device"
    assert re.fullmatch(r"[A-Z]{4}-[A-Z]{4}", grant["user_code"])

    pending = client.post("/api/auth/device/token", json={"device_code": grant["device_code"]})
    assert pending.status_code == 400 and pending.json()["error"] == "authorization_pending"

    approved = _approve(client, grant["user_code"], scopes=("conversations:read", "files:read"))
    assert approved.status_code == 200 and "Connected" in approved.text

    issued = client.post("/api/auth/device/token", json={"device_code": grant["device_code"]})
    assert issued.status_code == 200, issued.text
    body = issued.json()
    token = body["access_token"]
    assert body["token_type"] == "bearer" and body["scope"] == "conversations:read files:read"
    assert body["app"]["client_kind"] == "cli" and body["app"]["spawn"]["enabled"] is False
    assert body["app"]["created_by"] == USER and body["app"]["tenant_id"] == TENANT

    who = client.get("/api/bridge/whoami", headers=bearer(token))
    assert who.status_code == 200 and who.json()["scopes"] == ["conversations:read", "files:read"]
    assert client.get("/api/bridge/admin/status", headers=bearer(token)).status_code == 403  # not granted

    again = client.post("/api/auth/device/token", json={"device_code": grant["device_code"]})
    assert again.status_code == 400 and again.json()["error"] == "expired_token"


def test_deny_from_the_page(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    grant = _start(client)
    csrf = _csrf(client.get("/device"))
    code = normalize_user_code(grant["user_code"])
    denied = client.post("/device/decide", content=f"csrf={csrf}&user_code={code}&decision=deny", headers=FORM)
    assert denied.status_code == 200 and "Denied" in denied.text
    refused = client.post("/api/auth/device/token", json={"device_code": grant["device_code"]})
    assert refused.json()["error"] == "access_denied"


def test_wrong_code_and_forged_posts_are_refused(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    grant = _start(client)
    code = normalize_user_code(grant["user_code"])
    page = client.get("/device")
    assert page.headers["cache-control"] == "no-store" and "frame-ancestors 'none'" in page.headers["content-security-policy"]
    csrf = _csrf(page)

    wrong = client.post("/device", content=f"csrf={csrf}&user_code=BBBBBBBB", headers=FORM)
    assert wrong.status_code == 404 and "wrong" in wrong.text

    # No double-submit token (a cross-site form can't read our cookie): refused.
    assert client.post("/device/decide", content=f"user_code={code}&decision=approve&scope=files:read", headers=FORM).status_code == 403
    assert (
        client.post("/device/decide", content=f"csrf=forged&user_code={code}&decision=approve&scope=files:read", headers=FORM).status_code
        == 403
    )
    cross = client.post(
        "/device/decide",
        content=f"csrf={csrf}&user_code={code}&decision=approve&scope=files:read",
        headers={**FORM, "Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert cross.status_code == 403
    still = client.post("/api/auth/device/token", json={"device_code": grant["device_code"]})
    assert still.json()["error"] == "authorization_pending"


def test_pages_let_browsers_send_a_real_origin(tmp_path) -> None:
    """Under ``Referrer-Policy: no-referrer`` browsers post forms with ``Origin: null``, which the host
    guard refuses: the approval form would be unusable in a real browser. Same-origin posts pass."""
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    grant = _start(client)
    page = client.get("/device")
    assert page.headers["referrer-policy"] == "same-origin" and "content='same-origin'" in page.text
    csrf = _csrf(page)
    body = f"csrf={csrf}&user_code={normalize_user_code(grant['user_code'])}"
    assert client.post("/device", content=body, headers={**FORM, "Origin": "null"}).status_code == 403
    ok = client.post("/device", content=body, headers={**FORM, "Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 200 and "Approve this device?" in ok.text


def test_confirm_page_helps_spot_phishing_and_cookie_ignores_spoofed_proto(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    grant = _start(client)
    # A client can't make the CSRF cookie Secure-or-not by sending its own X-Forwarded-Proto.
    page = client.get("/device", headers={"X-Forwarded-Proto": "https"})
    assert "secure" not in page.headers["set-cookie"].lower()
    confirm = client.post("/device", content=f"csrf={_csrf(page)}&user_code={grant['user_code']}", headers=FORM)
    assert confirm.status_code == 200
    assert "just now" in confirm.text and "If someone sent you this code, deny it." in confirm.text
    assert "testclient" in confirm.text  # the requester's address is shown


def test_server_mode_binds_the_token_to_the_signed_in_approver(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _seed_other_user(runtime)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False, require_session=True)))
    grant = _start(client)  # no session needed to start or poll
    assert client.post("/api/auth/device/token", json={"device_code": grant["device_code"]}).json()["error"] == "authorization_pending"

    assert client.get("/device").status_code == 401  # a person must be signed in
    _app, app_token = register_app(runtime)
    assert client.get("/device", headers=bearer(app_token)).status_code == 403  # never an app

    as_z = _login(runtime, "user_z")
    approved = _approve(client, grant["user_code"], headers=as_z, scopes=("conversations:read",))
    assert approved.status_code == 200, approved.text
    issued = client.post("/api/auth/device/token", json={"device_code": grant["device_code"]}).json()
    assert issued["app"]["created_by"] == "user_z" and issued["app"]["tenant_id"] == TENANT
    who = client.get("/api/bridge/whoami", headers=bearer(issued["access_token"])).json()
    assert who["acting_user_id"] == "user_z"


def test_an_app_token_can_sign_itself_out(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False, require_session=True)))
    _app, token = register_app(runtime)
    assert client.get("/api/bridge/whoami", headers=bearer(token)).status_code == 200
    out = client.post("/api/bridge/whoami/revoke", headers=bearer(token))
    assert out.status_code == 200 and out.json()["app"]["status"] == "revoked"
    assert client.get("/api/bridge/whoami", headers=bearer(token)).status_code == 401


# ------------------------------------------------------------------------------------- client


def test_remote_urls_must_be_https_off_this_machine() -> None:
    assert check_remote_url("mail.example.com") == "https://mail.example.com"
    assert check_remote_url("http://127.0.0.1:3000/") == "http://127.0.0.1:3000"
    for bad in ("http://mail.example.com", "ftp://x", "https://u:p@x.example", "https://x.example/?a=1"):
        with pytest.raises(BridgeClientError):
            check_remote_url(bad)


def test_profiles_are_owner_only_and_used_whole(home, monkeypatch) -> None:
    path = write_profile("cloud", {"url": "https://cloud.example", "token": "t.acapp_cloud1234", "app_id": "app_1"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    write_profile("lab", {"url": "https://lab.example", "token": "t.acapp_lab5678"})
    with pytest.raises(ProfileError):
        write_profile("Bad Name!", {"url": "x", "token": "y"})
    with pytest.raises(ProfileError):
        set_current_profile("missing")

    # No current profile: the old resolution (saved local server / default) is untouched.
    assert resolve_client_config().profile is None
    set_current_profile("cloud")
    assert current_profile_name() == "cloud"
    config = resolve_client_config()
    assert (config.url, config.token, config.profile) == ("https://cloud.example", "t.acapp_cloud1234", "cloud")

    # Environment URL/token (e.g. the Claude Code plugin options) beat the *current* profile…
    monkeypatch.setenv("AUTOMAILIC_URL", "https://other.example")
    assert resolve_client_config().profile is None
    # …but an explicitly named profile wins, and is used whole: never cloud's token on lab's URL.
    monkeypatch.setenv("AUTOMAILIC_PROFILE", "lab")
    config = resolve_client_config()
    assert (config.url, config.token) == ("https://lab.example", "t.acapp_lab5678")
    assert resolve_client_config(profile="cloud").token == "t.acapp_cloud1234"
    monkeypatch.setenv("AUTOMAILIC_PROFILE", "local")
    assert resolve_client_config().profile is None
    monkeypatch.setenv("AUTOMAILIC_PROFILE", "nope")
    with pytest.raises(ProfileError):
        resolve_client_config()

    listed = {item["name"]: item for item in list_profiles()}
    assert set(listed) == {"cloud", "lab"} and listed["cloud"]["current"] is True
    assert "token" not in listed["cloud"] and listed["cloud"]["token_hint"] == "1234"


def test_client_identifies_itself(home) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, json={"app": {}})

    async def run() -> None:
        config = resolve_client_config("https://x.example", "t.acapp_x")
        async with BridgeClient(config, transport=httpx.MockTransport(handler)) as client:
            await client.whoami()

    asyncio.run(run())
    assert re.fullmatch(r"cli/\S+", seen["x-automailic-client"])


def _approving_sleep(runtime, codes: list[str], scopes=("conversations:read", "files:read")):
    """A stand-in for ``asyncio.sleep`` that approves the request on the first wait."""
    store = _store(runtime)

    async def sleep(_seconds: float) -> None:
        if codes and not getattr(sleep, "done", False):
            sleep.done = True  # type: ignore[attr-defined]
            await store.decide(codes[0], approve=True, tenant_id=TENANT, user_id=USER, scopes=list(scopes))

    return sleep


def test_device_login_against_the_real_app(tmp_path, home) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    codes: list[str] = []

    async def run() -> dict:
        return await device_login(
            "http://127.0.0.1:3000",
            client_name="Test CLI",
            client_kind="claude_code",
            scopes=None,
            on_code=lambda code, uri, _exp: codes.append(code) or uri,
            transport=httpx.ASGITransport(app=app),
            sleep=_approving_sleep(runtime, codes),
        )

    grant = asyncio.run(run())
    assert codes and grant["access_token"] and grant["app"]["kind"] == "claude_code"
    assert grant["app"]["client_kind"] == "claude_code"


def test_device_login_reports_denial(tmp_path, home) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    codes: list[str] = []
    store = _store(runtime)

    async def deny(_seconds: float) -> None:
        await store.decide(codes[0], approve=False)

    async def run() -> None:
        await device_login(
            "http://127.0.0.1:3000",
            client_name="Test CLI",
            on_code=lambda code, *_: codes.append(code),
            transport=httpx.ASGITransport(app=app),
            sleep=deny,
        )

    with pytest.raises(BridgeClientError) as denied:
        asyncio.run(run())
    assert denied.value.code == "access_denied"


def test_cli_login_status_logout_never_print_the_token(tmp_path, home, monkeypatch) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    transport = httpx.ASGITransport(app=app)
    codes: list[str] = []
    real_login = bridge_cli.device_login

    async def login(url, *, on_code, **kwargs):
        def capture(code, uri, expires_in):
            codes.append(code)
            on_code(code, uri, expires_in)

        return await real_login(url, on_code=capture, transport=transport, sleep=_approving_sleep(runtime, codes), **kwargs)

    class _Client(BridgeClient):
        def __init__(self, config, **kwargs):
            kwargs.pop("transport", None)
            super().__init__(config, transport=transport, **kwargs)

    monkeypatch.setattr(bridge_cli, "device_login", login)
    monkeypatch.setattr(bridge_cli, "BridgeClient", _Client)
    monkeypatch.setattr("automailic.bridge.client.BridgeClient", _Client)

    result = runner.invoke(bridge_cli.remote_app, ["login", "http://127.0.0.1:3000", "--profile", "box", "--name", "CI box"])
    assert result.exit_code == 0, result.output
    profile = read_profile("box")
    assert profile is not None and profile["token"] not in result.output
    assert "types this code" in result.output and codes[0][:4] in result.output.replace("-", "")
    assert current_profile_name() == "box"

    status = runner.invoke(bridge_cli.remote_app, ["status", "--json"])
    assert status.exit_code == 0, status.output
    info = json.loads(status.output)
    assert info["profile"] == "box" and info["app"] == "CI box" and profile["token"] not in status.output

    listed = runner.invoke(bridge_cli.remote_app, ["list"])
    assert "box" in listed.output and profile["token"] not in listed.output

    out = runner.invoke(bridge_cli.remote_app, ["logout"])
    assert out.exit_code == 0, out.output
    assert "Revoked" in out.output
    assert read_profile("box") is None and current_profile_name() is None
    client = TestClient(app)
    assert client.get("/api/bridge/whoami", headers=bearer(profile["token"])).status_code == 401
