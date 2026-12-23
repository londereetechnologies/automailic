"""Container / cloud deployment: env-driven serve settings, TLS-terminating-proxy mode,
the env-configured Entra sign-in app, and pinning Microsoft sign-in to trusted Entra
apps + directories (the "nOAuth" defence)."""

from __future__ import annotations

import asyncio
import base64
import json

import pytest
import typer
from fastapi.testclient import TestClient

from automailic import cli
from automailic.api import ApiSettings, create_app
from automailic.api.models import DesktopOAuthClient
from automailic.auth import (
    MSA_CONSUMER_TENANT_ID,
    AppAuthError,
    MicrosoftGraphVerifier,
    TrustedMicrosoftApp,
    VerifiedIdentity,
    check_microsoft_issuer,
    jwt_claims,
)
from automailic.bridge.spawn import worker_environment
from automailic.cli import LocalCliConfig
from automailic.drivers.rest import HttpResponse

from tests.support_setup_runtime import seed_setup_runtime

OUR_TENANT = "11111111-1111-1111-1111-111111111111"
ATTACKER_TENANT = "66666666-6666-6666-6666-666666666666"
OUR_APP = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OTHER_APP = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _jwt(claims: dict[str, object]) -> str:
    def part(obj: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part(claims)}.c2ln"


def _ms(tid: str | None, app: str | None, email: str = "ops@example.com") -> VerifiedIdentity:
    return VerifiedIdentity(email=email, provider="microsoft", issuer_tenant_id=tid, client_id=app)


# --------------------------------------------------------------------------- #
# Issuer pinning
# --------------------------------------------------------------------------- #

def test_pinned_app_accepts_its_own_directory_only() -> None:
    trusted = [TrustedMicrosoftApp(OUR_APP, OUR_TENANT)]
    check_microsoft_issuer(_ms(OUR_TENANT, OUR_APP), trusted)
    # nOAuth: an admin of another Entra tenant sets a user's `mail` to our operator's address.
    with pytest.raises(AppAuthError):
        check_microsoft_issuer(_ms(ATTACKER_TENANT, OUR_APP), trusted)
    # A Graph token issued to some other app (replayed into our login) is refused too.
    with pytest.raises(AppAuthError):
        check_microsoft_issuer(_ms(OUR_TENANT, OTHER_APP), trusted)


def test_multi_tenant_app_cannot_vouch_for_work_accounts_but_allows_personal() -> None:
    trusted = [TrustedMicrosoftApp(OUR_APP, "common")]
    with pytest.raises(AppAuthError):
        check_microsoft_issuer(_ms(OUR_TENANT, OUR_APP), trusted)
    check_microsoft_issuer(_ms(MSA_CONSUMER_TENANT_ID, OUR_APP), trusted)
    # Opaque (personal-account) Graph tokens carry no readable claims.
    check_microsoft_issuer(_ms(None, None), trusted)


def test_single_tenant_app_refuses_opaque_tokens_and_nothing_trusted_refuses_all() -> None:
    with pytest.raises(AppAuthError):
        check_microsoft_issuer(_ms(None, None), [TrustedMicrosoftApp(OUR_APP, OUR_TENANT)])
    with pytest.raises(AppAuthError):
        check_microsoft_issuer(_ms(OUR_TENANT, OUR_APP), [])


def test_issuer_pin_ignores_other_providers() -> None:
    check_microsoft_issuer(VerifiedIdentity(email="u@gmail.com", provider="google"), [])


class _FakeHttp:
    def __init__(self, status: int, body: object) -> None:
        self._status, self._body = status, body

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        return HttpResponse(status_code=self._status, json_body=self._body)


def test_graph_verifier_records_token_directory_and_app() -> None:
    verifier = MicrosoftGraphVerifier(_FakeHttp(200, {"mail": "ops@example.com"}))
    identity = asyncio.run(verifier.verify(_jwt({"tid": OUR_TENANT, "appid": OUR_APP})))
    assert (identity.issuer_tenant_id, identity.client_id) == (OUR_TENANT, OUR_APP)
    opaque = asyncio.run(verifier.verify("EwBopaque-consumer-token"))
    assert (opaque.issuer_tenant_id, opaque.client_id) == (None, None)
    assert jwt_claims("not.a-valid.jwt") is None


class _StaticVerifier:
    def __init__(self, identity: VerifiedIdentity) -> None:
        self._identity = identity

    async def verify(self, access_token: str) -> VerifiedIdentity:
        return self._identity


def _login(tmp_path, identity: VerifiedIdentity, **settings):
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(
        runtime,
        ApiSettings(docs_enabled=False, require_session=True, **settings),
        identity_verifiers={"microsoft": _StaticVerifier(identity)},
        enforce_issuer_pin=True,
    )
    with TestClient(app) as client:
        return client.post(
            "/api/auth/oauth/microsoft", headers={"X-Tenant-Id": "tenant_a"}, json={"access_token": "tok"}
        )


def test_login_through_env_entra_app_is_pinned_end_to_end(tmp_path) -> None:
    entra = {"entra_sign_in_client_id": OUR_APP, "entra_sign_in_tenant_id": OUR_TENANT}
    assert _login(tmp_path / "ok", _ms(OUR_TENANT, OUR_APP), **entra).status_code == 200
    spoofed = _login(tmp_path / "spoof", _ms(ATTACKER_TENANT, OUR_APP), **entra)
    assert spoofed.status_code == 401
    # No Entra app configured anywhere: Microsoft sign-in is refused outright.
    assert _login(tmp_path / "none", _ms(OUR_TENANT, OUR_APP)).status_code == 401


DESKTOP_APP = "dddddddd-dddd-dddd-dddd-dddddddddddd"


def _desktop(client_id: str = DESKTOP_APP, tenant_id: str | None = None) -> dict[str, DesktopOAuthClient]:
    return {"microsoft": DesktopOAuthClient(client_id=client_id, tenant_id=tenant_id)}


def test_login_through_desktop_entra_app_is_pinned_end_to_end(tmp_path) -> None:
    """The desktop app signs in with its own native-app registration: its appid is trusted,
    but only from its own directory."""
    desktop = {"desktop_oauth": _desktop(tenant_id=OUR_TENANT)}
    assert _login(tmp_path / "ok", _ms(OUR_TENANT, DESKTOP_APP), **desktop).status_code == 200
    assert _login(tmp_path / "spoof", _ms(ATTACKER_TENANT, DESKTOP_APP), **desktop).status_code == 401
    # Desktop settings without a client ID add nothing: with no other app, Microsoft is refused.
    empty = {"desktop_oauth": _desktop(client_id="", tenant_id=OUR_TENANT)}
    assert _login(tmp_path / "empty", _ms(OUR_TENANT, DESKTOP_APP), **empty).status_code == 401


def test_desktop_entra_app_shares_the_web_sign_in_directory_by_default(tmp_path) -> None:
    web = {"entra_sign_in_client_id": OUR_APP, "entra_sign_in_tenant_id": OUR_TENANT}
    shared = {**web, "desktop_oauth": _desktop()}
    assert _login(tmp_path / "ok", _ms(OUR_TENANT, DESKTOP_APP), **shared).status_code == 200
    assert _login(tmp_path / "spoof", _ms(ATTACKER_TENANT, DESKTOP_APP), **shared).status_code == 401
    # No directory anywhere: "common" admits personal accounts only, so a work account is refused.
    assert _login(tmp_path / "common", _ms(OUR_TENANT, DESKTOP_APP), desktop_oauth=_desktop()).status_code == 401
    # The descriptor tells the desktop app the same directory the allow-list pins.
    runtime, _, _ = seed_setup_runtime(tmp_path / "descriptor")
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True, **shared))
    with TestClient(app) as client:
        microsoft = client.get("/api/auth/descriptor").json()["desktop"]["providers"]["microsoft"]
    assert microsoft["tenant_id"] == OUR_TENANT
    assert microsoft["authority"] == f"https://login.microsoftonline.com/{OUR_TENANT}"


def test_descriptor_offers_env_entra_app_and_proxy_mode_forces_secure_cookies(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(
        runtime,
        ApiSettings(
            docs_enabled=False,
            require_session=True,
            force_secure_cookies=True,
            entra_sign_in_client_id=OUR_APP,
            entra_sign_in_tenant_id=OUR_TENANT,
        ),
        identity_verifiers={"microsoft": _StaticVerifier(_ms(OUR_TENANT, OUR_APP))},
        enforce_issuer_pin=True,
    )
    # TestClient speaks plain http:// — exactly the hop behind a TLS-terminating ingress.
    with TestClient(app) as client:
        descriptor = client.get("/api/auth/descriptor").json()
        assert descriptor["require_session"] is True
        assert descriptor["providers"]["microsoft"] == {
            "client_id": OUR_APP,
            "authority": f"https://login.microsoftonline.com/{OUR_TENANT}",
            "scopes": ["User.Read"],
        }
        login = client.post(
            "/api/auth/oauth/microsoft", headers={"X-Tenant-Id": "tenant_a"}, json={"access_token": "tok"}
        )
        assert login.status_code == 200
        cookies = login.headers.get_list("set-cookie")
        assert cookies and all("secure" in cookie.lower() for cookie in cookies)


# --------------------------------------------------------------------------- #
# CLI: env overrides + proxy mode
# --------------------------------------------------------------------------- #

def test_env_overrides_apply_over_saved_config(monkeypatch) -> None:
    monkeypatch.setenv("AUTOMAILIC_HOST", "0.0.0.0")
    monkeypatch.setenv("AUTOMAILIC_PORT", "8443")
    monkeypatch.setenv("AUTOMAILIC_FORWARDED_ALLOW_IPS", "10.0.0.0/8")
    monkeypatch.setenv("AUTOMAILIC_TLS_TERMINATED_BY_PROXY", "true")
    monkeypatch.setenv("AUTOMAILIC_OWNER_EMAIL", "ops@example.com")
    config = cli.apply_server_env_overrides(LocalCliConfig())
    assert (config.host, config.port, config.forwarded_allow_ips) == ("0.0.0.0", 8443, "10.0.0.0/8")
    assert config.tls_terminated_by_proxy is True
    assert config.user_email == "ops@example.com"
    monkeypatch.setenv("AUTOMAILIC_PORT", "eighty")
    with pytest.raises(typer.BadParameter):
        cli.apply_server_env_overrides(LocalCliConfig())


def test_entra_env_must_name_one_directory(monkeypatch) -> None:
    assert cli.entra_sign_in_from_env() == (None, None)
    monkeypatch.setenv("AUTOMAILIC_ENTRA_CLIENT_ID", OUR_APP)
    with pytest.raises(typer.BadParameter):
        cli.entra_sign_in_from_env()
    monkeypatch.setenv("AUTOMAILIC_ENTRA_TENANT_ID", "common")
    with pytest.raises(typer.BadParameter):
        cli.entra_sign_in_from_env()
    monkeypatch.setenv("AUTOMAILIC_ENTRA_TENANT_ID", OUR_TENANT)
    assert cli.entra_sign_in_from_env() == (OUR_APP, OUR_TENANT)


def _capture_launch(monkeypatch, tmp_path) -> dict[str, object]:
    monkeypatch.setenv("HOME", str(tmp_path))
    captured: dict[str, object] = {}
    monkeypatch.setattr(cli, "ensure_local_runtime", lambda c: object())
    monkeypatch.setattr(cli, "close_runtime", lambda r: None)

    def fake_create_app(runtime, settings):
        captured["settings"] = settings
        return object()

    monkeypatch.setattr(cli, "create_app", fake_create_app)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: captured.update(kw))
    return captured


@pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1"])
def test_proxy_mode_serves_http_but_always_enforces_sessions(tmp_path, monkeypatch, host) -> None:
    captured = _capture_launch(monkeypatch, tmp_path)
    cli.launch_server(
        LocalCliConfig(host=host, tls_terminated_by_proxy=True, forwarded_allow_ips="10.0.0.0/8"),
        open_browser=False,
        log_level="info",
    )
    settings = captured["settings"]
    # A loopback bind behind nginx is still internet-facing: sessions + Secure cookies regardless.
    assert settings.require_session is True
    assert settings.force_secure_cookies is True
    assert captured["ssl_certfile"] is None and captured["ssl_keyfile"] is None
    assert captured["forwarded_allow_ips"] == "10.0.0.0/8"
    # Open event streams must not hold SIGTERM until the orchestrator's 30 s SIGKILL.
    assert captured["timeout_graceful_shutdown"] == cli.GRACEFUL_SHUTDOWN_SECONDS < 30


def test_proxy_mode_refuses_an_operator_certificate(tmp_path, monkeypatch) -> None:
    _capture_launch(monkeypatch, tmp_path)
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_text("x")
    key.write_text("x")
    with pytest.raises(typer.BadParameter):
        cli.launch_server(
            LocalCliConfig(host="0.0.0.0", tls_terminated_by_proxy=True, ssl_certfile=str(cert), ssl_keyfile=str(key)),
            open_browser=False,
            log_level="info",
        )


def test_serve_init_if_missing_creates_workspace_in_automailic_home(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    home = tmp_path / "data"
    monkeypatch.setenv("AUTOMAILIC_HOME", str(home))
    monkeypatch.setenv("AUTOMAILIC_HOST", "0.0.0.0")
    monkeypatch.setenv("AUTOMAILIC_TLS_TERMINATED_BY_PROXY", "1")
    seen: dict[str, LocalCliConfig] = {}
    monkeypatch.setattr(cli, "launch_server", lambda config, **kw: seen.setdefault("config", config))

    refused = CliRunner().invoke(cli.app, ["serve", "--no-browser"])
    assert refused.exit_code != 0
    result = CliRunner().invoke(cli.app, ["serve", "--no-browser", "--init-if-missing"])
    assert result.exit_code == 0, result.output
    assert (home / "config.json").is_file()
    config = seen["config"]
    assert config.host == "0.0.0.0" and config.tls_terminated_by_proxy is True
    assert config.data_dir == str(home / "data")
    # Env settings are applied per start, never persisted into config.json.
    saved = json.loads((home / "config.json").read_text())
    assert saved["host"] == "127.0.0.1" and saved["tls_terminated_by_proxy"] is False


# --------------------------------------------------------------------------- #
# Bridge workers never inherit the server's secrets
# --------------------------------------------------------------------------- #

def test_bridge_worker_env_drops_server_and_cloud_identity_secrets() -> None:
    env = worker_environment(
        {
            "PATH": "/usr/bin",
            "HOME": "/data",
            "AUTOMAILIC_MASTER_KEY": "root",
            "AUTOMAILIC_LLM_API_KEY": "sk-x",
            "AUTOMAILIC_SECRET__MAILBOX__PASSWORD": "pw",
            "IDENTITY_ENDPOINT": "http://localhost:42356/msi/token",
            "IDENTITY_HEADER": "h",
            "AZURE_CLIENT_SECRET": "s",
            "AWS_ACCESS_KEY_ID": "AKIA",
            "AWS_SECRET_ACCESS_KEY": "s",
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials",
            "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE": "/var/run/secrets/token",
            "AWS_WEB_IDENTITY_TOKEN_FILE": "/var/run/secrets/eks",
            "GOOGLE_APPLICATION_CREDENTIALS": "/var/run/gcp.json",
            "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE": "/var/run/gcloud",
        }
    )
    assert env == {"PATH": "/usr/bin", "HOME": "/data"}


def test_bridge_worker_keeps_cloud_credentials_only_for_its_own_model_endpoint() -> None:
    parent = {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "AWS_ACCESS_KEY_ID": "AKIA",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/creds",
        "GOOGLE_APPLICATION_CREDENTIALS": "/var/run/gcp.json",
        "IDENTITY_ENDPOINT": "http://localhost:42356/msi/token",
        "AUTOMAILIC_MASTER_KEY": "root",
    }
    # A Bedrock-backed worker needs AWS credentials; it never gets another cloud's or the server's own.
    assert worker_environment(parent) == {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "AWS_ACCESS_KEY_ID": "AKIA",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/creds",
    }
