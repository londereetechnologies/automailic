from __future__ import annotations

import asyncio

import base64
from copy import deepcopy

import pytest

from automailic.drivers.graph import MicrosoftGraphDriver, MicrosoftGraphDriverConfig
from automailic.drivers.rest import HttpResponse
from automailic.email import CredentialBundle



# The Graph driver is natively async; tests drive its coroutines on one shared
# loop so background watch tasks survive until a later stop_watch.
_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


async def _noop_sleep(_seconds: float) -> None:
    return None


class FakeGraphHttpClient:
    def __init__(self) -> None:
        self.messages = {
            "msg_1": {
                "id": "msg_1",
                "internetMessageId": "<graph-1@example.com>",
                "internetMessageHeaders": [{"name": "Message-ID", "value": "<graph-1@example.com>"}],
                "subject": "Graph Subject",
                "receivedDateTime": "2026-05-31T12:00:00+00:00",
                "body": {"contentType": "html", "content": "<p>Graph body</p>"},
                "uniqueBody": {"contentType": "html", "content": "<p>Graph body</p>"},
                "bodyPreview": "Graph body",
                "hasAttachments": True,
                "categories": ["vip"],
                "conversationId": "conv-1",
                "from": {"emailAddress": {"address": "alice@example.com"}},
                "toRecipients": [{"emailAddress": {"address": "ops@example.com"}}],
                "ccRecipients": [],
                "flag": {"flagStatus": "notFlagged"},
                "isRead": False,
                "parentFolderId": "inbox",
                "attachments": [
                    {
                        "id": "att_1",
                        "name": "forecast.pdf",
                        "contentType": "application/pdf",
                        "size": 9,
                        "isInline": False,
                        "contentBytes": base64.b64encode(b"pdf-bytes").decode("ascii"),
                    }
                ],
            }
        }
        self.folders = [
            {"id": "inbox", "displayName": "Inbox", "parentFolderId": None,
             "unreadItemCount": 2, "totalItemCount": 5, "childFolderCount": 1},
            {"id": "archive", "displayName": "Archive", "parentFolderId": None,
             "unreadItemCount": 0, "totalItemCount": 10, "childFolderCount": 0},
            {"id": "deleteditems", "displayName": "Deleted Items", "parentFolderId": None,
             "unreadItemCount": 0, "totalItemCount": 0, "childFolderCount": 0},
        ]
        self.child_folders = {
            "inbox": [
                {"id": "receipts", "displayName": "Receipts", "parentFolderId": "inbox",
                 "unreadItemCount": 1, "totalItemCount": 3, "childFolderCount": 0},
            ],
        }
        self.categories = [{"id": "cat_1", "displayName": "vip"}]
        self.drafts: dict[str, dict[str, object]] = {}
        self.deleted: set[str] = set()
        self.sent_drafts: list[str] = []
        self.subscription_deleted = False
        self.invite_responses: list[tuple[str, str]] = []
        self.delta_cursor = "https://graph.microsoft.com/v1.0/delta/inbox/1"

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        path = url.split("/v1.0", 1)[-1]
        if path == "/me" and method == "GET":
            return HttpResponse(200, json_body={"mail": "ops@example.com", "displayName": "Ops"})
        if path == "/me/mailFolders" and method == "GET":
            return HttpResponse(200, json_body={"value": deepcopy(self.folders)})
        if path.startswith("/me/mailFolders/") and path.endswith("/childFolders") and method == "GET":
            parent = path.split("/")[-2]
            return HttpResponse(200, json_body={"value": deepcopy(self.child_folders.get(parent, []))})
        if path == "/me/outlook/masterCategories" and method == "GET":
            return HttpResponse(200, json_body={"value": deepcopy(self.categories)})
        if path == "/me/calendar/getSchedule" and method == "POST":
            return HttpResponse(
                200,
                json_body={
                    "value": [
                        {"scheduleId": sid, "availabilityView": "0", "scheduleItems": []}
                        for sid in json_body["schedules"]
                    ]
                },
            )
        if path.startswith("/me/events/") and method == "POST":
            self.invite_responses.append((path.split("/")[3], path.split("/")[-1]))
            return HttpResponse(202, json_body={})
        if path == "/me/people" and method == "GET":
            return HttpResponse(
                200,
                json_body={
                    "value": [
                        {
                            "displayName": "Jane Doe",
                            "scoredEmailAddresses": [{"address": "jane@example.com"}],
                        }
                    ]
                },
            )
        if path == "/me/mailFolders" and method == "POST":
            new = {"id": f"folder_{len(self.folders) + 1}", "displayName": json_body["displayName"],
                   "parentFolderId": None, "childFolderCount": 0}
            self.folders.append(new)
            return HttpResponse(201, json_body=new)
        if path.startswith("/me/mailFolders/") and path.endswith("/childFolders") and method == "POST":
            parent = path.split("/")[-2]
            new = {"id": f"child_{parent}", "displayName": json_body["displayName"],
                   "parentFolderId": parent, "childFolderCount": 0}
            self.child_folders.setdefault(parent, []).append(new)
            return HttpResponse(201, json_body=new)
        if path.startswith("/me/mailFolders/") and path.count("/") == 3 and method == "GET":
            # One folder, by id or well-known name (the fake's well-known folders use the
            # well-known name as their id; real Graph answers with the opaque id).
            fid = path.split("/")[-1]
            every = [*self.folders, *(child for children in self.child_folders.values() for child in children)]
            found = next((folder for folder in every if folder["id"] == fid), None)
            if found is None:
                return HttpResponse(404, json_body={"error": {"code": "ErrorItemNotFound", "message": "not found"}})
            return HttpResponse(200, json_body=deepcopy(found))
        if path.startswith("/me/mailFolders/") and method == "PATCH":
            fid = path.split("/")[-1]
            for folder in self.folders:
                if folder["id"] == fid:
                    folder["displayName"] = json_body["displayName"]
            return HttpResponse(200, json_body={"id": fid, "displayName": json_body["displayName"]})
        if path.startswith("/me/mailFolders/") and method == "DELETE":
            fid = path.split("/")[-1]
            self.folders = [folder for folder in self.folders if folder["id"] != fid]
            return HttpResponse(204, json_body={})
        if path == "/me/mailFolders/inbox/messages" and method == "GET":
            return HttpResponse(200, json_body={"value": [deepcopy(self.messages["msg_1"])]})
        if path == "/me/messages" and method == "POST":
            draft_id = f"draft_{len(self.drafts) + 1}"
            self.drafts[draft_id] = deepcopy(json_body)
            return HttpResponse(201, json_body={"id": draft_id})
        if (
            path.startswith("/me/messages/")
            and (path.endswith("/createReply") or path.endswith("/createForward"))
            and method == "POST"
        ):
            draft_id = f"draft_{len(self.drafts) + 1}"
            quoted = {"contentType": "HTML", "content": "<blockquote>original</blockquote>"}
            self.drafts[draft_id] = {"id": draft_id, "body": deepcopy(quoted)}
            return HttpResponse(
                201,
                json_body={"id": draft_id, "body": deepcopy(quoted), "internetMessageId": "<orig@graph>"},
            )
        if path.startswith("/me/messages/") and path.endswith("/send") and method == "POST":
            draft_id = path.split("/")[-2]
            self.sent_drafts.append(draft_id)
            return HttpResponse(202, json_body={})
        if path.startswith("/me/messages/") and path.endswith("/move") and method == "POST":
            message_id = path.split("/")[-2]
            self.messages[message_id]["parentFolderId"] = json_body["destinationId"]
            return HttpResponse(201, json_body=deepcopy(self.messages[message_id]))
        if path.startswith("/me/messages/") and method == "PATCH":
            message_id = path.split("/")[-1]
            target = self.messages.get(message_id) or self.drafts.get(message_id)
            target.update(deepcopy(json_body))
            return HttpResponse(200, json_body=deepcopy(target))
        if path.startswith("/me/messages/") and method == "DELETE":
            message_id = path.split("/")[-1]
            self.deleted.add(message_id)
            return HttpResponse(204, json_body={})
        if path == "/subscriptions" and method == "POST":
            return HttpResponse(201, json_body={"id": "sub_1"})
        if path == "/subscriptions/sub_1" and method == "DELETE":
            self.subscription_deleted = True
            return HttpResponse(204, json_body={})
        if path == "/me/mailFolders/inbox/messages/delta" and method == "GET":
            return HttpResponse(200, json_body={"value": [], "@odata.deltaLink": self.delta_cursor})
        if path == "/delta/inbox/1" and method == "GET":
            self.messages["msg_2"] = {
                "id": "msg_2",
                "internetMessageId": "<graph-2@example.com>",
                "bodyPreview": "New graph message",
            }
            return HttpResponse(
                200,
                json_body={
                    "value": [{"id": "msg_2", "internetMessageId": "<graph-2@example.com>"}],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/delta/inbox/2",
                },
            )
        if path.startswith("/me/messages/") and path.endswith("/attachments") and method == "GET":
            message_id = path.split("/")[-2]
            attachments = [
                {key: value for key, value in attachment.items() if key != "contentBytes"}
                for attachment in self.messages[message_id]["attachments"]
            ]
            return HttpResponse(200, json_body={"value": attachments})
        if "/attachments/" in path and method == "GET":
            _, _, message_id, _, attachment_id = path.split("/")[-5:]
            attachment = next(item for item in self.messages[message_id]["attachments"] if item["id"] == attachment_id)
            return HttpResponse(200, json_body=deepcopy(attachment))
        if path.startswith("/me/messages/") and method == "GET":
            message_id = path.split("/")[-1]
            return HttpResponse(200, json_body=deepcopy(self.messages.get(message_id) or self.drafts.get(message_id)))
        if path == "/me/messages" and method == "GET":
            filter_expr = (params or {}).get("$filter", "")
            if "conversationId eq" in filter_expr:
                conv = filter_expr.split("'")[1]
                matches = [m for m in self.messages.values() if m.get("conversationId") == conv]
                return HttpResponse(200, json_body={"value": [{"id": m["id"]} for m in matches]})
            if "internetMessageId eq" in filter_expr:
                wanted = filter_expr.split("'")[1]
                matches = [m for m in self.messages.values() if m.get("internetMessageId") == wanted]
                return HttpResponse(200, json_body={"value": [{"id": m["id"]} for m in matches]})
            return HttpResponse(200, json_body={"value": [deepcopy(self.messages["msg_1"])]})
        raise AssertionError(f"Unhandled Graph request: {method} {path}")


def make_driver() -> MicrosoftGraphDriver:
    driver = MicrosoftGraphDriver(
        MicrosoftGraphDriverConfig(mailbox_id="mailbox_graph", email_address="ops@example.com", max_retries=0),
        http_client=FakeGraphHttpClient(),
        sleep_func=_noop_sleep,
    )
    run(driver.connect(CredentialBundle(kind="oauth2", values={"access_token": "token"})))
    return driver


def test_graph_driver_lists_gets_and_attaches() -> None:
    driver = make_driver()

    mailboxes = run(driver.list_mailboxes())
    items = run(driver.list_messages("mailbox_graph"))
    message = run(driver.get_message("mailbox_graph", "msg_1"))
    attachment = run(driver.get_attachment("mailbox_graph", "msg_1", "att_1"))

    assert mailboxes[0].address == "ops@example.com"
    assert items[0].subject == "Graph Subject"
    assert items[0].thread_id == "conv-1"
    assert items[0].flags["read"] is False
    assert message.html_body == "<p>Graph body</p>"
    assert message.attachments[0].filename == "forecast.pdf"
    assert attachment == b"pdf-bytes"


def test_graph_create_draft_omits_forbidden_standard_headers() -> None:
    """Graph rejects internetMessageHeaders whose name isn't x-/X- prefixed.

    Regression: we set Message-ID (and In-Reply-To/References), so every create/send
    on Graph 400'd with "header name 'Message-ID' should start with 'x-'". Graph owns
    the Message-ID and threads replies natively, so the outgoing payload must carry no
    such headers.
    """
    from automailic.email import OutboundMessage

    driver = make_driver()
    http = driver._http_client  # type: ignore[attr-defined]

    draft_id = run(
        driver.create_draft(
            "mailbox_graph",
            OutboundMessage(
                to=["alex@example.com"],
                subject="Hi",
                text_body="This is a test message.",
                in_reply_to="<root@example.com>",
                references=["<root@example.com>"],
            ),
        )
    )
    headers = http.drafts[draft_id].get("internetMessageHeaders", [])
    # No standard (non-x-) headers slip through — Graph would reject the whole request.
    assert all(str(h["name"]).lower().startswith("x-") for h in headers), headers

    # And a full send (create_draft + send) goes through without raising.
    message_id = run(
        driver.send_message(
            "mailbox_graph",
            OutboundMessage(to=["alex@example.com"], subject="Hi", text_body="hello"),
        )
    )
    assert message_id


def test_graph_driver_attachment_content_id_populated_and_stripped() -> None:
    driver = make_driver()
    http = driver._http_client  # type: ignore[attr-defined]

    # Add an inline attachment with a contentId (angle-bracket form, as Graph returns).
    http.messages["msg_1"]["attachments"].append(
        {
            "id": "att_inline",
            "name": "logo.png",
            "contentType": "image/png",
            "size": 4,
            "isInline": True,
            "contentId": "<logo-cid@host>",
            "contentBytes": base64.b64encode(b"png!").decode("ascii"),
        }
    )

    descriptors = run(driver.list_attachments("mailbox_graph", "msg_1"))

    # Plain attachment (no contentId) -> content_id is None.
    plain = next(d for d in descriptors if d.id == "att_1")
    assert plain.content_id is None

    # Inline attachment with bracketed contentId -> brackets stripped.
    inline = next(d for d in descriptors if d.id == "att_inline")
    assert inline.content_id == "logo-cid@host"
    assert inline.disposition == "inline"


def test_graph_driver_gathers_thread_candidates_as_union_deduped() -> None:
    driver = make_driver()
    http = driver._http_client  # type: ignore[attr-defined]
    # A second message in the same provider conversation, plus a reply that only the
    # references signal would reach (different conversationId).
    http.messages["msg_2"] = {
        "id": "msg_2",
        "internetMessageId": "<graph-2@example.com>",
        "internetMessageHeaders": [{"name": "Message-ID", "value": "<graph-2@example.com>"}],
        "subject": "Graph Subject",
        "receivedDateTime": "2026-05-31T13:00:00+00:00",
        "body": {"contentType": "html", "content": "<p>Second</p>"},
        "bodyPreview": "Second",
        "conversationId": "conv-1",
        "from": {"emailAddress": {"address": "ops@example.com"}},
        "toRecipients": [{"emailAddress": {"address": "alice@example.com"}}],
        "ccRecipients": [],
    }
    http.messages["msg_ref"] = {
        "id": "msg_ref",
        "internetMessageId": "<ref-only@example.com>",
        "internetMessageHeaders": [{"name": "Message-ID", "value": "<ref-only@example.com>"}],
        "subject": "Graph Subject",
        "receivedDateTime": "2026-05-30T09:00:00+00:00",
        "body": {"contentType": "html", "content": "<p>Older</p>"},
        "bodyPreview": "Older",
        "conversationId": "conv-OTHER",
        "from": {"emailAddress": {"address": "alice@example.com"}},
        "toRecipients": [{"emailAddress": {"address": "ops@example.com"}}],
        "ccRecipients": [],
    }

    gathered = run(driver.list_thread_candidates(
        "mailbox_graph",
        provider_conversation_id="conv-1",
        message_ids=("ref-only@example.com", "graph-1@example.com"),
    ))

    ids = {message.provider_message_id for message in gathered}
    # Union of conversationId (msg_1, msg_2) and references (msg_ref); deduped.
    assert ids == {"msg_1", "msg_2", "msg_ref"}


def test_graph_driver_builds_folder_tree_with_ids_and_counts() -> None:
    driver = make_driver()

    tree = run(driver.list_folder_tree("mailbox_graph"))

    inbox = next(node for node in tree if node.id == "inbox")
    # Node ids are Graph folder ids (so message listing can address them), and
    # unread/total come straight from the provider counts.
    assert inbox.name == "Inbox"
    assert inbox.unread == 2 and inbox.total == 5
    # childFolderCount > 0 triggers a recursive fetch of nested folders.
    receipts = next(child for child in inbox.children if child.id == "receipts")
    assert receipts.name == "Receipts"
    assert receipts.parent_id == "inbox"
    assert receipts.unread == 1 and receipts.total == 3
    # A folder with no children does not recurse.
    archive = next(node for node in tree if node.id == "archive")
    assert archive.children == []


def test_graph_driver_creates_renames_and_deletes_folder() -> None:
    driver = make_driver()
    http_client = driver._http_client

    folder_id = run(driver.create_folder("mailbox_graph", "Projects"))
    assert folder_id in {f["id"] for f in http_client.folders}
    assert any(f["displayName"] == "Projects" for f in http_client.folders)

    run(driver.rename_folder("mailbox_graph", folder_id, "Active Projects"))
    assert any(f["displayName"] == "Active Projects" for f in http_client.folders)

    run(driver.delete_folder("mailbox_graph", folder_id))
    assert folder_id not in {f["id"] for f in http_client.folders}


def test_graph_driver_searches_people_contacts() -> None:
    driver = make_driver()
    results = run(driver.search_contacts("mailbox_graph", "jane", limit=5))
    assert results == [{"name": "Jane Doe", "email": "jane@example.com"}]
    assert driver.get_capabilities().contacts is True


def test_graph_driver_free_busy_and_invite_response() -> None:
    from datetime import datetime, timezone

    driver = make_driver()
    http_client = driver._http_client
    assert driver.get_capabilities().calendar is True

    availability = run(driver.get_free_busy(
        "mailbox_graph",
        ["alice@example.com", "bob@example.com"],
        datetime(2026, 6, 15, 9, tzinfo=timezone.utc),
        datetime(2026, 6, 15, 17, tzinfo=timezone.utc),
    ))
    assert {item["scheduleId"] for item in availability} == {"alice@example.com", "bob@example.com"}

    run(driver.respond_to_invite("mailbox_graph", "evt-1", "tentative", comment="maybe"))
    assert ("evt-1", "tentativelyAccept") in http_client.invite_responses


def test_graph_driver_handles_drafts_labels_and_polling() -> None:
    driver = make_driver()
    http_client = driver._http_client

    draft_id = run(driver.create_draft(
        "mailbox_graph",
        __import__("automailic.email", fromlist=["OutboundMessage"]).OutboundMessage(
            to=["customer@example.com"],
            subject="Graph Draft",
            text_body="Hello from Graph",
        ),
    ))
    run(driver.update_draft(
        "mailbox_graph",
        draft_id,
        __import__("automailic.email", fromlist=["OutboundMessage"]).OutboundMessage(
            to=["customer@example.com"],
            subject="Graph Draft",
            text_body="Updated",
        ),
    ))
    message_id = run(driver.send_draft("mailbox_graph", draft_id))
    run(driver.set_flags("mailbox_graph", "msg_1", {"read": True, "starred": True}))
    run(driver.add_labels("mailbox_graph", "msg_1", ["follow-up"]))
    run(driver.archive_message("mailbox_graph", "msg_1"))
    watch_id = run(driver.watch("mailbox_graph", lambda event: None))
    assert run(driver.poll("mailbox_graph")) == []
    events = run(driver.poll("mailbox_graph", since_state="https://graph.microsoft.com/v1.0/delta/inbox/1"))
    run(driver.stop_watch("mailbox_graph"))

    assert draft_id == "draft_1"
    assert message_id.startswith("<")
    assert http_client.messages["msg_1"]["isRead"] is True
    assert http_client.messages["msg_1"]["flag"]["flagStatus"] == "flagged"
    assert "follow-up" in http_client.messages["msg_1"]["categories"]
    assert http_client.messages["msg_1"]["parentFolderId"] == "archive"
    assert watch_id == "sub_1"
    assert len(events) == 1
    assert events[0].provider_message_id == "msg_2"
    assert http_client.subscription_deleted is True


def test_graph_driver_native_reply_and_forward() -> None:
    from automailic.email import OutboundMessage

    driver = make_driver()
    http_client = driver._http_client

    # Native reply: our body is prepended above Graph's server-quoted original.
    reply_draft = run(driver.create_reply(
        "mailbox_graph", "msg_1", OutboundMessage(to=[], subject="Re: x", html_body="<p>my reply</p>")
    ))
    reply_body = http_client.drafts[reply_draft]["body"]["content"]
    assert reply_body.startswith("<p>my reply</p>")
    assert "blockquote" in reply_body  # the quoted original survives

    # Native forward: our note is prepended and recipients are set on the draft.
    fwd_draft = run(driver.create_forward(
        "mailbox_graph", "msg_1", OutboundMessage(to=["bob@example.com"], subject="Fwd: x", html_body="<p>fyi</p>")
    ))
    fwd = http_client.drafts[fwd_draft]
    assert fwd["body"]["content"].startswith("<p>fyi</p>")
    assert {"emailAddress": {"address": "bob@example.com"}} in fwd["toRecipients"]


class FakeAppGraphHttpClient:
    """Handles the token endpoint plus app-only ``/users/{email}`` addressing."""

    def __init__(self) -> None:
        self.token_calls = 0
        self.user_paths: list[str] = []

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        if url.endswith("/oauth2/v2.0/token"):
            self.token_calls += 1
            return HttpResponse(200, json_body={"access_token": "app-token", "expires_in": 3600})
        path = url.split("/v1.0", 1)[-1]
        self.user_paths.append(path)
        if path == "/users/ops@example.com" and method == "GET":
            return HttpResponse(200, json_body={"mail": "ops@example.com", "displayName": "Ops"})
        if path == "/users/ops@example.com/mailFolders/inbox/messages" and method == "GET":
            return HttpResponse(200, json_body={"value": []})
        raise AssertionError(f"Unhandled Graph request: {method} {path}")


def test_application_credentials_address_users_endpoint_and_acquire_token() -> None:
    http_client = FakeAppGraphHttpClient()
    driver = MicrosoftGraphDriver(
        MicrosoftGraphDriverConfig(mailbox_id="mailbox_graph", email_address="ops@example.com", max_retries=0),
        http_client=http_client,
        sleep_func=_noop_sleep,
    )
    run(driver.connect(
        CredentialBundle(
            kind="microsoft_graph",
            values={"application": {"tenant_id": "tid", "client_id": "cid", "client_secret": "secret"}},
        )
    ))
    # connect() ran a health check via /users/{email}, not /me.
    assert "/users/ops@example.com" in http_client.user_paths
    assert all(not path.startswith("/me") for path in http_client.user_paths)
    assert http_client.token_calls == 1

    run(driver.list_messages("mailbox_graph", folder="inbox"))
    assert "/users/ops@example.com/mailFolders/inbox/messages" in http_client.user_paths
    # The app token is cached — no second token request for the follow-up call.
    assert http_client.token_calls == 1


def test_move_message_accepts_folder_display_names() -> None:
    """Tools validate folders against list_folders (display names) and then pass the name
    through; Graph's move needs an id or well-known name. Seen live as "Id is malformed"."""
    driver = make_driver()
    client = driver._http_client  # type: ignore[attr-defined]
    run(driver.move_message("mailbox_graph", "msg_1", "Archive"))
    assert client.messages["msg_1"]["parentFolderId"] == "archive"
    run(driver.move_message("mailbox_graph", "msg_1", "receipts"))  # child folder, case-insensitive
    assert client.messages["msg_1"]["parentFolderId"] == "receipts"
    run(driver.move_message("mailbox_graph", "msg_1", "JunkEmail"))  # well-known name passes through
    assert client.messages["msg_1"]["parentFolderId"] == "junkemail"
    try:
        run(driver.move_message("mailbox_graph", "msg_1", "No Such Folder"))
    except ValueError as exc:
        assert "unknown folder" in str(exc)
    else:
        raise AssertionError("expected unknown folder")


def _nest_folders(client) -> None:
    """Inbox/Receipts/2026 and an Archive/Receipts twin, like a real filing tree."""
    client.child_folders["inbox"][0]["childFolderCount"] = 1
    client.child_folders["receipts"] = [
        {"id": "receipts_2026", "displayName": "2026", "parentFolderId": "receipts",
         "unreadItemCount": 0, "totalItemCount": 1, "childFolderCount": 0},
    ]
    next(f for f in client.folders if f["id"] == "archive")["childFolderCount"] = 1
    client.child_folders["archive"] = [
        {"id": "archive_receipts", "displayName": "Receipts", "parentFolderId": "archive",
         "unreadItemCount": 0, "totalItemCount": 0, "childFolderCount": 0},
    ]


def test_list_folders_includes_nested_folders_by_path() -> None:
    """/me/mailFolders is only the top level, so the Inbox's subfolders were invisible to the
    agent and to program checks (seen live: "those folders don't exist in the mailbox")."""
    driver = make_driver()
    _nest_folders(driver._http_client)  # type: ignore[attr-defined]

    assert run(driver.list_folders("mailbox_graph")) == [
        "Inbox", "Inbox/Receipts", "Inbox/Receipts/2026", "Archive", "Archive/Receipts", "Deleted Items",
    ]


def test_move_message_accepts_folder_paths_and_unique_nested_names() -> None:
    driver = make_driver()
    client = driver._http_client  # type: ignore[attr-defined]
    _nest_folders(client)

    run(driver.move_message("mailbox_graph", "msg_1", "Inbox/Receipts/2026"))
    assert client.messages["msg_1"]["parentFolderId"] == "receipts_2026"
    run(driver.move_message("mailbox_graph", "msg_1", "archive/receipts"))  # a path, any case
    assert client.messages["msg_1"]["parentFolderId"] == "archive_receipts"
    run(driver.move_message("mailbox_graph", "msg_1", "2026"))  # only one folder has that name
    assert client.messages["msg_1"]["parentFolderId"] == "receipts_2026"
    try:
        run(driver.move_message("mailbox_graph", "msg_1", "Receipts"))  # two folders do
    except ValueError as exc:
        assert "Inbox/Receipts" in str(exc) and "Archive/Receipts" in str(exc)
    else:
        raise AssertionError("expected an ambiguous folder")


def test_messages_report_their_folder_by_path() -> None:
    """A message's folder name must be what list_folders calls it, so a program's
    `folder: Inbox/Receipts` condition (and its already-there check) matches."""
    driver = make_driver()
    client = driver._http_client  # type: ignore[attr-defined]
    _nest_folders(client)
    client.messages["msg_1"]["parentFolderId"] = "receipts_2026"

    message = run(driver.get_message("mailbox_graph", "msg_1"))

    assert message.provider_metadata["folder_name"] == "Inbox/Receipts/2026"


def test_throttled_requests_back_off_and_succeed() -> None:
    """Graph's MailboxConcurrency / 429 throttling must be retried with backoff, not
    surfaced as a failure on the first hit (seen live: 3 of 7 archives failed)."""
    driver = make_driver()
    driver._config = driver._config.model_copy(update={"max_retries": 4})  # type: ignore[attr-defined]
    inner = driver._http_client  # type: ignore[attr-defined]
    seen: list[str] = []

    class Throttling:
        def __init__(self) -> None:
            self.remaining = 3

        async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
            if url.endswith("/move") and self.remaining > 0:
                self.remaining -= 1
                seen.append("429")
                return HttpResponse(
                    429,
                    json_body={"error": {"code": "ApplicationThrottled", "message": "Application is over its MailboxConcurrency limit."}},
                    headers={"Retry-After": "0"},
                )
            seen.append("ok")
            return await inner.request(method, url, headers=headers, params=params, json_body=json_body, data=data)

    driver._http_client = Throttling()  # type: ignore[attr-defined]
    run(driver.move_message("mailbox_graph", "msg_1", "Archive"))
    assert seen.count("429") == 3 and seen[-1] == "ok"
    assert inner.messages["msg_1"]["parentFolderId"] == "archive"


def test_requests_are_bounded_per_mailbox() -> None:
    driver = make_driver()
    inner = driver._http_client  # type: ignore[attr-defined]
    in_flight = {"now": 0, "peak": 0}

    class Counting:
        async def request(self, method, url, **kw):
            in_flight["now"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
            await asyncio.sleep(0.01)
            try:
                return await inner.request(method, url, **kw)
            finally:
                in_flight["now"] -= 1

    driver._http_client = Counting()  # type: ignore[attr-defined]

    async def burst():
        await asyncio.gather(*(driver.list_folders("mailbox_graph") for _ in range(10)))

    run(burst())
    assert in_flight["peak"] <= 3


def test_graph_poll_changes_reports_an_expired_delta_token() -> None:
    """Graph answers 410 Gone for a delta token it no longer keeps: the driver says the
    cursor expired and forgets its own copy, so a poll with no cursor primes afresh."""
    from automailic.email import CursorExpiredError

    stale = "https://graph.microsoft.com/v1.0/delta/inbox/stale"

    class _ExpiredDelta(FakeGraphHttpClient):
        async def request(self, method, url, **kwargs):
            if url == stale:
                return HttpResponse(
                    410, json_body={"error": {"code": "SyncStateNotFound", "message": "sync state gone"}}
                )
            return await super().request(method, url, **kwargs)

    driver = MicrosoftGraphDriver(
        MicrosoftGraphDriverConfig(mailbox_id="mailbox_graph", email_address="ops@example.com", max_retries=0),
        http_client=_ExpiredDelta(),
        sleep_func=_noop_sleep,
    )
    run(driver.connect(CredentialBundle(kind="oauth2", values={"access_token": "token"})))

    with pytest.raises(CursorExpiredError):
        run(driver.poll_changes("mailbox_graph", since_state=stale))

    fresh = run(driver.poll_changes("mailbox_graph"))
    assert fresh.events == []
    assert fresh.cursor == "https://graph.microsoft.com/v1.0/delta/inbox/1"


def test_graph_search_in_a_folder_uses_its_collection_not_a_filter() -> None:
    driver = make_driver()
    client = driver._http_client
    calls: list[tuple[str, dict[str, object]]] = []
    original = client.request
    next_link = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$skiptoken=abc"

    async def request(method, url, *, headers=None, params=None, json_body=None, data=None):
        path = url.split("/v1.0", 1)[-1]
        if method == "GET" and path.split("?")[0] in {"/me/mailFolders/inbox/messages", "/me/messages"} and (
            "$search" in (params or {}) or "skiptoken" in path
        ):
            calls.append((path, dict(params or {})))
            if "skiptoken" in path:
                return HttpResponse(200, json_body={"value": []})
            return HttpResponse(200, json_body={"value": [deepcopy(client.messages["msg_1"])], "@odata.nextLink": next_link})
        return await original(method, url, headers=headers, params=params, json_body=json_body, data=data)

    client.request = request
    rows, cursor, total = run(driver.search_messages_page("mailbox_graph", 'say "hi" \\ there', folder="inbox", page_size=25))
    assert [r.provider_message_id for r in rows] == ["msg_1"] and cursor == next_link and total is None
    path, params = calls[0]
    # Graph rejects $filter alongside $search: the folder is the collection searched.
    assert path == "/me/mailFolders/inbox/messages" and "$filter" not in params and "$orderby" not in params
    assert params["$search"] == '"say \\"hi\\" \\\\ there"' and params["$top"] == 25
    rows, cursor, _ = run(driver.search_messages_page("mailbox_graph", "x", folder="inbox", page_cursor=cursor))
    assert rows == [] and cursor is None and calls[1][0].endswith("$skiptoken=abc")
    # Without a folder it searches the whole mailbox; the unpaged call still answers a list.
    assert [r.provider_message_id for r in run(driver.search_messages("mailbox_graph", "graph"))] == ["msg_1"]
    assert calls[2][0] == "/me/messages" and "$filter" not in calls[2][1]
