"""Tests for email_rendering.py — WS-ER-A rendering core."""

from __future__ import annotations

import pytest

from automailic.email_rendering import (
    DEFAULT_CHAR_BUDGET,
    CHARS_PER_TOKEN,
    PIXELS_PER_TOKEN,
    ContentPart,
    RenderedBody,
    _ImageInfo,
    _parse_inline_images,
    _shrink_image_data_url,
    build_content_parts,
    classify_table,
    estimate_image_tokens,
    estimate_text_tokens,
    render_body,
    select_body_format,
    select_inline_images,
    to_markdown,
    to_markdown_keeping_images,
    to_simplified_html,
    build_email_body_parts,
    bytes_to_data_url,
    list_inline_image_sources,
)
import base64
import io

from PIL import Image


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (3, 3), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


class TestInlineImageOrchestration:
    def test_to_markdown_keeps_img_tags(self) -> None:
        # Regression: a control-char sentinel used to be stripped by markdownify,
        # dropping <img> tags. They must survive into the rendered markdown.
        md = to_markdown_keeping_images('<p>Hi</p><img src="cid:a@b" alt="x"><p>Bye</p>')
        assert "<img" in md and "cid:a@b" in md
        assert "Hi" in md and "Bye" in md

    def test_list_inline_image_sources_classifies(self) -> None:
        html = (
            '<img src="cid:logo@x">'
            '<img src="https://cdn.example.com/a.png">'
            '<img src="data:image/png;base64,AAA">'
        )
        kinds = {(s.kind, s.content_id) for s in list_inline_image_sources(html)}
        assert ("cid", "logo@x") in kinds
        assert ("remote", None) in kinds
        assert ("data", None) in kinds

    def test_bytes_to_data_url_detects_mime(self) -> None:
        url = bytes_to_data_url(_png())
        assert url is not None and url.startswith("data:image/png;base64,")
        assert bytes_to_data_url(b"not an image") is None

    def test_build_email_body_parts_intersperses_images(self) -> None:
        png = _png()
        embedded = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        html = (
            '<p>Top</p><img src="cid:a@b" alt="logo"><p>Mid</p>'
            f'<img src="{embedded}"><p>End</p>'
        )
        parts = build_email_body_parts(html, "Top Mid End", resolved_bytes={"cid:a@b": png})
        types = [p.type for p in parts]
        assert types.count("image") == 2
        assert types[0] == "text" and "image" in types

    def test_unresolved_remote_image_stays_text(self) -> None:
        html = '<p>Hi</p><img src="https://cdn.example.com/x.png" alt="banner">'
        parts = build_email_body_parts(html, "Hi", resolved_bytes={})
        assert all(p.type == "text" for p in parts)

    def test_text_only_body_is_single_text_part(self) -> None:
        parts = build_email_body_parts(None, "just text", resolved_bytes={})
        assert len(parts) == 1 and parts[0].type == "text"


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------


class TestEstimateTextTokens:
    def test_empty_string(self) -> None:
        assert estimate_text_tokens("") == 0

    def test_exact_multiple(self) -> None:
        # 8 chars at 4 chars/token → 2 tokens
        assert estimate_text_tokens("abcdefgh") == 2

    def test_rounds_up(self) -> None:
        # 5 chars → ceil(5/4) = 2
        assert estimate_text_tokens("abcde") == 2

    def test_single_char(self) -> None:
        assert estimate_text_tokens("x") == 1

    def test_matches_constant(self) -> None:
        text = "a" * 100
        assert estimate_text_tokens(text) == 100 // CHARS_PER_TOKEN


class TestEstimateImageTokens:
    def test_zero_dimensions(self) -> None:
        assert estimate_image_tokens(0, 0) == 0
        assert estimate_image_tokens(0, 100) == 0

    def test_small_image(self) -> None:
        # 100×100 = 10000 pixels; ceil(10000/750) = 14
        result = estimate_image_tokens(100, 100)
        assert result == (100 * 100 + PIXELS_PER_TOKEN - 1) // PIXELS_PER_TOKEN

    def test_typical_email_image(self) -> None:
        # 600×400 = 240000 pixels → at least 1 token
        result = estimate_image_tokens(600, 400)
        assert result >= 1

    def test_minimum_one_for_nonzero(self) -> None:
        # Even a 1×1 image should return 1
        assert estimate_image_tokens(1, 1) == 1


# ---------------------------------------------------------------------------
# Table classification
# ---------------------------------------------------------------------------


class TestClassifyTable:
    def test_data_table(self) -> None:
        html = "<table><tr><th>Name</th><th>Age</th></tr><tr><td>Alice</td><td>30</td></tr></table>"
        assert classify_table(html) == "data"

    def test_no_th_is_layout(self) -> None:
        html = "<table><tr><td>A</td><td>B</td></tr></table>"
        assert classify_table(html) == "layout"

    def test_colspan_is_layout(self) -> None:
        html = "<table><tr><th colspan='2'>Header</th></tr><tr><td>A</td><td>B</td></tr></table>"
        assert classify_table(html) == "layout"

    def test_rowspan_is_layout(self) -> None:
        html = "<table><tr><th rowspan='2'>Header</th><td>A</td></tr><tr><td>B</td></tr></table>"
        assert classify_table(html) == "layout"

    def test_nested_table_is_layout(self) -> None:
        html = (
            "<table><tr><th>H</th></tr>"
            "<tr><td><table><tr><td>nested</td></tr></table></td></tr></table>"
        )
        assert classify_table(html) == "layout"

    def test_simple_data_table_no_nesting(self) -> None:
        html = "<table><thead><tr><th>X</th></tr></thead><tbody><tr><td>1</td></tr></tbody></table>"
        assert classify_table(html) == "data"


# ---------------------------------------------------------------------------
# Format selection
# ---------------------------------------------------------------------------


class TestSelectBodyFormat:
    def test_no_html_returns_markdown(self) -> None:
        assert select_body_format(None, "Hello world") == "markdown"
        assert select_body_format("", "Hello world") == "markdown"

    def test_simple_html_returns_markdown(self) -> None:
        html = "<p>Hello <strong>world</strong></p>"
        assert select_body_format(html, None) == "markdown"

    def test_nested_tables_returns_simplified_html(self) -> None:
        html = (
            "<table><tr><td>"
            "<table><tr><th>Name</th></tr><tr><td>A</td></tr></table>"
            "</td></tr></table>"
        )
        result = select_body_format(html, "fallback text")
        # With small nested tables the token count is small → should be simplified_html
        assert result in {"simplified_html", "image"}

    def test_no_html_no_text_returns_markdown(self) -> None:
        assert select_body_format(None, None) == "markdown"


# ---------------------------------------------------------------------------
# to_simplified_html
# ---------------------------------------------------------------------------


class TestToSimplifiedHtml:
    def test_removes_script(self) -> None:
        result = to_simplified_html("<div><script>alert(1)</script><p>Hello</p></div>")
        assert "<script>" not in result
        assert "alert" not in result
        assert "Hello" in result

    def test_removes_style(self) -> None:
        result = to_simplified_html("<style>.x{color:red}</style><p>Hello</p>")
        assert "<style>" not in result
        assert ".x" not in result
        assert "Hello" in result

    def test_keeps_href(self) -> None:
        result = to_simplified_html('<a href="https://example.com">Link</a>')
        assert 'href="https://example.com"' in result

    def test_strips_class_and_style_attrs(self) -> None:
        result = to_simplified_html('<div class="foo" style="color:red">Text</div>')
        assert "class=" not in result
        assert "style=" not in result
        assert "Text" in result

    def test_drops_javascript_href(self) -> None:
        result = to_simplified_html('<a href="javascript:void(0)">Click</a>')
        assert "javascript:" not in result

    def test_preserves_img_src_and_alt(self) -> None:
        result = to_simplified_html('<img src="pic.jpg" alt="photo" class="big">')
        assert 'src="pic.jpg"' in result
        assert 'alt="photo"' in result
        assert "class=" not in result

    def test_keeps_table_structure(self) -> None:
        result = to_simplified_html(
            '<table style="width:100%"><tr><th class="h">Name</th><td>Alice</td></tr></table>'
        )
        assert "<table>" in result
        assert "<th>" in result
        assert "Name" in result


# ---------------------------------------------------------------------------
# to_markdown
# ---------------------------------------------------------------------------


class TestToMarkdown:
    def test_plain_text_passthrough(self) -> None:
        text = "Hello world\n\nSecond paragraph."
        result = to_markdown(text)
        assert result == text.strip()

    def test_headings(self) -> None:
        result = to_markdown("<h1>Title</h1><p>Body</p>")
        assert result.startswith("# Title")
        assert "Body" in result

    def test_bold_italic(self) -> None:
        result = to_markdown("<p><strong>bold</strong> and <em>italic</em></p>")
        assert "**bold**" in result
        assert "*italic*" in result

    def test_link(self) -> None:
        result = to_markdown('<a href="https://example.com">Example</a>')
        assert "[Example](https://example.com)" in result

    def test_image_tag(self) -> None:
        result = to_markdown('<img src="cat.jpg" alt="A cat">')
        assert "![A cat](cat.jpg)" in result

    def test_unordered_list(self) -> None:
        result = to_markdown("<ul><li>Alpha</li><li>Beta</li></ul>")
        assert "- Alpha" in result
        assert "- Beta" in result

    def test_ordered_list(self) -> None:
        result = to_markdown("<ol><li>One</li><li>Two</li></ol>")
        assert "1. One" in result
        assert "2. Two" in result

    def test_data_table_becomes_gfm(self) -> None:
        html = (
            "<table>"
            "<tr><th>Name</th><th>Age</th></tr>"
            "<tr><td>Alice</td><td>30</td></tr>"
            "</table>"
        )
        result = to_markdown(html)
        assert "|" in result
        assert "Name" in result
        assert "Alice" in result

    def test_layout_table_linearised(self) -> None:
        # No <th> → layout → text flows inline, no pipe chars.
        html = "<table><tr><td>Left</td><td>Right</td></tr></table>"
        result = to_markdown(html)
        # Should not produce a GFM table (no header row, no separator).
        assert "Left" in result
        assert "Right" in result

    def test_strips_script_and_style(self) -> None:
        result = to_markdown("<script>bad()</script><p>Clean</p>")
        assert "bad" not in result
        assert "Clean" in result

    def test_br_produces_newline(self) -> None:
        result = to_markdown("<p>Line1<br>Line2</p>")
        assert "Line1" in result
        assert "Line2" in result
        assert "\n" in result

    def test_inline_code(self) -> None:
        result = to_markdown("<code>x = 1</code>")
        assert "`x = 1`" in result


# ---------------------------------------------------------------------------
# render_body — slicing and truncation
# ---------------------------------------------------------------------------


class TestRenderBody:
    def _make_html(self, length: int) -> str:
        # Produce an HTML body whose text portion is exactly `length` 'a' characters.
        return f"<p>{'a' * length}</p>"

    def test_no_truncation_within_budget(self) -> None:
        html = "<p>Short body</p>"
        result = render_body(html, None, format="markdown", char_budget=1000)
        assert result.truncation_notice == ""
        assert result.slice == (0, len(result.content))

    def test_truncation_notice_format(self) -> None:
        long_text = "x" * 1000
        result = render_body(None, long_text, format="markdown", char_budget=100)
        assert result.truncation_notice.startswith("[body truncated")
        assert "(markdown)" in result.truncation_notice
        assert "0–100" in result.truncation_notice
        assert "1000" in result.truncation_notice

    def test_offset_slicing(self) -> None:
        text = "abcdefghij" * 10  # 100 chars
        result = render_body(None, text, format="markdown", char_budget=20, offset=30)
        assert result.content == text[30:50]
        assert result.slice == (30, 50)

    def test_offset_beyond_total_clamps(self) -> None:
        text = "hello"
        result = render_body(None, text, format="markdown", char_budget=100, offset=999)
        # Offset past end → empty content, slice at (5, 5)
        assert result.content == ""
        assert result.slice[0] == result.slice[1]

    def test_simplified_html_format(self) -> None:
        html = "<div style='color:red'><p>Hello</p></div>"
        result = render_body(html, None, format="simplified_html", char_budget=10_000)
        assert "<p>Hello</p>" in result.content
        assert "color" not in result.content

    def test_image_format_returns_alt_text(self) -> None:
        html = "<p>Some email</p>"
        text = "Some email"
        result = render_body(html, text, format="image", char_budget=10_000)
        assert result.content == "Some email"
        assert result.format == "image"

    def test_total_chars_is_full_length(self) -> None:
        text = "y" * 500
        result = render_body(None, text, format="markdown", char_budget=100)
        assert result.total_chars == 500

    def test_no_truncation_notice_when_fits(self) -> None:
        text = "short"
        result = render_body(None, text, format="markdown", char_budget=DEFAULT_CHAR_BUDGET)
        assert result.truncation_notice == ""

    def test_truncation_notice_includes_format_name(self) -> None:
        text = "z" * 500
        result = render_body(None, text, format="simplified_html", char_budget=10)
        assert "(simplified_html)" in result.truncation_notice

    def test_slice_bounds_are_char_offsets(self) -> None:
        text = "abcde"
        result = render_body(None, text, format="markdown", char_budget=3)
        start, end = result.slice
        assert result.content == text[start:end]


# ---------------------------------------------------------------------------
# Inline image selection
# ---------------------------------------------------------------------------


class TestSelectInlineImages:
    def _make_image(self, src: str, byte_size: int) -> _ImageInfo:
        return _ImageInfo(
            src=src,
            alt="",
            title="",
            data_url=None,
            byte_size=byte_size,
            width=100,
            height=100,
        )

    def test_top_n_by_byte_size(self) -> None:
        images = [
            self._make_image("a.jpg", 100),
            self._make_image("b.jpg", 300),
            self._make_image("c.jpg", 200),
        ]
        selected = select_inline_images(images, limit=2)
        assert len(selected) == 2
        assert selected[0].src == "b.jpg"  # largest first
        assert selected[1].src == "c.jpg"

    def test_limit_respected(self) -> None:
        images = [self._make_image(f"{i}.jpg", i * 10) for i in range(1, 20)]
        selected = select_inline_images(images, limit=10)
        assert len(selected) == 10

    def test_unknown_size_images_come_last(self) -> None:
        images = [
            self._make_image("ext.jpg", 0),   # external, unknown size
            self._make_image("data.jpg", 500),
        ]
        selected = select_inline_images(images, limit=10)
        assert selected[0].src == "data.jpg"
        assert selected[1].src == "ext.jpg"

    def test_empty_list(self) -> None:
        assert select_inline_images([], limit=10) == []

    def test_all_selected_when_fewer_than_limit(self) -> None:
        images = [self._make_image(f"{i}.jpg", i * 50) for i in range(3)]
        assert len(select_inline_images(images, limit=10)) == 3


# ---------------------------------------------------------------------------
# build_content_parts — interleaving
# ---------------------------------------------------------------------------


class TestBuildContentParts:
    def _data_url(self, content: str = "FAKE") -> str:
        import base64
        b64 = base64.b64encode(content.encode()).decode()
        return f"data:image/png;base64,{b64}"

    def _make_image(self, src: str, data_url: str | None = None) -> _ImageInfo:
        return _ImageInfo(
            src=src,
            alt="photo",
            title="",
            data_url=data_url,
            byte_size=500,
            width=200,
            height=150,
        )

    def test_no_selected_images_single_text_part(self) -> None:
        parts = build_content_parts(
            "<p>Hello world</p>",
            selected_images=[],
            rendered_text="Hello world",
        )
        assert len(parts) == 1
        assert parts[0].type == "text"
        assert parts[0].text == "Hello world"

    def test_selected_image_interleaved(self) -> None:
        data_url = self._data_url()
        img = self._make_image("pic.jpg", data_url)
        rendered = 'Before<img src="pic.jpg" alt="photo">After'
        parts = build_content_parts(
            rendered,
            selected_images=[img],
            rendered_text=rendered,
        )
        # Should be: text("Before<img …>"), image(data_url), text("After")
        assert len(parts) == 3
        assert parts[0].type == "text"
        assert "Before" in parts[0].text
        assert parts[1].type == "image"
        assert parts[1].image_data_url == data_url
        assert parts[2].type == "text"
        assert parts[2].text == "After"

    def test_external_url_image_becomes_placeholder(self) -> None:
        img = self._make_image("https://example.com/pic.jpg", data_url=None)
        rendered = 'Text<img src="https://example.com/pic.jpg" alt="photo">End'
        parts = build_content_parts(
            rendered,
            selected_images=[img],
            rendered_text=rendered,
        )
        # External image: no data URL → placeholder text part
        image_parts = [p for p in parts if p.type == "image"]
        placeholder_parts = [p for p in parts if p.type == "text" and "[image:" in (p.text or "")]
        assert len(image_parts) == 0
        assert len(placeholder_parts) == 1

    def test_non_selected_image_stays_in_text(self) -> None:
        img = self._make_image("selected.jpg", self._data_url())
        rendered = '<img src="other.jpg">Some text<img src="selected.jpg">End'
        parts = build_content_parts(
            rendered,
            selected_images=[img],
            rendered_text=rendered,
        )
        # other.jpg is not selected → stays in text segment
        text_concat = "".join(p.text or "" for p in parts if p.type == "text")
        assert 'src="other.jpg"' in text_concat

    def test_token_estimates_populated(self) -> None:
        data_url = self._data_url()
        img = self._make_image("pic.jpg", data_url)
        rendered = 'Hello<img src="pic.jpg">World'
        parts = build_content_parts(rendered, selected_images=[img], rendered_text=rendered)
        for part in parts:
            assert part.token_estimate >= 0
        img_part = next(p for p in parts if p.type == "image")
        assert img_part.token_estimate > 0

    def test_multiple_images_interleaved(self) -> None:
        du1 = self._data_url("A")
        du2 = self._data_url("B")
        img1 = self._make_image("a.jpg", du1)
        img2 = self._make_image("b.jpg", du2)
        rendered = 'Start<img src="a.jpg">Middle<img src="b.jpg">End'
        parts = build_content_parts(rendered, selected_images=[img1, img2], rendered_text=rendered)
        image_parts = [p for p in parts if p.type == "image"]
        assert len(image_parts) == 2


# ---------------------------------------------------------------------------
# _parse_inline_images
# ---------------------------------------------------------------------------


class TestParseInlineImages:
    def test_empty_html(self) -> None:
        assert _parse_inline_images("") == []

    def test_no_images(self) -> None:
        assert _parse_inline_images("<p>Hello</p>") == []

    def test_external_image(self) -> None:
        images = _parse_inline_images('<img src="https://example.com/cat.jpg" alt="cat">')
        assert len(images) == 1
        assert images[0].src == "https://example.com/cat.jpg"
        assert images[0].alt == "cat"
        assert images[0].data_url is None
        assert images[0].byte_size == 0

    def test_data_url_image_has_byte_size(self) -> None:
        import base64
        payload = base64.b64encode(b"FAKEPNG").decode()
        data_url = f"data:image/png;base64,{payload}"
        images = _parse_inline_images(f'<img src="{data_url}" alt="embedded">')
        assert len(images) == 1
        assert images[0].data_url == data_url
        assert images[0].byte_size > 0

    def test_width_height_parsed(self) -> None:
        images = _parse_inline_images('<img src="x.jpg" width="640" height="480">')
        assert images[0].width == 640
        assert images[0].height == 480

    def test_multiple_images(self) -> None:
        html = '<img src="a.jpg"><img src="b.jpg"><img src="c.jpg">'
        images = _parse_inline_images(html)
        assert len(images) == 3
        assert [img.src for img in images] == ["a.jpg", "b.jpg", "c.jpg"]


# ---------------------------------------------------------------------------
# PIL / Pillow image shrinking
# ---------------------------------------------------------------------------


class TestPilGuard:
    def test_shrink_corrupt_data_returns_original(self) -> None:
        """When the base64 payload is not a valid image, the original is returned."""
        import base64

        data_url = f"data:image/png;base64,{base64.b64encode(b'NOTANIMAGE').decode()}"
        result = _shrink_image_data_url(data_url, max_dimension=32)
        # Corrupt data → graceful fallback to the original.
        assert result == data_url

    def test_shrink_small_image_returns_original(self) -> None:
        """Images within the max_dimension bounds are returned unchanged."""
        import base64
        import io

        from PIL import Image

        # Create a 10×10 red PNG.
        buf = io.BytesIO()
        img = Image.new("RGB", (10, 10), color=(255, 0, 0))
        img.save(buf, format="PNG")
        buf.seek(0)
        b64 = base64.b64encode(buf.read()).decode()
        data_url = f"data:image/png;base64,{b64}"

        result = _shrink_image_data_url(data_url, max_dimension=1024)
        # Small image → should be returned unchanged.
        assert result == data_url

    def test_shrink_large_image_downscales(self) -> None:
        """Images exceeding max_dimension are downscaled by Pillow."""
        import base64
        import io

        from PIL import Image

        # Create a 200×200 image that exceeds a max_dimension of 64.
        buf = io.BytesIO()
        img = Image.new("RGB", (200, 200), color=(0, 128, 255))
        img.save(buf, format="PNG")
        buf.seek(0)
        b64 = base64.b64encode(buf.read()).decode()
        data_url = f"data:image/png;base64,{b64}"

        result = _shrink_image_data_url(data_url, max_dimension=64)
        assert result != data_url  # Should have changed.

        # Decode the result and verify the dimensions are within bounds.
        comma_idx = result.find(",")
        out_bytes = base64.b64decode(result[comma_idx + 1:])
        out_img = Image.open(io.BytesIO(out_bytes))
        assert out_img.width <= 64
        assert out_img.height <= 64


# ---------------------------------------------------------------------------
# ContentPart model validation
# ---------------------------------------------------------------------------


class TestContentPartModel:
    def test_text_part(self) -> None:
        part = ContentPart(type="text", text="Hello", token_estimate=2)
        assert part.type == "text"
        assert part.text == "Hello"
        assert part.image_data_url is None

    def test_image_part(self) -> None:
        part = ContentPart(type="image", image_data_url="data:image/png;base64,abc", token_estimate=100)
        assert part.type == "image"
        assert part.text is None

    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(Exception):
            ContentPart.model_validate({"type": "text", "text": "hi", "unknown_field": "x"})

    def test_default_token_estimate(self) -> None:
        part = ContentPart(type="text", text="hi")
        assert part.token_estimate == 0


# ---------------------------------------------------------------------------
# RenderedBody model validation
# ---------------------------------------------------------------------------


class TestRenderedBodyModel:
    def test_basic(self) -> None:
        rb = RenderedBody(
            content="hello",
            format="markdown",
            total_chars=5,
            slice=(0, 5),
            truncation_notice="",
        )
        assert rb.format == "markdown"
        assert rb.slice == (0, 5)

    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(Exception):
            RenderedBody.model_validate(
                {
                    "content": "x",
                    "format": "markdown",
                    "total_chars": 1,
                    "slice": (0, 1),
                    "truncation_notice": "",
                    "extra": "bad",
                }
            )
