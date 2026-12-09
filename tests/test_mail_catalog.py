"""The mail catalog: a header row for every message in a folder, built from a bulk scan
(or a paged listing), replaced wholesale on refresh, and summarised for the whole mailbox."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.email import ThreadedAsyncEmailDriver
from automailic.mail_catalog import MailCatalog, MailCatalogService, catalog_path_for

from tests.support_setup_runtime import seed_setup_runtime
from tests.test_imap_bulk_triage import BulkFakeImap, _driver, _inbox, _raw
from tests.test_rule_authoring_read_tools import _give_mailbox_credentials as give_mailbox_credentials


class _Manager:
    def __init__(self, driver) -> None:  # type: ignore[no-untyped-def]
        self.driver = driver

    async def get_driver(self, tenant_id, mailbox_id):  # type: ignore[no-untyped-def]
        return self.driver


def test_refresh_catalogs_every_inbox_message_from_a_bulk_scan() -> None:
    client = BulkFakeImap(_inbox(1203))
    service = MailCatalogService(MailCatalog(), _Manager(ThreadedAsyncEmailDriver(_driver(client))))
    summary = asyncio.run(service.refresh("t", "primary"))
    assert summary["total"] == 1203 and summary["unread"] == 601
    assert summary["senders"] == 2 and summary["with_unsubscribe"] == 802
    (inbox,) = summary["folders"]
    assert inbox["folder"] == "INBOX" and inbox["complete"] is True and inbox["total"] == 1203
    assert summary["scanned"][0]["messages"] == 1203 and summary["scanned"][0]["mode"] == "full"
    # One flags-only pass, then headers 500 at a time.
    assert len([c for c in client.commands if c[0] == "FETCH"]) == 1 + 3


def test_refresh_replaces_the_folder_so_moved_mail_drops_out() -> None:
    client = BulkFakeImap(_inbox(30))
    driver = _driver(client)
    service = MailCatalogService(MailCatalog(), _Manager(ThreadedAsyncEmailDriver(driver)))
    asyncio.run(service.refresh("t", "primary"))
    driver.move_messages("primary", [f"INBOX:{i}" for i in range(1, 31) if i % 3], "Promotions")
    summary = asyncio.run(service.refresh("t", "primary", ["INBOX", "Promotions"]))
    by_folder = {f["folder"]: f for f in summary["folders"]}
    assert by_folder["INBOX"]["total"] == 10 and by_folder["Promotions"]["total"] == 20
    assert summary["total"] == 30


def test_catalog_is_kept_per_mailbox_and_tenant() -> None:
    catalog = MailCatalog()
    row = {"provider_message_id": "INBOX:1", "from_address": "A@X.example", "subject": "s", "read": False}
    catalog.replace_folder("t1", "m1", "INBOX", [row])
    catalog.replace_folder("t2", "m1", "INBOX", [row, {**row, "provider_message_id": "INBOX:2"}])
    assert catalog.summary("t1", "m1")["total"] == 1
    assert catalog.summary("t2", "m1")["total"] == 2
    assert catalog.summary("t1", "other")["total"] == 0


def test_catalog_file_sits_beside_a_file_backed_store(tmp_path) -> None:
    class _P:
        _db_path = str(tmp_path / "automailic.db")

    assert catalog_path_for(_P()) == str(tmp_path / "automailic.catalog.db")
    assert catalog_path_for(object()) == ":memory:"


def test_catalog_routes_refresh_by_listing_when_a_driver_has_no_bulk_scan(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    give_mailbox_credentials(runtime)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    with TestClient(app) as client:
        refreshed = client.post(
            "/api/mail/mailbox_a/catalog/refresh", headers={"X-Tenant-Id": "tenant_a"}, json={}
        )
        assert refreshed.status_code == 200, refreshed.text
        body = refreshed.json()
        assert body["total"] >= 1 and body["scanned"][0]["folder"] == "INBOX"
        summary = client.get("/api/mail/mailbox_a/catalog", headers={"X-Tenant-Id": "tenant_a"})
        assert summary.status_code == 200 and summary.json()["total"] == body["total"]


def test_a_second_refresh_fetches_headers_only_for_new_mail() -> None:
    client = BulkFakeImap(_inbox(40))
    service = MailCatalogService(MailCatalog(), _Manager(ThreadedAsyncEmailDriver(_driver(client))))
    asyncio.run(service.refresh("t", "primary"))
    inbox = client.mailboxes["INBOX"]
    inbox[:] = [e for e in inbox if e["uid"] not in {"3", "4"}]  # archived elsewhere
    inbox[0]["flags"] = [r"\Seen"] if r"\Seen" not in inbox[0]["flags"] else []  # read state flipped
    for uid in (41, 42, 43):
        inbox.append({"uid": str(uid), "raw": _raw(uid, "New <new@x.example>", f"New {uid}"), "flags": []})
    client.commands.clear()
    summary = asyncio.run(service.refresh("t", "primary"))
    (report,) = summary["scanned"]
    assert report["mode"] == "incremental"
    assert (report["added"], report["removed"], report["read_changed"]) == (3, 2, 1)
    assert summary["total"] == 41
    header_fetches = [c for c in client.commands if c[0] == "FETCH" and c[1] != "1:2,5:43"]
    assert header_fetches == [("FETCH", "41:43")]


def test_a_changed_uidvalidity_forces_a_full_rescan() -> None:
    client = BulkFakeImap(_inbox(10))
    client.uidvalidity = b"1"
    client.response = lambda name: ("OK", [client.uidvalidity])  # type: ignore[method-assign]
    service = MailCatalogService(MailCatalog(), _Manager(ThreadedAsyncEmailDriver(_driver(client))))
    asyncio.run(service.refresh("t", "primary"))
    assert asyncio.run(service.refresh("t", "primary"))["scanned"][0]["mode"] == "incremental"
    client.uidvalidity = b"2"
    summary = asyncio.run(service.refresh("t", "primary"))
    assert summary["scanned"][0]["mode"] == "full" and summary["total"] == 10
