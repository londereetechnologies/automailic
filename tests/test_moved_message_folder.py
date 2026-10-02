"""A moved message's record follows every move (conversation_manager/events.py).

The rules runtime reads the message record's folder for ``folder:`` conditions, and a
provider's own folder name wins when both are set. So every ``email.moved`` updates both: a
program's ``move:`` at arrival, the ``email.move`` tool and the mail API's move.
"""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.events import EmailMovedPayload, EventSource, EventType, create_event

from tests.support_bridge import TENANT, seed_bridge_runtime


def _message(runtime, conversation_id: str):
    return asyncio.run(runtime.persistence.list_messages_by_conversation(TENANT, conversation_id))[0]


def test_an_email_moved_event_moves_the_message_record(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    message = _message(runtime, cid)
    # A provider-given folder name (it wins over "folder" when both are set) must follow too.
    asyncio.run(runtime.persistence.upsert_message(
        message.model_copy(update={"metadata": {**message.metadata, "folder_name": "Inbox"}})
    ))
    moved = create_event(
        cid,
        EventType.EMAIL_MOVED,
        EventSource(kind="user", identity="test"),
        # As the mail API records it: the raw header value, brackets and case and all.
        EmailMovedPayload(message_id=f"<{message.message_id.upper()}>", from_folder="Inbox", to_folder="Archive"),
    )
    asyncio.run(runtime.conversation_manager.append_event(TENANT, cid, moved, dispatch_wake=False))
    after = _message(runtime, cid).metadata
    assert after["folder"] == "Archive" and after["folder_name"] == "Archive"
    explained = asyncio.run(runtime.setup_service.explain_program(TENANT, conversation_id=cid))
    assert explained["message"]["folder"] == "Archive"  # what `folder:` conditions now see


def test_the_mail_api_move_updates_the_record(tmp_path) -> None:
    runtime, _driver, cid = seed_bridge_runtime(tmp_path)
    client = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    response = client.post("/api/mail/mailbox_a/messages/provider-msg-1/move", json={"folder": "Archive"})
    assert response.status_code == 200, response.text
    assert _message(runtime, cid).metadata["folder"] == "Archive"
