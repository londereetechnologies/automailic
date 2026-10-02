from __future__ import annotations

from automailic.rag.chunking import chunk_message, chunk_text


def test_short_text_is_one_chunk() -> None:
    assert chunk_text("hello world") == ["hello world"]


def test_empty_text_yields_no_chunks() -> None:
    assert chunk_text("") == []
    assert chunk_text(None) == []
    assert chunk_text("   \n  ") == []


def test_chunks_respect_max_chars() -> None:
    paragraphs = "\n\n".join(f"Paragraph {i} " + "x" * 200 for i in range(10))
    chunks = chunk_text(paragraphs, max_chars=300, overlap=40)
    assert len(chunks) > 1
    assert all(len(c) <= 300 for c in chunks)


def test_long_paragraph_is_hard_split() -> None:
    # A single paragraph far larger than max_chars must still be split, not dropped.
    one_paragraph = "word " * 500  # ~2500 chars, no blank lines
    chunks = chunk_text(one_paragraph, max_chars=200, overlap=30)
    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks)
    # Coverage: every source word appears somewhere in the chunks.
    joined = " ".join(chunks)
    assert joined.count("word") >= 500


def test_consecutive_chunks_overlap() -> None:
    paragraphs = "\n\n".join(f"Alpha{i} bravo charlie delta echo foxtrot golf" for i in range(20))
    chunks = chunk_text(paragraphs, max_chars=120, overlap=40)
    assert len(chunks) >= 2
    # The tail of one chunk should reappear at the head of the next (overlap window).
    overlaps = sum(1 for a, b in zip(chunks, chunks[1:]) if _shares_token(a, b))
    assert overlaps >= 1


def test_subject_is_its_own_first_chunk() -> None:
    chunks = chunk_message(doc_id="m1", subject="Order #42 follow-up", body="Please add two pallets.")
    assert chunks[0].text == "Order #42 follow-up"
    assert chunks[0].ordinal == 0
    assert chunks[0].chunk_id == "m1#0"
    assert any("pallets" in c.text for c in chunks[1:])


def test_chunk_ids_are_stable_and_sequential() -> None:
    chunks = chunk_message(doc_id="abc", subject=None, body="one\n\ntwo\n\nthree")
    assert [c.chunk_id for c in chunks] == [f"abc#{i}" for i in range(len(chunks))]


def _shares_token(a: str, b: str) -> bool:
    tail = set(a.split()[-6:])
    head = set(b.split()[:6])
    return bool(tail & head)


# --- markdown-aware chunking (email bodies are markdown) -------------------------

def test_markdown_heading_starts_a_new_chunk() -> None:
    body = (
        "# Order summary\n"
        "We received your order for 3 pallets.\n\n"
        "## Shipping\n"
        "It will go out Friday.\n\n"
        "## Billing\n"
        "Net-30 terms apply as usual."
    )
    chunks = chunk_text(body, max_chars=60, overlap=10)
    # Each section heading begins a chunk, so sections aren't fused.
    assert any(c.startswith("# Order summary") for c in chunks)
    assert any(c.startswith("## Shipping") for c in chunks)
    assert any(c.startswith("## Billing") for c in chunks)
    # The heading stays attached to its section content.
    shipping = next(c for c in chunks if c.startswith("## Shipping"))
    assert "Friday" in shipping


def test_markdown_keeps_fenced_code_block_intact() -> None:
    body = (
        "Here is the config we discussed:\n\n"
        "```yaml\n"
        "name: acme\n"
        "items:\n"
        "  - valves\n"
        "  - pallets\n"
        "```\n\n"
        "Let me know if that looks right."
    )
    chunks = chunk_text(body, max_chars=500, overlap=20)
    fenced = [c for c in chunks if "```yaml" in c]
    assert len(fenced) == 1
    # The whole fence (open + body + close) survives in one chunk.
    assert fenced[0].count("```") == 2
    assert "name: acme" in fenced[0] and "- pallets" in fenced[0]


def test_markdown_disabled_falls_back_to_paragraphs() -> None:
    body = "# Not a heading boundary\nstill same block\n\nsecond paragraph"
    chunks = chunk_text(body, max_chars=500, overlap=20, markdown=False)
    # With markdown off, the '#' line is just text and the only split is the blank line.
    assert chunks[0].startswith("# Not a heading boundary")
    assert "still same block" in chunks[0]
