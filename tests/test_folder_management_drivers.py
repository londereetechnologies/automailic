"""Folder rename/delete per provider driver: a rename takes the new leaf name and keeps the
folder's parent, a delete takes the subfolders with it, and each driver refuses the folders
its provider relies on (IMAP special-use folders, Gmail system labels, Graph well-known
folders)."""

from __future__ import annotations

import asyncio

import pytest

from automailic.drivers.rest import HttpResponse
from automailic.email import EmailNotFoundError, FolderExistsError, ProtectedFolderError

from tests.test_gmail_driver import make_driver as make_gmail_driver
from tests.test_graph_driver import make_driver as make_graph_driver
from tests.test_imap_smtp_driver import FakeImapClient, _wire_mailbox
from tests.test_imap_smtp_driver import make_driver as make_imap_driver


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- IMAP


class SpecialUseImapClient(FakeImapClient):
    """A server that marks folders with RFC 6154 special-use flags and logs DELETEs."""

    special_use = {"Sent Messages": "\\Sent", "Bin": "\\Trash", "Everything": "\\All"}

    def __init__(self, mailboxes) -> None:
        super().__init__(mailboxes)
        self.deleted: list[str] = []

    def list(self):
        return (
            "OK",
            [
                f'({self.special_use.get(name, "")} \\HasNoChildren) "/" "{name}"'.encode("utf-8")
                for name in self.mailboxes
            ],
        )

    def delete(self, name):
        self.deleted.append(_wire_mailbox(name))
        return super().delete(name)


def _imap(extra: list[str]):
    driver, fake, _ = make_imap_driver()
    special = SpecialUseImapClient(fake.mailboxes)
    for name in extra:
        special.mailboxes.setdefault(name, [])
    driver._imap_client = special
    return driver, special


def test_imap_rename_keeps_the_parent_and_returns_the_new_path() -> None:
    driver, fake = _imap(["Projects", "Projects/2026"])

    assert driver.rename_folder("mailbox_1", "Projects/2026", "Current") == "Projects/Current"
    assert "Projects/Current" in fake.mailboxes and "Projects/2026" not in fake.mailboxes
    assert driver.rename_folder("mailbox_1", "Projects", "Work") == "Work"
    # Same name: nothing to do, same id back.
    assert driver.rename_folder("mailbox_1", "Work", "Work") == "Work"


def test_imap_rename_refuses_a_clash() -> None:
    driver, _ = _imap(["Projects", "Clients"])
    with pytest.raises(FolderExistsError):
        driver.rename_folder("mailbox_1", "Projects", "clients")


def test_imap_delete_removes_subfolders_deepest_first() -> None:
    driver, fake = _imap(["Projects", "Projects/2026", "Projects/2026/Q1", "Projects-old"])

    driver.delete_folder("mailbox_1", "Projects")

    assert fake.deleted == ["Projects/2026/Q1", "Projects/2026", "Projects"]
    assert "Projects-old" in fake.mailboxes  # a sibling sharing the prefix stays


@pytest.mark.parametrize(
    "folder",
    ["INBOX", "inbox", "Drafts", "Sent", "Archive", "Trash", "Sent Messages", "Bin", "Everything"],
)
def test_imap_refuses_configured_and_special_use_folders(folder) -> None:
    driver, fake = _imap(["Sent Messages", "Bin", "Everything"])
    with pytest.raises(ProtectedFolderError):
        driver.rename_folder("mailbox_1", folder, "Elsewhere")
    with pytest.raises(ProtectedFolderError):
        driver.delete_folder("mailbox_1", folder)
    assert fake.deleted == []


def test_imap_unknown_folder_is_not_found() -> None:
    driver, _ = _imap([])
    with pytest.raises(EmailNotFoundError):
        driver.delete_folder("mailbox_1", "Nowhere")


# --------------------------------------------------------------------------- Gmail


def _gmail():
    driver = make_gmail_driver()
    driver._http_client.labels = [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "CATEGORY_SOCIAL", "name": "CATEGORY_SOCIAL", "type": "system"},
        {"id": "Label_1", "name": "Projects", "type": "user"},
        {"id": "Label_2", "name": "Projects/2026", "type": "user"},
        {"id": "Label_3", "name": "Projects/2026/Q1", "type": "user"},
        {"id": "Label_4", "name": "Projects-old", "type": "user"},
    ]
    return driver, driver._http_client


def _names(http_client) -> dict[str, str]:
    return {label["id"]: label["name"] for label in http_client.labels}


def test_gmail_rename_by_name_carries_nested_labels() -> None:
    """The folder tree names Gmail labels by name; a rename keeps the label's parent and
    moves its nested labels along (Gmail's API leaves them behind otherwise)."""
    driver, http_client = _gmail()

    assert run(driver.rename_folder("mailbox_gmail", "Projects", "Work")) == "Work"
    assert _names(http_client) == {
        "INBOX": "INBOX", "CATEGORY_SOCIAL": "CATEGORY_SOCIAL", "Label_1": "Work",
        "Label_2": "Work/2026", "Label_3": "Work/2026/Q1", "Label_4": "Projects-old",
    }
    # A nested label by id: it keeps its parent.
    assert run(driver.rename_folder("mailbox_gmail", "Label_2", "Current")) == "Work/Current"
    assert _names(http_client)["Label_3"] == "Work/Current/Q1"


def test_gmail_rename_refuses_a_clash() -> None:
    driver, _ = _gmail()
    with pytest.raises(FolderExistsError):
        run(driver.rename_folder("mailbox_gmail", "Projects-old", "projects"))


def test_gmail_delete_removes_nested_labels() -> None:
    driver, http_client = _gmail()

    run(driver.delete_folder("mailbox_gmail", "projects"))  # names match ignoring case

    assert set(_names(http_client)) == {"INBOX", "CATEGORY_SOCIAL", "Label_4"}


def test_gmail_create_under_a_parent_named_by_name() -> None:
    driver, http_client = _gmail()
    label_id = run(driver.create_folder("mailbox_gmail", "Q2", parent_id="Projects/2026"))
    assert _names(http_client)[label_id] == "Projects/2026/Q2"


@pytest.mark.parametrize("label", ["INBOX", "CATEGORY_SOCIAL"])
def test_gmail_refuses_system_labels(label) -> None:
    driver, http_client = _gmail()
    with pytest.raises(ProtectedFolderError):
        run(driver.rename_folder("mailbox_gmail", label, "Mine"))
    with pytest.raises(ProtectedFolderError):
        run(driver.delete_folder("mailbox_gmail", label))
    assert label in _names(http_client)


def test_gmail_unknown_label_is_not_found() -> None:
    driver, _ = _gmail()
    with pytest.raises(EmailNotFoundError):
        run(driver.delete_folder("mailbox_gmail", "Nowhere"))


# --------------------------------------------------------------------------- Microsoft Graph


def test_graph_rename_patches_the_display_name_and_keeps_the_id() -> None:
    driver = make_graph_driver()
    http_client = driver._http_client
    original = http_client.request
    patches: list[tuple[str, object]] = []

    async def request(method, url, **kwargs):
        if method == "PATCH":
            patches.append((url.split("/v1.0", 1)[-1], kwargs.get("json_body")))
        return await original(method, url, **kwargs)

    http_client.request = request
    run(driver.list_folder_tree("mailbox_graph"))
    assert driver._folder_names["receipts"] == "Inbox/Receipts"

    assert run(driver.rename_folder("mailbox_graph", "receipts", "Invoices")) == "receipts"
    assert patches == [("/me/mailFolders/receipts", {"displayName": "Invoices"})]
    assert "receipts" not in driver._folder_names  # its cached path is stale now


@pytest.mark.parametrize("folder", ["inbox", "archive", "deleteditems"])
def test_graph_refuses_well_known_folders(folder) -> None:
    driver = make_graph_driver()
    http_client = driver._http_client
    with pytest.raises(ProtectedFolderError):
        run(driver.rename_folder("mailbox_graph", folder, "Mine"))
    with pytest.raises(ProtectedFolderError):
        run(driver.delete_folder("mailbox_graph", folder))
    assert folder in {item["id"] for item in http_client.folders}


def test_graph_tells_well_known_folders_apart_by_id_not_name() -> None:
    """Exchange localizes display names; the opaque id the tree hands out is what counts."""
    driver = make_graph_driver()
    http_client = driver._http_client
    original = http_client.request

    async def request(method, url, **kwargs):
        if method == "GET" and url.endswith("/me/mailFolders/inbox"):
            return HttpResponse(200, json_body={"id": "AAMkInboxOpaque=="})
        return await original(method, url, **kwargs)

    http_client.request = request
    with pytest.raises(ProtectedFolderError):
        run(driver.delete_folder("mailbox_graph", "AAMkInboxOpaque=="))


def test_graph_maps_folder_exists() -> None:
    driver = make_graph_driver()
    http_client = driver._http_client
    original = http_client.request

    async def request(method, url, **kwargs):
        if method == "PATCH":
            return HttpResponse(400, json_body={"error": {"code": "ErrorFolderExists", "message": "exists"}})
        return await original(method, url, **kwargs)

    http_client.request = request
    with pytest.raises(FolderExistsError):
        run(driver.rename_folder("mailbox_graph", "receipts", "Archive"))
