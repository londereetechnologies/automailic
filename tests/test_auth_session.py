"""Session auth that inherits identity from the mail server (OAuth-first slice).

Covers the session-token primitive (mint/validate/revoke, hashed at rest, expiry),
the login orchestration (provider-verified identity → resolved user → session), and
the HTTP loop: POST /api/auth/oauth/{provider} → cookie → GET /api/auth/me → logout.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.api.models import desktop_oauth_from_env, resolve_desktop_oauth
from automailic.auth import (
    AppAuthError,
    AppAuthService,
    AppSessionService,
    GoogleIdentityVerifier,
    MicrosoftGraphVerifier,
    VerifiedIdentity,
)
from automailic.drivers.rest import HttpResponse
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence

from tests.support_setup_runtime import seed_setup_runtime


class _FakeVerifier:
    """Stands in for a provider verifier: returns a fixed verified identity, or
    rejects, without touching the network."""

    def __init__(self, identity: VerifiedIdentity | None) -> None:
        self._identity = identity
        self.seen_tokens: list[str] = []

    async def verify(self, access_token: str) -> VerifiedIdentity:
        self.seen_tokens.append(access_token)
        if self._identity is None:
            raise AppAuthError("provider did not accept the sign-in token")
        return self._identity


class _FakeHttp:
    """Minimal AsyncHttpClient returning a canned response, recording calls."""

    def __init__(self, status: int, body: object) -> None:
        self._status = status
        self._body = body
        self.calls: list[tuple[str, str, dict | None]] = []

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        self.calls.append((method, url, headers))
        return HttpResponse(status_code=self._status, json_body=self._body)


# --------------------------------------------------------------------------- #
# Session token primitive
# --------------------------------------------------------------------------- #

def test_session_mint_validate_roundtrip_and_hashed_at_rest(tmp_path) -> None:
    persistence = ensure_async_persistence(SQLitePersistenceDriver(tmp_path / "s.db"))
    sessions = AppSessionService(persistence)

    async def scenario() -> None:
        token, record = await sessions.mint(
            tenant_id="tenant_a",
            user_id="user_a",
            email="ops@example.com",
            mailbox_ids=["mailbox_a"],
            auth_source="microsoft",
        )
        assert token.startswith("tenant_a.")

        validated = await sessions.validate(token)
        assert validated.user_id == "user_a"
        assert validated.mailbox_ids == ["mailbox_a"]

        # The raw token is never stored — only its hash keys the record. Looking up the
        # token verbatim as a config key finds nothing.
        assert await persistence.get_config("tenant_a", token) is None
        assert await persistence.get_config("tenant_a", AppSessionService._session_key(token)) is not None

    asyncio.run(scenario())


def test_session_rejects_garbage_expired_and_revoked(tmp_path) -> None:
    persistence = ensure_async_persistence(SQLitePersistenceDriver(tmp_path / "s.db"))
    sessions = AppSessionService(persistence)

    async def scenario() -> None:
        for bad in (None, "", "no-dot", "tenant_a.bogus"):
            try:
                await sessions.validate(bad)
                raise AssertionError(f"expected rejection for {bad!r}")
            except AppAuthError:
                pass

        # Expired token is rejected and proactively deleted.
        token, _ = await sessions.mint(
            tenant_id="tenant_a",
            user_id="user_a",
            email="ops@example.com",
            mailbox_ids=[],
            auth_source="microsoft",
            ttl=timedelta(seconds=-1),
        )
        try:
            await sessions.validate(token)
            raise AssertionError("expected expired rejection")
        except AppAuthError:
            pass
        assert await persistence.get_config("tenant_a", AppSessionService._session_key(token)) is None

        # Revocation makes a good token stop validating.
        live, _ = await sessions.mint(
            tenant_id="tenant_a", user_id="user_a", email="ops@example.com",
            mailbox_ids=[], auth_source="microsoft",
        )
        assert (await sessions.validate(live)).user_id == "user_a"
        await sessions.revoke(live)
        try:
            await sessions.validate(live)
            raise AssertionError("expected revoked rejection")
        except AppAuthError:
            pass

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Login orchestration — identity inherited from the mail server
# --------------------------------------------------------------------------- #

def test_login_oauth_resolves_known_user_and_binds_mailboxes(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)  # user_a <ops@example.com> owns mailbox_a
    persistence = ensure_async_persistence(runtime.persistence)
    sessions = AppSessionService(persistence)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    auth = AppAuthService(persistence, sessions, {"microsoft": verifier})

    async def scenario() -> None:
        token, record = await auth.login_oauth("tenant_a", "microsoft", "msal-access-token")
        assert verifier.seen_tokens == ["msal-access-token"]
        assert record.user_id == "user_a"
        assert record.email == "ops@example.com"
        assert record.mailbox_ids == ["mailbox_a"]
        # The minted token validates as a real session.
        assert (await sessions.validate(token)).user_id == "user_a"

    asyncio.run(scenario())


def test_login_oauth_rejects_unknown_identity_and_bad_token(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    persistence = ensure_async_persistence(runtime.persistence)
    sessions = AppSessionService(persistence)

    async def scenario() -> None:
        # A verified email with no matching user/mailbox in the workspace → no session.
        stranger = AppAuthService(
            persistence, sessions,
            {"microsoft": _FakeVerifier(VerifiedIdentity(email="intruder@evil.com", provider="microsoft"))},
        )
        try:
            await stranger.login_oauth("tenant_a", "microsoft", "tok")
            raise AssertionError("expected rejection for unknown identity")
        except AppAuthError:
            pass

        # A token the provider won't verify → no session.
        rejecting = AppAuthService(persistence, sessions, {"microsoft": _FakeVerifier(None)})
        try:
            await rejecting.login_oauth("tenant_a", "microsoft", "bad")
            raise AssertionError("expected rejection for bad token")
        except AppAuthError:
            pass

        # An unsupported provider → no session.
        try:
            await rejecting.login_oauth("tenant_a", "google", "tok")
            raise AssertionError("expected rejection for unsupported provider")
        except AppAuthError:
            pass

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# HTTP loop
# --------------------------------------------------------------------------- #

def test_oauth_login_sets_cookie_and_me_returns_principal(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(
        runtime,
        ApiSettings(docs_enabled=False),
        identity_verifiers={"microsoft": verifier},
    )

    with TestClient(app) as client:
        # No session yet → /api/auth/me is 401.
        assert client.get("/api/auth/me").status_code == 401

        login = client.post(
            "/api/auth/oauth/microsoft",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"access_token": "msal-access-token"},
        )
        assert login.status_code == 200
        body = login.json()["session"]
        assert body["user_id"] == "user_a"
        assert body["mailbox_ids"] == ["mailbox_a"]
        assert "ac_session" in login.cookies  # cookie was set

        # The cookie now authenticates /api/auth/me (TestClient persists cookies).
        me = client.get("/api/auth/me")
        assert me.status_code == 200
        principal = me.json()
        assert principal["tenant_id"] == "tenant_a"
        assert principal["user_id"] == "user_a"
        assert principal["email"] == "ops@example.com"

        # Logout is a cookie-authenticated mutation → CSRF token required (double-submit).
        csrf = client.cookies.get("ac_csrf")
        assert csrf  # login set a readable CSRF companion cookie
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
        assert client.get("/api/auth/me").status_code == 401


def test_oauth_login_rejected_for_unknown_identity_over_http(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="intruder@evil.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        login = client.post(
            "/api/auth/oauth/microsoft",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"access_token": "tok"},
        )
        assert login.status_code == 401
        assert "ac_session" not in login.cookies


# --------------------------------------------------------------------------- #
# Provider verifiers (server-side identity verification)
# --------------------------------------------------------------------------- #

def test_microsoft_verifier_reads_me_and_rejects_bad_token() -> None:
    ok = MicrosoftGraphVerifier(_FakeHttp(200, {"mail": "ops@example.com", "displayName": "Ops"}))
    identity = asyncio.run(ok.verify("graph-token"))
    assert identity.email == "ops@example.com"
    assert identity.provider == "microsoft"
    assert identity.display_name == "Ops"

    # Falls back to userPrincipalName when `mail` is absent.
    upn = MicrosoftGraphVerifier(_FakeHttp(200, {"userPrincipalName": "ops@example.com"}))
    assert asyncio.run(upn.verify("t")).email == "ops@example.com"

    # A token Graph won't accept (401) is rejected.
    bad = MicrosoftGraphVerifier(_FakeHttp(401, {"error": "invalid"}))
    try:
        asyncio.run(bad.verify("t"))
        raise AssertionError("expected rejection")
    except AppAuthError:
        pass


def test_google_verifier_requires_verified_email() -> None:
    ok = GoogleIdentityVerifier(_FakeHttp(200, {"email": "u@gmail.com", "email_verified": True, "name": "U"}))
    identity = asyncio.run(ok.verify("g-token"))
    assert identity.email == "u@gmail.com"
    assert identity.provider == "google"

    # Unverified email is refused even with a 200.
    unverified = GoogleIdentityVerifier(_FakeHttp(200, {"email": "u@gmail.com", "email_verified": False}))
    try:
        asyncio.run(unverified.verify("t"))
        raise AssertionError("expected rejection for unverified email")
    except AppAuthError:
        pass


# --------------------------------------------------------------------------- #
# Enforcement middleware — the API chokepoint for remote deployment
# --------------------------------------------------------------------------- #

def test_require_session_gates_api_but_allows_auth_and_health(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(
        runtime,
        ApiSettings(docs_enabled=False, require_session=True),
        identity_verifiers={"microsoft": verifier},
    )

    with TestClient(app) as client:
        # A protected /api/* route is blocked without a session.
        assert client.get("/api/conversations").status_code == 401

        # /health (outside /api/) and the login route stay reachable.
        assert client.get("/health").status_code == 200
        login = client.post(
            "/api/auth/oauth/microsoft",
            headers={"X-Tenant-Id": "tenant_a"},
            json={"access_token": "tok"},
        )
        assert login.status_code == 200

        # With the session cookie, the same protected route passes the gate.
        assert client.get("/api/conversations").status_code == 200

        # After logout the gate closes again (logout carries the CSRF token).
        csrf = client.cookies.get("ac_csrf")
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
        assert client.get("/api/conversations").status_code == 401


def test_trusted_mode_leaves_api_open(tmp_path) -> None:
    """Default (require_session=False) preserves the localhost 'trust the host' posture —
    no session needed — so existing callers and the rest of the suite are unaffected."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        assert client.get("/api/conversations").status_code == 200


# --------------------------------------------------------------------------- #
# Cross-tenant scoping, CSRF, and mailbox ownership
# --------------------------------------------------------------------------- #

def _login(client) -> str:
    """Log in as ops@example.com and return the CSRF token for mutations."""
    resp = client.post(
        "/api/auth/oauth/microsoft",
        headers={"X-Tenant-Id": "tenant_a"},
        json={"access_token": "tok"},
    )
    assert resp.status_code == 200
    return client.cookies.get("ac_csrf")


def test_session_pins_tenant_and_rejects_mismatched_header(tmp_path) -> None:
    """A session for tenant_a may not reach another tenant by sending X-Tenant-Id — the
    header must match the session's tenant or the request is refused."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _login(client)
        # Matching (or absent) tenant header is fine.
        assert client.get("/api/conversations").status_code == 200
        assert client.get("/api/conversations", headers={"X-Tenant-Id": "tenant_a"}).status_code == 200
        # A different tenant in the header is rejected even though the session is valid.
        mismatched = client.get("/api/conversations", headers={"X-Tenant-Id": "tenant_b"})
        assert mismatched.status_code == 403


def test_csrf_blocks_cookie_mutation_without_token(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        csrf = _login(client)
        # A cookie-authenticated mutation with no CSRF header is refused.
        no_token = client.post("/api/auth/logout")
        assert no_token.status_code == 403
        assert no_token.json()["error"]["code"] == "csrf_failed"
        # A wrong token is refused.
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": "wrong"}).status_code == 403
        # The matching double-submit token passes.
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200


def test_mailbox_ownership_guard_blocks_unowned_mailbox(tmp_path) -> None:
    """A session bound to no mailboxes can't approve an action on a conversation whose
    mailbox it doesn't own — the guard fires before the approval is even looked up."""
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    persistence = ensure_async_persistence(runtime.persistence)
    sessions = AppSessionService(persistence)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    # Mint a real session for the operator but bound to an empty mailbox set.
    token, _ = asyncio.run(
        sessions.mint(
            tenant_id="tenant_a",
            user_id="user_a",
            email="ops@example.com",
            mailbox_ids=[],
            auth_source="microsoft",
        )
    )

    with TestClient(app) as client:
        client.cookies.set("ac_session", token)
        client.cookies.set("ac_csrf", "csrf123")
        resp = client.post(
            f"/api/conversations/{conversation_id}/approve",
            headers={"X-CSRF-Token": "csrf123"},
            json={"request_id": "whatever"},
        )
        assert resp.status_code == 403
        assert "mailbox" in resp.json()["detail"]


def test_mailbox_ownership_guard_blocks_mail_send_on_unowned_mailbox(tmp_path) -> None:
    """The ownership sweep also covers the mailbox-path mail-action routes: a session not
    bound to mailbox_a can't send from it (the guard fires before any send is attempted)."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    persistence = ensure_async_persistence(runtime.persistence)
    sessions = AppSessionService(persistence)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    token, _ = asyncio.run(
        sessions.mint(
            tenant_id="tenant_a",
            user_id="user_a",
            email="ops@example.com",
            mailbox_ids=["someone-elses-mailbox"],
            auth_source="microsoft",
        )
    )
    with TestClient(app) as client:
        client.cookies.set("ac_session", token)
        client.cookies.set("ac_csrf", "csrf123")
        resp = client.post(
            "/api/mail/mailbox_a/send",
            headers={"X-CSRF-Token": "csrf123"},
            json={"to": ["x@example.com"], "subject": "hi", "body": "hello"},
        )
        assert resp.status_code == 403
        assert "mailbox" in resp.json()["detail"]


def test_actor_attributed_to_session_user_not_mailbox_owner(tmp_path) -> None:
    """Actor-derivation swap: an action records the authenticated *session* user as the
    actor, even when that differs from the mailbox owner. A second user (bound to
    mailbox_a) cancels a run on user_a's conversation; the cancel event must be
    attributed to the caller (user_b), not to mailbox_a's owner (user_a)."""
    from automailic.domain import User

    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    persistence = ensure_async_persistence(runtime.persistence)
    asyncio.run(persistence.upsert_user(User(id="user_b", tenant_id="tenant_a", email="second@example.com")))
    sessions = AppSessionService(persistence)
    app = create_app(runtime, ApiSettings(docs_enabled=False))

    token, _ = asyncio.run(
        sessions.mint(
            tenant_id="tenant_a", user_id="user_b", email="second@example.com",
            mailbox_ids=["mailbox_a"], auth_source="microsoft",
        )
    )
    with TestClient(app) as client:
        client.cookies.set("ac_session", token)
        client.cookies.set("ac_csrf", "csrf123")
        resp = client.post(
            f"/api/conversations/{conversation_id}/cancel",
            headers={"X-CSRF-Token": "csrf123"},
        )
        assert resp.status_code == 200

    events = asyncio.run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    cancels = [e for e in events if e.type.value == "agent.run_cancelled"]
    assert cancels, "expected an agent.run_cancelled event"
    assert cancels[-1].payload.model_dump(mode="json")["cancelled_by"] == "user_b"


def test_auth_descriptor_reachable_unauthenticated_and_reports_enforcement(tmp_path) -> None:
    """The login screen needs the descriptor before it has a session — it must be
    reachable in enforced mode and report whether sign-in is required."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))
    with TestClient(app) as client:
        resp = client.get("/api/auth/descriptor", headers={"X-Tenant-Id": "tenant_a"})
        assert resp.status_code == 200  # auth-exempt: not gated by the session requirement
        body = resp.json()
        assert body["require_session"] is True
        assert "providers" in body  # empty here (fake mailbox), shape is what the UI reads
        assert body["desktop"] == {"providers": {}}  # no desktop clients configured


def test_auth_descriptor_publishes_desktop_oauth_clients(tmp_path) -> None:
    """The desktop app reads its own native-app OAuth clients from the descriptor before it
    has a session; unset fields (Microsoft secret, Google authority) are left out."""
    runtime, _, _ = seed_setup_runtime(tmp_path)
    desktop = desktop_oauth_from_env(
        {
            "AUTOMAILIC_DESKTOP_MICROSOFT_CLIENT_ID": "ms-desktop-id",
            "AUTOMAILIC_DESKTOP_MICROSOFT_TENANT_ID": "11111111-2222-3333-4444-555555555555",
            "AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID": "g-desktop-id.apps.googleusercontent.com",
            "AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_SECRET": "g-installed-app-secret",
        }
    )
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True, desktop_oauth=desktop))
    with TestClient(app) as client:
        resp = client.get("/api/auth/descriptor", headers={"X-Tenant-Id": "tenant_a"})
        assert resp.status_code == 200
        assert resp.json()["desktop"]["providers"] == {
            "microsoft": {
                "client_id": "ms-desktop-id",
                "tenant_id": "11111111-2222-3333-4444-555555555555",
                "authority": "https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555",
                "scopes": ["openid", "profile", "email", "User.Read"],
            },
            "google": {
                "client_id": "g-desktop-id.apps.googleusercontent.com",
                "scopes": ["openid", "email", "profile"],
                "client_secret": "g-installed-app-secret",
            },
        }


def test_desktop_oauth_from_env_skips_unconfigured_providers() -> None:
    assert desktop_oauth_from_env({}) == {}
    assert desktop_oauth_from_env({"AUTOMAILIC_DESKTOP_GOOGLE_CLIENT_ID": "   "}) == {}
    # The environment only names a directory when it is set; create_app resolves the rest.
    only_ms = desktop_oauth_from_env({"AUTOMAILIC_DESKTOP_MICROSOFT_CLIENT_ID": "ms-id"})
    assert list(only_ms) == ["microsoft"]
    assert only_ms["microsoft"].tenant_id is None
    assert resolve_desktop_oauth(only_ms, web_sign_in_tenant_id=None)["microsoft"].tenant_id == "common"
    assert resolve_desktop_oauth(only_ms, web_sign_in_tenant_id="web-tid")["microsoft"].tenant_id == "web-tid"
    # A desktop-specific directory wins over the web sign-in's.
    pinned = resolve_desktop_oauth(
        desktop_oauth_from_env(
            {"AUTOMAILIC_DESKTOP_MICROSOFT_CLIENT_ID": "ms-id", "AUTOMAILIC_DESKTOP_MICROSOFT_TENANT_ID": "desktop-tid"}
        ),
        web_sign_in_tenant_id="web-tid",
    )
    assert pinned["microsoft"].tenant_id == "desktop-tid"
    assert pinned["microsoft"].authority == "https://login.microsoftonline.com/desktop-tid"
