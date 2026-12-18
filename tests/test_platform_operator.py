"""Platform operator identity and attestation endpoint (docs/hosted-zero-operator-access.md §10).

The platform operator (the maintainer running hosted cells) may see health and opaque billing
metadata, and is denied every tenant-data route, in every auth mode.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.api.routes.platform import PLATFORM_OPERATOR_HEADER, PLATFORM_OPERATOR_TOKEN_SHA256_ENV
from automailic.auth import VerifiedIdentity
from automailic.authz import (
    ROLE_ORG_ADMIN,
    ROLE_PLATFORM_OPERATOR,
    can_write_scope,
    is_platform_operator_path,
    permission_granted,
)
from automailic.domain import RuleScope, RuleScopeKind
from automailic.security.key_release import (
    ATTESTATION_ENV,
    AttestationEvidence,
    MOCK_ATTESTATION_PROVIDER,
)

from tests.test_tenant_isolation_routes import _FakeVerifier, _mint_session_cookie, _seed_two_tenant_runtime

TOKEN = "op-secret-token-value"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()

# Tenant-data routes an operator credential must never reach (a representative set per router).
TENANT_ROUTES = [
    ("GET", "/api/conversations"),
    ("GET", "/api/mail/mailboxes"),
    ("GET", "/api/alerts"),
    ("GET", "/api/watches"),
    ("GET", "/api/search?q=invoice"),
    ("GET", "/api/audit"),
    ("GET", "/api/me"),
    ("GET", "/api/org/invitations"),
    ("POST", "/api/drafts/edit"),
]


@pytest.fixture
def runtime(tmp_path):
    rt, _, _ = _seed_two_tenant_runtime(tmp_path)
    return rt


@pytest.fixture
def operator_env(monkeypatch):
    monkeypatch.setenv(PLATFORM_OPERATOR_TOKEN_SHA256_ENV, DIGEST)
    monkeypatch.delenv(ATTESTATION_ENV, raising=False)
    monkeypatch.delenv("AUTOMAILIC_KEY_PROVIDER", raising=False)


def _op(token: str = TOKEN) -> dict[str, str]:
    return {PLATFORM_OPERATOR_HEADER: token}


# --- authz vocabulary ---------------------------------------------------------------------------


def test_platform_operator_holds_no_tenant_authority():
    for scope in (
        RuleScope(kind=RuleScopeKind.GLOBAL),
        RuleScope(kind=RuleScopeKind.MAILBOX, ref="m1"),
        RuleScope(kind=RuleScopeKind.USER, ref="op"),
    ):
        assert not can_write_scope([ROLE_PLATFORM_OPERATOR], scope, actor_user_id="op")
        # Combining with org_admin must not produce a superuser.
        assert not can_write_scope([ROLE_PLATFORM_OPERATOR, ROLE_ORG_ADMIN], scope, actor_user_id="op")
    assert not permission_granted([ROLE_PLATFORM_OPERATOR], None)
    assert not permission_granted([ROLE_PLATFORM_OPERATOR, ROLE_ORG_ADMIN], "config.global")
    assert permission_granted([ROLE_ORG_ADMIN], "config.global")  # unchanged for tenants


@pytest.mark.parametrize(
    "path,allowed",
    [
        ("/api/platform/health", True),
        ("/api/platform/cell", True),
        ("/api/attestation", True),
        ("/health", True),
        ("/ready", True),
        ("/api/conversations", False),
        ("/api/attestation/../conversations", False),
        ("/healthz", False),
        ("/api/platformx", False),
    ],
)
def test_platform_operator_path_allowlist(path, allowed):
    assert is_platform_operator_path(path) is allowed


# --- confinement --------------------------------------------------------------------------------


@pytest.mark.parametrize("require_session", [False, True])
@pytest.mark.parametrize("method,path", TENANT_ROUTES)
def test_operator_credential_is_denied_on_tenant_routes(runtime, operator_env, require_session, method, path):
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=require_session))
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.request(method, path, headers={**_op(), "X-Tenant-Id": "tenant_a"}, json={})
    assert resp.status_code == 403, f"{method} {path}: {resp.status_code} {resp.text}"
    assert resp.json()["error"]["code"] == "platform_operator_forbidden"


def test_operator_credential_cannot_ride_a_tenant_session(runtime, operator_env, tmp_path):
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})
    with TestClient(app, raise_server_exceptions=False) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        assert client.get("/api/conversations").status_code == 200  # the session alone works
        resp = client.get("/api/conversations", headers=_op())
    assert resp.status_code == 403


def test_operator_credential_cannot_open_a_tenant_websocket(runtime, operator_env):
    import asyncio

    from automailic.api.routes.platform import PlatformOperatorConfinement

    sent = []

    async def downstream(scope, receive, send):  # pragma: no cover - must not be reached
        raise AssertionError("confined request reached the app")

    async def send(message):
        sent.append(message)

    scope = {"type": "websocket", "path": "/api/ws/events", "headers": [(b"x-platform-operator-token", b"t")]}
    asyncio.run(PlatformOperatorConfinement(downstream)(scope, None, send))
    assert sent == [{"type": "websocket.close", "code": 1008}]


def test_tenant_routes_unaffected_without_operator_header(runtime, operator_env):
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        assert client.get("/api/conversations", headers={"X-Tenant-Id": "tenant_a"}).status_code == 200


# --- platform routes ----------------------------------------------------------------------------


@pytest.mark.parametrize("require_session", [False, True])
def test_platform_routes_need_the_operator_credential(runtime, operator_env, require_session):
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=require_session))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/platform/cell").status_code == 401
        assert client.get("/api/platform/cell", headers=_op("wrong")).status_code == 401
        assert client.get("/api/platform/cell", headers=_op()).status_code == 200


def test_platform_routes_disabled_without_configured_digest(runtime, monkeypatch):
    monkeypatch.delenv(PLATFORM_OPERATOR_TOKEN_SHA256_ENV, raising=False)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/platform/health", headers=_op()).status_code == 404


def test_platform_tenant_session_cannot_use_platform_routes(runtime, operator_env, tmp_path):
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})
    with TestClient(app, raise_server_exceptions=False) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        assert client.get("/api/platform/cell").status_code == 401


def test_platform_cell_returns_only_opaque_metadata(runtime, operator_env):
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        body = client.get("/api/platform/cell", headers=_op()).json()
        health = client.get("/api/platform/health", headers=_op()).json()
    assert body["tenant_count"] == 2
    assert {t["tenant_id"] for t in body["tenants"]} == {"tenant_a", "tenant_b"}
    assert set(body["tenants"][0]) == {"tenant_id", "mailboxes", "users"}
    blob = json.dumps([body, health])
    for leaked in ("ops@example.com", "ops_b@example.com", "Tenant A", "Tenant B"):
        assert leaked not in blob
    assert health["principal"] == ROLE_PLATFORM_OPERATOR
    assert "key_provider" in health["security"]


# --- attestation --------------------------------------------------------------------------------


class _StubSource:
    def __init__(self) -> None:
        self.seen: list[bytes | None] = []

    def attest(self, runtime_data=None):
        self.seen.append(runtime_data)
        return AttestationEvidence(provider="azure-skr", token="header.claims.sig", runtime_data=None)


def test_attestation_outside_a_tee_says_so(runtime, operator_env):
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))
    with TestClient(app) as client:
        body = client.get("/api/attestation").json()
    assert body == {
        "attested": False,
        "provider": None,
        "message": "this server is not running in an attested environment",
    }


def test_attestation_is_public_and_binds_nonce(runtime, operator_env):
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))
    source = _StubSource()
    app.state.attestation_source = source
    nonce = base64.urlsafe_b64encode(b"client-nonce-1").rstrip(b"=").decode()
    with TestClient(app) as client:
        resp = client.get(f"/api/attestation?nonce={nonce}")
    assert resp.status_code == 200
    assert resp.json()["attested"] is True
    assert resp.json()["token"] == "header.claims.sig"
    assert source.seen == [b"client-nonce-1"]


@pytest.mark.parametrize("nonce", ["***", base64.urlsafe_b64encode(b"x" * 65).decode()])
def test_attestation_rejects_bad_nonce(runtime, operator_env, nonce):
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    app.state.attestation_source = _StubSource()
    with TestClient(app) as client:
        assert client.get(f"/api/attestation?nonce={nonce}").status_code == 422


def test_attestation_mock_is_labelled_unattested(runtime, operator_env, monkeypatch):
    monkeypatch.setenv(ATTESTATION_ENV, "mock")
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        body = client.get("/api/attestation").json()
    assert body["provider"] == MOCK_ATTESTATION_PROVIDER
    assert body["attested"] is False


def test_attestation_failure_is_503_without_details(runtime, operator_env):
    class Broken:
        def attest(self, runtime_data=None):
            raise RuntimeError("sev-snp report at /dev/sev-guest failed: secret detail")

    app = create_app(runtime, ApiSettings(docs_enabled=False))
    app.state.attestation_source = Broken()
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/attestation")
    assert resp.status_code == 503
    assert "secret detail" not in resp.text


def test_app_py_platform_edit_is_one_registration():
    """Hot-file protocol: the platform surface reaches app.py through one register call."""
    source = Path(__file__).resolve().parents[1] / "src" / "automailic" / "api" / "app.py"
    calls = [
        node
        for node in ast.walk(ast.parse(source.read_text()))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "register_platform"
    ]
    assert len(calls) == 1
