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
        words = criteria.split()
        if "SINCE" in words:
            day = datetime.strptime(words[words.index("SINCE") + 1], "%d-%b-%Y").replace(tzinfo=timezone.utc)
            if entry["received"] < day:
                return False
        for word in words:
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


class PreviewFakeImap(DatedFakeImap):
    """Answers BODYSTRUCTURE and partial fetches (BODY.PEEK[]<0.N>) the way Gmail does."""

    def __init__(self, mailboxes) -> None:
        super().__init__(mailboxes)
        self.partial_sizes: list[int] = []

    def uid(self, command, *args):
        if command.upper() == "FETCH":
            query = str(args[1]).upper()
            uids = self._expand_uid_set(str(args[0]))
            if "BODYSTRUCTURE" in query:
                data = []
                for seq, uid in enumerate(uids, 1):
                    entry = self._find_entry(uid)
                    if entry is None:
                        continue
                    part = '("application" "pdf" ("name" "a.pdf") NIL NIL "base64" 9 NIL ("attachment" ("filename" "a.pdf")) NIL NIL)'
                    body = '("text" "plain" ("charset" "utf-8") NIL NIL "7bit" 9 1 NIL NIL NIL)'
                    structure = f"({body}{part} \"mixed\" NIL NIL NIL)" if entry.get("pdf") else body
                    data.append(f"{seq} (UID {uid} BODYSTRUCTURE {structure})".encode())
                return "OK", data
            if "BODY.PEEK[]<0." in query:
                limit = int(query.split("<0.", 1)[1].split(">", 1)[0])
                data = []
                for seq, uid in enumerate(uids, 1):
                    entry = self._find_entry(uid)
                    if entry is None:
                        continue
                    payload = entry["raw"][:limit]
                    self.partial_sizes.append(len(payload))
                    data.append((f"{seq} (UID {uid} BODY[]<0> {{{len(payload)}}}".encode(), payload))
                    data.append(b")")
                return "OK", data
        return super().uid(command, *args)


def _with_big_message() -> dict[str, list[dict[str, object]]]:
    mailboxes = _promotions()
    big = (
        b"From: Shop <deals@shop.example>\r\nSubject: Big one\r\nMessage-ID: <big-1@shop.example>\r\n"
        b"Date: Tue, 01 Dec 2026 10:00:00 +0000\r\n\r\nOpening line https://track.example/x?y=1 of the deal.\r\n"
        + b"x" * 200_000
    )
    mailboxes["Promotions"].append(
        {"uid": "6", "raw": big, "flags": [], "received": BASE + timedelta(days=1), "pdf": True}
    )
    return mailboxes


def test_the_list_is_headers_only_and_previews_read_a_slice_of_each_message() -> None:
    client = PreviewFakeImap(_with_big_message())
    driver = _driver(client)
    rows, _, _ = driver.list_messages_page("primary", folder="Promotions", page_size=2, with_bodies=False)
    assert rows[0].subject == "Big one" and rows[0].snippet is None and rows[0].message_id == "big-1@shop.example"
    assert not [c for c in client.commands if c[0] == "FETCH" and "BODY.PEEK[]" in c[1]]

    previews = {p["provider_message_id"]: p for p in driver.preview_messages("primary", ["Promotions:6", "Promotions:1"])}
    assert previews["Promotions:6"]["snippet"].startswith("Opening line of the deal.")
    assert previews["Promotions:6"]["message_key"] == "big-1@shop.example"
    assert previews["Promotions:6"]["attachment_count"] == 1 and previews["Promotions:1"]["attachment_count"] == 0
    assert max(client.partial_sizes) <= 32 * 1024


def test_marking_a_folder_read_stores_seen_on_every_unread_message() -> None:
    client = DatedFakeImap(_promotions())
    driver = _driver(client)
    ids = driver.mark_folder_read("primary", "Promotions")
    assert sorted(ids) == ["Promotions:3", "Promotions:4", "Promotions:5"]
    assert driver.folder_counts("primary")["Promotions"] == {"unread": 0, "total": 5}


def test_a_big_folder_reads_dates_for_recent_mail_first(monkeypatch) -> None:
    import automailic.drivers.imap_smtp as imap_module

    monkeypatch.setattr(imap_module, "_DATE_WINDOW_MIN", 3)
    now = datetime.now(timezone.utc)
    ages = {"1": 400, "2": 3, "3": 100, "4": 1, "5": 45, "6": 10}  # uid -> days old; UIDs out of date order
    entries = [
        {"uid": uid, "raw": _raw(int(uid), "Shop <deals@shop.example>", f"{age}d"), "flags": [],
         "received": now - timedelta(days=age)}
        for uid, age in ages.items()
    ]
    client = DatedFakeImap({"INBOX": entries})
    driver = _driver(client)
    seen: list[str] = []
    rows, cursor, total = driver.list_messages_page("primary", folder="INBOX", page_size=2)
    assert total == 6 and _subjects(rows) == ["1d", "3d"]
    assert len(client.date_fetches[0].split(",")) < 6  # the first page didn't read every date
    seen += _subjects(rows)
    while cursor:
        rows, cursor, _ = driver.list_messages_page("primary", folder="INBOX", page_size=2, page_cursor=cursor)
        seen += _subjects(rows)
    assert seen == ["1d", "3d", "10d", "45d", "100d", "400d"]
