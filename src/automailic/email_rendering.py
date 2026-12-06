"""Email body rendering pipeline.

Shared by the timeline projector and the message body-inspection tools.
Provides format selection, table classification, HTML→markdown/simplified-HTML
conversion, per-format char slicing, and inline-image selection with
interleaved ContentPart assembly.

Dependencies: beautifulsoup4, lxml, markdownify, pillow (all required).
"""

from __future__ import annotations

import base64
import html
import io
import re
from typing import Literal

from bs4 import BeautifulSoup, Comment, Tag
from markdownify import markdownify as _markdownify
from PIL import Image
from pydantic import BaseModel, ConfigDict

# ---------------------------------------------------------------------------
# Token estimation constants
# ---------------------------------------------------------------------------

CHARS_PER_TOKEN: int = 4
"""Text → token ratio used throughout the project (matches prompt_assembly.py)."""

PIXELS_PER_TOKEN: int = 750
"""Approximate tokens consumed per pixel area of an inlined image.

Assumption: Claude-family vision models charge roughly 1 token per 750 pixels
(1568 px × 1568 px thumbnail ≈ ~3270 tokens in practice; this constant is a
conservative/rounded proxy used only for *comparison* between the simplified-
HTML and whole-message-as-image code paths).  The exact value can be tuned
once real usage data is available.
"""

# ---------------------------------------------------------------------------
# ContentPart — the multimodal unit consumed by the projector
# ---------------------------------------------------------------------------


class ContentPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text", "image"]
    text: str | None = None
    image_data_url: str | None = None
    token_estimate: int = 0


# ---------------------------------------------------------------------------
# RenderedBody — the output of render_body()
# ---------------------------------------------------------------------------


class RenderedBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str
    """The rendered body string in the chosen format, possibly truncated."""

    format: Literal["markdown", "simplified_html", "image"]
    """Which format was used."""

    total_chars: int
    """Total length of the full (un-truncated) rendered body."""

    slice: tuple[int, int]
    """Character offset range shown: (start, end) into the rendered body."""

    truncation_notice: str
    """Empty string when not truncated; human-readable notice otherwise."""


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------


def estimate_text_tokens(text: str) -> int:
    """Estimate the token count of *text* at CHARS_PER_TOKEN chars per token."""
    return max(0, (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)


def estimate_image_tokens(width: int, height: int) -> int:
    """Estimate the token count for an image of *width* × *height* pixels.

    Uses PIXELS_PER_TOKEN as the conversion constant.  Returns at least 1 for
    any non-zero image so callers can safely compare against text estimates.
    """
    pixels = max(0, width * height)
    if pixels == 0:
        return 0
    return max(1, (pixels + PIXELS_PER_TOKEN - 1) // PIXELS_PER_TOKEN)


# ---------------------------------------------------------------------------
# Low-level helpers (bs4 / lxml)
# ---------------------------------------------------------------------------


def _parse_html(html_body: str) -> BeautifulSoup:
    """Parse *html_body* using bs4 with the lxml backend."""
    return BeautifulSoup(html_body, "lxml")


# Inline styles that make an element invisible to the human reader. Text hidden this way
# is the classic carrier for prompt-injection in email ("ignore previous instructions…" in
# a white 0px span), so the agent must see what the person sees — nothing more.
_HIDDEN_STYLE_RE = re.compile(
    r"(?:^|;)\s*(?:"
    r"display\s*:\s*none"
    r"|visibility\s*:\s*(?:hidden|collapse)"
    r"|font-size\s*:\s*0(?:\.0+)?(?:px|pt|em|rem|%)?\s*(?:!important)?\s*(?:;|$)"
    r"|opacity\s*:\s*0(?:\.0+)?\s*(?:!important)?\s*(?:;|$)"
    r"|mso-hide\s*:\s*all"
    r"|max-height\s*:\s*0(?:px)?\s*(?:!important)?\s*;[^\"]*overflow\s*:\s*hidden"
    r")",
    re.IGNORECASE,
)


def _remove_hidden_elements(soup: BeautifulSoup) -> None:
    """Drop elements a mail client would not show: ``hidden``/``aria-hidden`` and inline
    styles such as ``display:none``, ``visibility:hidden``, ``font-size:0``, ``opacity:0``."""
    for tag in list(soup.find_all(True)):
        if not isinstance(tag, Tag) or tag.decomposed:
            continue
        attrs = tag.attrs or {}
        if "hidden" in attrs or str(attrs.get("aria-hidden", "")).strip().lower() == "true":
            tag.decompose()
            continue
        style = attrs.get("style")
        if isinstance(style, str) and _HIDDEN_STYLE_RE.search(style):
            tag.decompose()


def _extract_text(html_body: str) -> str:
    """Return the visible plain text from an HTML string."""
    soup = _parse_html(html_body)
    # Remove invisible elements.
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    _remove_hidden_elements(soup)
    text = soup.get_text(separator=" ")
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Table classification
# ---------------------------------------------------------------------------


def classify_table(table_html: str) -> Literal["data", "layout"]:
    """Classify a ``<table>`` fragment as ``"data"`` or ``"layout"``.

    A table is *data* when all of:
    - Has at least one ``<th>`` element.
    - No ``rowspan`` or ``colspan`` attributes on any cell.
    - No nested ``<table>`` inside it.

    Everything else is a *layout* table.

    Implemented via bs4 traversal (no regex scanning of raw HTML).
    """
    soup = BeautifulSoup(table_html, "lxml")
    outer_table = soup.find("table")
    if outer_table is None:
        return "layout"

    # Check for <th> elements.
    if not outer_table.find("th"):
        return "layout"

    # Check for rowspan / colspan on any cell.
    for cell in outer_table.find_all(["td", "th"]):
        if isinstance(cell, Tag):
            if cell.get("rowspan") or cell.get("colspan"):
                return "layout"

    # Check for nested <table>.
    # The outer_table itself is one table; any child <table> means nesting.
    inner_tables = outer_table.find_all("table")
    if inner_tables:
        return "layout"

    return "data"


# ---------------------------------------------------------------------------
# Format selection
# ---------------------------------------------------------------------------


def _has_nested_tables(html_body: str) -> bool:
    """Return True if *html_body* contains at least one nested table."""
    soup = _parse_html(html_body)
    for outer in soup.find_all("table"):
        if isinstance(outer, Tag) and outer.find("table"):
            return True
    return False


def select_body_format(
    html_body: str | None,
    text_body: str | None,
) -> Literal["markdown", "simplified_html", "image"]:
    """Choose the best rendering format for an email body.

    Decision order (per §5.1 of the spec):
    1. If there is no HTML, return ``"markdown"`` (text-only message).
    2. If HTML contains nested tables or otherwise unresolvable structure,
       prefer ``"simplified_html"``.
    3. Compare token estimates: if simplified HTML would cost more tokens than
       rendering the whole message as an image *plus* alt-text markdown, use
       ``"image"``.
    4. Otherwise ``"markdown"``.
    """
    if not html_body:
        return "markdown"

    if _has_nested_tables(html_body):
        # Check whether image would be cheaper than simplified HTML.
        simplified = to_simplified_html(html_body)
        simplified_tokens = estimate_text_tokens(simplified)
        # For image estimation we need dimensions; without a real render we use
        # a heuristic: assume a typical email viewport of 600 × 800 px.
        image_tokens = estimate_image_tokens(600, 800)
        alt_text = text_body or _extract_text(html_body)
        alt_tokens = estimate_text_tokens(alt_text)
        if simplified_tokens > image_tokens + alt_tokens:
            return "image"
        return "simplified_html"

    return "markdown"


# ---------------------------------------------------------------------------
# HTML → simplified HTML
# ---------------------------------------------------------------------------

# Attributes that carry meaningful *content*; all others are stripped.
_KEEP_ATTRS: set[str] = {"href", "src", "alt", "title", "colspan", "rowspan"}

# Tags to remove entirely (including their content).
_REMOVE_ENTIRELY = frozenset({"script", "style", "head"})


def to_simplified_html(html_body: str) -> str:
    """Return *html_body* with meaning-neutral styling and attributes stripped.

    Keeps structural HTML intact; removes ``<script>``, ``<style>``, inline
    event handlers, and any attributes that don't carry semantic meaning (i.e.
    anything not in ``href``, ``src``, ``alt``, ``title``, colspan/rowspan).
    """
    soup = _parse_html(html_body)

    # Remove script/style/head entirely.
    for tag_name in _REMOVE_ENTIRELY:
        for tag in soup.find_all(tag_name):
            tag.decompose()
    _remove_hidden_elements(soup)

    # Remove HTML comments.
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()

    # Strip disallowed attributes from every remaining tag.
    for tag in soup.find_all(True):
        if not isinstance(tag, Tag):
            continue
        attrs_to_keep: dict[str, object] = {}
        for attr, value in list(tag.attrs.items()):
            if attr.lower() not in _KEEP_ATTRS:
                continue
            # Drop javascript: hrefs / srcs.
            if isinstance(value, str) and value.strip().lower().startswith("javascript:"):
                continue
            attrs_to_keep[attr] = value
        tag.attrs = attrs_to_keep

    # Return the inner HTML of <body> if present, otherwise the whole soup.
    body = soup.find("body")
    if body is not None and isinstance(body, Tag):
        return body.decode_contents()
    return str(soup)


# ---------------------------------------------------------------------------
# HTML → Markdown (via markdownify)
# ---------------------------------------------------------------------------

_HTML_SIGNAL_RE = re.compile(r"<[a-zA-Z][a-zA-Z0-9]*[\s>/]", re.IGNORECASE)


def to_markdown(html_or_text: str) -> str:
    """Convert HTML *or* plain text to Markdown.

    Detection: if the input contains any HTML tag (``<tagname`` followed by a
    space, ``>``, or ``/>``) it is treated as HTML; otherwise as plain text
    (returned as-is, which is already valid Markdown).

    Uses markdownify for conversion, with table support enabled.
    Layout tables (no <th>, or with colspan/rowspan, or nested) are linearised
    to plain text; data tables become GFM pipe tables.
    """
    if not _HTML_SIGNAL_RE.search(html_or_text):
        return html_or_text.strip()
    try:
        return _html_to_markdown(html_or_text)
    except RecursionError:
        # Pathologically deep nesting (a few thousand <div>s — trivial to send) blows
        # markdownify's recursive walk. Fall back to the visible text, extracted
        # iteratively, rather than failing the message.
        return _visible_text_lines(html_or_text)


def _visible_text_lines(html_body: str) -> str:
    soup = _parse_html(html_body)
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    _remove_hidden_elements(soup)
    lines = (" ".join(line.split()) for line in soup.get_text(separator="\n").splitlines())
    return "\n".join(line for line in lines if line)


def _html_to_markdown(html_or_text: str) -> str:
    # Pre-process: classify each <table> and convert layout tables to plain text
    # so markdownify only sees data tables.
    soup = _parse_html(html_or_text)

    # Remove script/style/head.
    for tag_name in ("script", "style", "head"):
        for tag in soup.find_all(tag_name):
            tag.decompose()
    _remove_hidden_elements(soup)

    # Handle each outermost <table>.
    for table in soup.find_all("table"):
        if not isinstance(table, Tag):
            continue
        # Skip nested tables (they will be handled when their parent is processed).
        if table.find_parent("table"):
            continue

        table_html = str(table)
        if classify_table(table_html) == "layout":
            # Linearise: extract cell text, join with spaces.
            cells = [
                cell.get_text(separator=" ").strip()
                for cell in table.find_all(["td", "th"])
            ]
            text_node = soup.new_string(" ".join(c for c in cells if c))
            table.replace_with(text_node)

    # Now run markdownify on the processed HTML.
    processed_html = str(soup)
    md = _markdownify(
        processed_html,
        heading_style="ATX",
        bullets="-",
        convert=["a", "b", "blockquote", "br", "code", "em", "h1", "h2", "h3",
                 "h4", "h5", "h6", "hr", "i", "img", "li", "ol", "p", "pre",
                 "s", "strong", "table", "td", "th", "tr", "ul"],
    )

    # Collapse excessive blank lines.
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


# ---------------------------------------------------------------------------
# Body rendering with slicing
# ---------------------------------------------------------------------------

DEFAULT_CHAR_BUDGET: int = 25_000


def render_body(
    html_body: str | None,
    text_body: str | None,
    *,
    format: Literal["markdown", "simplified_html", "image"],
    char_budget: int = DEFAULT_CHAR_BUDGET,
    offset: int = 0,
) -> RenderedBody:
    """Render an email body in the given *format*, applying char slicing.

    Args:
        html_body: The raw HTML body of the message, or None.
        text_body: The plain-text body, or None.
        format: The target format (``"markdown"``, ``"simplified_html"``, or
            ``"image"``).  Callers should obtain this from
            :func:`select_body_format`.
        char_budget: Maximum number of characters to return in a single slice.
            Defaults to :data:`DEFAULT_CHAR_BUDGET` (25 000).
        offset: Starting character offset into the rendered body.  Defaults to
            0 (the beginning).  Negative offsets count from the END (Python-style),
            so ``offset=-2000`` returns the last 2000 chars — handy for reading the
            footer of a newsletter (where the unsubscribe link usually lives) in one
            call without first learning ``total_chars``.

    Returns:
        A :class:`RenderedBody` with the sliced content, slice bounds, total
        length, and a truncation notice when applicable.
    """
    # 1. Produce the full rendered string in the requested format.
    if format == "markdown":
        if html_body:
            full = to_markdown(html_body)
        else:
            full = (text_body or "").strip()
    elif format == "simplified_html":
        if html_body:
            full = to_simplified_html(html_body)
        else:
            # No HTML available — fall back to text body wrapped in a paragraph.
            full = f"<p>{html.escape(text_body or '')}</p>" if text_body else ""
    else:
        # format == "image": the "content" is the alt-text markdown.
        alt_text = text_body or _extract_text(html_body or "")
        full = alt_text.strip()

    total_chars = len(full)
    # Negative offset counts from the end (Python-style), so the agent can grab the footer
    # in one call: offset=-2000 → start at total_chars-2000.
    resolved_offset = total_chars + offset if offset < 0 else offset
    start = max(0, min(resolved_offset, total_chars))
    end = min(total_chars, start + char_budget)
    sliced = full[start:end]

    if total_chars > char_budget or start > 0:
        notice = (
            f"[body truncated — showing chars {start}–{end} of {total_chars} ({format})]"
        )
    else:
        notice = ""

    return RenderedBody(
        content=sliced,
        format=format,
        total_chars=total_chars,
        slice=(start, end),
        truncation_notice=notice,
    )


# ---------------------------------------------------------------------------
# Inline image selection and ContentPart interleaving
# ---------------------------------------------------------------------------


class _ImageInfo(BaseModel):
    """Metadata about a single inline image found in an HTML body."""

    model_config = ConfigDict(extra="forbid")

    src: str
    alt: str
    title: str
    data_url: str | None
    byte_size: int
    width: int
    height: int


def _parse_inline_images(html_body: str) -> list[_ImageInfo]:
    """Extract ``<img>`` tags from *html_body* and return their metadata.

    For data-URL sources the byte size is derived from the base64 payload.
    For external URLs the byte_size is 0 (unknown at this stage).
    Dimensions are read from ``width``/``height`` attributes, defaulting to 0
    when absent.
    """
    soup = _parse_html(html_body)
    images: list[_ImageInfo] = []

    for img_tag in soup.find_all("img"):
        if not isinstance(img_tag, Tag):
            continue
        src = img_tag.get("src", "") or ""
        if not isinstance(src, str):
            src = " ".join(src)
        alt = img_tag.get("alt", "") or ""
        if not isinstance(alt, str):
            alt = " ".join(alt)
        title = img_tag.get("title", "") or ""
        if not isinstance(title, str):
            title = " ".join(title)

        try:
            w = int(img_tag.get("width") or 0)
        except (ValueError, TypeError):
            w = 0
        try:
            h = int(img_tag.get("height") or 0)
        except (ValueError, TypeError):
            h = 0

        data_url: str | None = None
        byte_size = 0
        if src.startswith("data:"):
            data_url = src
            comma_idx = src.find(",")
            if comma_idx != -1:
                b64_payload = src[comma_idx + 1:]
                byte_size = len(b64_payload) * 3 // 4

        images.append(
            _ImageInfo(
                src=src,
                alt=alt,
                title=title,
                data_url=data_url,
                byte_size=byte_size,
                width=w,
                height=h,
            )
        )

    return images


def _shrink_image_data_url(data_url: str, max_dimension: int = 1024) -> str:
    """Shrink an image data-URL so neither dimension exceeds *max_dimension*.

    Uses Pillow (PIL.Image) to downscale.  If the image is already within
    bounds, returns the original data-URL unchanged.  Any decoding error
    returns the original unchanged.
    """
    try:
        comma_idx = data_url.find(",")
        if comma_idx == -1:
            return data_url
        header = data_url[:comma_idx]
        b64_data = data_url[comma_idx + 1:]
        img_bytes = base64.b64decode(b64_data)
        img = Image.open(io.BytesIO(img_bytes))

        # Only shrink if necessary.
        if img.width <= max_dimension and img.height <= max_dimension:
            return data_url

        img.thumbnail((max_dimension, max_dimension), Image.LANCZOS)

        # Re-encode in the same format if possible.
        fmt = img.format or "PNG"
        buf = io.BytesIO()
        img.save(buf, format=fmt)
        buf.seek(0)
        new_b64 = base64.b64encode(buf.read()).decode("ascii")

        # Determine MIME type from header (e.g. "data:image/jpeg;base64").
        mime = "image/png"
        if "image/" in header:
            mime = header.split("image/")[1].split(";")[0]
            mime = f"image/{mime}"

        return f"data:{mime};base64,{new_b64}"
    except Exception:  # noqa: BLE001
        # Any failure → return original unchanged.
        return data_url


def select_inline_images(
    images: list[_ImageInfo],
    *,
    limit: int = 10,
) -> list[_ImageInfo]:
    """Return up to *limit* images prioritised by descending byte size.

    Images with ``byte_size == 0`` (external URLs without known size) are
    included last, sorted by their original order.
    """
    known = sorted(
        (img for img in images if img.byte_size > 0),
        key=lambda img: img.byte_size,
        reverse=True,
    )
    unknown = [img for img in images if img.byte_size == 0]
    return (known + unknown)[:limit]


def build_content_parts(
    html_body: str,
    *,
    selected_images: list[_ImageInfo],
    rendered_text: str,
) -> list[ContentPart]:
    """Build an interleaved list of text/image ContentParts.

    The *rendered_text* (already converted to markdown or simplified HTML) is
    split at each ``<img>`` tag that belongs to *selected_images*.  For every
    selected image the split produces:
    - A text part containing everything up to (and including) the opening
      ``<img …>`` tag.
    - An image part with the data URL (shrunk if needed).
    - Continuation collected into the next text segment.

    Non-selected images remain as ``<img>`` tags in the text stream.

    Args:
        html_body: The original HTML, used only to detect ``<img>`` tag
            positions; the actual text content comes from *rendered_text*.
        selected_images: The images to inline (from :func:`select_inline_images`).
        rendered_text: The already-rendered body text (markdown or simplified
            HTML) in which ``<img>`` tags are preserved as literal text.

    Returns:
        A list of :class:`ContentPart` instances, interleaved text/image.
    """
    # Build a set of src values we will inline.
    inline_srcs: set[str] = {img.src for img in selected_images}
    src_to_info: dict[str, _ImageInfo] = {img.src: img for img in selected_images}

    # Find all <img …> spans in rendered_text so we can split around them.
    img_tag_re = re.compile(r"(<img\b[^>]*>)", re.IGNORECASE)

    parts: list[ContentPart] = []
    last_end = 0

    for m in img_tag_re.finditer(rendered_text):
        tag_str = m.group(1)
        # Extract src from the tag string.
        src_m = re.search(r'\bsrc\s*=\s*"([^"]*)"', tag_str, re.IGNORECASE)
        if src_m is None:
            src_m = re.search(r"\bsrc\s*=\s*'([^']*)'", tag_str, re.IGNORECASE)
        src = src_m.group(1) if src_m else ""

        if src not in inline_srcs:
            # Non-selected image: leave tag in text stream.
            continue

        # Text segment up to (and including) the opening <img> tag.
        text_segment = rendered_text[last_end: m.end()]
        if text_segment:
            tok = estimate_text_tokens(text_segment)
            parts.append(ContentPart(type="text", text=text_segment, token_estimate=tok))

        # Image part.
        info = src_to_info[src]
        data_url = info.data_url
        if data_url is None:
            # External URL — we cannot embed it; represent as a text placeholder.
            placeholder = f"[image: {info.alt or info.src}]"
            parts.append(
                ContentPart(
                    type="text",
                    text=placeholder,
                    token_estimate=estimate_text_tokens(placeholder),
                )
            )
        else:
            # Downscale via Pillow if needed.
            shrunk_url = _shrink_image_data_url(data_url)
            w = info.width or 600
            h = info.height or 400
            img_tokens = estimate_image_tokens(w, h)
            parts.append(
                ContentPart(
                    type="image",
                    image_data_url=shrunk_url,
                    token_estimate=img_tokens,
                )
            )

        last_end = m.end()

    # Trailing text segment (everything after the last selected <img>).
    tail = rendered_text[last_end:]
    if tail:
        tok = estimate_text_tokens(tail)
        parts.append(ContentPart(type="text", text=tail, token_estimate=tok))

    # If no images were interleaved, return a single text part.
    if not parts:
        tok = estimate_text_tokens(rendered_text)
        parts.append(ContentPart(type="text", text=rendered_text, token_estimate=tok))

    return parts


# ---------------------------------------------------------------------------
# Inline-image orchestration: source enumeration → resolution → body parts
# ---------------------------------------------------------------------------


class InlineImageSource(BaseModel):
    """An ``<img>`` source the caller may need to fetch bytes for."""

    model_config = ConfigDict(extra="forbid")

    src: str
    kind: Literal["data", "cid", "remote"]
    content_id: str | None = None  # for kind == "cid": the cid (no "cid:" prefix, no <>)


def _classify_img_src(src: str) -> InlineImageSource | None:
    src = (src or "").strip()
    if not src:
        return None
    lowered = src.lower()
    if lowered.startswith("data:"):
        return InlineImageSource(src=src, kind="data")
    if lowered.startswith("cid:"):
        cid = src[4:].strip().strip("<>")
        return InlineImageSource(src=src, kind="cid", content_id=cid)
    if lowered.startswith(("http://", "https://")):
        return InlineImageSource(src=src, kind="remote")
    return None


def list_inline_image_sources(html_body: str) -> list[InlineImageSource]:
    """Enumerate distinct ``<img>`` sources in *html_body*, classified by kind.

    The caller uses this to decide what bytes to fetch (``cid:`` via the driver,
    ``remote`` via an opt-in HTTP fetch); ``data:`` sources carry their own bytes.
    """
    seen: set[str] = set()
    sources: list[InlineImageSource] = []
    for img in _parse_inline_images(html_body):
        classified = _classify_img_src(img.src)
        if classified is None or classified.src in seen:
            continue
        seen.add(classified.src)
        sources.append(classified)
    return sources


def bytes_to_data_url(raw: bytes) -> str | None:
    """Convert image bytes to a ``data:`` URL, detecting the MIME type via Pillow.

    Returns ``None`` when the bytes are not a Pillow-decodable image.
    """
    if not raw:
        return None
    try:
        img = Image.open(io.BytesIO(raw))
        fmt = (img.format or "PNG").lower()
    except Exception:  # noqa: BLE001 - non-image bytes
        return None
    mime = f"image/{'jpeg' if fmt in {'jpg', 'jpeg'} else fmt}"
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _image_dims_and_size(data_url: str) -> tuple[int, int, int]:
    """Return ``(width, height, byte_size)`` for a data-URL image (0s on failure)."""
    try:
        comma_idx = data_url.find(",")
        raw = base64.b64decode(data_url[comma_idx + 1:])
        img = Image.open(io.BytesIO(raw))
        return img.width, img.height, len(raw)
    except Exception:  # noqa: BLE001
        return 0, 0, 0


def to_markdown_keeping_images(html_body: str) -> str:
    """Convert HTML to Markdown while preserving ``<img>`` tags as literal text.

    ``to_markdown`` would rewrite ``<img>`` to ``![alt](url)``; here the tags are
    swapped for sentinels, the rest is markdownified, then the original ``<img>``
    tags are restored so :func:`build_content_parts` can split on them.
    """
    soup = _parse_html(html_body)
    _remove_hidden_elements(soup)
    placeholders: dict[str, str] = {}
    for index, img in enumerate(soup.find_all("img")):
        if not isinstance(img, Tag):
            continue
        # Plain-ASCII sentinel: control chars (e.g. \x00) get stripped by
        # markdownify, which would break the restore below.
        token = f"IMGSENTINELxx{index}xxIMGSENTINEL"
        placeholders[token] = str(img)
        img.replace_with(soup.new_string(token))
    md = to_markdown(str(soup))
    for token, tag in placeholders.items():
        md = md.replace(token, tag)
    return md


def _slice_text_preserving_tags(text: str, budget: int) -> tuple[str, bool]:
    """Slice *text* to *budget* chars without cutting inside an ``<img>`` tag."""
    if len(text) <= budget:
        return text, False
    cut = budget
    last_open = text.rfind("<", 0, cut)
    last_close = text.rfind(">", 0, cut)
    if last_open > last_close:  # budget landed inside a tag — back up to its start
        cut = last_open
    return text[:cut], True


def build_email_body_parts(
    html_body: str | None,
    text_body: str | None,
    *,
    resolved_bytes: dict[str, bytes] | None = None,
    limit: int = 10,
    char_budget: int = DEFAULT_CHAR_BUDGET,
) -> list[ContentPart]:
    """Build the multimodal body of an email turn as interleaved ContentParts.

    Inline images are interspersed at their ``<img>`` positions per
    email-representation-design §3.3. *resolved_bytes* maps an ``<img>`` ``src``
    to fetched bytes (``cid:`` via driver, opt-in ``remote``); ``data:`` images
    carry their own bytes. Up to *limit* images (largest first) are inlined; the
    rest stay as ``<img>`` tags. Text is sliced to *char_budget* with a notice.
    """
    resolved_bytes = resolved_bytes or {}

    # Plain-text body (no HTML): a single text part, budget-sliced.
    if not html_body:
        rendered = render_body(None, text_body, format="markdown", char_budget=char_budget)
        text = rendered.content
        if rendered.truncation_notice:
            text = f"{text}\n{rendered.truncation_notice}"
        if not text:
            return []
        return [ContentPart(type="text", text=text, token_estimate=estimate_text_tokens(text))]

    # Resolve every parsed image to a data URL where possible.
    images = _parse_inline_images(html_body)
    resolved_images: list[_ImageInfo] = []
    for img in images:
        data_url = img.data_url
        if data_url is None and img.src in resolved_bytes:
            data_url = bytes_to_data_url(resolved_bytes[img.src])
        if data_url is not None:
            data_url = _shrink_image_data_url(data_url)
            width, height, byte_size = _image_dims_and_size(data_url)
            resolved_images.append(
                img.model_copy(
                    update={
                        "data_url": data_url,
                        "byte_size": byte_size or img.byte_size,
                        "width": width or img.width,
                        "height": height or img.height,
                    }
                )
            )
        else:
            resolved_images.append(img)

    # Select which images to inline (largest first), keeping only resolved ones.
    selected = [img for img in select_inline_images(resolved_images, limit=limit) if img.data_url]

    rendered_text = to_markdown_keeping_images(html_body)
    sliced_text, truncated = _slice_text_preserving_tags(rendered_text, char_budget)

    parts = build_content_parts(html_body, selected_images=selected, rendered_text=sliced_text)
    if truncated:
        notice = f"[body truncated to {char_budget} chars; use message.inspect_body for more]"
        parts.append(ContentPart(type="text", text=notice, token_estimate=estimate_text_tokens(notice)))
    return parts
