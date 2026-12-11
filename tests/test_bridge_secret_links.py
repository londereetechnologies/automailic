"""Claude Code bridge — one-time links for entering a secret without it passing through Claude.

docs/claude-admin-console.md. The console (``admin:read``) sees what automailic is waiting for
(``secrets_needed``) and gets a single-use, 15-minute link. The operator types the value into
automailic's own page. The value never appears in any response. In server mode the page needs a
signed-in person with authority over that secret; an app token can never use it.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.bridge.secret_links import create_link, parse_form, pending_fields
from automailic.domain import utc_now
from automailic.runtime_bootstrap import AgentRuntimeProvider

from tests.support_bridge import TENANT, USER, bearer, register_app, seed_bridge_runtime
from tests.test_bridge_admin_console import CONSOLE, _seed_other_user
from tests.test_route_authority import _login

SECRET = "sk-test-DO-NOT-ECHO-4471"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def _await_model_key(runtime) -> None:
    """The assistant is configured but has no key: automailic opens a pending secure-input request.
    The base URL is a local dead end, so nothing ever calls out with the test key."""
    asyncio.run(
        runtime.setup_service.configure_agent_runtime_bootstrap(
            TENANT,
            enabled=True,
            provider=AgentRuntimeProvider.OPENAI_COMPATIBLE,
            model="test-model",
            base_url="http://127.0.0.1:9/v1",
            actor="test",
        )
    )


def _status(client: TestClient, token: str) -> dict:
    response = client.get("/api/bridge/admin/status", headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()


def test_model_key_through_a_one_time_link(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _await_model_key(runtime)
    _app, token = register_app(runtime, scopes=CONSOLE)
    _plain, plain = register_app(runtime, name="No admin")
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))

    (needed,) = _status(client, token)["attention"]["secrets_needed"]
    assert needed["field_name"] == "api_key" and needed["for"] == "agent_runtime"
    assert client.post("/api/bridge/admin/secret-link", headers=bearer(plain), json={"request_id": needed["request_id"]}).status_code == 403
    assert client.post("/api/bridge/admin/secret-link", headers=bearer(token), json={"request_id": "nope"}).status_code == 404

    link = client.post("/api/bridge/admin/secret-link", headers=bearer(token), json={"request_id": needed["request_id"]})
    assert link.status_code == 200, link.text
    url = link.json()["url"]
    assert url.startswith(f"http://testserver/secret-entry/{TENANT}/")
    path = urlparse(url).path

    page = client.get(path)
    assert page.status_code == 200 and "<form method='post'>" in page.text and "type='password'" in page.text
    assert page.headers["cache-control"] == "no-store" and page.headers["referrer-policy"] == "same-origin"
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert client.get(path, headers=bearer(token)).status_code == 403  # an app token can never use the page

    # What a browser sends for this form: under "same-origin" the page's real Origin. Under the old
    # "no-referrer" it sent ``Origin: null``, which the host/Origin guard refuses.
    assert client.post(path, content=f"field__api_key={SECRET}", headers={**FORM, "Origin": "null"}).status_code == 403
    saved = client.post(path, content=f"field__api_key={SECRET}", headers={**FORM, "Origin": "http://testserver"})
    assert saved.status_code == 200 and "Saved" in saved.text
    assert SECRET not in saved.text and SECRET not in link.text and SECRET not in page.text
    status = _status(client, token)
    assert status["assistant"]["api_key_configured"] is True and status["attention"]["secrets_needed"] == []
    assert SECRET not in str(status)
    assert asyncio.run(runtime.persistence.get_config(TENANT, "agent.runtime.secret.default.api_key")) == SECRET
    assert client.post(path, content=f"field__api_key={SECRET}x", headers=FORM).status_code == 410  # single use
    assert asyncio.run(runtime.persistence.get_config(TENANT, "agent.runtime.secret.default.api_key")) == SECRET


def test_links_expire_and_blank_submissions_keep_the_form(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _await_model_key(runtime)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    (request,) = asyncio.run(runtime.setup_service.list_secure_input_requests(TENANT))

    stale, _ = asyncio.run(
        create_link(
            runtime.persistence, TENANT, request_id=request.id, bundle_key=None, created_for=USER, app_id=None,
            now=utc_now() - timedelta(minutes=16),
        )
    )
    assert client.get(f"/secret-entry/{TENANT}/{stale}").status_code == 410
    fresh, _ = asyncio.run(
        create_link(runtime.persistence, TENANT, request_id=request.id, bundle_key=None, created_for=USER, app_id=None)
    )
    blank = client.post(f"/secret-entry/{TENANT}/{fresh}", content="field__api_key=", headers=FORM)
    assert blank.status_code == 422 and "<form" in blank.text  # nothing entered: the form again, link still alive
    assert client.get(f"/secret-entry/{TENANT}/{fresh}").status_code == 200
    assert client.get(f"/secret-entry/{TENANT}/not-a-real-nonce").status_code == 410


def test_server_mode_needs_a_signed_in_person_with_authority(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _seed_other_user(runtime)  # user_z: no roles
    _await_model_key(runtime)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False, require_session=True)))
    (request,) = asyncio.run(runtime.setup_service.list_secure_input_requests(TENANT))
    nonce, _ = asyncio.run(
        create_link(runtime.persistence, TENANT, request_id=request.id, bundle_key=None, created_for=USER, app_id=None)
    )
    path = f"/secret-entry/{TENANT}/{nonce}"

    assert client.get(path).status_code == 401  # sign in first
    as_z = _login(runtime, "user_z")
    assert client.get(path, headers=as_z).status_code == 403  # the model key is a workspace secret
    assert client.post(path, headers={**as_z, **FORM}, content=f"field__api_key={SECRET}").status_code == 403
    as_a = _login(runtime, USER)  # org admin
    assert client.get(path, headers=as_a).status_code == 200
    saved = client.post(path, headers={**as_a, **FORM}, content=f"field__api_key={SECRET}")
    assert saved.status_code == 200 and SECRET not in saved.text
    assert asyncio.run(runtime.persistence.get_config(TENANT, "agent.runtime.secret.default.api_key")) == SECRET


def test_form_parsing_and_bundles_units() -> None:
    assert parse_form(b"field__api_key=abc&other=x&field__empty=&field__pw=p%26w") == {"api_key": "abc", "pw": "p&w"}
    one = SimpleNamespace(id="r1", bundle_key=None)
    graph = [SimpleNamespace(id=f"g{i}", bundle_key="secure_input.bundle.mailbox.primary") for i in range(3)]
    assert pending_fields([one, *graph], {"request_id": "r1", "bundle_key": None}) == [one]
    assert pending_fields([one, *graph], {"request_id": "g0", "bundle_key": "secure_input.bundle.mailbox.primary"}) == graph


def test_status_hides_other_users_mailbox_secrets(tmp_path) -> None:
    """A pending credential for someone else's mailbox is theirs: not listed, and no link for it."""
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _seed_other_user(runtime)

    async def pending_for(mailbox_id: str) -> str:
        from automailic.setup.models import SecureFieldSpec  # noqa: PLC0415

        record = await runtime.setup_service._create_secure_input_request(
            TENANT, SecureFieldSpec(name="password", description=f"Password for {mailbox_id}"),
            target_config_key=f"email.credentials.{mailbox_id}", bundle_key=None, conversation_id=None,
            metadata={"mailbox_id": mailbox_id}, actor="test", source_kind="system",
        )
        return record.id

    mine, theirs = asyncio.run(pending_for("mailbox_a")), asyncio.run(pending_for("mailbox_z"))
    _app, token = register_app(runtime, scopes=CONSOLE)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    listed = {item["request_id"] for item in _status(client, token)["attention"]["secrets_needed"]}
    assert mine in listed and theirs not in listed
    assert client.post("/api/bridge/admin/secret-link", headers=bearer(token), json={"request_id": theirs}).status_code == 404
