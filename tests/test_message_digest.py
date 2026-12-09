"""Smart-ingestion previews: a model-written summary (≤2 sentences) and brief (≤20 words,
verbatim when the message is that short), stored on the message after ingest, searchable,
and served to the UI next to the snippet."""

from __future__ import annotations

import asyncio

from automailic.conversation_manager import ConversationManager
from automailic.email import RawMessage
from automailic.message_digest import (
    BRIEF_MAX_WORDS,
    MessageDigest,
    finalize_digest,
    limit_brief,
    limit_summary,
    verbatim_brief,
)
from automailic.persistence import ensure_async_persistence
from automailic.persistence.base import message_search_haystack

from tests.test_mail_watch_supervisor import _raw, _seed

LONG_BODY = (
    "Hi there, thanks for reaching out about the warehouse lead. We will need to come out and "
    "take a look at the site before we can quote, and Thursday morning works best for our crew. "
    "Please confirm the address and whether the loading dock is accessible."
)


# --------------------------------------------------------------------------- length rules


def test_short_content_is_its_own_brief_verbatim() -> None:
    assert verbatim_brief("  Sounds good,\n see you Thursday!  ") == "Sounds good, see you Thursday!"
    assert verbatim_brief(" ".join(["word"] * BRIEF_MAX_WORDS)) is not None
    assert verbatim_brief(" ".join(["word"] * (BRIEF_MAX_WORDS + 1))) is None
    assert verbatim_brief("   ") is None
    # The verbatim rule wins over whatever the model wrote.
    summary, brief = finalize_digest(
        MessageDigest(summary="Keith confirms Thursday.", brief="Keith agrees to meet."),
        content="Sounds good, see you Thursday!",
    )
    assert brief == "Sounds good, see you Thursday!"
    assert summary == "Keith confirms Thursday."


def test_model_output_is_held_to_the_limits() -> None:
    overlong = " ".join(f"w{i}" for i in range(40)) + "."
    brief = limit_brief(overlong)
    assert brief is not None and len(brief.rstrip("…").split()) == BRIEF_MAX_WORDS and brief.endswith("…")
    assert limit_brief("First sentence here. Second one.") == "First sentence here."
    assert limit_summary("One. Two! Three? Four.") == "One. Two!"
    assert limit_summary("") is None and limit_brief(None) is None
    summary, brief = finalize_digest(
        MessageDigest(summary="They need a site visit before quoting. Thursday morning works.", brief=overlong),
        content=LONG_BODY,
    )
    assert summary == "They need a site visit before quoting. Thursday morning works."
    assert brief is not None and brief.endswith("…")


# --------------------------------------------------------------------------- ingest


def _long_raw(provider_id: str, message_id: str, subject: str) -> RawMessage:
    raw = _raw(provider_id, message_id, subject)
    return raw.model_copy(update={"text_body": LONG_BODY})


def _manager(tmp_path, summarize):
    persistence = ensure_async_persistence(_seed(tmp_path))
    manager = ConversationManager(persistence)
    manager.set_summarizer(summarize)
    return persistence, manager


def test_ingest_writes_summary_and_brief_in_the_background(tmp_path) -> None:
    prompts: list[str] = []

    async def summarize(tenant_id: str, prompt: str) -> MessageDigest:
        assert tenant_id == "tenant_a"
        prompts.append(prompt)
        return MessageDigest(
            summary="They need a site visit before quoting. Thursday morning works for their crew.",
            brief="Site visit needed before quoting; Thursday morning works.",
        )

    persistence, manager = _manager(tmp_path, summarize)

    async def scenario() -> None:
        result = await manager.ingest_message("mailbox_a", _long_raw("p-1", "lead@example.com", "Re: Business Lead"))
        await manager.drain_message_digests()
        [record] = await persistence.list_messages_by_conversation("tenant_a", result.conversation_id)
        assert record.summary == "They need a site visit before quoting. Thursday morning works for their crew."
        assert record.brief == "Site visit needed before quoting; Thursday morning works."
        assert record.snippet and record.snippet.startswith("Hi there")
        assert "Subject: Re: Business Lead" in prompts[0] and "loading dock" in prompts[0]
        # The summary is searchable.
        assert "site visit" in message_search_haystack(record)
        hits = await persistence.search_messages("tenant_a", text="quoting")  # type: ignore[call-arg]
        assert [hit.message_id for hit in hits] == [record.message_id]
        # Conversation rows carry the latest message's previews.
        fields = await manager.get_mail_summary_fields("tenant_a", result.conversation_id)
        assert fields.summary == record.summary and fields.brief == record.brief
        # Timeline events (immutable, written before the summary) get it joined on read.
        dumped = [e.model_dump(mode="json") for e in await manager.get_events("tenant_a", result.conversation_id)]
        await manager.attach_message_previews("tenant_a", dumped)
        [received] = [e for e in dumped if e["type"] == "email.received"]
        assert received["payload"]["brief"] == record.brief
        assert received["payload"]["summary"] == record.summary

    asyncio.run(scenario())


def test_backfill_and_dumb_ingest_write_no_model_previews(tmp_path) -> None:
    calls: list[str] = []

    async def summarize(tenant_id: str, prompt: str) -> MessageDigest:
        calls.append(prompt)
        return MessageDigest(summary="s.", brief="b")

    persistence, manager = _manager(tmp_path, summarize)

    async def scenario() -> None:
        await manager.ingest_message("mailbox_a", _long_raw("p-1", "old@example.com", "Old"), backfill=True)
        await manager.drain_message_digests()
        assert calls == []
        manager.set_summarizer(None)
        result = await manager.ingest_message("mailbox_a", _long_raw("p-2", "new@example.com", "New"))
        await manager.drain_message_digests()
        [record] = await persistence.list_messages_by_conversation("tenant_a", result.conversation_id)
        assert record.summary is None and record.brief is None and record.snippet

    asyncio.run(scenario())


def test_a_failing_model_leaves_the_snippet(tmp_path) -> None:
    async def summarize(tenant_id: str, prompt: str) -> MessageDigest:
        raise RuntimeError("model unavailable")

    persistence, manager = _manager(tmp_path, summarize)

    async def scenario() -> None:
        result = await manager.ingest_message("mailbox_a", _long_raw("p-1", "x@example.com", "Hello"))
        await manager.drain_message_digests()
        [record] = await persistence.list_messages_by_conversation("tenant_a", result.conversation_id)
        assert record.summary is None and record.brief is None and record.snippet

    asyncio.run(scenario())
