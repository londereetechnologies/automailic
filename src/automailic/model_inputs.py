"""Model-family-aware rendering of the timeline into model inputs (WS-ER-F).

The event timeline stores email/tool content in a clean, provider-agnostic form
(see ``email_rendering.ContentPart`` and the §10 design note). Different model
families accept multimodal content differently, so converting *timeline → model
inputs* is model-family aware and lives here, isolated from the timeline itself.

Two seams are implemented as **pure functions** so they can be unit-tested
without a live model:

1. :func:`render_user_prompt` — turn the assembled user turns (which may carry
   image ``ContentPart``s) into the value passed to ``Agent.run_sync``: a flat
   ``str`` when there are no images (no behaviour change), or a pydantic-ai
   multimodal ``list`` (text + :class:`BinaryContent` / :class:`ImageUrl`) when
   there are.

2. :func:`render_tool_result_batch` — the OpenAI image-in-tool-result
   indirection (§10). When the model family does **not** support image tool
   results, a tool result that would carry an image instead returns the sentinel
   text ``"see next user turn"`` and the image(s) are emitted in a *single* user
   turn placed after the whole batch of tool results. Anthropic-native families
   (flag ``True``) carry the images in the tool result directly.

Nothing here mutates the event log; the indirection is a render-time transform
only.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic_ai import BinaryContent, ImageUrl

if TYPE_CHECKING:  # avoid a hard import cycle at module load
    from automailic.email_rendering import ContentPart
    from automailic.prompt_assembly import ProjectedMessage

# Sentinel text substituted for an image-bearing tool result when the model
# family rejects images inside tool results (§10).
SEE_NEXT_USER_TURN = "see next user turn"

# pydantic-ai accepts a str OR a sequence of "user content" items as the prompt.
UserContent = str | BinaryContent | ImageUrl


@dataclass(frozen=True)
class ModelFamily:
    """A model family's relevant rendering capabilities.

    Today the runtime only routes through the OpenAI-compatible provider, which
    cannot take images inside tool-result messages; the default mirrors that.
    WS-ER-H (Anthropic-native provider) will construct a family with
    ``supports_image_tool_results=True`` and pass it through.
    """

    name: str = "openai"
    supports_image_tool_results: bool = False


# Convenience singletons. The OpenAI family is the runtime default today.
OPENAI_FAMILY = ModelFamily(name="openai", supports_image_tool_results=False)
ANTHROPIC_FAMILY = ModelFamily(name="anthropic", supports_image_tool_results=True)


def _data_url_to_user_content(image_data_url: str) -> UserContent:
    """Convert an ``image_data_url`` ContentPart value into pydantic-ai content.

    ``data:`` URLs are decoded to :class:`BinaryContent` (so the bytes travel
    inline); any other URL is passed through as an :class:`ImageUrl`.
    """
    if image_data_url.startswith("data:"):
        header, _, payload = image_data_url.partition(",")
        # header looks like "data:image/png;base64"
        media_type = "image/png"
        meta = header[len("data:") :]
        if meta:
            media_type = meta.split(";", 1)[0] or media_type
        is_base64 = ";base64" in header
        if is_base64:
            try:
                data = base64.b64decode(payload, validate=False)
            except (binascii.Error, ValueError):
                data = b""
        else:
            data = payload.encode("utf-8")
        return BinaryContent(data=data, media_type=media_type)
    return ImageUrl(url=image_data_url)


def _iter_parts(content: "str | list[ContentPart]") -> "list[ContentPart] | None":
    """Return the ContentPart list for ``content`` or ``None`` if it is a string."""
    if isinstance(content, str):
        return None
    return content


def render_user_prompt(turns: "list[ProjectedMessage]", fallback: str = "") -> "str | list[UserContent]":
    """Render projected turns into the prompt value for ``Agent.run_sync``.

    pydantic-ai owns the *conversation history* (it replays tool calls/results
    in its own loop); the value we pass is the single user prompt that opens the
    run. Today the runner serialises ``turns`` to a flat string (``user_prompt``);
    this preserves that exactly when there are no images, and only switches to a
    multimodal list when at least one turn carries an image ``ContentPart``.

    - **No images anywhere** → returns a ``str`` (the joined text), identical in
      shape to the legacy path. Falls back to ``fallback`` when empty.
    - **At least one image** → returns a ``list`` interleaving text segments and
      :class:`BinaryContent`/:class:`ImageUrl`, in timeline order.
    """
    has_image = False
    for turn in turns:
        parts = _iter_parts(turn.content)
        if parts is None:
            continue
        if any(part.type == "image" for part in parts):
            has_image = True
            break

    if not has_image:
        text = _render_turns_text(turns)
        return text or fallback

    # Multimodal: walk every turn, emitting role-prefixed text and image content
    # in order. Consecutive text is coalesced so the list stays compact.
    items: list[UserContent] = []
    text_buffer: list[str] = []

    def flush() -> None:
        if text_buffer:
            joined = "".join(text_buffer)
            if joined:
                items.append(joined)
            text_buffer.clear()

    for turn in turns:
        prefix = _turn_prefix(turn)
        parts = _iter_parts(turn.content)
        if parts is None:
            text_buffer.append(f"[{prefix}] {turn.content}\n\n")
            continue
        text_buffer.append(f"[{prefix}] ")
        for part in parts:
            if part.type == "image" and part.image_data_url:
                flush()
                items.append(_data_url_to_user_content(part.image_data_url))
            elif part.type == "text" and part.text is not None:
                text_buffer.append(part.text)
        text_buffer.append("\n\n")
    flush()
    return items


def _turn_prefix(turn: "ProjectedMessage") -> str:
    prefix = turn.role.upper()
    if turn.name:
        prefix = f"{prefix}:{turn.name}"
    return prefix


def _render_turns_text(turns: "list[ProjectedMessage]") -> str:
    """Flat-string serialisation matching PromptAssembler._render_turns sans trailer.

    The assembler's ``user_prompt`` already carries the closing "Continue …"
    line; the runner passes that string today. Here we reproduce the same
    body so the no-image path is byte-identical to using ``assembly.user_prompt``
    minus the trailer — but in practice the runner keeps passing
    ``assembly.user_prompt`` for the string case, so this is only used as a
    standalone fallback / for tests.
    """
    lines: list[str] = []
    for turn in turns:
        prefix = _turn_prefix(turn)
        parts = _iter_parts(turn.content)
        if parts is None:
            lines.append(f"[{prefix}] {turn.content}")
            continue
        segments: list[str] = []
        for part in parts:
            if part.type == "text" and part.text is not None:
                segments.append(part.text)
            elif part.type == "image":
                segments.append("[image]")
        lines.append(f"[{prefix}] {''.join(segments)}")
    return "\n\n".join(lines)


# ---------------------------------------------------------------------------
# Tool-result image indirection (§10)
# ---------------------------------------------------------------------------


@dataclass
class ToolResultRender:
    """A single tool result after model-family rendering.

    ``call_id`` / ``tool_name`` identify the call; ``text`` is the textual
    return value the model sees; ``images`` are the images that travel *with*
    the tool result (only populated when the family supports image tool results).
    """

    call_id: str
    tool_name: str
    text: str
    images: list[UserContent] = field(default_factory=list)


@dataclass
class ToolResultBatchRender:
    """The full render of a batch of tool results.

    ``results`` is the per-call rendered tool results. ``trailing_user_images``
    is a single user turn's worth of image content emitted *after* the batch,
    used only for the OpenAI-style indirection; empty otherwise.
    """

    results: list[ToolResultRender]
    trailing_user_images: list[UserContent] = field(default_factory=list)


@dataclass(frozen=True)
class ToolResultInput:
    """Provider-agnostic tool result coming off the timeline.

    ``text`` is the textual result; ``image_data_urls`` are any images the
    result carries (empty for text-only tools).
    """

    call_id: str
    tool_name: str
    text: str
    image_data_urls: list[str] = field(default_factory=list)


def render_tool_result_batch(
    results: "list[ToolResultInput]",
    family: ModelFamily,
) -> ToolResultBatchRender:
    """Render a batch of tool results for a model family (§10).

    - **Family supports image tool results** (Anthropic-native): images stay on
      each tool result; nothing is emitted after the batch.
    - **Family does NOT** (OpenAI-compatible, the default): an image-bearing
      tool result's text becomes :data:`SEE_NEXT_USER_TURN` and its images are
      collected into a *single* trailing user turn placed after the whole batch
      (OpenAI rejects a user turn until every call in the batch has a result,
      and rejects images inside tool results). Text-only results are unchanged.
    """
    rendered: list[ToolResultRender] = []
    trailing: list[UserContent] = []

    for item in results:
        images = [_data_url_to_user_content(url) for url in item.image_data_urls]
        if not images:
            rendered.append(ToolResultRender(item.call_id, item.tool_name, item.text))
            continue
        if family.supports_image_tool_results:
            rendered.append(
                ToolResultRender(item.call_id, item.tool_name, item.text, images=images)
            )
        else:
            rendered.append(
                ToolResultRender(item.call_id, item.tool_name, SEE_NEXT_USER_TURN)
            )
            trailing.extend(images)

    return ToolResultBatchRender(results=rendered, trailing_user_images=trailing)
