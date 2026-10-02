"""CLI for the local sandbox mailbox: AUTOMAILIC_HOME workspace isolation,
`automailic mailbox add-local`, and `automailic mail deliver|compose-test|list`."""

from __future__ import annotations

import asyncio
import json
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest
from typer.testing import CliRunner

from automailic import cli
from automailic.cli import app, default_root_dir
from automailic.drivers.common import get_attachment_bytes
from automailic.drivers.local import LocalMailDriver, LocalMailDriverConfig, LocalMailStore
from automailic.email import CredentialBundle, OutboundAttachment, OutboundMessage

runner = CliRunner()
AGENCY = "quotes@castleandcompass.example"
CUSTOMER = "jane@example.com"
PDF = b"%PDF-1.7\n" + bytes(range(256)) * 4 + b"%%EOF"


@pytest.fixture
def demo_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "demo-home"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AUTOMAILIC_HOME", str(home))
    # Never probe (or open a browser on) whatever real server listens on the default port.
    monkeypatch.setattr(cli, "is_server_running", lambda config: False)
    monkeypatch.setattr(cli.webbrowser, "open", lambda *args, **kwargs: None)
    return home


def _ok(result) -> dict:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _configure(tenant_name: str = "Castle & Compass") -> None:
    result = runner.invoke(app, ["quickstart", "--configure-only", "--tenant-name", tenant_name])
    assert result.exit_code == 0, result.output


def _add_agency() -> dict:
    return _ok(
        runner.invoke(
            app, ["mailbox", "add-local", "--address", AGENCY, "--display-name", "Castle & Compass Quotes"]
        )
    )


def test_automailic_home_relocates_the_whole_workspace(demo_home, tmp_path) -> None:
    assert runner.invoke(app, ["config-path"]).stdout.strip() == str(demo_home / "config.json")
    _configure()
    payload = json.loads((demo_home / "config.json").read_text())
    assert payload["data_dir"] == str(demo_home / "data")
    assert payload["sensitive_config_path"] == str(demo_home / "sensitive-config.json")
    assert (demo_home / "sensitive-config.json").is_file()
    assert not (tmp_path / "home" / ".automailic").exists()  # the real workspace is untouched
    status = runner.invoke(app, ["status"])
    assert status.exit_code == 0, status.output
    assert f"home: {demo_home}" in status.stdout
    assert f"database: {demo_home / 'data' / 'automailic.db'}" in status.stdout


def test_relative_automailic_home_is_made_absolute(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AUTOMAILIC_HOME", "demo-home")
    assert default_root_dir().resolve() == (tmp_path / "demo-home").resolve()
    assert default_root_dir().is_absolute()
    monkeypatch.setenv("AUTOMAILIC_HOME", "  ")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert default_root_dir() == tmp_path / "home" / ".automailic"


def test_mailbox_add_local_connects_the_workspace(demo_home) -> None:
    _configure()
    payload = _ok(
        runner.invoke(
            app,
            ["mailbox", "add-local", "--address", "Quotes@CastleAndCompass.example", "--display-name", "Castle & Compass Quotes"],
        )
    )
    assert payload["healthcheck"]["ok"] is True
    assert (payload["mailbox_id"], payload["provider"], payload["address"]) == ("primary", "local", AGENCY)
    assert payload["root"] == str(demo_home / "data" / "local-mail")
    assert (Path(payload["path"]) / "index.json").is_file()
    assert _add_agency()["healthcheck"]["ok"] is True  # idempotent

    refused = runner.invoke(app, ["mailbox", "add-local", "--address", "sales@castleandcompass.example"])
    assert refused.exit_code != 0
    assert "AUTOMAILIC_HOME" in refused.output

    bad = runner.invoke(app, ["mailbox", "add-local", "--address", "../../etc@example.com"])
    assert bad.exit_code != 0


def test_mailbox_add_local_needs_a_saved_workspace(demo_home) -> None:
    result = runner.invoke(app, ["mailbox", "add-local", "--address", AGENCY])
    assert result.exit_code != 0
    assert "quickstart" in result.output


def test_mail_deliver_compose_list_and_reply_round_trip(demo_home, tmp_path) -> None:
    _configure()
    _add_agency()
    root = demo_home / "data" / "local-mail"
    brief = tmp_path / "brief.pdf"
    brief.write_bytes(PDF)

    composed = _ok(
        runner.invoke(
            app,
            [
                "mail", "compose-test",
                "--from", "Jane Smith <jane@example.com>",
                "--to", AGENCY,
                "--subject", "Quote request: Scottish Highlands",
                "--body", "Two adults, 7 nights in mid-May.",
                "--attach", str(brief),
            ],
        )
    )
    assert list(composed["delivered"]) == [AGENCY] and composed["sent_copy"]
    request_id = composed["message_id"]

    listing = _ok(runner.invoke(app, ["mail", "list", "--address", AGENCY]))
    [row] = listing["messages"]
    assert (row["subject"], row["attachments"], row["message_id"]) == (
        "Quote request: Scottish Highlands", ["brief.pdf"], request_id
    )
    assert get_attachment_bytes(Path(row["path"]).read_bytes(), "1") == PDF
    assert _ok(runner.invoke(app, ["mail", "list"]))["mailboxes"] == [CUSTOMER, AGENCY]
    assert _ok(runner.invoke(app, ["mail", "list", "--address", CUSTOMER, "--folder", "sent items"]))["total"] == 1

    # Deliver a fixture from a file, then the same bytes from stdin: the repeat is flagged.
    fixture = tmp_path / "lisbon.eml"
    fixture.write_bytes(
        b"Message-ID: <lisbon-1@example.org>\r\nFrom: Bob <bob@example.org>\r\n"
        b"To: quotes@castleandcompass.example\r\nSubject: Lisbon weekend\r\n\r\nQuote please.\r\n"
    )
    first = _ok(runner.invoke(app, ["mail", "deliver", "--to", AGENCY, str(fixture)]))
    assert first["delivered"][0]["message_id"] == "<lisbon-1@example.org>"
    repeat = runner.invoke(app, ["mail", "deliver", "--to", AGENCY, "-"], input=fixture.read_bytes())
    assert repeat.exit_code == 0 and "--fresh" in repeat.stderr
    fresh = _ok(runner.invoke(app, ["mail", "deliver", "--to", AGENCY, "--fresh", str(fixture)]))
    assert fresh["delivered"][0]["message_id"] != "<lisbon-1@example.org>"

    typo = runner.invoke(app, ["mail", "deliver", "--to", "quotes@castleandcompas.example", str(fixture)])
    assert typo.exit_code != 0 and "--create" in typo.output
    empty = runner.invoke(app, ["mail", "deliver", "--to", AGENCY, "-"], input=b"")
    assert empty.exit_code != 0

    # Automailic (through the driver) replies with a PDF; Jane answers with --reply-latest.
    async def agency_replies() -> str:
        driver = LocalMailDriver(
            LocalMailDriverConfig(mailbox_id="primary", email_address=AGENCY, root_dir=str(root))
        )
        await driver.connect(CredentialBundle(kind="local"))
        inbound = next(
            item for item in await driver.list_messages("primary") if item.subject.startswith("Quote request")
        )
        return await driver.send_reply(
            "primary",
            inbound.provider_message_id,
            OutboundMessage(
                subject="",
                text_body="Your quote is attached.",
                to=[CUSTOMER],
                attachments=[OutboundAttachment(filename="quote.pdf", mime_type="application/pdf", content=PDF)],
            ),
        )

    reply_id = asyncio.run(agency_replies())
    [jane_row] = _ok(runner.invoke(app, ["mail", "list", "--address", CUSTOMER]))["messages"]
    assert jane_row["attachments"] == ["quote.pdf"] and jane_row["message_id"] == reply_id

    answered = _ok(
        runner.invoke(app, ["mail", "compose-test", "--from", CUSTOMER, "--reply-latest", "--body", "Booked, thanks!"])
    )
    assert list(answered["delivered"]) == [AGENCY]
    assert answered["subject"] == "Re: Quote request: Scottish Highlands"
    agency = LocalMailStore(root).mailbox(AGENCY)
    newest = agency.records("Inbox")[0]
    headers = BytesParser(policy=policy.default).parsebytes(agency.raw_bytes(newest["id"]), headersonly=True)
    assert headers["In-Reply-To"] == reply_id
    assert request_id in headers["References"] and reply_id in headers["References"]

    stray = runner.invoke(
        app, ["mail", "compose-test", "--from", CUSTOMER, "--to", "nobody@example.net", "--subject", "x"]
    )
    assert stray.exit_code != 0 and "--create" in stray.output
