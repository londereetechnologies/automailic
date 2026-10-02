"""Turn files attached to a user message into model input (T03.E5 slice 3).

Policy (owner): every upload already lives in the conversation VFS (visible to tools). When the
message is sent, each ref is resolved and split by type:

- **images** → inlined as a multimodal ``image`` ContentPart (an *input item* the model sees), in
  addition to staying in the VFS;
- **other files** → a reference line appended to the message text, so the model knows the file
  exists and a tool can read it from the VFS.

The returned ``content_parts`` is ``None`` when no image was attached (text-only path, no behaviour
change); otherwise it is ``[text, image, image, …]`` for the assembler to project as a user turn.
"""

from __future__ import annotations

import base64
from typing import Any

from automailic.email_rendering import ContentPart
from automailic.vfs import VirtualFileSystem

IMAGE_MIME_PREFIX = "image/"
# A flat per-image token allowance for context-budgeting (real cost is provider-specific; this
# keeps an attached image from being treated as free without trying to be exact).
_IMAGE_TOKEN_ESTIMATE = 1024


def _estimate_text_tokens(text: str) -> int:
    return max(1, len(text) // 4)


async def build_user_chat_content(
    vfs: VirtualFileSystem,
    tenant_id: str,
    conversation_id: str,
    text: str,
    file_refs: list[str],
) -> tuple[str, list[dict[str, Any]] | None, list[str]]:
    """Resolve attached refs into ``(text, content_parts, file_refs)`` for ``create_user_chat_event``."""
    if not file_refs:
        return text, None, []

    image_parts: list[ContentPart] = []
    reference_lines: list[str] = []
    resolved_refs: list[str] = []
    for ref in file_refs:
        try:
            filename, mime_type, data = await vfs.resolve_bytes(tenant_id, conversation_id, ref)
        except Exception:  # noqa: BLE001 - a missing/unreadable attachment shouldn't drop the message
            continue
        resolved_refs.append(ref)
        if mime_type.startswith(IMAGE_MIME_PREFIX):
            encoded = base64.b64encode(data).decode("ascii")
            image_parts.append(
                ContentPart(
                    type="image",
                    image_data_url=f"data:{mime_type};base64,{encoded}",
                    token_estimate=_IMAGE_TOKEN_ESTIMATE,
                )
            )
        else:
            reference_lines.append(f"📎 Uploaded file: {ref} ({filename})")

    final_text = text
    if reference_lines:
        joined = "\n".join(reference_lines)
        final_text = f"{text}\n\n{joined}" if text.strip() else joined

    if not image_parts:
        return final_text, None, resolved_refs

    text_part = ContentPart(type="text", text=final_text, token_estimate=_estimate_text_tokens(final_text))
    parts = [text_part, *image_parts]
    return final_text, [part.model_dump(mode="json") for part in parts], resolved_refs
