"""T14.V1 — Request-layer tenant isolation across all extracted routers.

Proves G3: a session bound to tenant A cannot reach tenant B's resources
through any of the extracted router modules (mail, alerts, drafts, org,
watches, conversations, config, search). Also asserts that enforced mode
(require_session=True) 401s a guarded route with no session.

Extends T-E.2 (test_tenant_isolation.py) from store-level isolation to
request-layer enforcement. The mechanism under test is get_tenant_id()
(api/app.py:512) which pins the resolved tenant to the session's tenant
and 403s any request where the X-Tenant-Id header disagrees.

Bypass audit: every route file under src/automailic/api/routes/ that
declares X-Tenant-Id immediately delegates to deps.get_tenant_id(request,
tenant_id) — there is no route that reads tenant_id and uses it directly
without going through that resolver. This is verified in the audit test
at the bottom of this file.

Routers covered:
  - routes/conversations.py  (/api/conversations)
  - routes/mail.py           (/api/mail/mailboxes)
  - routes/alerts.py         (/api/alerts, /api/alerts/badge)
  - routes/drafts.py         (/api/drafts/edit)
  - routes/org.py            (/api/org/invitations)
  - routes/watches.py        (/api/watches)
  - routes/config.py         (/api/aggregate-rules)
  - routes/search.py         (/api/search)
"""

from __future__ import annotations

import asyncio
import ast
import os

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.auth import AppAuthError, AppSessionService, VerifiedIdentity
from automailic.domain import Mailbox, Tenant, User
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.bootstrap import build_encrypting_persistence, build_runtime_services, bootstrap_tenant
from automailic.drivers.manager import PersistedMailboxDriverManager

from tests.support_setup_runtime import FakeSetupDriver, make_raw_message, seed_setup_runtime


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

class _FakeVerifier:
    """Identity verifier that accepts any token, returning a fixed identity."""

    def __init__(self, identity: VerifiedIdentity) -> None:
        self._identity = identity

    async def verify(self, access_token: str) -> VerifiedIdentity:
        return self._identity


def _seed_two_tenant_runtime(tmp_path):
    """Seed two fully independent tenants (A and B) into one runtime.

    Tenant A: tenant_a / user_a / ops@example.com / mailbox_a
    Tenant B: tenant_b / user_b / ops_b@example.com / mailbox_b

    Returns (runtime, fake_driver_a, fake_driver_b).
    """
    persistence = SQLitePersistenceDriver(tmp_path / "two_tenant.db")

    # Tenant A
    persistence.upsert_tenant(Tenant(id="tenant_a", name="Tenant A"))
    persistence.upsert_user(User(id="user_a", tenant_id="tenant_a", email="ops@example.com"))
    persistence.upsert_mailbox(
        Mailbox(
            id="mailbox_a",
            tenant_id="tenant_a",
            user_id="user_a",
            provider="fake",
            address="ops@example.com",
        )
    )
    persistence.set_config("tenant_a", "automation.default_mode", "automated")

    # Tenant B
    persistence.upsert_tenant(Tenant(id="tenant_b", name="Tenant B"))
    persistence.upsert_user(User(id="user_b", tenant_id="tenant_b", email="ops_b@example.com"))
    persistence.upsert_mailbox(
        Mailbox(
            id="mailbox_b",
            tenant_id="tenant_b",
            user_id="user_b",
            provider="fake",
            address="ops_b@example.com",
        )
    )
    persistence.set_config("tenant_b", "automation.default_mode", "automated")

    persistence = build_encrypting_persistence(persistence)
    fake_a = FakeSetupDriver()
    fake_a.messages["provider-msg-1"] = make_raw_message()
    fake_b = FakeSetupDriver()

    def _builder(mailbox, connection, credential_provider):
        if mailbox.id == "mailbox_a":
            return fake_a
        return fake_b

    runtime = build_runtime_services(
        persistence,
        driver_manager=PersistedMailboxDriverManager(
            persistence,
            provider_builders={"fake": _builder},
        ),
    )
    asyncio.run(bootstrap_tenant(runtime, "tenant_a"))
    asyncio.run(bootstrap_tenant(runtime, "tenant_b"))
    return runtime, fake_a, fake_b


def _mint_session_cookie(client: TestClient, app, tmp_path, tenant_id: str, email: str):
    """Log in as *email* in *tenant_id* and return the CSRF token.

    Side-effect: the TestClient now holds the ac_session + ac_csrf cookies.
    """
    verifier = _FakeVerifier(VerifiedIdentity(email=email, provider="microsoft"))
    # We need to call the login endpoint; the verifier is already wired into the app
    # at construction time so we just POST here.
    resp = client.post(
        "/api/auth/oauth/microsoft",
        headers={"X-Tenant-Id": tenant_id},
        json={"access_token": "test-token"},
    )
    assert resp.status_code == 200, f"login failed for {email}: {resp.text}"
    return client.cookies.get("ac_csrf")


# ---------------------------------------------------------------------------
# Core assertion helpers
# ---------------------------------------------------------------------------

def _assert_cross_tenant_403(client: TestClient, method: str, path: str, **request_kwargs):
    """Assert that a session-authenticated client for tenant_a gets a 403
    when it sends X-Tenant-Id: tenant_b."""
    existing_headers = request_kwargs.pop("headers", {})
    headers = {**existing_headers, "X-Tenant-Id": "tenant_b"}
    fn = getattr(client, method.lower())
    resp = fn(path, headers=headers, **request_kwargs)
    assert resp.status_code == 403, (
        f"{method} {path} with mismatched X-Tenant-Id should 403 "
        f"(got {resp.status_code}): {resp.text}"
    )


def _assert_no_session_401(method: str, path: str, runtime, **request_kwargs):
    """In require_session=True mode, assert a route returns 401 with no session cookie."""
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))
    with TestClient(app, raise_server_exceptions=False) as client:
        fn = getattr(client, method.lower())
        resp = fn(path, **request_kwargs)
        assert resp.status_code == 401, (
            f"{method} {path} without session should 401 in enforced mode "
            f"(got {resp.status_code}): {resp.text}"
        )


# ---------------------------------------------------------------------------
# T14.V1.1 — Cross-tenant 403 on every router
# ---------------------------------------------------------------------------

def test_conversations_router_cross_tenant_403(tmp_path) -> None:
    """GET /api/conversations pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        _assert_cross_tenant_403(client, "GET", "/api/conversations")


def test_mail_router_list_mailboxes_cross_tenant_403(tmp_path) -> None:
    """GET /api/mail/mailboxes pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        _assert_cross_tenant_403(client, "GET", "/api/mail/mailboxes")


def test_alerts_router_list_cross_tenant_403(tmp_path) -> None:
    """GET /api/alerts pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        _assert_cross_tenant_403(client, "GET", "/api/alerts")


def test_alerts_router_badge_cross_tenant_403(tmp_path) -> None:
    """GET /api/alerts/badge pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        _assert_cross_tenant_403(client, "GET", "/api/alerts/badge")


def test_watches_router_list_cross_tenant_403(tmp_path) -> None:
    """GET /api/watches pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        _assert_cross_tenant_403(client, "GET", "/api/watches")


def test_org_router_list_invitations_cross_tenant_403(tmp_path) -> None:
    """GET /api/org/invitations pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        _assert_cross_tenant_403(client, "GET", "/api/org/invitations")


def test_config_router_aggregate_rules_cross_tenant_403(tmp_path) -> None:
    """GET /api/aggregate-rules pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        _assert_cross_tenant_403(client, "GET", "/api/aggregate-rules")


def test_search_router_cross_tenant_403(tmp_path) -> None:
    """POST /api/search pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        csrf = _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        # POST: must include CSRF header since cookie auth is in force.
        resp = client.post(
            "/api/search",
            headers={"X-Tenant-Id": "tenant_b", "X-CSRF-Token": csrf},
            json={"text": "test query"},
        )
        assert resp.status_code == 403, (
            f"POST /api/search with mismatched X-Tenant-Id should 403 "
            f"(got {resp.status_code}): {resp.text}"
        )


def test_drafts_edit_router_cross_tenant_403(tmp_path) -> None:
    """POST /api/drafts/edit pinned to tenant_a → 403 when header says tenant_b."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        csrf = _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        resp = client.post(
            "/api/drafts/edit",
            headers={"X-Tenant-Id": "tenant_b", "X-CSRF-Token": csrf},
            json={
                "instruction": "make it shorter",
                "subject": "Hello",
                "body_html": "<p>Hi there</p>",
                "scope": "full",
            },
        )
        assert resp.status_code == 403, (
            f"POST /api/drafts/edit with mismatched X-Tenant-Id should 403 "
            f"(got {resp.status_code}): {resp.text}"
        )


# ---------------------------------------------------------------------------
# T14.V1.2 — Matching or absent header is always allowed (no false positives)
# ---------------------------------------------------------------------------

def test_matching_tenant_header_is_allowed(tmp_path) -> None:
    """A session for tenant_a with X-Tenant-Id: tenant_a is allowed (not a false positive)."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        resp = client.get("/api/conversations", headers={"X-Tenant-Id": "tenant_a"})
        assert resp.status_code == 200, f"Matching tenant header should be allowed: {resp.text}"


def test_absent_tenant_header_is_allowed(tmp_path) -> None:
    """A session for tenant_a with no X-Tenant-Id header is allowed — session pins the tenant."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    verifier = _FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        resp = client.get("/api/conversations")
        assert resp.status_code == 200, f"Absent tenant header with valid session should be allowed: {resp.text}"


# ---------------------------------------------------------------------------
# T14.V1.3 — Enforced mode 401 with no session
# ---------------------------------------------------------------------------

def test_require_session_401_conversations(tmp_path) -> None:
    """In enforced mode, GET /api/conversations without a session is 401."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    _assert_no_session_401("GET", "/api/conversations", runtime)


def test_require_session_401_mail_mailboxes(tmp_path) -> None:
    """In enforced mode, GET /api/mail/mailboxes without a session is 401."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    _assert_no_session_401("GET", "/api/mail/mailboxes", runtime)


def test_require_session_401_alerts(tmp_path) -> None:
    """In enforced mode, GET /api/alerts without a session is 401."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    _assert_no_session_401("GET", "/api/alerts", runtime)


def test_require_session_401_watches(tmp_path) -> None:
    """In enforced mode, GET /api/watches without a session is 401."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    _assert_no_session_401("GET", "/api/watches", runtime)


def test_require_session_401_org_invitations(tmp_path) -> None:
    """In enforced mode, GET /api/org/invitations without a session is 401."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    _assert_no_session_401("GET", "/api/org/invitations", runtime)


def test_require_session_401_aggregate_rules(tmp_path) -> None:
    """In enforced mode, GET /api/aggregate-rules without a session is 401."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    _assert_no_session_401("GET", "/api/aggregate-rules", runtime)


# ---------------------------------------------------------------------------
# T14.V1.4 — Auth-exempt routes remain reachable without a session
# ---------------------------------------------------------------------------

def test_auth_exempt_health_is_unrestricted(tmp_path) -> None:
    """GET /health is not in /api/* — always reachable regardless of session mode."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_auth_exempt_auth_descriptor_is_reachable(tmp_path) -> None:
    """GET /api/auth/descriptor is exempt from session enforcement (the login screen
    needs it before a session exists)."""
    runtime, _, _ = _seed_two_tenant_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))
    with TestClient(app) as client:
        # /api/auth/ is in _AUTH_EXEMPT_PREFIXES — no session needed.
        # Multi-tenant seed: the pre-session login screen must say which tenant, so we
        # pass the hint. The point is exemption — it is reachable (not 401) without a
        # session; in this two-tenant seed it needs the X-Tenant-Id hint to resolve.
        resp = client.get("/api/auth/descriptor", headers={"X-Tenant-Id": "tenant_a"})
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# T14.V1.5 — Static bypass audit: no route reads X-Tenant-Id directly
#            without going through deps.get_tenant_id()
# ---------------------------------------------------------------------------

def test_no_route_bypasses_get_tenant_id(tmp_path) -> None:
    """Static AST audit: every function in routes/* that declares a
    ``tenant_id: str = Header(..., alias="X-Tenant-Id")`` parameter must
    also call ``deps.get_tenant_id`` in its body.  A function that uses the
    raw ``tenant_id`` parameter without routing it through ``get_tenant_id``
    is a potential bypass of the session-pinning layer.

    This test enumerates every route function in every routes/*.py file,
    checks the above invariant, and fails with a BLOCKER report if any
    function violates it.
    """
    routes_dir = os.path.join(
        os.path.dirname(__file__),
        "..", "src", "automailic", "api", "routes",
    )
    routes_dir = os.path.normpath(routes_dir)

    def _delegation_target(fn: ast.AsyncFunctionDef) -> str | None:
        """If the body (ignoring a leading docstring) is exactly
        ``return await <name>(...)``, return <name>. These are the /api/setup/*
        aliases that forward to a /api/config/* handler which does the resolving."""
        body = list(fn.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]
        if len(body) != 1 or not isinstance(body[0], ast.Return):
            return None
        value = body[0].value
        if (
            isinstance(value, ast.Await)
            and isinstance(value.value, ast.Call)
            and isinstance(value.value.func, ast.Name)
        ):
            return value.value.func.id
        return None

    tenant_fns: set[tuple[str, str]] = set()
    direct: set[tuple[str, str]] = set()         # calls deps.get_tenant_id() itself
    delegates: dict[tuple[str, str], str] = {}   # forwards to a sibling handler

    for filename in sorted(os.listdir(routes_dir)):
        if not filename.endswith(".py") or filename.startswith("_"):
            continue
        filepath = os.path.join(routes_dir, filename)
        with open(filepath) as fh:
            source = fh.read()
        tree = ast.parse(source, filename=filepath)

        # Walk all function definitions (including nested, e.g. inside register()).
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue

            # Does the function have a `tenant_id` parameter with X-Tenant-Id alias?
            has_tenant_param = any(
                arg.arg == "tenant_id"
                for arg in node.args.args + node.args.kwonlyargs
            )
            if not has_tenant_param:
                continue

            key = (filename, node.name)
            tenant_fns.add(key)

            # Does the function call deps.get_tenant_id?
            calls_get_tenant_id = False
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    func = child.func
                    # deps.get_tenant_id(...)
                    if (
                        isinstance(func, ast.Attribute)
                        and func.attr == "get_tenant_id"
                        and isinstance(func.value, ast.Name)
                        and func.value.id == "deps"
                    ):
                        calls_get_tenant_id = True
                        break

            if calls_get_tenant_id:
                direct.add(key)
                continue
            target = _delegation_target(node)
            if target is not None:
                delegates[key] = target

    # A delegator is safe iff its target (in the same file) ultimately resolves to a
    # direct caller. Iterate to a fixpoint so chains of aliases resolve.
    safe = set(direct)
    changed = True
    while changed:
        changed = False
        for key, target in delegates.items():
            if key not in safe and (key[0], target) in safe:
                safe.add(key)
                changed = True

    # Map: filename → list of function names that violate the invariant.
    bypasses: dict[str, list[str]] = {}
    for filename, funcname in sorted(tenant_fns):
        if (filename, funcname) not in safe:
            bypasses.setdefault(filename, []).append(funcname)

    if bypasses:
        lines = [
            "BLOCKER: the following route functions accept X-Tenant-Id but do NOT call "
            "deps.get_tenant_id() — they may bypass session pinning:",
        ]
        for fname, fns in sorted(bypasses.items()):
            for fn in fns:
                lines.append(f"  routes/{fname} :: {fn}")
        raise AssertionError("\n".join(lines))


# ---------------------------------------------------------------------------
# T14.V1.6 — A query-string tenant can never override a session's tenant
#            (Domain 14 visibility pass). `?tenant=` exists so a plain
#            <a download>/<img> link works without the X-Tenant-Id header;
#            it may only stand in for that header (trusted host, no session).
# ---------------------------------------------------------------------------

def _is_get_tenant_id_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "get_tenant_id"
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "get_tenant_id"
        and isinstance(func.value, ast.Name)
        and func.value.id == "deps"
    )


def _short_circuited_tenant_resolutions(source: str, filename: str = "<src>") -> list[str]:
    """Every `x or await deps.get_tenant_id(...)` / `... if x else await deps.get_tenant_id(...)`:
    tenant resolution another value can short-circuit, so a session's pinned tenant is bypassed.
    (`deps.get_tenant_id(request, tenant_id or tenant)` is fine: the `or` is inside the call.)"""
    found: list[str] = []

    class _Finder(ast.NodeVisitor):
        def __init__(self) -> None:
            self.functions: list[str] = []

        def visit_AsyncFunctionDef(self, node: ast.AST) -> None:
            self.functions.append(node.name)  # type: ignore[attr-defined]
            self.generic_visit(node)
            self.functions.pop()

        visit_FunctionDef = visit_AsyncFunctionDef

        def _flag_if_wrapping(self, node: ast.AST, operands: list[ast.AST]) -> None:
            if any(_is_get_tenant_id_call(child) for operand in operands for child in ast.walk(operand)):
                where = self.functions[-1] if self.functions else "<module>"
                found.append(f"{filename}:{node.lineno} {where}: {ast.unparse(node)}")  # type: ignore[attr-defined]

        def visit_BoolOp(self, node: ast.BoolOp) -> None:
            self._flag_if_wrapping(node, list(node.values))
            self.generic_visit(node)

        def visit_IfExp(self, node: ast.IfExp) -> None:
            self._flag_if_wrapping(node, [node.body, node.orelse])
            self.generic_visit(node)

    _Finder().visit(ast.parse(source, filename=filename))
    return found


def test_no_route_short_circuits_get_tenant_id() -> None:
    """Static audit: no route resolves its tenant as `tenant or await deps.get_tenant_id(...)`
    (the old /attachments and /image-proxy bypass: a `?tenant=` query overrode the session)."""
    api_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "src", "automailic", "api"))
    sources = [os.path.join(api_dir, "app.py")] + [
        os.path.join(api_dir, "routes", name)
        for name in sorted(os.listdir(os.path.join(api_dir, "routes")))
        if name.endswith(".py")
    ]
    offenders: list[str] = []
    for path in sources:
        with open(path) as fh:
            offenders += _short_circuited_tenant_resolutions(fh.read(), os.path.relpath(path, api_dir))
    assert not offenders, "BLOCKER: tenant resolution can be short-circuited:\n  " + "\n  ".join(offenders)

    # The detector itself catches the bypass idioms, and leaves the sanctioned form alone.
    bad = (
        "async def a(request, tenant, tenant_id):\n"
        "    resolved = tenant or await deps.get_tenant_id(request, tenant_id)\n"
        "async def b(request, tenant, tenant_id):\n"
        "    return tenant if tenant else await deps.get_tenant_id(request, tenant_id)\n"
    )
    assert len(_short_circuited_tenant_resolutions(bad)) == 2
    good = "async def c(request, tenant, tenant_id):\n    return await deps.get_tenant_id(request, tenant_id or tenant)\n"
    assert _short_circuited_tenant_resolutions(good) == []


def test_mail_query_tenant_cannot_override_the_session_tenant(tmp_path) -> None:
    """A tenant_a session sending `?tenant=tenant_b` to the header-less mail routes is a 403
    (before: the query value won and tenant_b's attachment bytes came back)."""
    runtime, _fake_a, fake_b = _seed_two_tenant_runtime(tmp_path)
    fake_b.messages["provider-msg-1"] = make_raw_message()
    fake_b.attachment_bytes = {"att-1": b"tenant-b-secret"}

    async def connect(tenant: str, mailbox_id: str, user_id: str, address: str) -> None:
        ref = f"email.connection.{mailbox_id}"
        await runtime.persistence.set_config(
            tenant,
            ref,
            {
                "provider": "fake",
                "driver_config": {"mailbox_id": mailbox_id, "email_address": address},
                "credentials": {"kind": "password", "values": {"username": address, "password": "secret"}},
            },
        )
        await runtime.persistence.upsert_mailbox(
            Mailbox(
                id=mailbox_id, tenant_id=tenant, user_id=user_id, provider="fake", address=address, connection_config_ref=ref
            )
        )

    asyncio.run(connect("tenant_a", "mailbox_a", "user_a", "ops@example.com"))
    asyncio.run(connect("tenant_b", "mailbox_b", "user_b", "ops_b@example.com"))
    verifier =_FakeVerifier(VerifiedIdentity(email="ops@example.com", provider="microsoft"))
    app = create_app(runtime, ApiSettings(docs_enabled=False), identity_verifiers={"microsoft": verifier})
    attachment_b = "/api/mail/mailbox_b/messages/provider-msg-1/attachments/att-1"

    with TestClient(app) as client:
        _mint_session_cookie(client, app, tmp_path, "tenant_a", "ops@example.com")
        stolen = client.get(attachment_b, params={"tenant": "tenant_b"})
        assert stolen.status_code == 403, stolen.text
        assert b"tenant-b-secret" not in stolen.content
        proxied = client.get(
            "/api/mail/mailbox_b/image-proxy", params={"url": "https://example.com/pixel.png", "tenant": "tenant_b"}
        )
        assert proxied.status_code == 403, proxied.text
        # The session's own tenant in the query is fine: that is what plain links send.
        own = client.get("/api/mail/mailbox_a/messages/provider-msg-1/attachments/att-1", params={"tenant": "tenant_a"})
        assert own.status_code == 200, own.text

    # Trusted host (no session): the query tenant still stands in for the missing header.
    with TestClient(app) as anonymous:
        trusted = anonymous.get(attachment_b, params={"tenant": "tenant_b"})
        assert trusted.status_code == 200 and trusted.content == b"tenant-b-secret"
