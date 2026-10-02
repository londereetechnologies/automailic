"""Unit tests for the WS-ER-F model-family-aware timeline→inputs rendering."""

from __future__ import annotations

import base64

from pydantic_ai import BinaryContent, ImageUrl

from automailic.email_rendering import ContentPart
from automailic.model_inputs import (
    ANTHROPIC_FAMILY,
    OPENAI_FAMILY,
    SEE_NEXT_USER_TURN,
    ModelFamily,
    ToolResultInput,
    render_tool_result_batch,
    render_user_prompt,
)
from automailic.prompt_assembly import ProjectedMessage

PNG_DATA = b"\x89PNG\r\n\x1a\n"
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_DATA).decode()


def _text_turn(role: str, text: str, event_id: str) -> ProjectedMessage:
    return ProjectedMessage(
        role=role,
        content=text,
        source_event_id=event_id,
        source_event_type="chat.user",
    )


def _image_turn(event_id: str) -> ProjectedMessage:
    return ProjectedMessage(
        role="user",
        content=[
            ContentPart(type="text", text="[INBOUND] see attached<img src='x'>", token_estimate=4),
            ContentPart(type="image", image_data_url=PNG_DATA_URL, token_estimate=10),
            ContentPart(type="text", text="</img> regards", token_estimate=2),
        ],
        source_event_id=event_id,
        source_event_type="email.received",
    )


# --- Capability flag ---------------------------------------------------------


def test_default_openai_family_rejects_image_tool_results() -> None:
    assert OPENAI_FAMILY.supports_image_tool_results is False
    assert ANTHROPIC_FAMILY.supports_image_tool_results is True
    # Flag is settable for a future provider.
    assert ModelFamily().supports_image_tool_results is False


# --- render_user_prompt ------------------------------------------------------


def test_text_only_turns_render_to_string() -> None:
    turns = [
        _text_turn("user", "Handle this thread", "e1"),
        _text_turn("assistant", "On it", "e2"),
    ]
    prompt = render_user_prompt(turns)
    assert isinstance(prompt, str)
    assert "Handle this thread" in prompt
    assert "On it" in prompt


def test_content_part_text_only_turns_still_render_to_string() -> None:
    # A turn whose content is a ContentPart list but with NO image must still
    # produce a flat string (no behaviour change vs the legacy path).
    turns = [
        ProjectedMessage(
            role="user",
            content=[ContentPart(type="text", text="just text", token_estimate=2)],
            source_event_id="e1",
            source_event_type="email.received",
        )
    ]
    prompt = render_user_prompt(turns)
    assert isinstance(prompt, str)
    assert "just text" in prompt


def test_empty_turns_use_fallback() -> None:
    assert render_user_prompt([], fallback="Continue") == "Continue"


def test_turns_with_image_render_multimodal_list() -> None:
    turns = [_text_turn("user", "look:", "e0"), _image_turn("e1")]
    prompt = render_user_prompt(turns)
    assert isinstance(prompt, list)
    # Exactly one BinaryContent carrying the decoded PNG bytes.
    binaries = [item for item in prompt if isinstance(item, BinaryContent)]
    assert len(binaries) == 1
    assert binaries[0].media_type == "image/png"
    assert binaries[0].data == PNG_DATA
    # Surrounding text is preserved as string items.
    texts = [item for item in prompt if isinstance(item, str)]
    assert any("see attached" in t for t in texts)
    assert any("regards" in t for t in texts)


def test_non_data_url_image_renders_as_image_url() -> None:
    turns = [
        ProjectedMessage(
            role="user",
            content=[
                ContentPart(type="text", text="pic", token_estimate=1),
                ContentPart(
                    type="image",
                    image_data_url="https://cdn.example/x.png",
                    token_estimate=10,
                ),
            ],
            source_event_id="e1",
            source_event_type="email.received",
        )
    ]
    prompt = render_user_prompt(turns)
    assert isinstance(prompt, list)
    urls = [item for item in prompt if isinstance(item, ImageUrl)]
    assert len(urls) == 1
    assert urls[0].url == "https://cdn.example/x.png"


# --- render_tool_result_batch (§10) ------------------------------------------


def test_openai_family_image_tool_result_uses_sentinel_and_trailing_turn() -> None:
    batch = [
        ToolResultInput(call_id="c1", tool_name="lookup", text="{ok}"),
        ToolResultInput(
            call_id="c2",
            tool_name="attachment.view",
            text="here is the doc",
            image_data_urls=[PNG_DATA_URL],
        ),
    ]
    rendered = render_tool_result_batch(batch, OPENAI_FAMILY)
    # Text-only result unchanged.
    assert rendered.results[0].text == "{ok}"
    assert rendered.results[0].images == []
    # Image-bearing result's text becomes the sentinel; no image on the result.
    assert rendered.results[1].text == SEE_NEXT_USER_TURN
    assert rendered.results[1].images == []
    # Image emitted in a single trailing user turn AFTER the batch.
    assert len(rendered.trailing_user_images) == 1
    assert isinstance(rendered.trailing_user_images[0], BinaryContent)
    assert rendered.trailing_user_images[0].data == PNG_DATA


def test_openai_family_multiple_image_results_share_one_trailing_turn() -> None:
    batch = [
        ToolResultInput(call_id="c1", tool_name="a", text="x", image_data_urls=[PNG_DATA_URL]),
        ToolResultInput(call_id="c2", tool_name="b", text="y", image_data_urls=[PNG_DATA_URL]),
    ]
    rendered = render_tool_result_batch(batch, OPENAI_FAMILY)
    assert [r.text for r in rendered.results] == [SEE_NEXT_USER_TURN, SEE_NEXT_USER_TURN]
    # Both images collected into the one trailing user turn.
    assert len(rendered.trailing_user_images) == 2


def test_anthropic_family_keeps_images_in_tool_result() -> None:
    batch = [
        ToolResultInput(
            call_id="c1",
            tool_name="attachment.view",
            text="here is the doc",
            image_data_urls=[PNG_DATA_URL],
        ),
    ]
    rendered = render_tool_result_batch(batch, ANTHROPIC_FAMILY)
    # Image stays on the tool result; nothing trails the batch.
    assert rendered.results[0].text == "here is the doc"
    assert len(rendered.results[0].images) == 1
    assert isinstance(rendered.results[0].images[0], BinaryContent)
    assert rendered.trailing_user_images == []


def test_text_only_batch_is_pass_through_for_both_families() -> None:
    batch = [ToolResultInput(call_id="c1", tool_name="lookup", text="plain")]
    for family in (OPENAI_FAMILY, ANTHROPIC_FAMILY):
        rendered = render_tool_result_batch(batch, family)
        assert rendered.results[0].text == "plain"
        assert rendered.results[0].images == []
        assert rendered.trailing_user_images == []
