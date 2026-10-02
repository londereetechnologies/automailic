"""A tiny document canvas: one layout, two outputs (PDF + PNG page preview).

This is the rendering engine *inside the mock agency tools* (the stand-in for a
Figma/Canva export). It is deliberately dependency-free for the PDF half — the
standard Helvetica fonts, JPEG images, vector shapes — and uses Pillow (already a
product dependency) to rasterize a page preview.

Coordinates are PDF points (1/72 in) measured from the TOP-LEFT of the page; text
``y`` is the baseline. Layout code measures text with the real Helvetica metrics,
so wrapping in the PDF is exact and the PNG preview is a close approximation.
"""

from __future__ import annotations

import io
import zlib
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageDraw, ImageFont

Color = tuple[int, int, int]

LETTER = (612.0, 792.0)

# Adobe Helvetica / Helvetica-Bold advance widths (1/1000 em) for ASCII 32..126.
_HELVETICA = [
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
]
_HELVETICA_BOLD = [
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
    975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
    333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584,
]
# A handful of common non-ASCII characters (cp1252) so wrapping stays honest.
_EXTRA = {"•": 350, "–": 556, "—": 1000, "’": 222, "‘": 222, "“": 333, "”": 333, "…": 1000, "é": 556, "·": 278}

FONTS = {
    "regular": ("F1", "Helvetica", _HELVETICA),
    "bold": ("F2", "Helvetica-Bold", _HELVETICA_BOLD),
    "italic": ("F3", "Helvetica-Oblique", _HELVETICA),
}


def text_width(text: str, font: str = "regular", size: float = 10.0) -> float:
    widths = FONTS[font][2]
    total = 0
    for char in text:
        code = ord(char)
        if 32 <= code <= 126:
            total += widths[code - 32]
        else:
            total += _EXTRA.get(char, 556)
    return total * size / 1000.0


def wrap(text: str, width: float, *, font: str = "regular", size: float = 10.0) -> list[str]:
    """Greedy word wrap using the real font metrics. Honors explicit newlines."""
    lines: list[str] = []
    for paragraph in str(text).split("\n"):
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if text_width(candidate, font, size) <= width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines


@dataclass
class _Page:
    ops: list[tuple[Any, ...]] = field(default_factory=list)
    links: list[tuple[float, float, float, float, str]] = field(default_factory=list)


class Document:
    """Record drawing operations once; emit a PDF and/or PNG previews from them."""

    def __init__(self, *, size: tuple[float, float] = LETTER, title: str = "", author: str = "") -> None:
        self.width, self.height = size
        self.title = title
        self.author = author
        self.pages: list[_Page] = []
        self._images: dict[str, Image.Image] = {}
        self.new_page()

    # ------------------------------------------------------------------ drawing
    @property
    def page(self) -> _Page:
        return self.pages[-1]

    def new_page(self) -> None:
        self.pages.append(_Page())

    def rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        *,
        fill: Color | None = None,
        stroke: Color | None = None,
        line_width: float = 1.0,
        radius: float = 0.0,
    ) -> None:
        self.page.ops.append(("rect", x, y, w, h, fill, stroke, line_width, radius))

    def line(self, x1: float, y1: float, x2: float, y2: float, *, color: Color = (0, 0, 0), width: float = 1.0) -> None:
        self.page.ops.append(("line", x1, y1, x2, y2, color, width))

    def circle(self, cx: float, cy: float, r: float, *, fill: Color) -> None:
        self.page.ops.append(("circle", cx, cy, r, fill))

    def text(
        self,
        x: float,
        y: float,
        text: str,
        *,
        font: str = "regular",
        size: float = 10.0,
        color: Color = (0, 0, 0),
        align: str = "left",
    ) -> None:
        if not text or not text.strip():
            return
        if align != "left":
            width = text_width(text, font, size)
            x = x - width if align == "right" else x - width / 2
        self.page.ops.append(("text", x, y, text, font, size, color))

    def paragraph(
        self,
        x: float,
        y: float,
        text: str,
        *,
        width: float,
        font: str = "regular",
        size: float = 10.0,
        color: Color = (0, 0, 0),
        leading: float | None = None,
        max_lines: int | None = None,
    ) -> float:
        """Draw wrapped text starting at baseline ``y``; return the y below the block."""
        leading = leading or size * 1.35
        lines = wrap(text, width, font=font, size=size)
        if max_lines is not None and len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = lines[-1].rstrip(" .,;") + "…"
        for line in lines:
            self.text(x, y, line, font=font, size=size, color=color)
            y += leading
        return y

    def image(self, x: float, y: float, w: float, h: float, image: Image.Image, *, key: str | None = None) -> None:
        key = key or f"img{len(self._images) + 1}"
        if key not in self._images:
            self._images[key] = image.convert("RGB")
        self.page.ops.append(("image", x, y, w, h, key))

    def link(self, x: float, y: float, w: float, h: float, url: str) -> None:
        self.page.links.append((x, y, w, h, url))

    # -------------------------------------------------------------------- PDF
    def to_pdf(self) -> bytes:
        objects: list[bytes] = []

        def add(body: bytes) -> int:
            objects.append(body)
            return len(objects)

        catalog_id = add(b"")  # placeholder, patched below
        pages_id = add(b"")
        font_ids = {
            key: add(
                f"<< /Type /Font /Subtype /Type1 /BaseFont /{base} /Encoding /WinAnsiEncoding >>".encode()
            )
            for key, (_alias, base, _w) in FONTS.items()
        }
        image_ids: dict[str, int] = {}
        for key, img in self._images.items():
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=86, optimize=True)
            data = buffer.getvalue()
            header = (
                f"<< /Type /XObject /Subtype /Image /Width {img.width} /Height {img.height} "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(data)} >>\nstream\n"
            ).encode()
            image_ids[key] = add(header + data + b"\nendstream")

        font_resources = " ".join(f"/{FONTS[k][0]} {oid} 0 R" for k, oid in font_ids.items())
        page_ids: list[int] = []
        for page in self.pages:
            content = zlib.compress(self._content_stream(page))
            content_id = add(
                f"<< /Length {len(content)} /Filter /FlateDecode >>\nstream\n".encode() + content + b"\nendstream"
            )
            used = sorted({op[5] for op in page.ops if op[0] == "image"})
            xobjects = " ".join(f"/{key} {image_ids[key]} 0 R" for key in used)
            annots = ""
            if page.links:
                annot_ids = []
                for (lx, ly, lw, lh, url) in page.links:
                    x1, y1, x2, y2 = lx, self.height - ly - lh, lx + lw, self.height - ly
                    annot_ids.append(
                        add(
                            (
                                f"<< /Type /Annot /Subtype /Link /Rect [{x1:.2f} {y1:.2f} {x2:.2f} {y2:.2f}] "
                                f"/Border [0 0 0] /A << /S /URI /URI ({_pdf_escape(url)}) >> >>"
                            ).encode("latin-1")
                        )
                    )
                annots = " /Annots [" + " ".join(f"{a} 0 R" for a in annot_ids) + "]"
            resources = f"<< /Font << {font_resources} >>" + (f" /XObject << {xobjects} >>" if xobjects else "") + " >>"
            page_ids.append(
                add(
                    (
                        f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {self.width:.0f} {self.height:.0f}] "
                        f"/Resources {resources} /Contents {content_id} 0 R{annots} >>"
                    ).encode()
                )
            )
        kids = " ".join(f"{pid} 0 R" for pid in page_ids)
        objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()
        objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()
        info_id = add(
            (
                f"<< /Title {_pdf_text_string(self.title)} /Author {_pdf_text_string(self.author)} "
                f"/Producer (Castle & Compass Design Studio) >>"
            ).encode("ascii")
        )

        out = io.BytesIO()
        out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for index, body in enumerate(objects, start=1):
            offsets.append(out.tell())
            out.write(f"{index} 0 obj\n".encode() + body + b"\nendobj\n")
        xref_at = out.tell()
        out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
        for offset in offsets:
            out.write(f"{offset:010d} 00000 n \n".encode())
        out.write(
            f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n"
            f"startxref\n{xref_at}\n%%EOF\n".encode()
        )
        return out.getvalue()

    def _content_stream(self, page: _Page) -> bytes:
        h = self.height
        parts: list[str] = []
        for op in page.ops:
            kind = op[0]
            if kind == "rect":
                _, x, y, w, rh, fill, stroke, lw, radius = op
                path = _rounded_rect_path(x, h - y - rh, w, rh, radius)
                if fill is not None:
                    parts.append(f"{_rgb(fill)} rg")
                if stroke is not None:
                    parts.append(f"{_rgb(stroke)} RG {lw:.2f} w")
                paint = "B" if fill is not None and stroke is not None else ("f" if fill is not None else "S")
                parts.append(f"{path} {paint}")
            elif kind == "line":
                _, x1, y1, x2, y2, color, width = op
                parts.append(f"{_rgb(color)} RG {width:.2f} w {x1:.2f} {h - y1:.2f} m {x2:.2f} {h - y2:.2f} l S")
            elif kind == "circle":
                _, cx, cy, r, fill = op
                parts.append(f"{_rgb(fill)} rg {_circle_path(cx, h - cy, r)} f")
            elif kind == "text":
                _, x, y, text, font, size, color = op
                alias = FONTS[font][0]
                parts.append(
                    f"BT {_rgb(color)} rg /{alias} {size:.2f} Tf 1 0 0 1 {x:.2f} {h - y:.2f} Tm ({_pdf_escape(text)}) Tj ET"
                )
            elif kind == "image":
                _, x, y, w, ih, key = op
                parts.append(f"q {w:.2f} 0 0 {ih:.2f} {x:.2f} {h - y - ih:.2f} cm /{key} Do Q")
        return "\n".join(parts).encode("cp1252", errors="replace")

    # -------------------------------------------------------------------- PNG
    def render_png(self, page_index: int = 0, *, scale: float = 1.0) -> bytes:
        """Rasterize one page to PNG (a preview — the PDF is the real document)."""
        page = self.pages[page_index]
        width, height = int(self.width * scale), int(self.height * scale)
        canvas = Image.new("RGB", (width, height), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)
        s = scale
        for op in page.ops:
            kind = op[0]
            if kind == "rect":
                _, x, y, w, rh, fill, stroke, lw, radius = op
                box = [x * s, y * s, (x + w) * s, (y + rh) * s]
                draw.rounded_rectangle(
                    box,
                    radius=radius * s,
                    fill=fill,
                    outline=stroke,
                    width=max(1, round(lw * s)) if stroke is not None else 0,
                )
            elif kind == "line":
                _, x1, y1, x2, y2, color, lw = op
                draw.line([x1 * s, y1 * s, x2 * s, y2 * s], fill=color, width=max(1, round(lw * s)))
            elif kind == "circle":
                _, cx, cy, r, fill = op
                draw.ellipse([(cx - r) * s, (cy - r) * s, (cx + r) * s, (cy + r) * s], fill=fill)
            elif kind == "text":
                _, x, y, text, font, size, color = op
                position = (round(x * s), round(y * s))
                try:
                    draw.text(position, text, font=_raster_font(font, size * s), fill=color, anchor="ls")
                except OSError:  # some system fonts fail at tiny pixel sizes; preview only
                    draw.text(position, text, font=_fallback_font(size * s), fill=color, anchor="ls")
            elif kind == "image":
                _, x, y, w, ih, key = op
                img = self._images[key].resize((max(1, int(w * s)), max(1, int(ih * s))), Image.LANCZOS)
                canvas.paste(img, (int(x * s), int(y * s)))
        buffer = io.BytesIO()
        canvas.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


def _rgb(color: Color) -> str:
    return " ".join(f"{channel / 255:.3f}" for channel in color)


def _pdf_text_string(text: str) -> str:
    """A PDF text string for metadata: UTF-16BE with a byte-order mark, as a hex string
    (content streams use WinAnsi, but /Info strings are PDFDocEncoding or UTF-16)."""
    return "<FEFF" + text.encode("utf-16-be").hex().upper() + ">"


def _pdf_escape(text: str) -> str:
    safe = text.encode("cp1252", errors="replace").decode("cp1252")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


_K = 0.5523  # Bezier circle constant


def _rounded_rect_path(x: float, y: float, w: float, h: float, r: float) -> str:
    if r <= 0:
        return f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re"
    r = min(r, w / 2, h / 2)
    k = r * _K
    x2, y2 = x + w, y + h
    return (
        f"{x + r:.2f} {y:.2f} m {x2 - r:.2f} {y:.2f} l "
        f"{x2 - r + k:.2f} {y:.2f} {x2:.2f} {y + r - k:.2f} {x2:.2f} {y + r:.2f} c "
        f"{x2:.2f} {y2 - r:.2f} l "
        f"{x2:.2f} {y2 - r + k:.2f} {x2 - r + k:.2f} {y2:.2f} {x2 - r:.2f} {y2:.2f} c "
        f"{x + r:.2f} {y2:.2f} l "
        f"{x + r - k:.2f} {y2:.2f} {x:.2f} {y2 - r + k:.2f} {x:.2f} {y2 - r:.2f} c "
        f"{x:.2f} {y + r:.2f} l "
        f"{x:.2f} {y + r - k:.2f} {x + r - k:.2f} {y:.2f} {x + r:.2f} {y:.2f} c h"
    )


def _circle_path(cx: float, cy: float, r: float) -> str:
    k = r * _K
    return (
        f"{cx + r:.2f} {cy:.2f} m "
        f"{cx + r:.2f} {cy + k:.2f} {cx + k:.2f} {cy + r:.2f} {cx:.2f} {cy + r:.2f} c "
        f"{cx - k:.2f} {cy + r:.2f} {cx - r:.2f} {cy + k:.2f} {cx - r:.2f} {cy:.2f} c "
        f"{cx - r:.2f} {cy - k:.2f} {cx - k:.2f} {cy - r:.2f} {cx:.2f} {cy - r:.2f} c "
        f"{cx + k:.2f} {cy - r:.2f} {cx + r:.2f} {cy - k:.2f} {cx + r:.2f} {cy:.2f} c h"
    )


# Arial first: metrically compatible with Helvetica (what the PDF uses) and, unlike
# macOS Helvetica.ttc, renders at the tiny pixel sizes a scaled preview needs.
_FONT_CANDIDATES = {
    "regular": [
        ("/System/Library/Fonts/Supplemental/Arial.ttf", 0),
        ("/Library/Fonts/Arial.ttf", 0),
        ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0),
    ],
    "bold": [
        ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 0),
        ("/Library/Fonts/Arial Bold.ttf", 0),
        ("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
    ],
    "italic": [
        ("/System/Library/Fonts/Supplemental/Arial Italic.ttf", 0),
        ("/Library/Fonts/Arial Italic.ttf", 0),
        ("/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf", 0),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf", 0),
    ],
}
_font_cache: dict[tuple[str, int], Any] = {}


def _fallback_font(size: float) -> Any:
    try:
        return ImageFont.load_default(size=max(1, round(size)))
    except TypeError:  # pragma: no cover - very old Pillow
        return ImageFont.load_default()


def _raster_font(font: str, size: float) -> Any:
    key = (font, max(1, round(size)))
    if key in _font_cache:
        return _font_cache[key]
    loaded: Any = None
    for path, index in _FONT_CANDIDATES.get(font, []):
        try:
            loaded = ImageFont.truetype(path, key[1], index=index)
            break
        except OSError:
            continue
    if loaded is None:
        try:
            loaded = ImageFont.load_default(size=key[1])
        except TypeError:  # pragma: no cover - very old Pillow
            loaded = ImageFont.load_default()
    _font_cache[key] = loaded
    return loaded
