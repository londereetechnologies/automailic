from __future__ import annotations

from datetime import datetime, timezone

from automailic.events import (
    AgentResponsePayload,
    Event,
    EventBus,
    EventSource,
    EventType,
)


def _event(conversation_id: str) -> Event:
    return Event(
        id="evt_1",
        conversation_id=conversation_id,
        sequence=1,
        type=EventType.AGENT_RESPONSE,
        timestamp=datetime.now(timezone.utc),
        source=EventSource(kind="agent", identity="run_1"),
        payload=AgentResponsePayload(text="hi", model_used="gpt-5.4"),
    )


def test_conversation_publish_back_compat() -> None:
    bus = EventBus()
    queue = bus.subscribe("conv_1")
    bus.publish(_event("conv_1"))
    assert queue.get_nowait().conversation_id == "conv_1"


def test_topic_isolation() -> None:
    bus = EventBus()
    a = bus.subscribe_topic("alerts:t:user:a")
    b = bus.subscribe_topic("alerts:t:user:b")
    bus.publish_topic("alerts:t:user:a", {"hello": "a"})
    assert a.get_nowait() == {"hello": "a"}
    assert b.empty()


def test_conversation_stream_is_just_a_topic() -> None:
    # A conversation event must not leak onto an unrelated alert topic.
    bus = EventBus()
    conv = bus.subscribe("conv_1")
    alert = bus.subscribe_topic("alerts:t:user:a")
    bus.publish(_event("conv_1"))
    assert conv.get_nowait().conversation_id == "conv_1"
    assert alert.empty()


def test_unsubscribe_topic_cleans_up() -> None:
    bus = EventBus()
    q = bus.subscribe_topic("topic_x")
    bus.unsubscribe_topic("topic_x", q)
    # Publishing to a topic with no subscribers is a no-op (and the bucket is gone).
    bus.publish_topic("topic_x", 1)
    assert q.empty()
