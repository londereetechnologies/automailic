"""Chunking for the RAG index (Domain 09).

Splits a message/memory body into embed-sized chunks with a small overlap so a match
near a boundary isn't lost. The **subject is its own chunk** (ordinal 0) — it's short,
high-signal, and shouldn't be diluted by being packed with body text.

Email bodies are **markdown** (``MessageRecord.unique_body`` is rendered markdown with
quoted history and signatures stripped upstream), so chunking is markdown-structure
aware by default: it segments on headings, horizontal rules, and blank lines, keeps
fenced code blocks intact, and starts a fresh chunk at each heading so a section's
content stays together. Set ``markdown=False`` for plain text.

Sizes are in characters (a cheap proxy for tokens; ~4 chars/token).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DEFAULT_MAX_CHARS = 1000
DEFAULT_OVERLAP = 120

_PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")
_HEADING = re.compile(r"^#{1,6}\s")
_HRULE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    text: str
    ordinal: int


def chunk_message(
    *,
    doc_id: str,
    subject: str | None,
    body: str | None,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap: int = DEFAULT_OVERLAP,
    markdown: bool = True,
    summary: str | None = None,
) -> list[Chunk]:
    """Chunk a message into ``[subject?, *body_chunks, summary?]`` with stable ``chunk_id``s.

    The model-written ``summary`` (``message_digest.py``) goes last so adding it to an
    already-indexed message only adds a chunk: the earlier ids keep their text.

    ``chunk_id`` is ``f"{doc_id}#{ordinal}"`` so re-chunking the same document yields the
    same ids (idempotent upsert). Email bodies default to markdown-aware splitting.
    """
    texts: list[str] = []
    subject_text = (subject or "").strip()
    if subject_text:
        texts.append(subject_text)
    texts.extend(chunk_text(body, max_chars=max_chars, overlap=overlap, markdown=markdown))
    summary_text = (summary or "").strip()
    if summary_text:
        texts.append(summary_text)
    return [Chunk(chunk_id=f"{doc_id}#{i}", text=text, ordinal=i) for i, text in enumerate(texts)]


def chunk_text(
    text: str | None,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap: int = DEFAULT_OVERLAP,
    markdown: bool = True,
) -> list[str]:
    """Split *text* into chunks of at most ``max_chars``, preferring markdown block (or,
    with ``markdown=False``, blank-line paragraph) boundaries and carrying a short
    overlap between consecutive chunks."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    blocks = _markdown_blocks(cleaned) if markdown else [
        p.strip() for p in _PARAGRAPH_SPLIT.split(cleaned) if p.strip()
    ]
    segments: list[str] = []
    for block in blocks:
        if len(block) <= max_chars:
            segments.append(block)
        else:
            segments.extend(_hard_split(block, max_chars=max_chars, overlap=overlap))

    chunks: list[str] = []
    buffer = ""
    for segment in segments:
        # A heading starts a fresh chunk so a section's content stays together.
        forces_break = markdown and bool(_HEADING.match(segment))
        candidate = segment if not buffer else f"{buffer}\n\n{segment}"
        if not forces_break and len(candidate) <= max_chars:
            buffer = candidate
            continue
        if buffer:
            chunks.append(buffer)
        tail = "" if forces_break else _overlap_tail(buffer, overlap) if buffer else ""
        if tail and len(tail) + len(segment) + 1 <= max_chars:
            buffer = f"{tail} {segment}"
        else:
            buffer = segment
    if buffer:
        chunks.append(buffer)
    return chunks


def _markdown_blocks(text: str) -> list[str]:
    """Segment markdown into blocks: split on blank lines, headings, and horizontal
    rules; keep fenced code blocks (``` / ~~~) intact as single blocks."""
    blocks: list[str] = []
    buffer: list[str] = []
    in_fence = False
    fence_marker = ""

    def flush() -> None:
        nonlocal buffer
        if buffer:
            block = "\n".join(buffer).strip()
            if block:
                blocks.append(block)
            buffer = []

    for line in text.split("\n"):
        if in_fence:
            buffer.append(line)
            if line.strip().startswith(fence_marker):
                in_fence = False
                flush()
            continue
        fence = _FENCE.match(line)
        if fence:
            flush()
            in_fence = True
            fence_marker = fence.group(1)
            buffer.append(line)
            continue
        stripped = line.strip()
        if stripped == "":
            flush()
            continue
        if _HEADING.match(line) or _HRULE.match(stripped):
            flush()  # heading / rule begins its own block (and, in packing, a new chunk)
            buffer.append(line)
            flush()
            continue
        buffer.append(line)
    flush()
    return blocks


def _hard_split(text: str, *, max_chars: int, overlap: int) -> list[str]:
    """Split a single over-long paragraph into char windows with overlap, snapping the
    cut to a nearby space so words aren't bisected when one is close to the boundary."""
    windows: list[str] = []
    step = max(1, max_chars - overlap)
    start = 0
    length = len(text)
    while start < length:
        end = min(start + max_chars, length)
        if end < length:
            space = text.rfind(" ", start + step, end)
            if space != -1:
                end = space
        windows.append(text[start:end].strip())
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return [window for window in windows if window]


def _overlap_tail(text: str, overlap: int) -> str:
    if overlap <= 0 or len(text) <= overlap:
        return text if overlap > 0 else ""
    tail = text[-overlap:]
    space = tail.find(" ")
    return tail[space + 1 :] if space != -1 else tail
