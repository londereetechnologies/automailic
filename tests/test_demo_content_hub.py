"""Castle & Compass Content Hub: a hosted MCP server behind OAuth 2.1 (demo/travel_agency/hosted).

Real HTTP against uvicorn threads (``serve_in_thread``): discovery metadata, dynamic client
registration, the authorization endpoint (error page vs. redirect, consent), the token
endpoint (PKCE, single-use codes, refresh rotation with reuse detection, client
authentication), revocation, the resource server's 401/403 challenges, and real MCP
sessions through the SDK's streamable-HTTP client — including the SDK's own OAuth client
doing discovery, registration, authorization and scope step-up by itself. OpenID Connect
(id_token verified against the JWKS with PyJWT, UserInfo) and the whoami tool at the end.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import html
import json
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("mcp")

import httpx  # noqa: E402
import jwt  # noqa: E402  (PyJWT: a dependency of mcp)
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from mcp.shared._httpx_utils import create_mcp_http_client  # noqa: E402

DEMO_ROOT = Path(__file__).resolve().parents[1] / "demo" / "travel_agency"
if str(DEMO_ROOT) not in sys.path:
    sys.path.insert(0, str(DEMO_ROOT))

from agency_tools import content_data  # noqa: E402
from agency_tools.pricing import OFFERS, RESORTS  # noqa: E402
from hosted.content_hub import serve_in_thread  # noqa: E402

REDIRECT = "http://127.0.0.1:7777/callback"
ACCEPT = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "probe", "version": "0"}},
}
TOOLS = {"search_content", "get_article", "list_assets", "get_asset", "publish_document", "list_published", "whoami"}
ALEX = {"email": "alex@castleandcompass.example", "name": "Alex Rivera"}


class Clock:
    """A settable clock the hub reads instead of time.time()."""

    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(scope="module")
def clock() -> Clock:
    return Clock()


@pytest.fixture(scope="module")
def hub(clock: Clock) -> Any:
    """The default hub: dynamic registration, consent screen, rotation on, fake clock."""
    with serve_in_thread(clock=clock) as server:
        yield server


@pytest.fixture
def http(hub: Any) -> Any:
    with httpx.Client(base_url=hub.base_url, follow_redirects=False, timeout=10) as client:
        yield client


# ----------------------------------------------------------------------- helpers


def register(http: httpx.Client, **metadata: Any) -> dict[str, Any]:
    body = {"redirect_uris": [REDIRECT], "client_name": "Test Agent", "token_endpoint_auth_method": "none", **metadata}
    response = http.post("/register", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def authorize_params(server: Any, client: dict[str, Any], challenge: str, **overrides: Any) -> dict[str, str]:
    params = {
        "response_type": "code",
        "client_id": client["client_id"],
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": server.mcp_url,
        "state": "state-123",
        "scope": "content.read",
    }
    params.update(overrides)
    return {key: value for key, value in params.items() if value is not None}


def redirect_query(response: httpx.Response) -> dict[str, str]:
    assert response.status_code == 302, response.text
    return {key: values[0] for key, values in parse_qs(urlsplit(response.headers["location"]).query).items()}


def nonce_of(page: httpx.Response) -> str:
    match = re.search(r'name="nonce" value="([^"]+)"', page.text)
    assert match, page.text
    return match.group(1)


def approve(http: httpx.Client, params: dict[str, str], decision: str = "allow") -> httpx.Response:
    """GET /authorize, then click Allow/Deny on the consent screen (or pass through auto-approve)."""
    page = http.get("/authorize", params=params)
    if page.status_code == 302:  # --auto-approve
        return page
    assert page.status_code == 200, page.text
    return http.post("/authorize/decision", data={"nonce": nonce_of(page), "decision": decision})


def authorize(http: httpx.Client, server: Any, client: dict[str, Any], **overrides: Any) -> tuple[str, str]:
    """A completed authorization: (code, code_verifier)."""
    verifier, challenge = pkce()
    return redirect_query(approve(http, authorize_params(server, client, challenge, **overrides)))["code"], verifier


def exchange(http: httpx.Client, server: Any, client: dict[str, Any], code: str, verifier: str, **overrides: Any) -> httpx.Response:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "client_id": client["client_id"],
        "code_verifier": verifier,
        "resource": server.mcp_url,
    }
    data.update(overrides)
    return http.post("/token", data={key: value for key, value in data.items() if value is not None})


def signed_in(http: httpx.Client, server: Any, *, scope: str = "content.read", **metadata: Any) -> tuple[dict, dict]:
    """Register, consent and exchange: (client, token response)."""
    client = register(http, **metadata)
    code, verifier = authorize(http, server, client, scope=scope)
    response = exchange(http, server, client, code, verifier)
    assert response.status_code == 200, response.text
    return client, response.json()


def refresh(http: httpx.Client, server: Any, client: dict[str, Any], token: str, **extra: str) -> httpx.Response:
    data = {"grant_type": "refresh_token", "refresh_token": token, "client_id": client["client_id"], "resource": server.mcp_url}
    return http.post("/token", data={**data, **extra})


def probe(http: httpx.Client, token: str, message: Any = INITIALIZE) -> httpx.Response:
    """POST one JSON-RPC message to /mcp with a bearer token."""
    return http.post("/mcp", json=message, headers={**ACCEPT, "Authorization": f"Bearer {token}"})


@contextlib.asynccontextmanager
async def mcp_session(server: Any, token: str) -> AsyncIterator[ClientSession]:
    async with create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as client:
        async with streamable_http_client(server.mcp_url, http_client=client) as (read, write, _session_id):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


# --------------------------------------------------------------------- discovery


def test_protected_resource_metadata_is_served_at_both_well_known_paths(hub: Any, http: httpx.Client) -> None:
    expected = {
        "resource": f"{hub.base_url}/mcp",
        "authorization_servers": [hub.base_url],
        "scopes_supported": ["content.read", "content.write"],
        "bearer_methods_supported": ["header"],
        "resource_name": "Castle & Compass Content Hub",
    }
    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        response = http.get(path)
        assert response.status_code == 200
        assert response.json() == expected


def test_authorization_server_metadata(hub: Any, http: httpx.Client) -> None:
    base = hub.base_url
    metadata = http.get("/.well-known/oauth-authorization-server").json()
    assert metadata["issuer"] == base and not base.endswith("/")
    assert metadata["authorization_endpoint"] == f"{base}/authorize"
    assert metadata["token_endpoint"] == f"{base}/token"
    assert metadata["registration_endpoint"] == f"{base}/register"
    assert metadata["revocation_endpoint"] == f"{base}/revoke"
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert metadata["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert metadata["response_types_supported"] == ["code"]
    assert metadata["token_endpoint_auth_methods_supported"] == ["none", "client_secret_post", "client_secret_basic"]
    assert metadata["scopes_supported"] == ["content.read", "content.write", "openid", "email", "profile"]
    assert metadata["authorization_response_iss_parameter_supported"] is True
    assert http.get("/.well-known/openid-configuration").json() == metadata


# ------------------------------------------------------------ client registration


def test_dynamic_client_registration(http: httpx.Client) -> None:
    public = register(http, client_name="Trip Planner", scope="content.read", client_uri="https://planner.example")
    assert public["client_id"].startswith("cch_client_") and isinstance(public["client_id_issued_at"], int)
    assert "client_secret" not in public and "client_secret_expires_at" not in public
    assert public["token_endpoint_auth_method"] == "none"
    assert public["redirect_uris"] == [REDIRECT]
    assert public["grant_types"] == ["authorization_code", "refresh_token"]
    assert public["response_types"] == ["code"]
    assert (public["client_name"], public["scope"], public["client_uri"]) == ("Trip Planner", "content.read", "https://planner.example")

    # token_endpoint_auth_method defaults to client_secret_basic (RFC 7591 §2): a secret is issued
    response = http.post("/register", json={"redirect_uris": ["https://planner.example/oauth/callback", "http://localhost:3000/cb"]})
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    confidential = response.json()
    assert confidential["token_endpoint_auth_method"] == "client_secret_basic"
    assert confidential["client_secret"] and confidential["client_secret_expires_at"] == 0
    assert confidential["client_id"] != public["client_id"]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"redirect_uris": ["http://planner.example/callback"]}, "invalid_redirect_uri"),  # http only for loopback
        ({"redirect_uris": ["https://planner.example/cb#fragment"]}, "invalid_redirect_uri"),
        ({"redirect_uris": ["com.example.app:/callback"]}, "invalid_redirect_uri"),
        ({"redirect_uris": []}, "invalid_redirect_uri"),
        ({"client_name": "No redirect URIs"}, "invalid_redirect_uri"),
        ({"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "private_key_jwt"}, "invalid_client_metadata"),
        ({"redirect_uris": [REDIRECT], "grant_types": ["client_credentials"]}, "invalid_client_metadata"),
        ({"redirect_uris": [REDIRECT], "scope": "content.admin"}, "invalid_client_metadata"),
    ],
)
def test_registration_rejects_bad_metadata(http: httpx.Client, body: dict[str, Any], error: str) -> None:
    response = http.post("/register", json=body)
    assert response.status_code == 400
    assert response.json()["error"] == error


# ------------------------------------------------------------------- /authorize


def test_authorize_shows_an_error_page_instead_of_redirecting_to_unknown_clients_or_uris(hub: Any, http: httpx.Client) -> None:
    client = register(http)
    _verifier, challenge = pkce()
    for params in (
        authorize_params(hub, {"client_id": "cch_client_unknown"}, challenge),
        authorize_params(hub, client, challenge, client_id=None),
        authorize_params(hub, client, challenge, redirect_uri="http://127.0.0.1:7777/somewhere-else"),
        authorize_params(hub, client, challenge, redirect_uri="https://attacker.example/callback"),
    ):
        response = http.get("/authorize", params=params)
        assert response.status_code == 400
        assert "location" not in response.headers
        assert response.headers["content-type"].startswith("text/html")
        assert "Castle &amp; Compass Content Hub" in response.text


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"resource": "http://127.0.0.1:1/mcp"}, "invalid_target"),
        ({"resource": None}, "invalid_target"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"scope": "content.read content.admin"}, "invalid_scope"),
    ],
)
def test_authorize_errors_redirect_back_with_state_and_iss(hub: Any, http: httpx.Client, overrides: dict, error: str) -> None:
    client = register(http)
    _verifier, challenge = pkce()
    query = redirect_query(http.get("/authorize", params=authorize_params(hub, client, challenge, **overrides)))
    assert query["error"] == error
    assert (query["state"], query["iss"]) == ("state-123", hub.base_url)
    assert "code" not in query


def test_loopback_redirect_uris_may_use_any_port(hub: Any, http: httpx.Client) -> None:
    client = register(http, redirect_uris=["http://127.0.0.1/callback"])
    ephemeral = "http://127.0.0.1:54321/callback"
    code, verifier = authorize(http, hub, client, redirect_uri=ephemeral)
    assert exchange(http, hub, client, code, verifier, redirect_uri=ephemeral).status_code == 200
    # ...but the token request must repeat the redirect_uri actually used
    code, verifier = authorize(http, hub, client, redirect_uri=ephemeral)
    response = exchange(http, hub, client, code, verifier, redirect_uri="http://127.0.0.1/callback")
    assert response.json()["error"] == "invalid_grant"


def test_consent_screen_allow_and_deny(hub: Any, http: httpx.Client) -> None:
    client = register(http, client_name="Trip Planner <b>")
    verifier, challenge = pkce()
    page = http.get("/authorize", params=authorize_params(hub, client, challenge, scope="content.read content.write"))
    assert page.status_code == 200
    assert page.headers["x-frame-options"] == "DENY" and page.headers["cache-control"] == "no-store"
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page.text)).split())
    assert "Castle & Compass Content Hub" in text
    assert "Signed in as alex@castleandcompass.example" in text
    assert "Trip Planner <b> wants to:" in text
    assert "Read content (articles, images)" in text and "Publish documents" in text
    assert "Trip Planner &lt;b&gt;" in page.text  # the client's name is escaped

    nonce = nonce_of(page)
    allowed = http.post("/authorize/decision", data={"nonce": nonce, "decision": "allow"})
    assert allowed.headers["location"].startswith(REDIRECT + "?")
    query = redirect_query(allowed)
    assert set(query) == {"code", "state", "iss"}
    assert (query["state"], query["iss"]) == ("state-123", hub.base_url)
    replayed = http.post("/authorize/decision", data={"nonce": nonce, "decision": "allow"})
    assert replayed.status_code == 400 and "location" not in replayed.headers  # the nonce is single-use
    assert exchange(http, hub, client, query["code"], verifier).json()["scope"] == "content.read content.write"

    _verifier, challenge = pkce()
    page = http.get("/authorize", params=authorize_params(hub, client, challenge))  # read only
    assert "Read content (articles, images)" in page.text and "Publish documents" not in page.text
    denied = redirect_query(http.post("/authorize/decision", data={"nonce": nonce_of(page), "decision": "deny"}))
    assert denied["error"] == "access_denied"
    assert (denied["state"], denied["iss"]) == ("state-123", hub.base_url)


# ------------------------------------------------------------------------ /token


def test_authorization_codes_are_single_use_and_a_replay_revokes_their_tokens(hub: Any, http: httpx.Client) -> None:
    client = register(http)
    code, verifier = authorize(http, hub, client)
    first = exchange(http, hub, client, code, verifier)
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    tokens = first.json()
    assert set(tokens) == {"access_token", "token_type", "expires_in", "refresh_token", "scope"}
    assert (tokens["token_type"], tokens["expires_in"], tokens["scope"]) == ("Bearer", 3600, "content.read")
    assert probe(http, tokens["access_token"]).status_code == 200

    replay = exchange(http, hub, client, code, verifier)
    assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
    assert probe(http, tokens["access_token"]).status_code == 401  # RFC 6749 §4.1.2
    assert refresh(http, hub, client, tokens["refresh_token"]).json()["error"] == "invalid_grant"


def test_token_endpoint_checks_pkce_redirect_uri_resource_and_client(hub: Any, http: httpx.Client) -> None:
    client, other = register(http), register(http)
    for overrides, status, error in [
        ({"code_verifier": secrets.token_urlsafe(48)}, 400, "invalid_grant"),  # PKCE mismatch
        ({"code_verifier": None}, 400, "invalid_request"),
        ({"redirect_uri": "http://127.0.0.1:7777/other"}, 400, "invalid_grant"),
        ({"resource": None}, 400, "invalid_target"),
        ({"resource": "http://127.0.0.1:1/mcp"}, 400, "invalid_target"),
        ({"client_id": other["client_id"]}, 400, "invalid_grant"),
        ({"client_id": "cch_client_unknown"}, 401, "invalid_client"),
    ]:
        code, verifier = authorize(http, hub, client)
        response = exchange(http, hub, client, code, verifier, **overrides)
        assert (response.status_code, response.json()["error"]) == (status, error), overrides
    assert http.post("/token", data={"grant_type": "password", "client_id": client["client_id"]}).json()["error"] == "unsupported_grant_type"
    assert http.post("/token", data={"client_id": client["client_id"]}).json()["error"] == "invalid_request"
    assert http.post("/token", json={"grant_type": "authorization_code"}).json()["error"] == "invalid_request"


def test_authorization_codes_expire_after_60_seconds(hub: Any, http: httpx.Client, clock: Clock) -> None:
    client = register(http)
    code, verifier = authorize(http, hub, client)
    clock.advance(61)
    response = exchange(http, hub, client, code, verifier)
    assert response.json()["error"] == "invalid_grant" and "expired" in response.json()["error_description"]


def test_refresh_token_rotation_and_reuse_detection(hub: Any, http: httpx.Client) -> None:
    client, tokens = signed_in(http, hub, scope="content.read content.write")
    first = refresh(http, hub, client, tokens["refresh_token"])
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    rotated = first.json()
    assert rotated["refresh_token"] != tokens["refresh_token"]
    assert rotated["scope"] == "content.read content.write"
    narrowed = refresh(http, hub, client, rotated["refresh_token"], scope="content.read")  # narrowing is allowed
    assert narrowed.json()["scope"] == "content.read"
    latest = narrowed.json()
    assert refresh(http, hub, client, latest["refresh_token"], scope="content.read content.admin").json()["error"] == "invalid_scope"
    assert probe(http, latest["access_token"]).status_code == 200

    reuse = refresh(http, hub, client, tokens["refresh_token"])  # an already-rotated token: treated as stolen
    assert reuse.status_code == 400 and reuse.json()["error"] == "invalid_grant"
    assert "reuse" in reuse.json()["error_description"]
    assert refresh(http, hub, client, latest["refresh_token"]).json()["error"] == "invalid_grant"  # the family is revoked
    for access_token in (tokens["access_token"], rotated["access_token"], latest["access_token"]):
        assert probe(http, access_token).status_code == 401


def test_refresh_tokens_stay_valid_when_rotation_is_off() -> None:
    with serve_in_thread(rotate_refresh_tokens=False, auto_approve=True) as server:
        with httpx.Client(base_url=server.base_url, follow_redirects=False, timeout=10) as http:
            client, tokens = signed_in(http, server)
            for _ in range(2):
                response = refresh(http, server, client, tokens["refresh_token"])
                assert response.status_code == 200
                assert response.json()["refresh_token"] == tokens["refresh_token"]
                assert response.json()["access_token"] != tokens["access_token"]


def test_confidential_clients_must_use_their_registered_auth_method(hub: Any, http: httpx.Client) -> None:
    basic = register(http, token_endpoint_auth_method="client_secret_basic")
    post = register(http, token_endpoint_auth_method="client_secret_post")

    def token_request(client: dict, *, auth: tuple[str, str] | None = None, **form: str) -> httpx.Response:
        code, verifier = authorize(http, hub, client)
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": verifier, "resource": hub.mcp_url}
        return http.post("/token", data={**data, **form}, auth=auth)

    assert token_request(basic, auth=(basic["client_id"], basic["client_secret"])).status_code == 200
    wrong_secret = token_request(basic, auth=(basic["client_id"], "not-the-secret"))
    assert (wrong_secret.status_code, wrong_secret.json()["error"]) == (401, "invalid_client")
    assert wrong_secret.headers["www-authenticate"].startswith("Basic realm=")
    in_body = token_request(basic, client_id=basic["client_id"], client_secret=basic["client_secret"])
    assert (in_body.status_code, in_body.json()["error"]) == (401, "invalid_client")  # registered for basic

    assert token_request(post, client_id=post["client_id"], client_secret=post["client_secret"]).status_code == 200
    assert token_request(post, client_id=post["client_id"]).status_code == 401  # secret missing
    both = token_request(post, auth=(post["client_id"], post["client_secret"]), client_secret=post["client_secret"])
    assert both.json()["error"] == "invalid_request"  # one authentication method per request


def test_preregistered_client_with_client_secret_basic_when_registration_is_off() -> None:
    settings = {"dcr_enabled": False, "client_id": "automailic-dev", "client_secret": "s3cret-value", "auto_approve": True}
    with serve_in_thread(**settings) as server:
        with httpx.Client(base_url=server.base_url, follow_redirects=False, timeout=10) as http:
            assert "registration_endpoint" not in http.get("/.well-known/oauth-authorization-server").json()
            assert http.post("/register", json={"redirect_uris": [REDIRECT]}).status_code == 404

            client = {"client_id": "automailic-dev"}
            callback = "http://127.0.0.1:4321/oauth/callback"  # no --redirect-uri: any loopback URI
            verifier, challenge = pkce()
            query = redirect_query(http.get("/authorize", params=authorize_params(server, client, challenge, redirect_uri=callback)))
            assert query["iss"] == server.base_url
            data = {"grant_type": "authorization_code", "code": query["code"], "redirect_uri": callback, "code_verifier": verifier, "resource": server.mcp_url}
            response = http.post("/token", data=data, auth=("automailic-dev", "s3cret-value"))
            assert response.status_code == 200, response.text
            tokens = response.json()
            assert probe(http, tokens["access_token"]).status_code == 200

            renewed = http.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}, auth=("automailic-dev", "s3cret-value"))
            assert renewed.status_code == 200
            denied = http.post("/token", data={"grant_type": "refresh_token", "refresh_token": renewed.json()["refresh_token"]}, auth=("automailic-dev", "wrong"))
            assert (denied.status_code, denied.json()["error"]) == (401, "invalid_client")
            assert denied.headers["www-authenticate"] == 'Basic realm="Castle & Compass Content Hub"'

            unknown = http.get("/authorize", params=authorize_params(server, {"client_id": "someone-else"}, challenge, redirect_uri=callback))
            assert unknown.status_code == 400 and "location" not in unknown.headers
            remote = http.get("/authorize", params=authorize_params(server, client, challenge, redirect_uri="https://elsewhere.example/cb"))
            assert remote.status_code == 400 and "location" not in remote.headers


def test_revocation(hub: Any, http: httpx.Client) -> None:
    client, tokens = signed_in(http, hub)
    revoke = {"token": tokens["access_token"], "token_type_hint": "access_token", "client_id": client["client_id"]}
    response = http.post("/revoke", data=revoke)
    assert response.status_code == 200 and response.content == b""
    assert probe(http, tokens["access_token"]).status_code == 401
    renewed = refresh(http, hub, client, tokens["refresh_token"])  # revoking an access token leaves its grant alone
    assert renewed.status_code == 200

    fresh = renewed.json()
    assert http.post("/revoke", data={"token": fresh["refresh_token"], "client_id": client["client_id"]}).status_code == 200
    assert probe(http, fresh["access_token"]).status_code == 401  # a refresh token takes its whole family with it
    assert refresh(http, hub, client, fresh["refresh_token"]).json()["error"] == "invalid_grant"
    assert http.post("/revoke", data={"token": "cch_at_unknown", "client_id": client["client_id"]}).status_code == 200


# ------------------------------------------------------------- resource server


def test_mcp_endpoint_challenges_missing_and_invalid_tokens(hub: Any, http: httpx.Client, clock: Clock) -> None:
    metadata = f"{hub.base_url}/.well-known/oauth-protected-resource/mcp"
    missing = http.post("/mcp", json=INITIALIZE, headers=ACCEPT)
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == f'Bearer resource_metadata="{metadata}", scope="content.read"'
    assert http.get("/mcp", headers=ACCEPT).status_code == 401
    assert http.delete("/mcp").status_code == 401

    invalid = f'Bearer error="invalid_token", resource_metadata="{metadata}", scope="content.read"'
    wrong_audience = hub.mint_tokens(resource="http://127.0.0.1:1/mcp")
    for token in ("cch_at_not-a-real-token", wrong_audience["access_token"], hub.mint_tokens()["refresh_token"]):
        response = probe(http, token)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == invalid
        assert response.json()["error"] == "invalid_token"

    expiring = hub.mint_tokens()["access_token"]
    assert probe(http, expiring).status_code == 200
    clock.advance(3601)
    expired = probe(http, expiring)
    assert expired.status_code == 401 and expired.headers["www-authenticate"] == invalid
    assert "expired" in expired.json()["error_description"]


def test_publish_document_requires_the_write_scope(hub: Any, http: httpx.Client) -> None:
    metadata = f"{hub.base_url}/.well-known/oauth-protected-resource/mcp"
    arguments = {"title": "t", "filename": "t.txt", "mime_type": "text/plain", "document_base64": "aGk="}
    publish = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "publish_document", "arguments": arguments}}
    reader = hub.mint_tokens("content.read")["access_token"]
    for message in (publish, [publish]):  # a single message or a batch
        response = probe(http, reader, message)
        assert response.status_code == 403
        assert response.headers["www-authenticate"] == (
            f'Bearer error="insufficient_scope", scope="content.read content.write", resource_metadata="{metadata}"'
        )
        assert response.json()["error"] == "insufficient_scope"
    # Past the gate, a message without a session gets the transport's 400 — not a 401/403.
    search = {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "search_content", "arguments": {"query": "x"}}}
    assert probe(http, reader, search).status_code == 400
    assert probe(http, hub.mint_tokens("content.read content.write")["access_token"], publish).status_code == 400


def test_mcp_sessions_are_bound_to_the_oauth_client_that_created_them(hub: Any, http: httpx.Client) -> None:
    created = probe(http, hub.mint_tokens()["access_token"])
    assert created.status_code == 200
    headers = {**ACCEPT, "Mcp-Session-Id": created.headers["mcp-session-id"], "MCP-Protocol-Version": "2025-06-18"}
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    same_client = hub.mint_tokens()["access_token"]  # e.g. after a refresh
    assert http.post("/mcp", json=ping, headers={**headers, "Authorization": f"Bearer {same_client}"}).status_code == 200
    other_client = hub.mint_tokens(client_id=register(http)["client_id"])["access_token"]
    assert http.post("/mcp", json=ping, headers={**headers, "Authorization": f"Bearer {other_client}"}).status_code == 404


def test_authenticated_mcp_session_reads_content(hub: Any, http: httpx.Client) -> None:
    _client, tokens = signed_in(http, hub)  # a real OAuth flow; read-only scope

    async def run() -> tuple[list[str], dict[str, Any]]:
        async with mcp_session(hub, tokens["access_token"]) as session:
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert set(tools) == TOOLS
            assert tools["search_content"].annotations.readOnlyHint is True
            assert tools["publish_document"].annotations.readOnlyHint is False
            schema = tools["publish_document"].inputSchema
            assert schema["properties"]["document_base64"]["contentEncoding"] == "base64"
            assert set(schema["required"]) == {"title", "filename", "mime_type", "document_base64"}

            found = (await session.call_tool("search_content", {"query": "polynesian monorail"})).structuredContent
            assert found["results"][0]["article_id"] == "resort-polynesian"
            assert found["results"][0]["snippet"]
            article = (await session.call_tool("get_article", {"article_id": "resort-polynesian"})).structuredContent
            assert "## Client-ready blurb" in article["body_markdown"]
            assert article["image_urls"] == [f"{hub.base_url}/assets/lagoon-palms.jpg", f"{hub.base_url}/assets/fireworks-night.jpg"]

            assets = (await session.call_tool("list_assets", {})).structuredContent["assets"]
            assert {asset["asset_id"] for asset in assets} == set(content_data.ASSETS)
            logo = next(asset for asset in assets if asset["asset_id"] == "brand-logo")
            assert logo["url"] == f"{hub.base_url}/assets/brand-logo.png" and "guide-first-timers" in logo["used_in"]

            image = await session.call_tool("get_asset", {"asset_id": "savanna-sunset"})
            resource = image.content[1].resource
            assert (resource.mimeType, str(resource.uri)) == ("image/jpeg", f"{hub.base_url}/assets/savanna-sunset.jpg")
            data = base64.b64decode(resource.blob)
            assert data[:3] == b"\xff\xd8\xff" and image.structuredContent["size_bytes"] == len(data)

            assert (await session.call_tool("get_article", {"article_id": "nope"})).isError
            return article["image_urls"], {"savanna-sunset.jpg": data}

    image_urls, blobs = asyncio.run(run())
    for url in image_urls:  # plain, public, absolute URLs (what file.fetch downloads)
        response = httpx.get(url, timeout=10)
        assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
    assert http.get("/assets/savanna-sunset.jpg").content == blobs["savanna-sunset.jpg"]


def test_publish_document_round_trip(hub: Any, http: httpx.Client) -> None:
    _client, tokens = signed_in(http, hub, scope="content.read content.write", client_name="Proposal Bot")
    pdf = b"%PDF-1.4\n" + secrets.token_bytes(4096)

    async def run() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        async with mcp_session(hub, tokens["access_token"]) as session:
            arguments = {
                "title": "Smith Family — Vacation Proposal",
                "filename": "smith-proposal.pdf",
                "mime_type": "application/pdf",
                "document_base64": base64.b64encode(pdf).decode(),
            }
            result = await session.call_tool("publish_document", arguments)
            assert not result.isError, result.content
            bad = await session.call_tool("publish_document", {**arguments, "document_base64": "not base64!"})
            assert bad.isError
            listed = (await session.call_tool("list_published", {})).structuredContent["documents"]
            return result.structuredContent["published"], listed

    published, listed = asyncio.run(run())
    assert published["size_bytes"] == len(pdf) and published["sha256"] == hashlib.sha256(pdf).hexdigest()
    assert published["url"] == f"{hub.base_url}/published/{published['doc_id']}"
    assert published["published_by"] == "alex@castleandcompass.example via Proposal Bot"
    assert published["doc_id"] in [doc["doc_id"] for doc in listed]
    download = http.get(f"/published/{published['doc_id']}")
    assert download.status_code == 200 and download.content == pdf
    assert download.headers["content-type"] == "application/pdf"
    assert 'filename="smith-proposal.pdf"' in download.headers["content-disposition"]


def test_asset_and_published_routes(http: httpx.Client) -> None:
    for asset in content_data.ASSETS.values():
        response = http.get(f"/assets/{asset.filename}")
        assert response.status_code == 200, asset.asset_id
        assert response.headers["content-type"] == asset.mime_type
        magic = b"\x89PNG" if asset.extension == "png" else b"\xff\xd8\xff"
        assert response.content.startswith(magic)
    assert http.get("/assets/castle-sunset.png").status_code == 404
    assert http.get("/assets/nothing-here.jpg").status_code == 404
    assert http.get("/published/doc-missing").status_code == 404


# ------------------------------------------------------------- seed content


def test_seed_content_covers_every_resort_offer_and_guide() -> None:
    articles = content_data.ARTICLES.values()
    assert {a.resort_id for a in articles if a.kind == "resort"} == set(RESORTS)
    assert {a.offer_id for a in articles if a.kind == "offer"} == {offer["id"] for offer in OFFERS}
    assert {"guide-first-timers", "guide-when-to-go"} <= set(content_data.ARTICLES)
    for article in articles:
        assert 1 <= len(article.asset_ids) <= 2 and set(article.asset_ids) <= set(content_data.ASSETS)
        assert "$" not in article.body_markdown  # prices come from the pricing tools, not the CMS
    top = [article.article_id for article, _score, _snippet in content_data.search("skyliner", 3)]
    assert set(top) == {"resort-pop-century", "resort-art-of-animation", "resort-caribbean-beach"}


# ------------------------------------------------ the SDK's own OAuth client


class _MemoryStorage:
    def __init__(self) -> None:
        self.tokens: Any = None
        self.client_info: Any = None

    async def get_tokens(self) -> Any:
        return self.tokens

    async def set_tokens(self, tokens: Any) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> Any:
        return self.client_info

    async def set_client_info(self, client_info: Any) -> None:
        self.client_info = client_info


def test_sdk_oauth_client_discovers_registers_authorizes_and_steps_up() -> None:
    """Given only the MCP URL, the MCP SDK's OAuthClientProvider finds everything else: 401 →
    resource metadata → AS metadata → DCR → PKCE authorization (auto-approved) → token; then a
    publish with a read-only token gets 403 insufficient_scope and it re-authorizes for write."""
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientMetadata
    from pydantic import AnyUrl

    with serve_in_thread(auto_approve=True) as server:
        storage = _MemoryStorage()
        authorize_urls: list[str] = []
        callbacks: list[dict[str, str]] = []

        async def redirect_handler(url: str) -> None:  # the "browser": auto-approve redirects straight back
            authorize_urls.append(url)
            async with httpx.AsyncClient(timeout=10) as browser:
                callbacks.append(redirect_query(await browser.get(url)))

        async def callback_handler() -> tuple[str, str | None]:
            query = callbacks.pop()
            assert query["iss"] == server.base_url
            return query["code"], query["state"]

        provider = OAuthClientProvider(
            server_url=server.mcp_url,
            client_metadata=OAuthClientMetadata(client_name="SDK agent", redirect_uris=[AnyUrl(REDIRECT)]),
            storage=storage,
            redirect_handler=redirect_handler,
            callback_handler=callback_handler,
        )

        async def run() -> None:
            async with create_mcp_http_client(auth=provider) as client:
                async with streamable_http_client(server.mcp_url, http_client=client) as (read, write, _session_id):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        found = await session.call_tool("search_content", {"query": "winter offer"})
                        assert found.structuredContent["results"][0]["article_id"] == "offer-winter27-all"
                        arguments = {"title": "Note", "filename": "note.txt", "mime_type": "text/plain", "document_base64": "aGVsbG8="}
                        published = await session.call_tool("publish_document", arguments)
                        assert not published.isError, published.content

        asyncio.run(run())

    queries = [parse_qs(urlsplit(url).query) for url in authorize_urls]
    assert [query["scope"] for query in queries] == [["content.read"], ["content.read content.write"]]
    for query in queries:
        assert query["resource"] == [server.mcp_url] and query["code_challenge_method"] == ["S256"]
    assert storage.client_info.token_endpoint_auth_method == "client_secret_basic" and storage.client_info.client_secret
    assert storage.tokens.scope == "content.read content.write"


# ----------------------------------------------------------------- OpenID Connect


@pytest.fixture(scope="module")
def oidc_hub() -> Any:
    """Auto-approve and the real clock, so id_tokens verify with PyJWT against wall-clock time."""
    with serve_in_thread(auto_approve=True) as server:
        yield server


@pytest.fixture
def oidc_http(oidc_hub: Any) -> Any:
    with httpx.Client(base_url=oidc_hub.base_url, follow_redirects=False, timeout=10) as client:
        yield client


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def verify_id_token(http: httpx.Client, server: Any, id_token: str, client_id: str) -> dict[str, Any]:
    """Verify as a relying party would: the JWKS key named by kid, RS256, iss, aud, exp and iat."""
    header = jwt.get_unverified_header(id_token)
    assert (header["alg"], header["typ"]) == ("RS256", "JWT")
    key = next(key for key in http.get("/.well-known/jwks.json").json()["keys"] if key["kid"] == header["kid"])
    return jwt.decode(id_token, jwt.PyJWK(key).key, algorithms=["RS256"], audience=client_id, issuer=server.base_url)


def test_openid_connect_discovery_and_jwks(oidc_hub: Any, oidc_http: httpx.Client) -> None:
    base = oidc_hub.base_url
    metadata = oidc_http.get("/.well-known/openid-configuration").json()
    assert metadata["userinfo_endpoint"] == f"{base}/userinfo"
    assert metadata["jwks_uri"] == f"{base}/.well-known/jwks.json"
    assert metadata["id_token_signing_alg_values_supported"] == ["RS256"]
    assert metadata["subject_types_supported"] == ["public"]
    assert {"openid", "email", "profile"} <= set(metadata["scopes_supported"])
    assert {"sub", "iss", "aud", "exp", "iat", "nonce", "email", "email_verified", "name"} <= set(metadata["claims_supported"])
    (key,) = oidc_http.get("/.well-known/jwks.json").json()["keys"]
    assert (key["kty"], key["alg"], key["use"]) == ("RSA", "RS256", "sig") and key["kid"] and key["n"] and key["e"]
    assert not {"d", "p", "q"} & set(key)  # the public half only
    prm = oidc_http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["scopes_supported"] == ["content.read", "content.write"]  # the resource lists only its own scopes


def test_id_token_claims_signature_and_nonce(oidc_hub: Any, oidc_http: httpx.Client) -> None:
    client = register(oidc_http)
    nonce = secrets.token_urlsafe(16)
    code, verifier = authorize(oidc_http, oidc_hub, client, scope="content.read openid email profile", nonce=nonce)
    tokens = exchange(oidc_http, oidc_hub, client, code, verifier).json()
    assert tokens["scope"] == "content.read openid email profile"
    claims = verify_id_token(oidc_http, oidc_hub, tokens["id_token"], client["client_id"])
    assert (claims["iss"], claims["aud"], claims["nonce"]) == (oidc_hub.base_url, client["client_id"], nonce)
    assert (claims["email"], claims["email_verified"], claims["name"]) == (ALEX["email"], True, ALEX["name"])
    assert claims["sub"].startswith("usr_") and claims["exp"] - claims["iat"] == 3600
    assert claims["auth_time"] <= claims["iat"]
    assert probe(oidc_http, tokens["access_token"]).status_code == 200  # still an ordinary MCP access token

    # the scope decides what is released; no nonce at /authorize, none in the id_token
    code, verifier = authorize(oidc_http, oidc_hub, client, scope="content.read openid")
    minimal_token = exchange(oidc_http, oidc_hub, client, code, verifier).json()["id_token"]
    minimal = verify_id_token(oidc_http, oidc_hub, minimal_token, client["client_id"])
    assert minimal["sub"] == claims["sub"]
    assert not {"email", "email_verified", "name", "nonce"} & set(minimal)

    header, _payload, signature = tokens["id_token"].split(".")
    forged = base64.urlsafe_b64encode(json.dumps({**claims, "email": "mallory@example.com"}).encode()).rstrip(b"=").decode()
    with pytest.raises(jwt.InvalidSignatureError):
        verify_id_token(oidc_http, oidc_hub, f"{header}.{forged}.{signature}", client["client_id"])
    with pytest.raises(jwt.InvalidAudienceError):
        verify_id_token(oidc_http, oidc_hub, tokens["id_token"], "some-other-client")


def test_refresh_returns_a_new_id_token(oidc_hub: Any, oidc_http: httpx.Client) -> None:
    client = register(oidc_http)
    code, verifier = authorize(oidc_http, oidc_hub, client, scope="content.read openid email", nonce="n-0123")
    tokens = exchange(oidc_http, oidc_hub, client, code, verifier).json()
    original = verify_id_token(oidc_http, oidc_hub, tokens["id_token"], client["client_id"])
    refreshed = refresh(oidc_http, oidc_hub, client, tokens["refresh_token"]).json()
    renewed = verify_id_token(oidc_http, oidc_hub, refreshed["id_token"], client["client_id"])
    for claim in ("iss", "sub", "aud", "auth_time", "email"):
        assert renewed[claim] == original[claim], claim
    assert renewed["iat"] >= original["iat"] and "nonce" not in renewed  # the nonce belongs to the code exchange
    narrowed = refresh(oidc_http, oidc_hub, client, refreshed["refresh_token"], scope="content.read").json()
    assert narrowed["scope"] == "content.read" and "id_token" not in narrowed  # no openid, no id_token

    plain_client, plain = signed_in(oidc_http, oidc_hub)  # plain OAuth: no id_token anywhere
    assert "id_token" not in plain
    assert "id_token" not in refresh(oidc_http, oidc_hub, plain_client, plain["refresh_token"]).json()

    with serve_in_thread(auto_approve=True, rotate_refresh_tokens=False) as server:
        with httpx.Client(base_url=server.base_url, follow_redirects=False, timeout=10) as http:
            client, tokens = signed_in(http, server, scope="content.read openid profile")
            again = refresh(http, server, client, tokens["refresh_token"]).json()
            assert again["refresh_token"] == tokens["refresh_token"]
            assert verify_id_token(http, server, again["id_token"], client["client_id"])["name"] == ALEX["name"]


def test_userinfo_releases_the_claims_its_scopes_allow(oidc_hub: Any, oidc_http: httpx.Client) -> None:
    client = register(oidc_http)
    code, verifier = authorize(oidc_http, oidc_hub, client, scope="openid email profile")
    tokens = exchange(oidc_http, oidc_hub, client, code, verifier).json()
    assert tokens["scope"] == "openid email profile"
    subject = verify_id_token(oidc_http, oidc_hub, tokens["id_token"], client["client_id"])["sub"]
    info = oidc_http.get("/userinfo", headers=bearer(tokens["access_token"]))
    assert info.status_code == 200 and info.headers["cache-control"] == "no-store"
    assert info.json() == {"sub": subject, "email": ALEX["email"], "email_verified": True, "name": ALEX["name"]}
    assert oidc_http.post("/userinfo", headers=bearer(tokens["access_token"])).json() == info.json()  # GET or POST
    content = probe(oidc_http, tokens["access_token"])  # an identity-only token can't read content
    assert content.status_code == 403 and 'scope="content.read"' in content.headers["www-authenticate"]

    released = {
        scope: set(oidc_http.get("/userinfo", headers=bearer(oidc_hub.mint_tokens(scope)["access_token"])).json())
        for scope in ("openid", "openid email", "openid profile")
    }
    assert released == {"openid": {"sub"}, "openid email": {"sub", "email", "email_verified"}, "openid profile": {"sub", "name"}}

    without_openid = oidc_http.get("/userinfo", headers=bearer(oidc_hub.mint_tokens("content.read email profile")["access_token"]))
    assert without_openid.status_code == 403 and without_openid.json()["error"] == "insufficient_scope"
    realm = 'Bearer realm="Castle & Compass Content Hub"'
    assert without_openid.headers["www-authenticate"] == f'{realm}, error="insufficient_scope", scope="openid"'
    missing = oidc_http.get("/userinfo")
    assert missing.status_code == 401 and missing.headers["www-authenticate"] == realm
    invalid = oidc_http.get("/userinfo", headers=bearer("cch_at_not-a-real-token"))
    assert invalid.status_code == 401 and invalid.json()["error"] == "invalid_token"
    assert invalid.headers["www-authenticate"].startswith(f'{realm}, error="invalid_token"')


def test_consent_screen_lists_identity_when_openid_is_requested(hub: Any, http: httpx.Client) -> None:
    client = register(http)
    _verifier, challenge = pkce()
    page = http.get("/authorize", params=authorize_params(hub, client, challenge, scope="content.read openid email profile"))
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page.text)).split())
    assert "See your email address and name" in text and "Read content (articles, images)" in text
    assert "Publish documents" not in text
    identity_only = http.get("/authorize", params=authorize_params(hub, client, challenge, scope="openid email"))
    assert "See your email address and name" in identity_only.text and "Read content" not in identity_only.text
    plain = http.get("/authorize", params=authorize_params(hub, client, challenge))
    assert "See your email address and name" not in plain.text and "Read content (articles, images)" in plain.text


def test_whoami_over_an_authenticated_mcp_session(hub: Any, http: httpx.Client) -> None:
    _client, tokens = signed_in(http, hub)  # plain OAuth, no OIDC: automailic' fallback path

    async def run() -> tuple[Any, Any]:
        async with mcp_session(hub, tokens["access_token"]) as session:
            tool = next(tool for tool in (await session.list_tools()).tools if tool.name == "whoami")
            return tool, (await session.call_tool("whoami", {})).structuredContent

    tool, account = asyncio.run(run())
    assert tool.annotations.readOnlyHint is True and not tool.inputSchema.get("properties")
    assert account == {"account": {**ALEX, "workspace": "Castle & Compass Travel"}}
