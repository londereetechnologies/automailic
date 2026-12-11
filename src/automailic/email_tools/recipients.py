"""Who a reply (or reply-all) goes to — shared by the agent's ``email.reply`` tool and the
web UI's composer (``GET /api/mail/{mailbox}/messages/{id}/reply-recipients``)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from email.utils import getaddresses


@dataclass(frozen=True)
class ReplyRecipients:
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)

    @property
    def all(self) -> list[str]:
        return [*self.to, *self.cc]


def header_addresses(*values: str) -> list[str]:
    """Bare addresses from address headers (``"Doe, Jane" <jane@x>, bob@y``), in order."""
    return [address.strip() for _, address in getaddresses([v for v in values if v]) if address.strip()]


def _header(headers: Mapping[str, str], name: str) -> str:
    """A header value, matched case-insensitively (providers vary: ``Reply-To`` / ``Reply-to``)."""
    if name in headers:
        return headers[name] or ""
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value or ""
    return ""


def reply_recipients(
    headers: Mapping[str, str],
    own_addresses: Iterable[str],
    *,
    reply_all: bool,
) -> ReplyRecipients:
    """To/Cc for a reply to the message with these headers.

    To is the Reply-To (falling back to From). Replying to a message you sent yourself goes
    back to its original To instead. Reply-all adds every other To/Cc recipient on Cc. The
    user's own addresses are never included, and addresses are de-duplicated
    case-insensitively (first spelling wins)."""
    own = {address.strip().lower() for address in own_addresses if address and address.strip()}
    seen: set[str] = set(own)

    def take(addresses: Iterable[str]) -> list[str]:
        kept: list[str] = []
        for address in addresses:
            key = address.lower()
            if key in seen:
                continue
            seen.add(key)
            kept.append(address)
        return kept

    sender = header_addresses(_header(headers, "Reply-To")) or header_addresses(_header(headers, "From"))
    original_to = header_addresses(_header(headers, "To"))
    original_cc = header_addresses(_header(headers, "Cc"))
    from_self = bool(sender) and all(address.lower() in own for address in sender)

    if from_self:
        # Following up on your own message: the conversation continues with its recipients.
        to = take(original_to)
        cc = take(original_cc) if reply_all else []
        return ReplyRecipients(to=to, cc=cc)

    to = take(sender)
    cc = take([*original_to, *original_cc]) if reply_all else []
    return ReplyRecipients(to=to, cc=cc)
