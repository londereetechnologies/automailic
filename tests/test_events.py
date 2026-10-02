from __future__ import annotations

from datetime import datetime, timezone

import pytest

from automailic.events import (
    AgentResponsePayload,
    EmailReceivedPayload,
    Event,
    EventSource,
    EventType,
    MAX_EVENT_PAYLOAD_BYTES,
    create_email_received_event,
    create_tool_call_event,
    create_user_chat_event,
)


def test_event_round_trip_deserializes_to_typed_payload() -> None:
    raw = {
        "id": "0197f710-4a35-7ab8-bdbd-8717d1b1de22",
        "conversation_id": "conv_123",
        "sequence": 1,
        "type": EventType.AGENT_RESPONSE,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": {"kind": "agent", "identity": "run_123"},
        "payload": {
            "text": "Draft looks good.",
            "references": ["evt_1"],
            "model_used": "gpt-5.4",
            "token_usage": 42,
            "latency_ms": 150,
        },
    }

    event = Event.from_dict(raw)

    assert isinstance(event.payload, AgentResponsePayload)
    assert event.payload.model_used == "gpt-5.4"
    assert Event.from_dict(event.to_dict()) == event


def test_payload_must_match_event_type() -> None:
    with pytest.raises(ValueError):
        Event(
            id="evt_1",
            conversation_id="conv_123",
            sequence=1,
            type=EventType.USER_CHAT,
            timestamp=datetime.now(timezone.utc),
            source=EventSource(kind="user", identity="user_1"),
            payload=AgentResponsePayload(text="bad", references=[], model_used="x"),
        )


def test_payload_size_limit_is_enforced() -> None:
    with pytest.raises(ValueError):
        create_email_received_event(
            "conv_123",
            {
                "message_id": "msg@example.com",
                "from_address": "sender@example.com",
                "subject": "Too large",
                "date": datetime.now(timezone.utc),
                "snippet": "x" * (MAX_EVENT_PAYLOAD_BYTES + 1),
            },
        )


def test_convenience_builders_fill_expected_defaults() -> None:
    email_event = create_email_received_event(
        "conv_123",
        {
            "message_id": "msg@example.com",
            "from_address": "sender@example.com",
            "subject": "Hello",
            "date": datetime.now(timezone.utc),
            "snippet": "Hi there",
        },
    )
    chat_event = create_user_chat_event("conv_123", "user_1", "Summarize this")
    tool_event = create_tool_call_event(
        "conv_123",
        "run_1",
        "message.get_body",
        {"message_id": "msg@example.com"},
        requires_approval=False,
    )

    assert isinstance(email_event.payload, EmailReceivedPayload)
    assert email_event.source.kind == "driver"
    assert chat_event.source.identity == "user_1"
    assert tool_event.payload.tool_name == "message.get_body"
