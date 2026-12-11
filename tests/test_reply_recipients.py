"""The shared reply / reply-all recipient rule (agent ``email.reply`` + web composer)."""

from __future__ import annotations

from automailic.email_tools.recipients import header_addresses, reply_recipients

ME = "me@example.com"


def test_reply_goes_to_the_sender_only() -> None:
    headers = {"From": "Alice <alice@example.com>", "To": f"{ME}, bob@example.com", "Cc": "carol@example.com"}
    result = reply_recipients(headers, [ME], reply_all=False)
    assert (result.to, result.cc) == (["alice@example.com"], [])


def test_reply_all_puts_the_other_recipients_on_cc_without_me_or_duplicates() -> None:
    headers = {
        "From": "Alice <alice@example.com>",
        "To": f"Me <ME@Example.com>, \"Doe, Bob\" <bob@example.com>, ALICE@example.com",
        "Cc": "carol@example.com, Bob@Example.com, me-too@example.com",
    }
    result = reply_recipients(headers, [ME, "me-too@example.com"], reply_all=True)
    assert result.to == ["alice@example.com"]
    assert result.cc == ["bob@example.com", "carol@example.com"]
    assert result.all == ["alice@example.com", "bob@example.com", "carol@example.com"]


def test_reply_to_wins_over_from_and_header_names_are_case_insensitive() -> None:
    headers = {"From": "alice@example.com", "reply-to": "Desk <desk@example.com>", "To": f"{ME}, alice@example.com"}
    result = reply_recipients(headers, [ME], reply_all=True)
    # The From address is still a recipient on the original, so reply-all keeps it on Cc.
    assert (result.to, result.cc) == (["desk@example.com"], ["alice@example.com"])


def test_replying_to_my_own_message_continues_with_its_recipients() -> None:
    headers = {"From": f"Me <{ME}>", "To": "alice@example.com", "Cc": "bob@example.com"}
    assert reply_recipients(headers, [ME], reply_all=False).to == ["alice@example.com"]
    result = reply_recipients(headers, [ME.upper()], reply_all=True)
    assert (result.to, result.cc) == (["alice@example.com"], ["bob@example.com"])


def test_missing_headers_yield_no_recipients() -> None:
    assert reply_recipients({}, [ME], reply_all=True).all == []
    assert header_addresses("", "  ") == []
