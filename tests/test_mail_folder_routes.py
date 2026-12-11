"""Folder management over the mail API (create, rename, delete), through the real app on
the local sandbox mailbox: system folders are refused, names are checked, nested folders
and the mail inside follow a rename, and a delete does what the provider does."""

from __future__ import annotations

import asyncio
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.cli import LocalCliConfig, close_runtime, ensure_local_runtime
from automailic.drivers.local import LocalMailStore, compose_local_message, provision_local_mailbox
from automailic.email import is_system_folder_path
from automailic.mail_catalog import MailCatalog, MailCatalogService

TENANT = "folders"
ADDRESS = "ops@folders.example"
HEADERS = {"X-Tenant-Id": TENANT}
BASE = "/api/mail/primary/folders"


@pytest.fixture
def client(tmp_path):
    config = LocalCliConfig(
        data_dir=str(tmp_path / "data"),
        sensitive_config_path=str(tmp_path / "sensitive-config.json"),
        tenant_id=TENANT,
        tenant_name="Folders",
        user_id="operator",
        user_email="operator@folders.example",
    )
    runtime = ensure_local_runtime(config)
    root = config.data_path / "local-mail"
    asyncio.run(provision_local_mailbox(runtime, TENANT, address=ADDRESS, display_name="Ops", root=root))
    try:
        with TestClient(create_app(runtime, ApiSettings(docs_enabled=False))) as test_client:
            test_client.mail_root = root  # type: ignore[attr-defined]
            yield test_client
    finally:
        close_runtime(runtime)


def _tree(client: TestClient) -> dict[str, dict]:
    """Every folder in the tree by id."""
    found: dict[str, dict] = {}

    def walk(nodes: list[dict]) -> None:
        for node in nodes:
            found[node["id"]] = node
            walk(node.get("children") or [])

    walk(client.get(BASE, headers=HEADERS).json()["tree"])
    return found


def _url(folder_id: str) -> str:
    return f"{BASE}/{quote(folder_id, safe='')}"


def _deliver(client: TestClient, subject: str) -> str:
    sent = LocalMailStore(client.mail_root).send(  # type: ignore[attr-defined]
        compose_local_message(sender="Jane <jane@example.com>", to=ADDRESS, subject=subject, text="hi")
    )
    return sent.delivered[ADDRESS]


def test_create_rename_and_delete_a_folder_tree(client) -> None:
    created = client.post(BASE, json={"name": "Clients"}, headers=HEADERS)
    assert created.status_code == 200, created.text
    assert created.json()["folder_id"] == "Clients"
    nested = client.post(BASE, json={"name": " VIP ", "parent_id": "Clients"}, headers=HEADERS)
    assert nested.json()["folder_id"] == "Clients/VIP"  # trimmed, nested under its parent
    assert [child["id"] for child in _tree(client)["Clients"]["children"]] == ["Clients/VIP"]

    message = _deliver(client, "Renewal")
    moved = client.post(f"/api/mail/primary/messages/{message}/move", json={"folder": "Clients/VIP"}, headers=HEADERS)
    assert moved.status_code == 200, moved.text

    renamed = client.patch(_url("Clients"), json={"name": "Customers"}, headers=HEADERS)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json() == {
        "mailbox_id": "primary", "folder_id": "Customers", "previous_folder_id": "Clients", "name": "Customers",
    }
    tree = _tree(client)
    assert "Clients" not in tree and tree["Customers/VIP"]["total"] == 1  # the mail came along

    # A nested folder keeps its parent; its id may arrive with the slash encoded or not.
    assert client.patch(_url("Customers/VIP"), json={"name": "Gold"}, headers=HEADERS).json()["folder_id"] == "Customers/Gold"
    assert client.patch(f"{BASE}/Customers/Gold", json={"name": "Platinum"}, headers=HEADERS).json()["folder_id"] == (
        "Customers/Platinum"
    )

    deleted = client.delete(_url("Customers"), headers=HEADERS)
    assert deleted.status_code == 200, deleted.text
    tree = _tree(client)
    assert not any(folder_id.startswith("Customers") for folder_id in tree)
    # The local sandbox, like Outlook, keeps the mail: it moves to Deleted.
    assert tree["Deleted"]["total"] == 1


@pytest.mark.parametrize("folder_id", ["Inbox", "INBOX", "Sent", "Drafts", "Archive", "Junk", "Deleted"])
def test_system_folders_cannot_be_renamed_or_deleted(client, folder_id) -> None:
    renamed = client.patch(_url(folder_id), json={"name": "Elsewhere"}, headers=HEADERS)
    assert renamed.status_code == 400 and "system folder" in renamed.json()["detail"]
    deleted = client.delete(_url(folder_id), headers=HEADERS)
    assert deleted.status_code == 400 and "system folder" in deleted.json()["detail"]
    assert folder_id.capitalize() in {node.capitalize() for node in _tree(client)}


def test_names_are_checked(client) -> None:
    client.post(BASE, json={"name": "Clients"}, headers=HEADERS)
    client.post(BASE, json={"name": "Vendors"}, headers=HEADERS)

    for bad in ("", "   ", "a/b", "back\\slash", "x" * 129, "tab\there"):
        response = client.post(BASE, json={"name": bad}, headers=HEADERS)
        assert response.status_code == 400, (bad, response.text)
    # A new top-level folder can't take a system folder's name; inside another it may.
    assert client.post(BASE, json={"name": "inbox"}, headers=HEADERS).status_code == 400
    assert client.post(BASE, json={"name": "Archive", "parent_id": "Clients"}, headers=HEADERS).status_code == 200
    # Names clash ignoring case.
    clash = client.post(BASE, json={"name": "clients"}, headers=HEADERS)
    assert clash.status_code == 409 and "already exists" in clash.json()["detail"]
    assert client.patch(_url("Vendors"), json={"name": "CLIENTS"}, headers=HEADERS).status_code == 409
    assert client.patch(_url("Vendors"), json={"name": "Sent"}, headers=HEADERS).status_code == 400
    # A case-only rename is the same folder, not a clash.
    assert client.patch(_url("Vendors"), json={"name": "VENDORS"}, headers=HEADERS).json()["folder_id"] == "VENDORS"


def test_unknown_folders_are_not_found(client) -> None:
    assert client.patch(_url("Nowhere"), json={"name": "Somewhere"}, headers=HEADERS).status_code == 404
    assert client.delete(_url("Nowhere"), headers=HEADERS).status_code == 404
    assert client.post(BASE, json={"name": "Child", "parent_id": "Nowhere"}, headers=HEADERS).status_code == 404


def test_system_folder_names() -> None:
    for path in ("Inbox", "INBOX", "Sent Items", "Deleted Items", "[Gmail]/All Mail", "CATEGORY_SOCIAL", "TRASH", "spam"):
        assert is_system_folder_path(path), path
    for path in ("Clients", "Inbox/Receipts", "Projects/Archive", "Archives"):
        assert not is_system_folder_path(path), path


def test_catalog_forgets_a_renamed_or_deleted_folder_and_its_subfolders() -> None:
    catalog = MailCatalog()
    row = {"from_address": "a@x.example", "subject": "s", "read": False}
    for folder in ("Clients", "Clients/VIP", "Clients VIP", "clients", "INBOX"):
        catalog.replace_folder("t", "m", folder, [{**row, "provider_message_id": f"{folder}:1"}])
    service = MailCatalogService(catalog, driver_manager=None)

    service.forget_folder("t", "m", "Clients")

    left = {folder["folder"] for folder in catalog.summary("t", "m")["folders"]}
    assert left == {"Clients VIP", "clients", "INBOX"}  # exact names only: IMAP names are case-sensitive
    assert catalog.summary("t", "m")["total"] == 3
