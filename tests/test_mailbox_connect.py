"""Connecting a mailbox by signing in to it (automailic.mailbox_connect).

One account, several mailboxes: the host allows a number, the person approves each one at
Google or Microsoft, and either login then opens the same account."""

from __future__ import annotations

import asyncio
import base64
import json
from urllib.parse import parse_qs, urlsplit

import pytest
import typer
from fastapi.testclient import TestClient

from automailic import cli
from automailic.api import ApiSettings, create_app
from automailic.api import app as app_module
from automailic.auth import AppAuthError, AppAuthService, AppSessionService, VerifiedIdentity
from automailic.authz import ROLE_ORG_ADMIN
from automailic.bootstrap import build_encrypting_persistence, build_runtime_services
from automailic.domain import Mailbox, Tenant, User
from automailic.drivers.rest import HttpResponse
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.setup.models import MailboxConfigurationRequest
from automailic.tool_framework import ToolValidationError

TENANT = "local"
HOST, MEMBER = "local-user", "member"
WORK, GMAIL = "alex@work.example", "alex@gmail.example"
GOOGLE_ID, ENTRA_ID, DIRECTORY = "1-a.apps.googleusercontent.com", "entra-app", "11111111-1111-1111-1111-111111111111"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"


def _jwt(claims: dict) -> str:
    part = lambda obj: base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")  # noqa: E731
    return f"{part({'alg': 'RS256'})}.{part(claims)}.c2ln"


class _Providers:
    """Google's and Microsoft's token endpoints and Graph /me. Tests edit the attributes."""

    def __init__(self) -> None:
        self.nonce = ""
        self.google = {"email": GMAIL, "email_verified": True, "aud": GOOGLE_ID, "iss": "https://accounts.google.com"}
        self.google_scope = f"openid email {GMAIL_SCOPE}"
        self.microsoft_mail, self.directory = WORK, DIRECTORY
        self.refresh_token: str | None = "refresh-1"
        self.redeemed: list[dict[str, list[str]]] = []

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        host = urlsplit(url).netloc
        if host == "graph.microsoft.com":
            return HttpResponse(status_code=200, json_body={"mail": self.microsoft_mail})
        self.redeemed.append(parse_qs(data.decode()))
        body = {"expires_in": 3600, "refresh_token": self.refresh_token}
        if host == "oauth2.googleapis.com":
            body |= {
                "access_token": "google-access",
                "scope": self.google_scope,
                "id_token": _jwt({**self.google, "nonce": self.nonce}),
            }
        else:
            body |= {
                "access_token": _jwt({"tid": self.directory, "appid": ENTRA_ID}),
                "id_token": _jwt({"aud": ENTRA_ID, "nonce": self.nonce}),
            }
        return HttpResponse(status_code=200, json_body=body)


class _World:
    def __init__(self, tmp_path, monkeypatch) -> None:
        store = SQLitePersistenceDriver(tmp_path / "connect.db")
        store.upsert_tenant(Tenant(id=TENANT, name="Local"))
        store.upsert_user(User(id=HOST, tenant_id=TENANT, email=WORK, roles=[ROLE_ORG_ADMIN]))
        store.upsert_user(User(id=MEMBER, tenant_id=TENANT, email="member@work.example"))
        store.upsert_mailbox(
            Mailbox(
                id="__system__", tenant_id=TENANT, user_id=HOST, provider="system",
                address="system@automailic.local", settings={"system_mailbox": True},
            )
        )
        self.raw = store
        self.runtime = build_runtime_services(build_encrypting_persistence(store))
        self.store = ensure_async_persistence(self.runtime.persistence)
        self.providers = _Providers()
        monkeypatch.setattr(app_module, "HttpxAsyncClient", lambda *a, **k: self.providers)
        self.app = create_app(
            self.runtime,
            ApiSettings(
                docs_enabled=False, require_session=True, mail_watch_enabled=False,
                google_sign_in_client_id=GOOGLE_ID, google_client_secret="google-secret",
                entra_sign_in_client_id=ENTRA_ID, entra_sign_in_tenant_id=DIRECTORY, entra_client_secret="entra-secret",
            ),
        )
        self.client = TestClient(self.app, base_url="https://mail.example", follow_redirects=False)

    def signed_in(self, user_id: str, source: str = "microsoft") -> dict[str, str]:
        user = asyncio.run(self.store.get_user(TENANT, user_id))
        token, _ = asyncio.run(
            AppSessionService(self.store).mint(
                tenant_id=TENANT, user_id=user_id, email=user.email, mailbox_ids=[], auth_source=source
            )
        )
        return {"Authorization": f"Bearer {token}"}

    def allow(self, count: int, who: str = HOST) -> None:
        response = self.client.put(
            "/api/mailbox-connect/allowance", headers=self.signed_in(HOST), json={"allowance": count, "user_id": who}
        )
        assert response.status_code == 200, response.text

    def start(self, provider: str, headers: dict[str, str], hint: str | None = None):
        body = {"provider": provider, **({"login_hint": hint} if hint else {})}
        return self.client.post("/api/mailbox-connect/start", headers=headers, json=body)

    def query(self, started) -> dict[str, str]:
        assert started.status_code == 200, started.text
        return {k: v[0] for k, v in parse_qs(urlsplit(started.json()["authorization_url"]).query).items()}

    def finish(self, query: dict[str, str], headers: dict[str, str], **params: str) -> dict[str, str]:
        self.providers.nonce = query["nonce"]
        response = self.client.get(
            "/auth/mailbox/callback", headers=headers, params=params or {"state": query["state"], "code": "code-1"}
        )
        assert response.status_code == 303 and response.headers["location"].startswith("/ui?")
        return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}

    def connect(self, provider: str, headers: dict[str, str], hint: str | None = None) -> dict[str, str]:
        return self.finish(self.query(self.start(provider, headers, hint)), headers)

    def mailboxes(self) -> dict[str, Mailbox]:
        rows = asyncio.run(self.store.list_mailboxes(TENANT))
        return {row.address: row for row in rows if row.id != "__system__"}


@pytest.fixture
def world(tmp_path, monkeypatch) -> _World:
    return _World(tmp_path, monkeypatch)


def test_the_host_connects_a_work_and_a_gmail_mailbox_and_either_login_opens_the_account(world) -> None:
    me = world.signed_in(HOST)
    status = world.client.get("/api/mailbox-connect", headers=me).json()
    assert status == {
        "providers": ["google", "microsoft"], "used": 0, "allowance": 1, "can_set_allowance": True,
        "suggested": {"provider": "microsoft", "login_hint": WORK},
    }
    world.allow(2)
    assert "mailbox" in world.connect("microsoft", me, WORK)
    assert "mailbox" in world.connect("google", me)

    boxes = world.mailboxes()
    assert {a: (m.provider, m.user_id) for a, m in boxes.items()} == {
        WORK: ("microsoft_graph", HOST), GMAIL: ("gmail_api", HOST),
    }
    # The code was redeemed by the server with the secret and the PKCE verifier.
    assert [r["client_secret"] for r in world.providers.redeemed] == [["entra-secret"], ["google-secret"]]
    assert all(r["code_verifier"][0] for r in world.providers.redeemed)
    # Lasting access is stored in the shape the drivers refresh from, and encrypted at rest.
    ref = f"email.credentials.{boxes[GMAIL].id}"
    stored = asyncio.run(world.store.get_config(TENANT, ref))["values"]["delegated"]
    assert (stored["refresh_token"], stored["client_id"]) == ("refresh-1", GOOGLE_ID)
    assert "refresh-1" not in json.dumps(world.raw.get_config(TENANT, ref))

    class _Verifier:
        def __init__(self, email: str, provider: str) -> None:
            self.identity = VerifiedIdentity(email=email, provider=provider)

        async def verify(self, _token: str) -> VerifiedIdentity:
            return self.identity

    auth = AppAuthService(
        world.store, AppSessionService(world.store),
        {"google": _Verifier(GMAIL, "google"), "microsoft": _Verifier(WORK, "microsoft")},
    )
    for provider in ("google", "microsoft"):
        _, record = asyncio.run(auth.login_oauth(TENANT, provider, "t"))
        assert record.user_id == HOST and len(record.mailbox_ids) >= 2


def test_the_authorization_request(world) -> None:
    me = world.signed_in(HOST)
    google = world.query(world.start("google", me, GMAIL))
    assert google["redirect_uri"] == "https://mail.example/auth/mailbox/callback"
    assert google["access_type"] == "offline" and "consent" in google["prompt"]
    assert GMAIL_SCOPE in google["scope"].split() and google["login_hint"] == GMAIL
    assert google["code_challenge_method"] == "S256" and "client_secret" not in google
    microsoft = world.start("microsoft", me)
    assert urlsplit(microsoft.json()["authorization_url"]).path.startswith(f"/{DIRECTORY}/")
    assert "offline_access" in world.query(microsoft)["scope"].split()


def test_the_allowance_is_the_hosts_decision(world) -> None:
    me, member = world.signed_in(HOST), world.signed_in(MEMBER, "google")
    refused = world.start("google", member)
    assert refused.status_code == 403 and "ask the host" in refused.json()["detail"]
    grab = world.client.put("/api/mailbox-connect/allowance", headers=member, json={"allowance": 5})
    assert grab.status_code == 403
    assert "mailbox" in world.connect("microsoft", me)
    assert world.start("google", me).status_code == 403  # one by default, even for the host
    # Reconnecting what is already connected needs no room.
    assert "mailbox" in world.connect("microsoft", me, WORK)
    assert len(world.mailboxes()) == 1
    world.allow(1, MEMBER)
    assert "mailbox" in world.connect("google", member)
    assert world.mailboxes()[GMAIL].user_id == MEMBER


def test_the_allowance_is_checked_again_when_the_mailbox_is_created(world) -> None:
    """A login hint only says which mailbox the person means; another may come back."""
    me = world.signed_in(HOST)
    assert "mailbox" in world.connect("microsoft", me)
    query = world.query(world.start("microsoft", me, WORK))
    world.providers.microsoft_mail = "second@work.example"
    assert "may connect 1 mailbox" in world.finish(query, me)["mailbox_error"]
    assert set(world.mailboxes()) == {WORK}


def test_a_sign_in_is_single_use_and_only_for_the_person_who_started_it(world) -> None:
    me, member = world.signed_in(HOST), world.signed_in(MEMBER)
    query = world.query(world.start("google", me))
    assert "someone else" in world.finish(query, member)["mailbox_error"]
    assert "session ended" in world.finish(query, {})["mailbox_error"]
    assert "mailbox" in world.finish(query, me)  # the attempts above didn't use it up
    assert "already used" in world.finish(query, me)["mailbox_error"]
    assert len(world.mailboxes()) == 1
    declined = world.query(world.start("google", me, GMAIL))
    outcome = world.finish(declined, me, state=declined["state"], error="access_denied")
    assert outcome["mailbox_error"] == "mailbox access was declined"


@pytest.mark.parametrize(
    ("provider", "change", "message"),
    [
        ("google", {"google_scope": "openid email"}, "wasn't ticked"),
        ("google", {"refresh_token": None}, "lasting access"),
        ("google", {"google": {"email": GMAIL, "email_verified": False, "aud": GOOGLE_ID, "iss": "accounts.google.com"}}, "confirm"),
        ("google", {"google": {"email": GMAIL, "email_verified": True, "aud": "other", "iss": "accounts.google.com"}}, "matched"),
        ("microsoft", {"directory": "22222222-2222-2222-2222-222222222222"}, "does not trust"),
    ],
)
def test_refused_provider_answers_connect_nothing(world, provider, change, message) -> None:
    for name, value in change.items():
        setattr(world.providers, name, value)
    assert message in world.connect(provider, world.signed_in(HOST))["mailbox_error"]
    assert world.mailboxes() == {}


def test_an_address_connected_by_someone_else_or_another_way_is_left_alone(world) -> None:
    world.allow(1, MEMBER)
    member = world.signed_in(MEMBER)
    imap = Mailbox(
        id="primary", tenant_id=TENANT, user_id=HOST, provider="imap_smtp", address=GMAIL,
        connection_config_ref="email.connection.primary",
    )
    asyncio.run(world.store.upsert_mailbox(imap))
    assert "someone else" in world.connect("google", member)["mailbox_error"]
    world.allow(2)
    assert "another way" in world.connect("google", world.signed_in(HOST))["mailbox_error"]
    assert world.mailboxes()[GMAIL].provider == "imap_smtp"


# --------------------------------------------------------------------------- setup by chat / API


def _setup(world, address: str, *, actor: str | None, mailbox_id: str = "__system__", **extra):
    request = MailboxConfigurationRequest(
        mailbox_id=mailbox_id, provider="imap_smtp", driver_config={"email_address": address}, **extra
    )
    return asyncio.run(
        world.runtime.setup_service.configure_mailbox(
            TENANT, request, conversation_id=None, actor="test", actor_user_id=actor
        )
    )


def test_setting_up_another_address_never_overwrites_a_connected_mailbox(world) -> None:
    first = _setup(world, WORK, actor=HOST)["mailbox_id"]
    with pytest.raises(ToolValidationError, match="may connect 1 mailbox"):
        _setup(world, GMAIL, actor=HOST)
    world.allow(2)
    second = _setup(world, GMAIL, actor=HOST)["mailbox_id"]
    assert first == "primary" and second != first
    assert {a: m.id for a, m in world.mailboxes().items()} == {WORK: first, GMAIL: second}
    assert _setup(world, WORK, actor=HOST)["mailbox_id"] == first  # same address = same mailbox


def test_a_member_cannot_set_up_mailboxes_by_chat_without_permission(world) -> None:
    host_box = _setup(world, WORK, actor=HOST)["mailbox_id"]
    with pytest.raises(ToolValidationError, match="isn't allowed"):
        _setup(world, "member@work.example", actor=MEMBER)
    with pytest.raises(ToolValidationError, match="owner or an admin"):
        _setup(world, "x@evil.example", actor=MEMBER, mailbox_id=host_box)
    world.allow(1, MEMBER)
    assert _setup(world, "member@work.example", actor=MEMBER)["mailbox_id"] != host_box
    with pytest.raises(ToolValidationError, match="another credential"):
        _setup(world, "member@work.example", actor=MEMBER, credential_ref=f"email.credentials.{host_box}")


# --------------------------------------------------------------------------- sign-in takeover


def test_a_members_mailbox_cannot_vouch_for_sign_ins_or_capture_the_hosts_login(world) -> None:
    """A member's own Entra app must not become trusted, nor a mailbox named after the host."""
    world.allow(1, MEMBER)
    request = MailboxConfigurationRequest(
        mailbox_id="__system__", provider="microsoft_graph",
        driver_config={"email_address": "member@work.example", "client_id": "evil-app", "tenant_id": "evil-dir"},
    )
    asyncio.run(
        world.runtime.setup_service.configure_mailbox(
            TENANT, request, conversation_id=None, actor="test", actor_user_id=MEMBER
        )
    )
    login = world.client.post(
        "/api/auth/oauth/microsoft", json={"access_token": _jwt({"tid": "evil-dir", "appid": "evil-app"})}
    )
    assert login.status_code == 401 and "does not trust" in login.json()["detail"]

    for box_id, owner in (("a-first", MEMBER), ("z-last", HOST)):
        asyncio.run(
            world.store.upsert_mailbox(
                Mailbox(id=box_id, tenant_id=TENANT, user_id=owner, provider="imap_smtp", address="shared@x.example")
            )
        )
    auth = AppAuthService(world.store, AppSessionService(world.store), {})
    assert asyncio.run(auth._resolve_user(TENANT, "shared@x.example")).id == HOST
    with pytest.raises(AppAuthError):
        asyncio.run(auth._resolve_user(TENANT, "stranger@x.example"))


def test_me_is_the_signed_in_person(world) -> None:
    me = world.client.get("/api/me", headers=world.signed_in(MEMBER)).json()
    assert me["user_id"] == MEMBER and me["roles"] == []


def test_client_secrets_need_their_client_id(monkeypatch) -> None:
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "ENTRA_CLIENT_ID", "ENTRA_CLIENT_SECRET"):
        monkeypatch.delenv(f"AUTOMAILIC_{name}", raising=False)
    assert cli.mailbox_client_secrets_from_env() == {"google_client_secret": None, "entra_client_secret": None}
    monkeypatch.setenv("AUTOMAILIC_GOOGLE_CLIENT_SECRET", "s")
    with pytest.raises(typer.BadParameter):
        cli.mailbox_client_secrets_from_env()
    monkeypatch.setenv("AUTOMAILIC_GOOGLE_CLIENT_ID", GOOGLE_ID)
    assert cli.mailbox_client_secrets_from_env()["google_client_secret"] == "s"
    assert "'s'" not in repr(ApiSettings(google_client_secret="s"))
