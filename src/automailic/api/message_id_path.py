"""A path convertor for provider message ids, which may contain slashes.

IMAP ids are ``<folder>:<uid>``, and folder names carry the server's hierarchy
delimiter: every Gmail system folder is ``[Gmail]/...``, so a message in Spam is
``[Gmail]/Spam:11080``. The client percent-encodes the slash, but the server decodes
the path before routing, so a plain ``{provider_message_id}`` segment never matches and
every such request 404s (seen live: mail in Spam could not be opened or moved).

``{provider_message_id:message_id}`` matches across slashes but never swallows one of
the action suffixes the mail routes put after the id (``/move``, ``/attachments/...``),
so ``GET .../messages/{id}`` and ``GET .../messages/{id}/attachments`` stay distinct
whatever order they are registered in.
"""

from __future__ import annotations

from starlette.convertors import Convertor, register_url_convertor

# Path segments that follow a message id in the mail routes (see api/routes/mail.py).
MESSAGE_ROUTE_SUFFIXES = (
    "archive", "trash", "flags", "move", "body", "headers", "conversation", "attachments",
)


class MessageIdConvertor(Convertor[str]):
    regex = r"(?:(?!/(?:" + "|".join(MESSAGE_ROUTE_SUFFIXES) + r")(?:/|$))[^?#])+"

    def convert(self, value: str) -> str:
        return value

    def to_string(self, value: str) -> str:
        return value


register_url_convertor("message_id", MessageIdConvertor())
