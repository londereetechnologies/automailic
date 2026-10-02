from __future__ import annotations

from automailic.identity import (
    ConversationResolution,
    ParentConversationRef,
    SubjectMatchCandidate,
    compute_conversation_id,
    derive_conversation_id,
    extract_message_ids,
    normalize_message_id,
    normalize_subject,
    parse_threading_headers,
)


def test_message_id_normalization_strips_brackets_and_case() -> None:
    assert normalize_message_id(" <AbC@Example.com> ") == "abc@example.com"


def test_extract_message_ids_handles_folded_reference_header() -> None:
    header = "<root@example.com>\n <child@example.com> malformed <third@example.com>"
    assert extract_message_ids(header) == (
        "root@example.com",
        "child@example.com",
        "third@example.com",
    )


def test_parse_threading_headers_extracts_participants_and_provider_thread_id() -> None:
    parsed = parse_threading_headers(
        "Message-ID: <child@example.com>\n"
        "In-Reply-To: <root@example.com>\n"
        "References: <root@example.com> <child@example.com>\n"
        "Subject: Re: Quarterly Update\n"
        "From: Alice <alice@example.com>\n"
        "To: Bob <bob@example.com>\n"
        "Cc: Carol <carol@example.com>\n"
        "X-GM-THRID: 12345\n\n"
    )

    assert parsed.message_id == "child@example.com"
    assert parsed.references[0] == "root@example.com"
    assert parsed.provider_thread_id == "12345"
    assert parsed.participants == frozenset({"alice@example.com", "bob@example.com", "carol@example.com"})


def test_compute_conversation_id_ignores_unknown_references() -> None:
    # References we've never stored must NOT seed the key — otherwise a
    # reference-prepending client collapses every thread into one conversation.
    # With no known ancestor, the message becomes its own (fresh) root.
    resolution = compute_conversation_id(
        parse_threading_headers(
            {
                "Message-ID": "<child@example.com>",
                "References": "<root@example.com> <mid@example.com>",
            }
        )
    )

    assert resolution.conversation_id == derive_conversation_id("child@example.com")
    assert resolution.root_message_id == "child@example.com"
    assert resolution.matched_by == "message_id"


def test_compute_conversation_id_inherits_from_oldest_known_reference() -> None:
    # The oldest reference we actually hold wins, even when In-Reply-To is also known.
    known = {
        "root@example.com": ParentConversationRef(
            conversation_id="conv_root", root_message_id="root@example.com"
        ),
        "mid@example.com": ParentConversationRef(
            conversation_id="conv_mid", root_message_id="root@example.com"
        ),
    }
    resolution = compute_conversation_id(
        parse_threading_headers(
            {
                "Message-ID": "<child@example.com>",
                "In-Reply-To": "<mid@example.com>",
                "References": "<root@example.com> <mid@example.com>",
            }
        ),
        parent_lookup=known.get,
    )

    assert resolution.conversation_id == "conv_root"
    assert resolution.root_message_id == "root@example.com"
    assert resolution.matched_by == "references_known"


def test_compute_conversation_id_does_not_collapse_on_prepended_root() -> None:
    # A shared, prepended root we don't hold is ignored; only the genuinely known
    # ancestor (the real thread root) decides the conversation.
    known = {
        "real-root@example.com": ParentConversationRef(
            conversation_id="conv_real", root_message_id="real-root@example.com"
        ),
    }
    resolution = compute_conversation_id(
        parse_threading_headers(
            {
                "Message-ID": "<child@example.com>",
                "References": "<prepended-shared@server> <real-root@example.com>",
            }
        ),
        parent_lookup=known.get,
    )

    assert resolution.conversation_id == "conv_real"
    assert resolution.matched_by == "references_known"


def test_compute_conversation_id_inherits_from_known_parent() -> None:
    headers = parse_threading_headers(
        {
            "Message-ID": "<child@example.com>",
            "In-Reply-To": "<parent@example.com>",
        }
    )
    resolution = compute_conversation_id(
        headers,
        parent_lookup=lambda _: ParentConversationRef(
            conversation_id="conv_existing",
            root_message_id="root@example.com",
        ),
    )

    assert resolution == ConversationResolution(
        conversation_id="conv_existing",
        root_message_id="root@example.com",
        confidence="medium",
        provisional=False,
        matched_by="in_reply_to_parent",
    )


def test_compute_conversation_id_uses_orphan_root_when_parent_missing() -> None:
    resolution = compute_conversation_id(
        parse_threading_headers(
            {
                "Message-ID": "<child@example.com>",
                "In-Reply-To": "<missing@example.com>",
            }
        ),
        parent_lookup=lambda _: None,
    )

    assert resolution.conversation_id == derive_conversation_id("missing@example.com")
    assert resolution.provisional is True
    assert resolution.matched_by == "in_reply_to_orphan"


def test_compute_conversation_id_falls_back_to_subject_and_participants() -> None:
    resolution = compute_conversation_id(
        parse_threading_headers(
            {
                "Message-ID": "<new@example.com>",
                "Subject": "Re: Weekly sync",
                "From": "Alice <alice@example.com>",
                "To": "Bob <bob@example.com>",
            }
        ),
        subject_candidates=[
            SubjectMatchCandidate(
                conversation_id="conv_subject",
                normalized_subject=normalize_subject("Weekly sync"),
                participants=frozenset({"alice@example.com", "other@example.com"}),
            )
        ],
    )

    assert resolution.conversation_id == "conv_subject"
    assert resolution.matched_by == "subject_participants"


def test_compute_conversation_id_defaults_to_message_root() -> None:
    resolution = compute_conversation_id(
        parse_threading_headers({"Message-ID": "<solo@example.com>"})
    )

    assert resolution.conversation_id == derive_conversation_id("solo@example.com")
    assert resolution.matched_by == "message_id"