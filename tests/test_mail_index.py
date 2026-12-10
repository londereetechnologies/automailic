"""The folder index: the catalog serves folder pages (sorted, filtered, counted) and a
background sync keeps it current cheaply — one STATUS when nothing changed, a CONDSTORE
delta when something did."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from automailic.email import ThreadedAsyncEmailDriver
from automailic.mail_catalog import MailCatalog, MailCatalogService
from tests.test_imap_bulk_triage import _driver, _raw
from tests.test_imap_list_order import BASE, DatedFakeImap
from tests.test_mail_catalog import _Manager


class CondstoreFakeImap(DatedFakeImap):
    """Adds CONDSTORE: a modseq per message, STATUS with UIDNEXT/HIGHESTMODSEQ and
    UID FETCH ... (CHANGEDSINCE n)."""

    def __init__(self, mailboxes) -> None:
        super().__init__(mailboxes)
        self.capabilities = (*self.capabilities, "CONDSTORE")
        self.modseq = 1
        self.uidnext = 100
        for entries in self.mailboxes.values():
            for entry in entries:
                entry["modseq"] = 1
        self.statuses = 0
        self.changed_fetches = 0

    def touch(self, entry) -> None:
        self.modseq += 1
        entry["modseq"] = self.modseq

    def add(self, folder: str, uid: int, subject: str, received) -> None:
        entry = {"uid": str(uid), "raw": _raw(uid, "Ann <ann@example.com>", subject), "flags": [], "received": received}
        self.mailboxes[folder].append(entry)
        self.touch(entry)

    def status(self, mailbox, names):
        self.statuses += 1
        name = mailbox.strip('"')
        entries = self.mailboxes[name]
        uidnext = max([int(e["uid"]) for e in entries] + [0]) + 1
        return "OK", [f'"{name}" (MESSAGES {len(entries)} UIDNEXT {uidnext} UIDVALIDITY 777 HIGHESTMODSEQ {self.modseq})'.encode()]

    def uid(self, command, *args):
        if command.upper() == "FETCH" and "INTERNALDATE" in str(args[1]).upper():
            since = None
            if "CHANGEDSINCE" in str(args[1]).upper():
                self.changed_fetches += 1
                since = int(str(args[1]).rsplit(" ", 1)[1].rstrip(")"))
            entries = self.mailboxes[self.selected_folder]
            wanted = {e["uid"] for e in entries} if str(args[0]) == "1:*" else set(self._expand_uid_set(str(args[0])))
            data = []
            for seq, entry in enumerate(entries, 1):
                if entry["uid"] not in wanted or (since is not None and entry["modseq"] <= since):
                    continue
                stamp = entry["received"].strftime("%d-%b-%Y %H:%M:%S +0000")
                flags = " ".join(entry["flags"])
                data.append(f'{seq} (UID {entry["uid"]} FLAGS ({flags}) INTERNALDATE "{stamp}")'.encode())
            return "OK", data or [None]
        return super().uid(command, *args)


def _inbox() -> dict[str, list[dict[str, object]]]:
    # UIDs out of received order, as after a batch move.
    ages = {"1": 3, "2": 1, "3": 2}
    return {
        "INBOX": [
            {"uid": uid, "raw": _raw(int(uid), "Shop <deals@shop.example>", f"{age}d"), "flags": [],
             "received": BASE - timedelta(days=age)}
            for uid, age in ages.items()
        ]
    }


def _subjects(rows) -> list[str]:
    return [row["subject"] for row in rows]


def test_pages_come_from_the_index_and_a_sync_applies_only_what_changed() -> None:
    client = CondstoreFakeImap(_inbox())
    service = MailCatalogService(MailCatalog(), _Manager(ThreadedAsyncEmailDriver(_driver(client))))
    asyncio.run(service.refresh("t", "primary", ["INBOX"]))
    rows, total = service.catalog.page("t", "primary", "INBOX")
    assert total == 3 and _subjects(rows) == ["1d", "2d", "3d"]
    from automailic.drivers.common import header_row

    assert header_row("INBOX:9", b"From: a@b.c\r\nMessage-ID: <x@y>\r\n\r\n", read=False)["message_id"] == "x@y"

    # Nothing changed: one STATUS, no FETCH.
    fetches = client.changed_fetches
    assert asyncio.run(service.sync_folder("t", "primary", "INBOX"))["mode"] == "unchanged"
    assert client.changed_fetches == fetches

    # New mail, a flag set elsewhere, and a message archived elsewhere.
    client.add("INBOX", 4, "new", BASE)
    flagged = next(e for e in client.mailboxes["INBOX"] if e["uid"] == "3")
    flagged["flags"] = [r"\Flagged"]
    client.touch(flagged)
    client.mailboxes["INBOX"][:] = [e for e in client.mailboxes["INBOX"] if e["uid"] != "1"]
    report = asyncio.run(service.sync_folder("t", "primary", "INBOX"))
    assert report["mode"] == "delta" and report["added"] == 1

    rows, total = service.catalog.page("t", "primary", "INBOX")
    assert total == 3 and _subjects(rows) == ["new", "1d", "2d"]
    rows, total = service.catalog.page("t", "primary", "INBOX", show=["flagged"])
    assert total == 1 and _subjects(rows) == ["2d"]
    rows, _ = service.catalog.page("t", "primary", "INBOX", sort="flagged_first")
    assert _subjects(rows)[0] == "2d"
    rows, total = service.catalog.page("t", "primary", "INBOX", offset=2, limit=2)
    assert _subjects(rows) == ["2d"]


def test_a_folder_not_indexed_yet_is_listed_from_the_server_while_it_builds() -> None:
    client = CondstoreFakeImap(_inbox())
    service = MailCatalogService(MailCatalog(), _Manager(ThreadedAsyncEmailDriver(_driver(client))))

    async def run():
        first = await service.page("t", "primary", "INBOX", sort="date_desc", show=[], offset=0, limit=50)
        await asyncio.sleep(0.2)  # the background scan
        second = await service.page("t", "primary", "INBOX", sort="date_desc", show=[], offset=0, limit=50)
        for task in service.__dict__.get("_sync_loops", {}).values():
            task.cancel()
        return first, second

    first, second = asyncio.run(run())
    assert first is None
    assert second is not None and second[1] == 3


def test_a_waiting_client_hears_which_folders_changed() -> None:
    service = MailCatalogService(MailCatalog(), _Manager(None))

    async def run():
        first = await service.changes_since("t", "primary", None)
        assert first["folders"] == [] and not first["reset"]
        waiter = asyncio.create_task(service.changes_since("t", "primary", first["cursor"], wait=5))
        await asyncio.sleep(0.05)
        assert not waiter.done()  # held open until something changes
        service.note_changed("t", "primary", ["Promotions"])
        changed = await asyncio.wait_for(waiter, 1)
        assert changed["folders"] == ["Promotions"] and changed["cursor"] != first["cursor"]
        # Nothing new since: a zero wait answers at once, with no folders.
        again = await service.changes_since("t", "primary", changed["cursor"])
        assert again["folders"] == []
        # A cursor from before a restart asks the client to reload everything.
        stale = await service.changes_since("t", "primary", "oldepoch:7")
        assert stale["reset"]

    asyncio.run(run())


def test_new_mail_wakes_the_sync_instead_of_waiting_for_the_round() -> None:
    client = CondstoreFakeImap(_inbox())
    service = MailCatalogService(MailCatalog(), _Manager(ThreadedAsyncEmailDriver(_driver(client))))

    async def run():
        await service.refresh("t", "primary", ["INBOX"])
        service.note_viewed("t", "primary", "INBOX")  # starts the loop
        await asyncio.sleep(0.1)  # first round: unchanged
        cursor = (await service.changes_since("t", "primary", None))["cursor"]
        client.add("INBOX", 4, "new", BASE)
        service.request_sync("t", "primary", "INBOX")
        changed = await service.changes_since("t", "primary", cursor, wait=2)
        for task in service.__dict__.get("_sync_loops", {}).values():
            task.cancel()
        return changed

    changed = asyncio.run(run())
    assert changed["folders"] == ["INBOX"]
    rows, total = service.catalog.page("t", "primary", "INBOX")
    assert total == 4 and rows[0]["subject"] == "new"
