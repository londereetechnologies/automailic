from __future__ import annotations

import base64
import asyncio
from copy import deepcopy

import pytest

from automailic.drivers.gmail import GmailApiDriver, GmailApiDriverConfig, _urlsafe_b64encode
from automailic.drivers.rest import HttpResponse
from automailic.email import (
    CredentialBundle,
    MailPollResult,
    OutboundMessage,
    QuotaExceededError,
    SubscriptionHandle,
)

# The Gmail driver is natively async; tests drive its coroutines on one shared loop
# so background watch tasks created in one call survive until a later stop_watch.
_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


async def _noop_sleep(_seconds: float) -> None:
    return None


def gmail_payload(message_id: str, *, subject: str, text: str, html: str, labels: list[str], history_id: str) -> dict[str, object]:
    return {
        "id": message_id,
        "threadId": "thread-1",
        "historyId": history_id,
        "labelIds": labels,
        "snippet": text,
        "internalDate": "1717156800000",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "Message-ID", "value": f"<{message_id}@example.com>"},
                {"name": "From", "value": "alice@example.com"},
                {"name": "Subject", "value": subject},
            ],
            "parts": [
                {
                    "mimeType": "text/plain",
                    "body": {"data": _urlsafe_b64encode(text.encode("utf-8"))},
                },
                {
                    "mimeType": "text/html",
                    "body": {"data": _urlsafe_b64encode(html.encode("utf-8"))},
                },
                {
                    "mimeType": "application/pdf",
                    "filename": "brief.pdf",
                    "body": {"attachmentId": "att_1", "size": 10},
                },
            ],
        },
    }


class FakeGmailHttpClient:
    def __init__(self, *, quota_error: bool = False) -> None:
        self.profile = {"emailAddress": "ops@example.com", "messagesTotal": 1, "historyId": "10"}
        self.messages = {
            "gm_1": gmail_payload(
                "gm_1",
                subject="Gmail Subject",
                text="Gmail text",
                html="<p>Gmail html</p>",
                labels=["INBOX", "UNREAD"],
                history_id="10",
            )
        }
        self.labels = [{"id": "INBOX", "name": "INBOX"}, {"id": "STARRED", "name": "STARRED"}]
        self.drafts: dict[str, dict[str, object]] = {}
        self.sent_raw: list[str] = []
        self.watch_stopped = False
        self.quota_error = quota_error
        self.history_polls = 0
        self.calls: list[tuple[str, str, object, object]] = []

    async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
        path = url.split("/gmail/v1/users/me", 1)[-1]
        self.calls.append((method, path, deepcopy(params), deepcopy(json_body)))
        if self.quota_error and path == "/profile" and method == "GET":
            return HttpResponse(
                403,
                json_body={
                    "error": {
                        "message": "quota exceeded",
                        "errors": [{"reason": "quotaExceeded"}],
                    }
                },
            )
        if path == "/profile" and method == "GET":
            return HttpResponse(200, json_body=deepcopy(self.profile))
        if path == "/labels" and method == "GET":
            return HttpResponse(200, json_body={"labels": deepcopy(self.labels)})
        if path == "/labels" and method == "POST":
            new = {"id": f"Label_{len(self.labels) + 1}", "name": json_body["name"]}
            self.labels.append(new)
            return HttpResponse(200, json_body=new)
        if path.startswith("/labels/") and method == "GET":
            label_id = path.split("/")[-1]
            return HttpResponse(200, json_body=next(label for label in self.labels if label["id"] == label_id))
        if path.startswith("/labels/") and method == "PATCH":
            label_id = path.split("/")[-1]
            for label in self.labels:
                if label["id"] == label_id:
                    label["name"] = json_body["name"]
            return HttpResponse(200, json_body={"id": label_id, "name": json_body["name"]})
        if path.startswith("/labels/") and method == "DELETE":
            label_id = path.split("/")[-1]
            self.labels = [label for label in self.labels if label["id"] != label_id]
            return HttpResponse(204, json_body={})
        if path == "/messages" and method == "GET":
            message_refs = [{"id": message_id} for message_id in self.messages]
            return HttpResponse(200, json_body={"messages": message_refs})
        if path.startswith("/messages/") and path.endswith("/attachments/att_1") and method == "GET":
            return HttpResponse(200, json_body={"data": _urlsafe_b64encode(b"brief-bytes")})
        if path.startswith("/messages/") and path.endswith("/modify") and method == "POST":
            message_id = path.split("/")[-2]
            labels = set(self.messages[message_id]["labelIds"])
            labels.update(json_body.get("addLabelIds") or [])
            labels.difference_update(json_body.get("removeLabelIds") or [])
            self.messages[message_id]["labelIds"] = sorted(labels)
            return HttpResponse(200, json_body=deepcopy(self.messages[message_id]))
        if path.startswith("/messages/") and path.endswith("/trash") and method == "POST":
            message_id = path.split("/")[-2]
            labels = set(self.messages[message_id]["labelIds"])
            labels.add("TRASH")
            labels.discard("INBOX")
            self.messages[message_id]["labelIds"] = sorted(labels)
            return HttpResponse(200, json_body=deepcopy(self.messages[message_id]))
        if path.startswith("/messages/") and method == "DELETE":
            message_id = path.split("/")[-1]
            self.messages.pop(message_id, None)
            return HttpResponse(204, json_body={})
        if path.startswith("/messages/") and method == "GET":
            message_id = path.split("/")[-1]
            return HttpResponse(200, json_body=deepcopy(self.messages[message_id]))
        if path == "/messages/send" and method == "POST":
            self.sent_raw.append(json_body["raw"])
            return HttpResponse(200, json_body={"id": "gm_sent_1"})
        if path == "/drafts" and method == "POST":
            draft_id = f"draft_{len(self.drafts) + 1}"
            self.drafts[draft_id] = deepcopy(json_body)
            return HttpResponse(200, json_body={"id": draft_id})
        if path.startswith("/drafts/") and method == "PUT":
            draft_id = path.split("/")[-1]
            self.drafts[draft_id] = deepcopy(json_body)
            return HttpResponse(200, json_body={"id": draft_id})
        if path.startswith("/drafts/") and path.endswith("/send") and method == "POST":
            return HttpResponse(200, json_body={})
        if path.startswith("/drafts/") and method == "DELETE":
            draft_id = path.split("/")[-1]
            self.drafts.pop(draft_id, None)
            return HttpResponse(204, json_body={})
        if path == "/watch" and method == "POST":
            return HttpResponse(200, json_body={"historyId": "10", "expiration": "999999"})
        if path == "/stop" and method == "POST":
            self.watch_stopped = True
            return HttpResponse(200, json_body={})
        if path == "/history" and method == "GET":
            self.history_polls += 1
            if self.history_polls == 1:
                return HttpResponse(200, json_body={"historyId": "10", "history": []})
            self.messages["gm_2"] = gmail_payload(
                "gm_2",
                subject="Later Gmail Subject",
                text="Later text",
                html="<p>Later html</p>",
                labels=["INBOX"],
                history_id="11",
            )
            return HttpResponse(
                200,
                json_body={
                    "historyId": "11",
                    "history": [{"messagesAdded": [{"message": {"id": "gm_2"}}]}],
                },
            )
        raise AssertionError(f"Unhandled Gmail request: {method} {path}")


def make_driver(*, quota_error: bool = False) -> GmailApiDriver:
    driver = GmailApiDriver(
        GmailApiDriverConfig(mailbox_id="mailbox_gmail", email_address="ops@example.com", max_retries=0),
        http_client=FakeGmailHttpClient(quota_error=quota_error),
        sleep_func=_noop_sleep,
    )
    run(driver.connect(CredentialBundle(kind="oauth2", values={"access_token": "token"})))
    return driver


def test_gmail_driver_lists_gets_and_handles_attachments() -> None:
    driver = make_driver()

    items = run(driver.list_messages("mailbox_gmail"))
    message = run(driver.get_message("mailbox_gmail", "gm_1"))
    attachment = run(driver.get_attachment("mailbox_gmail", "gm_1", "att_1"))

    assert items[0].subject == "Gmail Subject"
    assert items[0].flags["read"] is False
    assert message.text_body == "Gmail text"
    assert message.html_body == "<p>Gmail html</p>"
    assert message.attachments[0].filename == "brief.pdf"
    assert attachment == b"brief-bytes"


def test_gmail_driver_creates_renames_and_deletes_label_folder() -> None:
    driver = make_driver()
    http_client = driver._http_client

    folder_id = run(driver.create_folder("mailbox_gmail", "Projects"))
    assert any(label["id"] == folder_id and label["name"] == "Projects" for label in http_client.labels)

    # Nested folder resolves the parent label's name and prefixes it.
    nested_id = run(driver.create_folder("mailbox_gmail", "2026", parent_id=folder_id))
    assert any(label["id"] == nested_id and label["name"] == "Projects/2026" for label in http_client.labels)

    run(driver.rename_folder("mailbox_gmail", folder_id, "Active"))
    assert any(label["name"] == "Active" for label in http_client.labels)

    run(driver.delete_folder("mailbox_gmail", folder_id))
    assert folder_id not in {label["id"] for label in http_client.labels}


def test_gmail_driver_sends_drafts_mutates_labels_and_polls() -> None:
    driver = make_driver()
    http_client = driver._http_client

    message_id = run(driver.send_message(
        "mailbox_gmail",
        OutboundMessage(to=["customer@example.com"], subject="Ping", text_body="hello"),
    ))
    draft_id = run(driver.create_draft(
        "mailbox_gmail",
        OutboundMessage(to=["customer@example.com"], subject="Draft", text_body="draft 1"),
    ))
    run(driver.update_draft(
        "mailbox_gmail",
        draft_id,
        OutboundMessage(to=["customer@example.com"], subject="Draft", text_body="draft 2"),
    ))
    sent_draft_message_id = run(driver.send_draft("mailbox_gmail", draft_id))
    run(driver.set_flags("mailbox_gmail", "gm_1", {"read": True, "starred": True}))
    flags = run(driver.get_flags("mailbox_gmail", "gm_1"))
    run(driver.archive_message("mailbox_gmail", "gm_1"))
    run(driver.add_labels("mailbox_gmail", "gm_1", ["CUSTOM"]))
    run(driver.watch("mailbox_gmail", lambda event: None))
    first_poll = run(driver.poll("mailbox_gmail"))
    second_poll = run(driver.poll("mailbox_gmail", since_state="10"))
    run(driver.stop_watch("mailbox_gmail"))

    assert message_id.startswith("<")
    assert sent_draft_message_id.startswith("<")
    assert len(http_client.sent_raw) == 1
    assert flags["read"] is True
    assert flags["starred"] is True
    assert "INBOX" not in http_client.messages["gm_1"]["labelIds"]
    assert "CUSTOM" in http_client.messages["gm_1"]["labelIds"]
    assert first_poll == []
    assert len(second_poll) == 1
    assert second_poll[0].provider_message_id == "gm_2"
    assert http_client.watch_stopped is True


def test_gmail_driver_maps_quota_errors() -> None:
    with pytest.raises(QuotaExceededError):
        make_driver(quota_error=True)


def test_gmail_driver_attachment_content_id_populated_and_stripped() -> None:
    """Gmail parts with a Content-ID header yield content_id with brackets stripped; absent -> None."""
    driver = make_driver()
    http = driver._http_client  # type: ignore[attr-defined]

    # Add an inline image part with a Content-ID header to the existing message payload.
    existing_payload = http.messages["gm_1"]["payload"]
    existing_payload["parts"].append(  # type: ignore[index]
        {
            "mimeType": "image/png",
            "filename": "logo.png",
            "headers": [
                {"name": "Content-ID", "value": "<logo-cid@example.com>"},
                {"name": "Content-Disposition", "value": "inline"},
            ],
            "body": {"attachmentId": "att_logo", "size": 8},
        }
    )

    message = run(driver.get_message("mailbox_gmail", "gm_1"))

    # The plain PDF attachment (no Content-ID header) -> content_id is None.
    pdf = next(d for d in message.attachments if d.filename == "brief.pdf")
    assert pdf.content_id is None

    # The inline PNG with a bracketed Content-ID -> brackets stripped.
    png = next(d for d in message.attachments if d.filename == "logo.png")
    assert png.content_id == "logo-cid@example.com"


def test_gmail_driver_advertises_watch_mode_poll() -> None:
    """T01.5: Gmail exposes watch_mode='poll' so the supervisor polls via historyId."""
    driver = make_driver()

    assert driver.get_capabilities().watch_mode == "poll"


def test_gmail_driver_subscription_methods_are_stubbed() -> None:
    """The Pub/Sub webhook/subscription seam raises until WS-E implements it."""
    driver = make_driver()
    handle = SubscriptionHandle(id="sub_1")

    with pytest.raises(NotImplementedError, match="WS-E stub"):
        run(driver.create_subscription("mailbox_gmail", "https://hook.example", client_state="cs"))
    with pytest.raises(NotImplementedError, match="WS-E stub"):
        run(driver.renew_subscription("mailbox_gmail", handle))
    with pytest.raises(NotImplementedError, match="WS-E stub"):
        run(driver.delete_subscription("mailbox_gmail", handle))
    with pytest.raises(NotImplementedError, match="WS-E stub"):
        run(driver.parse_webhook({}, b"{}"))


def test_gmail_poll_changes_returns_events_and_authoritative_cursor() -> None:
    """T01.5: poll_changes emits email.received events and the response historyId cursor."""
    driver = make_driver()

    # First history poll returns no changes (fake's first page).
    first = run(driver.poll_changes("mailbox_gmail", since_state="10"))
    assert isinstance(first, MailPollResult)
    assert first.events == []
    assert first.cursor == "10"
    assert first.fully_drained is True

    # Second poll surfaces the newly-added message.
    second = run(driver.poll_changes("mailbox_gmail", since_state="10"))
    assert isinstance(second, MailPollResult)
    assert len(second.events) == 1
    event = second.events[0]
    assert event.event_type == "email.received"
    assert event.provider_message_id == "gm_2"
    assert event.mailbox_id == "mailbox_gmail"
    assert second.cursor == "11"
    assert second.fully_drained is True


def test_gmail_poll_changes_cursor_round_trips() -> None:
    """T01.5: The cursor returned from poll_changes can be passed back as since_state."""
    driver = make_driver()

    # Establish starting cursor via first poll.
    first = run(driver.poll_changes("mailbox_gmail", since_state="10"))
    assert first.cursor == "10"

    # Passing that cursor back in should surface the next batch.
    second = run(driver.poll_changes("mailbox_gmail", since_state=first.cursor))
    assert second.cursor == "11"
    assert len(second.events) == 1
    assert second.events[0].provider_message_id == "gm_2"

    # Passing the latest cursor on a drained feed keeps the cursor stable.
    third = run(driver.poll_changes("mailbox_gmail", since_state=second.cursor))
    # The fake client wraps around after history_polls > 2: history_polls will be
    # 3, which goes back to the "first" branch of the counter (always adds new gm_2
    # again in the fake — that's fine; what matters is cursor never goes backwards).
    assert third.cursor is not None
    assert third.cursor >= second.cursor  # historyId is monotonically non-decreasing


def test_gmail_poll_changes_cursor_never_regresses() -> None:
    """T01.5: When the API returns no new historyId the prior cursor is kept."""

    class NoNewHistoryIdFake(FakeGmailHttpClient):
        """Simulates an edge case where historyId is absent from the /history response."""

        async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
            path = url.split("/gmail/v1/users/me", 1)[-1]
            if path == "/history" and method == "GET":
                # Return history with no ``historyId`` key — driver must keep prior cursor.
                return HttpResponse(200, json_body={"history": []})
            return await super().request(method, url, headers=headers, params=params, json_body=json_body, data=data)

    driver = GmailApiDriver(
        GmailApiDriverConfig(mailbox_id="mailbox_gmail", email_address="ops@example.com", max_retries=0),
        http_client=NoNewHistoryIdFake(),
        sleep_func=_noop_sleep,
    )
    run(driver.connect(CredentialBundle(kind="oauth2", values={"access_token": "token"})))

    result = run(driver.poll_changes("mailbox_gmail", since_state="42"))
    # No historyId in response — cursor must remain "42", never regress to empty/None.
    assert result.cursor == "42"
    assert result.events == []


def _paginated_history_driver():
    """A driver whose /history answers in two pages (page 2 only with pageToken)."""

    class PaginatedHistoryFake(FakeGmailHttpClient):
        """Returns a nextPageToken on the first /history call."""

        async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
            path = url.split("/gmail/v1/users/me", 1)[-1]
            if path == "/history" and method == "GET":
                self.history_polls += 1
                self.page_tokens = [*getattr(self, "page_tokens", []), (params or {}).get("pageToken")]
                if not (params or {}).get("pageToken"):
                    # First page: one event + a nextPageToken.
                    self.messages["gm_2"] = gmail_payload(
                        "gm_2",
                        subject="Page 1",
                        text="page1",
                        html="<p>p1</p>",
                        labels=["INBOX"],
                        history_id="20",
                    )
                    return HttpResponse(
                        200,
                        json_body={
                            "historyId": "20",
                            "nextPageToken": "tok_page2",
                            "history": [{"id": "15", "messagesAdded": [{"message": {"id": "gm_2"}}]}],
                        },
                    )
                # Second page: more events, no token.
                self.messages["gm_3"] = gmail_payload(
                    "gm_3",
                    subject="Page 2",
                    text="page2",
                    html="<p>p2</p>",
                    labels=["INBOX"],
                    history_id="21",
                )
                return HttpResponse(
                    200,
                    json_body={
                        "historyId": "21",
                        "history": [{"id": "18", "messagesAdded": [{"message": {"id": "gm_3"}}]}],
                    },
                )
            return await super().request(method, url, headers=headers, params=params, json_body=json_body, data=data)

    driver = GmailApiDriver(
        GmailApiDriverConfig(mailbox_id="mailbox_gmail", email_address="ops@example.com", max_retries=0),
        http_client=PaginatedHistoryFake(),
        sleep_func=_noop_sleep,
    )
    run(driver.connect(CredentialBundle(kind="oauth2", values={"access_token": "token"})))
    return driver


def test_gmail_poll_changes_walks_every_history_page() -> None:
    """One poll drains all pages; the cursor reaches the head only after the last page
    (jumping to page 1's historyId used to skip everything on page 2)."""
    driver = _paginated_history_driver()
    result = run(driver.poll_changes("mailbox_gmail", since_state="10"))
    assert [event.provider_message_id for event in result.events] == ["gm_2", "gm_3"]
    assert result.fully_drained is True
    assert result.cursor == "21"
    assert driver._http_client.page_tokens == [None, "tok_page2"]  # type: ignore[attr-defined]


def test_gmail_poll_changes_page_cap_keeps_a_resumable_cursor(monkeypatch) -> None:
    from automailic.drivers import gmail

    monkeypatch.setattr(gmail, "_HISTORY_MAX_PAGES", 1)
    driver = _paginated_history_driver()
    first = run(driver.poll_changes("mailbox_gmail", since_state="10"))
    assert first.fully_drained is False
    assert first.cursor == "15"  # last record processed, not the mailbox head
    assert [event.provider_message_id for event in first.events] == ["gm_2"]


def test_gmail_poll_changes_baseline_establishment_on_first_poll() -> None:
    """T01.5: On first poll with no stored historyId, baseline from profile without flooding."""
    driver = make_driver()
    http_client: FakeGmailHttpClient = driver._http_client  # type: ignore[assignment]

    # No since_state and no stored state — should establish baseline, return no events.
    result = run(driver.poll_changes("mailbox_gmail"))
    assert isinstance(result, MailPollResult)
    assert result.events == []
    # Cursor is the profile's historyId ("10" per FakeGmailHttpClient).
    assert result.cursor == "10"
    assert result.fully_drained is True
    # The baseline must NOT have triggered a /history call (history_polls stays 0).
    assert http_client.history_polls == 0


def test_gmail_driver_service_account_impersonates_mailbox_address() -> None:
    """Org-wide path: a service_account bundle with no explicit subject impersonates
    the configured mailbox address, and the minted bearer token reaches the API."""
    import json
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from automailic.drivers.gmail import _urlsafe_b64decode

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")

    class ServiceAccountFake:
        def __init__(self) -> None:
            self.assertion: str | None = None
            self.auth_headers: list[str] = []

        async def request(self, method, url, *, headers=None, params=None, json_body=None, data=None):
            if "oauth2.googleapis.com/token" in url:
                from urllib.parse import parse_qs

                form = {k: v[0] for k, v in parse_qs(data.decode("utf-8")).items()}
                self.assertion = form["assertion"]
                return HttpResponse(200, json_body={"access_token": "sa-token", "expires_in": 3600})
            self.auth_headers.append((headers or {}).get("Authorization", ""))
            return HttpResponse(200, json_body={"emailAddress": "ops@example.com", "historyId": "10"})

    fake = ServiceAccountFake()
    driver = GmailApiDriver(
        GmailApiDriverConfig(mailbox_id="mailbox_gmail", email_address="ops@example.com", max_retries=0),
        http_client=fake,
        sleep_func=_noop_sleep,
    )
    run(driver.connect(
        CredentialBundle(
            kind="gmail_api",
            values={
                "service_account": {
                    "client_email": "svc@project.iam.gserviceaccount.com",
                    "private_key": pem,
                    # No "subject" — the driver defaults it to email_address.
                }
            },
        )
    ))

    assert fake.assertion is not None
    _, claims_seg, _ = fake.assertion.split(".")
    claims = json.loads(_urlsafe_b64decode(claims_seg))
    assert claims["sub"] == "ops@example.com"  # impersonates the configured mailbox
    # The connect()/health_check GET /profile carried the minted bearer token.
    assert fake.auth_headers and fake.auth_headers[0] == "Bearer sa-token"

def test_gmail_poll_changes_reports_an_expired_history_id() -> None:
    """A server off longer than Gmail keeps history gets 404 from history.list: the driver
    says the cursor expired (retrying it can never work) and forgets its own copy."""
    from automailic.email import CursorExpiredError

    class _ExpiredHistory(FakeGmailHttpClient):
        async def request(self, method, url, **kwargs):
            if url.endswith("/history") and method == "GET":
                return HttpResponse(404, json_body={"error": {"message": "Requested entity was not found."}})
            return await super().request(method, url, **kwargs)

    driver = GmailApiDriver(
        GmailApiDriverConfig(mailbox_id="mailbox_gmail", email_address="ops@example.com", max_retries=0),
        http_client=_ExpiredHistory(),
        sleep_func=_noop_sleep,
    )
    run(driver.connect(CredentialBundle(kind="oauth2", values={"access_token": "token"})))

    with pytest.raises(CursorExpiredError):
        run(driver.poll_changes("mailbox_gmail", since_state="3"))

    # With no cursor, the next poll starts a fresh baseline from the profile.
    fresh = run(driver.poll_changes("mailbox_gmail"))
    assert fresh.events == [] and fresh.cursor == "10"


def test_gmail_search_pages_with_the_label_and_page_token() -> None:
    driver = make_driver()
    client = driver._http_client
    client.messages["gm_2"] = gmail_payload(
        "gm_2", subject="Invoice 2", text="t", html="<p>t</p>", labels=["INBOX"], history_id="11"
    )
    calls: list[dict[str, object]] = []
    original = client.request

    async def request(method, url, *, headers=None, params=None, json_body=None, data=None):
        path = url.split("/gmail/v1/users/me", 1)[-1]
        if path == "/messages" and method == "GET":
            calls.append(dict(params or {}))
            if params.get("pageToken") is None:
                return HttpResponse(200, json_body={"messages": [{"id": "gm_1"}], "nextPageToken": "tok-2"})
            return HttpResponse(200, json_body={"messages": [{"id": "gm_2"}]})
        return await original(method, url, headers=headers, params=params, json_body=json_body, data=data)

    client.request = request
    first, cursor, total = run(driver.search_messages_page("mailbox_gmail", "invoice", folder="INBOX", page_size=1))
    assert [m.provider_message_id for m in first] == ["gm_1"] and cursor == "tok-2" and total is None
    second, cursor, _ = run(driver.search_messages_page("mailbox_gmail", "invoice", folder="INBOX", page_cursor=cursor, page_size=1))
    assert [m.provider_message_id for m in second] == ["gm_2"] and cursor is None
    assert calls[0] == {"q": "invoice", "labelIds": "INBOX", "maxResults": 1, "pageToken": None}
    assert calls[1]["pageToken"] == "tok-2"
    # The unpaged call still answers with a list.
    assert [m.provider_message_id for m in run(driver.search_messages("mailbox_gmail", "invoice"))] == ["gm_1"]


# --- Label names vs label ids ---------------------------------------------------
# The folder tree, rules and agent tools name Gmail labels by name; the Gmail API's
# labelIds / addLabelIds / removeLabelIds take ids. System labels share name and id
# ("INBOX"); user labels do not ("Receipts" is "Label_7").


def make_labelled_driver() -> GmailApiDriver:
    driver = make_driver()
    driver._http_client.labels = [
        {"id": "INBOX", "name": "INBOX"},
        {"id": "TRASH", "name": "TRASH"},
        {"id": "UNREAD", "name": "UNREAD"},
        {"id": "Label_7", "name": "Receipts"},
        {"id": "Label_8", "name": "Projects/2026"},
    ]
    return driver


def modify_bodies(http_client: FakeGmailHttpClient) -> list[dict[str, object]]:
    return [body for method, path, _params, body in http_client.calls if method == "POST" and path.endswith("/modify")]


def test_gmail_move_into_user_label_sends_its_id() -> None:
    driver = make_labelled_driver()
    http_client = driver._http_client

    assert "Receipts" in run(driver.list_folders("mailbox_gmail"))
    run(driver.move_message("mailbox_gmail", "gm_1", "Receipts"))

    body = modify_bodies(http_client)[-1]
    assert body["addLabelIds"] == ["Label_7"]
    assert body["removeLabelIds"] == ["INBOX"]
    assert http_client.messages["gm_1"]["labelIds"] == ["Label_7", "UNREAD"]


def test_gmail_move_accepts_label_id_and_nested_name() -> None:
    driver = make_labelled_driver()
    http_client = driver._http_client

    run(driver.move_message("mailbox_gmail", "gm_1", "Label_7"))
    assert modify_bodies(http_client)[-1]["addLabelIds"] == ["Label_7"]

    run(driver.move_message("mailbox_gmail", "gm_1", "projects/2026"))
    assert modify_bodies(http_client)[-1]["addLabelIds"] == ["Label_8"]


def test_gmail_move_into_system_label_is_unchanged() -> None:
    driver = make_labelled_driver()
    http_client = driver._http_client

    run(driver.move_message("mailbox_gmail", "gm_1", "TRASH"))

    body = modify_bodies(http_client)[-1]
    assert body["addLabelIds"] == ["TRASH"]
    assert body["removeLabelIds"] == ["INBOX"]


def test_gmail_move_back_to_inbox_keeps_inbox() -> None:
    driver = make_labelled_driver()
    http_client = driver._http_client
    http_client.messages["gm_1"]["labelIds"] = ["Label_7", "TRASH"]

    run(driver.move_message("mailbox_gmail", "gm_1", "INBOX"))

    body = modify_bodies(http_client)[-1]
    assert body["addLabelIds"] == ["INBOX"]
    assert body["removeLabelIds"] == ["TRASH"]


def test_gmail_label_and_unlabel_resolve_names() -> None:
    driver = make_labelled_driver()
    http_client = driver._http_client

    run(driver.add_labels("mailbox_gmail", "gm_1", ["Receipts", "UNREAD"]))
    assert modify_bodies(http_client)[-1]["addLabelIds"] == ["Label_7", "UNREAD"]

    run(driver.remove_labels("mailbox_gmail", "gm_1", ["Receipts"]))
    assert modify_bodies(http_client)[-1]["removeLabelIds"] == ["Label_7"]


def test_gmail_list_and_search_by_user_label_send_its_id() -> None:
    driver = make_labelled_driver()
    http_client = driver._http_client

    run(driver.list_messages("mailbox_gmail", folder="Receipts"))
    run(driver.search_messages("mailbox_gmail", "invoice", folder="Receipts"))
    run(driver.list_messages("mailbox_gmail"))

    list_params = [params for method, path, params, _body in http_client.calls if method == "GET" and path == "/messages"]
    assert [params["labelIds"] for params in list_params] == ["Label_7", "Label_7", "INBOX"]


def test_gmail_label_lookup_is_cached_and_refreshed_on_miss() -> None:
    driver = make_labelled_driver()
    http_client = driver._http_client

    def label_fetches() -> int:
        return sum(1 for method, path, _p, _b in http_client.calls if method == "GET" and path == "/labels")

    run(driver.move_message("mailbox_gmail", "gm_1", "Receipts"))
    run(driver.move_message("mailbox_gmail", "gm_1", "Receipts"))
    assert label_fetches() == 1

    # A label created outside this driver: the miss refreshes the cache once.
    http_client.labels.append({"id": "Label_9", "name": "Travel"})
    run(driver.move_message("mailbox_gmail", "gm_1", "Travel"))
    assert modify_bodies(http_client)[-1]["addLabelIds"] == ["Label_9"]
    assert label_fetches() == 2


def test_gmail_rename_and_delete_folder_accept_label_name() -> None:
    driver = make_labelled_driver()
    http_client = driver._http_client

    run(driver.rename_folder("mailbox_gmail", "Receipts", "Bills"))
    assert {"id": "Label_7", "name": "Bills"} in http_client.labels
    run(driver.move_message("mailbox_gmail", "gm_1", "Bills"))
    assert modify_bodies(http_client)[-1]["addLabelIds"] == ["Label_7"]

    run(driver.delete_folder("mailbox_gmail", "Bills"))
    assert "Label_7" not in {label["id"] for label in http_client.labels}


def test_gmail_label_cache_is_dropped_when_folders_change() -> None:
    """A label deleted and made again under the same name gets a new id: a move after
    that must not use the old id still in the name -> id cache."""
    driver = make_labelled_driver()
    http_client = driver._http_client

    run(driver.move_message("mailbox_gmail", "gm_1", "Receipts"))
    assert modify_bodies(http_client)[-1]["addLabelIds"] == ["Label_7"]

    run(driver.delete_folder("mailbox_gmail", "Receipts"))
    new_id = run(driver.create_folder("mailbox_gmail", "Receipts"))
    assert new_id != "Label_7"
    run(driver.move_message("mailbox_gmail", "gm_1", "Receipts"))
    assert modify_bodies(http_client)[-1]["addLabelIds"] == [new_id]

    run(driver.rename_folder("mailbox_gmail", "Receipts", "Bills"))
    run(driver.move_message("mailbox_gmail", "gm_1", "Bills"))
    assert modify_bodies(http_client)[-1]["addLabelIds"] == [new_id]
