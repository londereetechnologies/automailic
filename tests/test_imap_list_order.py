"""Folder lists on IMAP: received-date order (not UID order), real paging, read/flag
filters, the match count, and per-folder unread/total counts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tests.test_imap_bulk_triage import BulkFakeImap, _driver, _raw

BASE = datetime(2025, 6, 1, 9, 0, tzinfo=timezone.utc)


class DatedFakeImap(BulkFakeImap):
    """Answers UID FETCH (UID INTERNALDATE), SEARCH with SEEN/UNSEEN/FLAGGED/UNFLAGGED,
    STATUS, and the UIDVALIDITY response, from per-message `received` datetimes."""

    def __init__(self, mailboxes) -> None:
        super().__init__(mailboxes)
        self.date_fetches: list[str] = []

    def _matches(self, entry, criteria: str) -> bool:
        flags = entry["flags"]
        for word in criteria.split():
            if word == "UNSEEN" and r"\Seen" in flags:
                return False
            if word == "SEEN" and r"\Seen" not in flags:
                return False
            if word == "FLAGGED" and r"\Flagged" not in flags:
                return False
            if word == "UNFLAGGED" and r"\Flagged" in flags:
                return False
        return True

    def uid(self, command, *args):
        command = command.upper()
        entries = self.mailboxes[self.selected_folder]
        if command == "SEARCH" and args and args[0] is None:
            criteria = str(args[-1])
            return "OK", [" ".join(e["uid"] for e in entries if self._matches(e, criteria)).encode()]
        if command == "FETCH" and "INTERNALDATE" in str(args[1]).upper():
            self.date_fetches.append(str(args[0]))
            data = []
            for seq, uid in enumerate(self._expand_uid_set(str(args[0])), 1):
                entry = self._find_entry(uid)
                if entry is None:
                    continue
                stamp = entry["received"].strftime("%d-%b-%Y %H:%M:%S +0000")
                data.append(f'{seq} (UID {uid} INTERNALDATE "{stamp}")'.encode())
            return "OK", data
        return super().uid(command, *args)

    def response(self, code):
        return code, [b"777"]

    def status(self, mailbox, names):
        name = mailbox.strip('"')
        if name not in self.mailboxes:
            return "NO", [b"no such mailbox"]
        entries = self.mailboxes[name]
        unseen = sum(1 for e in entries if r"\Seen" not in e["flags"])
        return "OK", [f'"{name}" (MESSAGES {len(entries)} UNSEEN {unseen})'.encode()]


def _promotions() -> dict[str, list[dict[str, object]]]:
    # Batch-moved mail: UIDs follow the order of the move, not when it arrived. UID 1 is
    # the newest message; UID 5 the oldest.
    entries = []
    for uid in range(1, 6):
        entries.append({
            "uid": str(uid),
            "raw": _raw(uid, "Shop <deals@shop.example>", f"Deal {uid}"),
            "flags": [r"\Seen"] if uid in (1, 2) else ([r"\Flagged"] if uid == 4 else []),
            "received": BASE - timedelta(days=uid),
        })
    return {"INBOX": [], "Promotions": entries}


def _subjects(items) -> list[str]:
    return [item.subject for item in items]


def test_folders_list_newest_received_first_not_by_uid_and_page_through() -> None:
    driver = _driver(DatedFakeImap(_promotions()))
    first, cursor, total = driver.list_messages_page("primary", folder="Promotions", page_size=2)
    assert total == 5 and _subjects(first) == ["Deal 1", "Deal 2"] and cursor
    second, cursor, _ = driver.list_messages_page("primary", folder="Promotions", page_size=2, page_cursor=cursor)
    third, last, _ = driver.list_messages_page("primary", folder="Promotions", page_size=2, page_cursor=cursor)
    assert _subjects(second) == ["Deal 3", "Deal 4"] and _subjects(third) == ["Deal 5"] and last is None

    oldest, _, _ = driver.list_messages_page("primary", folder="Promotions", sort="date_asc")
    assert _subjects(oldest) == ["Deal 5", "Deal 4", "Deal 3", "Deal 2", "Deal 1"]


def test_unread_and_flagged_first_and_filters() -> None:
    driver = _driver(DatedFakeImap(_promotions()))
    unread_first, _, _ = driver.list_messages_page("primary", folder="Promotions", sort="unread_first")
    assert _subjects(unread_first) == ["Deal 3", "Deal 4", "Deal 5", "Deal 1", "Deal 2"]
    flagged_first, _, _ = driver.list_messages_page("primary", folder="Promotions", sort="flagged_first")
    assert _subjects(flagged_first)[0] == "Deal 4"

    unread, _, total = driver.list_messages_page("primary", folder="Promotions", show="unread")
    assert total == 3 and _subjects(unread) == ["Deal 3", "Deal 4", "Deal 5"]
    flagged, _, total = driver.list_messages_page("primary", folder="Promotions", show="flagged")
    assert total == 1 and _subjects(flagged) == ["Deal 4"]


def test_received_dates_are_fetched_once_per_message() -> None:
    client = DatedFakeImap(_promotions())
    driver = _driver(client)
    driver.list_messages_page("primary", folder="Promotions")
    driver.list_messages_page("primary", folder="Promotions", sort="date_asc")
    assert len(client.date_fetches) == 1


def test_folder_counts_come_from_status() -> None:
    driver = _driver(DatedFakeImap(_promotions()))
    counts = driver.folder_counts("primary")
    assert counts["Promotions"] == {"unread": 3, "total": 5}
    assert counts["INBOX"] == {"unread": 0, "total": 0}


def test_filters_combine() -> None:
    driver = _driver(DatedFakeImap(_promotions()))
    rows, _, total = driver.list_messages_page("primary", folder="Promotions", show="unread,unflagged")
    assert total == 2 and _subjects(rows) == ["Deal 3", "Deal 5"]
