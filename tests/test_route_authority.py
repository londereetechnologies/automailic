"""Domain 14 — the web API checks the signed-in user on bridge app management and on the
rules, program and skills routes (they used to act as the operator for every session).

A session user manages only the app registrations they made (org admins and the workspace owner
manage all). They read only the programs and rules they may see: the org program, their mailboxes
and their personal scope. They change only what their authority covers, and explain only mail they
can see. The trusted local host (no session) keeps the operator's access; the rest of the suite
covers that.
"""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.auth import AppSessionService
from automailic.persistence import ensure_async_persistence

from tests.support_bridge import TENANT, USER, bearer, seed_bridge_runtime
from tests.test_bridge_admin_console import _seed_other_user

PROGRAM_A = """## Expense mail
```yaml
when:
  subject: expense
do:
  - label: [finance]
```
"""

PROGRAM_Z = """## Newsletters
```yaml
when:
  sender: '*@news.example'
do:
  - label: [news]
```
"""


def _client(runtime) -> TestClient:
    return TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))


def _login(runtime, user_id: str) -> dict[str, str]:
    """A user session as the sign-in routes mint it: bound to the user's own mailboxes."""

    async def mint() -> str:
        persistence = ensure_async_persistence(runtime.persistence)
        mailbox_ids = [mailbox.id for mailbox in await persistence.list_mailboxes(TENANT, user_id=user_id)]
        token, _record = await AppSessionService(persistence).mint(
            tenant_id=TENANT, user_id=user_id, email=f"{user_id}@example.com",
            mailbox_ids=mailbox_ids, auth_source="microsoft",
        )
        return token

    return bearer(asyncio.run(mint()))


# --------------------------------------------------------------------------- bridge apps


def test_app_registrations_are_managed_by_their_owner_or_an_admin(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _seed_other_user(runtime)  # user_z: no roles, owns mailbox_z
    app_a, token_a = asyncio.run(runtime.bridge.apps.register(TENANT, name="A's Claude", created_by=USER))
    app_z, _token_z = asyncio.run(runtime.bridge.apps.register(TENANT, name="Z's Claude", created_by="user_z"))
    nonce = asyncio.run(runtime.bridge.apps.create_reveal(TENANT, app_a.id, token_a))
    client = _client(runtime)
    as_z, as_a = _login(runtime, "user_z"), _login(runtime, USER)

    listed = client.get("/api/bridge/apps", headers=as_z).json()["apps"]
    assert [item["id"] for item in listed] == [app_z.id]
    base = f"/api/bridge/apps/{app_a.id}"
    for method, path, body in (
        ("GET", base, None),
        ("PATCH", base, {"name": "mine now"}),
        ("POST", f"{base}/rotate", {}),
        ("POST", f"{base}/revoke", None),
        ("GET", f"{base}/reveal?nonce={nonce}", None),
    ):
        response = client.request(method, path, headers=as_z, json=body)
        assert response.status_code == 404, (method, path, response.text)
    # Nothing happened to A's app, and Z's click didn't burn A's one-time link.
    assert not asyncio.run(runtime.bridge.apps.get(TENANT, app_a.id)).revoked
    assert client.get(f"{base}/reveal?nonce={nonce}", headers=as_a).status_code == 200

    assert client.get(f"/api/bridge/apps/{app_z.id}", headers=as_z).status_code == 200
    # user_a is an org admin: sees and manages every app.
    assert {item["id"] for item in client.get("/api/bridge/apps", headers=as_a).json()["apps"]} == {app_a.id, app_z.id}
    assert client.post(f"/api/bridge/apps/{app_z.id}/revoke", headers=as_a).status_code == 200


# --------------------------------------------------------------------------- rules, programs, skills


def test_program_routes_act_as_the_session_user(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    conv_z = _seed_other_user(runtime)
    client = _client(runtime)
    # The trusted local host (the operator) sets up user_a's mailbox program and the org program.
    assert client.put("/api/program", json={"scope": "mailbox:mailbox_a", "text": PROGRAM_A}).status_code == 200
    as_z, as_a = _login(runtime, "user_z"), _login(runtime, USER)

    # Reads: user_z sees the org program and their own, never user_a's mailbox program.
    scopes = {entry["scope"] for entry in client.get("/api/programs", headers=as_z).json()["programs"]}
    assert "mailbox:mailbox_a" not in scopes
    assert client.get("/api/program", headers=as_z, params={"scope": "mailbox:mailbox_a"}).status_code == 403
    own = client.get("/api/program", headers=as_z)
    assert own.status_code == 200 and own.json()["scope"] == "mailbox:mailbox_z" and own.json()["can_edit"] is True
    assert client.get("/api/program", headers=as_z, params={"scope": "org"}).json()["can_edit"] is False

    # Writes: their own mailbox program yes; the org program and user_a's no (refused before compiling).
    assert client.put("/api/program", headers=as_z, json={"scope": "mailbox:mailbox_z", "text": PROGRAM_Z}).status_code == 200
    for scope in ("org", "mailbox:mailbox_a"):
        assert client.put("/api/program", headers=as_z, json={"scope": scope, "text": PROGRAM_Z}).status_code == 403
        step = {"scope": scope, "name": "Sneaky", "step": {"do": [{"label": ["x"]}]}}
        assert client.post("/api/program/step", headers=as_z, json=step).status_code == 403
    removal = client.delete("/api/program/step", headers=as_z, params={"name": "Expense mail", "scope": "mailbox:mailbox_a"})
    assert removal.status_code == 403
    assert "Expense mail" in client.get("/api/program", params={"scope": "mailbox:mailbox_a"}).json()["text"]
    # user_a is an org admin: the org program is theirs to change, and they can read user_z's.
    assert client.put("/api/program", headers=as_a, json={"scope": "org", "text": PROGRAM_Z}).status_code == 200
    assert client.get("/api/program", headers=as_a, params={"scope": "mailbox:mailbox_z"}).status_code == 200

    # Explain: only mail user_z can see.
    explain = "/api/program/explain"
    a_message = asyncio.run(runtime.persistence.list_messages_by_conversation(TENANT, cid))[0].message_id
    assert client.post(explain, headers=as_z, json={"conversation_id": cid}).status_code == 403
    assert client.post(explain, headers=as_z, json={"message_id": a_message}).status_code == 403
    assert client.post(explain, headers=as_z, json={"message_id": a_message, "conversation_id": conv_z}).status_code == 404
    other = {"context": {"sender": "a@b.com", "subject": "hi", "mailbox_id": "mailbox_a"}}
    assert client.post(explain, headers=as_z, json=other).status_code == 403
    mine = client.post(explain, headers=as_z, json={"conversation_id": conv_z})
    assert mine.status_code == 200, mine.text


def test_rule_and_skill_routes_act_as_the_session_user(tmp_path) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _seed_other_user(runtime)
    client = _client(runtime)
    assert client.put("/api/program", json={"scope": "mailbox:mailbox_a", "text": PROGRAM_A}).status_code == 200
    a_rule = next(rule for rule in client.get("/api/rules").json()["rules"] if rule["name"] == "Expense mail")
    as_z = _login(runtime, "user_z")

    # user_a's rule is invisible to user_z: not listed, and 404 to read, test, change or delete.
    assert a_rule["id"] not in {rule["id"] for rule in client.get("/api/rules", headers=as_z).json()["rules"]}
    rule_path = f"/api/rules/{a_rule['id']}"
    assert client.get(rule_path, headers=as_z).status_code == 404
    assert client.patch(rule_path, headers=as_z, json={"enabled": False}).status_code == 404
    assert client.delete(rule_path, headers=as_z).status_code == 404
    assert client.post("/api/rules/test", headers=as_z, json={"context": {}, "rule_id": a_rule["id"]}).status_code == 404
    assert client.get(rule_path).json()["enabled"] is True  # untouched

    # A rule user_z creates lands in their own mailbox program (their personal scope), and they can change it.
    created = client.post(
        "/api/rules", headers=as_z,
        json={"id": "z-news", "name": "Z news", "match": {"sender": "*@news.example"}, "effects": {"set_label": ["news"]}},
    )
    assert created.status_code == 200, created.text
    assert created.json()["program"] == "mailbox:mailbox_z"
    assert client.patch(f"/api/rules/{created.json()['id']}", headers=as_z, json={"enabled": False}).status_code == 200

    # Skills are tenant-wide: an org admin's job.
    skill = {"id": "z.skill", "name": "Z skill", "instructions": "Do things."}
    assert client.post("/api/skills", headers=as_z, json=skill).status_code == 403
    assert client.post("/api/skills", headers=_login(runtime, USER), json=skill).status_code == 200
    assert client.delete("/api/skills/z.skill", headers=as_z).status_code == 403
