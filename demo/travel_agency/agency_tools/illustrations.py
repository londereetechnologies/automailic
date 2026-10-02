"""Procedural illustrations for the mock agency's brand/asset library.

The demo can't ship real resort photography, so the design tool and the cloud
drive use these flat, deterministic illustrations instead (sky gradient + glow +
silhouettes). Every scene is keyed by name so the same asset renders identically
in the quote PDF, the resort spotlight brochures, and the previews.
"""

from __future__ import annotations

import math
import random
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter

Color = tuple[int, int, int]

NAVY: Color = (21, 34, 66)
GOLD: Color = (201, 162, 74)


def _gradient(width: int, height: int, top: Color, bottom: Color) -> Image.Image:
    img = Image.new("RGB", (width, height), top)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / max(1, height - 1)
        draw.line([(0, y), (width, y)], fill=tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)))
    return img


def _glow(img: Image.Image, center: tuple[int, int], radius: int, color: Color, strength: int = 3) -> None:
    layer = Image.new("RGB", img.size, (0, 0, 0))
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).ellipse(
        [center[0] - radius * strength, center[1] - radius * strength, center[0] + radius * strength, center[1] + radius * strength],
        fill=120,
    )
    mask = mask.filter(ImageFilter.GaussianBlur(radius * 1.4))
    layer.paste(color, (0, 0, *img.size))
    img.paste(layer, (0, 0), mask)
    ImageDraw.Draw(img).ellipse(
        [center[0] - radius, center[1] - radius, center[0] + radius, center[1] + radius], fill=color
    )


def _stars(draw: ImageDraw.ImageDraw, width: int, height: int, count: int, seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(count):
        x, y = rng.randrange(width), rng.randrange(height)
        r = rng.choice([1, 1, 1, 2])
        shade = rng.randrange(190, 255)
        draw.ellipse([x - r, y - r, x + r, y + r], fill=(shade, shade, min(255, shade + 20)))


def _firework(draw: ImageDraw.ImageDraw, cx: int, cy: int, radius: int, color: Color, rays: int = 22) -> None:
    for i in range(rays):
        angle = 2 * math.pi * i / rays
        inner = radius * 0.25
        x1, y1 = cx + math.cos(angle) * inner, cy + math.sin(angle) * inner
        x2, y2 = cx + math.cos(angle) * radius, cy + math.sin(angle) * radius
        draw.line([(x1, y1), (x2, y2)], fill=color, width=3)
        draw.ellipse([x2 - 4, y2 - 4, x2 + 4, y2 + 4], fill=color)


def _castle(draw: ImageDraw.ImageDraw, cx: int, base: int, scale: float, color: Color) -> None:
    def tower(x: float, width: float, height: float, spire: float) -> None:
        draw.rectangle([x - width / 2, base - height, x + width / 2, base], fill=color)
        draw.polygon([(x - width / 2 - 4 * scale, base - height), (x + width / 2 + 4 * scale, base - height), (x, base - height - spire)], fill=color)

    draw.rectangle([cx - 150 * scale, base - 90 * scale, cx + 150 * scale, base], fill=color)
    for offset in range(-150, 151, 20):  # crenellations
        draw.rectangle([cx + offset * scale, base - 100 * scale, cx + (offset + 10) * scale, base - 90 * scale], fill=color)
    tower(cx, 70 * scale, 210 * scale, 120 * scale)
    tower(cx - 70 * scale, 36 * scale, 160 * scale, 80 * scale)
    tower(cx + 70 * scale, 36 * scale, 160 * scale, 80 * scale)
    tower(cx - 130 * scale, 30 * scale, 125 * scale, 60 * scale)
    tower(cx + 130 * scale, 30 * scale, 125 * scale, 60 * scale)
    tower(cx - 32 * scale, 22 * scale, 185 * scale, 70 * scale)
    tower(cx + 32 * scale, 22 * scale, 185 * scale, 70 * scale)


def _palm(draw: ImageDraw.ImageDraw, x: int, base: int, height: int, color: Color, lean: float = 0.25) -> None:
    points = []
    for i in range(21):
        t = i / 20
        points.append((x + lean * height * t * t, base - height * t))
    for i in range(len(points) - 1):
        width = int(12 - 7 * (i / len(points)))
        draw.line([points[i], points[i + 1]], fill=color, width=max(3, width))
    top = points[-1]
    for angle in (-160, -130, -100, -70, -40, -15, 15):
        rad = math.radians(angle)
        length = height * 0.42
        tip = (top[0] + math.cos(rad) * length, top[1] + math.sin(rad) * length * 0.55 + length * 0.25)
        mid = (top[0] + math.cos(rad) * length * 0.5, top[1] + math.sin(rad) * length * 0.4)
        draw.polygon([top, mid, tip, (mid[0], mid[1] + 9)], fill=color)


def _acacia(draw: ImageDraw.ImageDraw, x: int, base: int, scale: float, color: Color) -> None:
    draw.polygon([(x - 6 * scale, base), (x + 6 * scale, base), (x + 3 * scale, base - 120 * scale), (x - 3 * scale, base - 120 * scale)], fill=color)
    draw.line([(x, base - 90 * scale), (x - 55 * scale, base - 150 * scale)], fill=color, width=int(7 * scale))
    draw.line([(x, base - 100 * scale), (x + 60 * scale, base - 155 * scale)], fill=color, width=int(7 * scale))
    draw.ellipse([x - 150 * scale, base - 190 * scale, x + 150 * scale, base - 140 * scale], fill=color)


def _giraffe(draw: ImageDraw.ImageDraw, x: int, base: int, scale: float, color: Color) -> None:
    body = [x - 40 * scale, base - 95 * scale, x + 40 * scale, base - 60 * scale]
    draw.ellipse(body, fill=color)
    for lx in (-32, -18, 18, 32):
        draw.line([(x + lx * scale, base - 70 * scale), (x + lx * scale, base)], fill=color, width=int(6 * scale))
    draw.line([(x + 30 * scale, base - 85 * scale), (x + 62 * scale, base - 190 * scale)], fill=color, width=int(12 * scale))
    draw.ellipse([x + 52 * scale, base - 205 * scale, x + 84 * scale, base - 185 * scale], fill=color)


def _row_of_buildings(draw: ImageDraw.ImageDraw, width: int, base: int, colors: list[Color], roof: Color, seed: int) -> None:
    rng = random.Random(seed)
    x = -20
    while x < width:
        w = rng.randrange(90, 150)
        h = rng.randrange(80, 140)
        color = colors[rng.randrange(len(colors))]
        draw.rectangle([x, base - h, x + w, base], fill=color)
        draw.polygon([(x - 8, base - h), (x + w + 8, base - h), (x + w / 2, base - h - 45)], fill=roof)
        for wy in range(base - h + 22, base - 20, 34):
            for wx in range(x + 16, x + w - 20, 30):
                draw.rectangle([wx, wy, wx + 14, wy + 18], fill=(255, 250, 235))
        x += w + rng.randrange(6, 20)


def _water(draw: ImageDraw.ImageDraw, width: int, top: int, height: int, color: Color, seed: int) -> None:
    draw.rectangle([0, top, width, top + height], fill=color)
    rng = random.Random(seed)
    light = tuple(min(255, c + 40) for c in color)
    for _ in range(60):
        y = rng.randrange(top + 6, top + height)
        x = rng.randrange(width)
        length = rng.randrange(20, 70)
        draw.line([(x, y), (x + length, y)], fill=light, width=2)


@lru_cache(maxsize=32)
def scene(name: str, width: int = 1200, height: int = 700) -> Image.Image:
    """Return a named illustration (cached; callers must not mutate it)."""
    builder = _SCENES.get(name, _SCENES["castle_sunset"])
    return builder(width, height)


def _castle_sunset(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (44, 30, 96), (247, 150, 94))
    draw = ImageDraw.Draw(img)
    _stars(draw, w, h // 3, 80, 7)
    _glow(img, (int(w * 0.72), int(h * 0.62)), 48, (255, 214, 140))
    draw = ImageDraw.Draw(img)
    _firework(draw, int(w * 0.22), int(h * 0.22), 70, (255, 214, 120))
    _firework(draw, int(w * 0.8), int(h * 0.18), 55, (255, 150, 200))
    _castle(draw, w // 2, int(h * 0.8), 1.25, (38, 26, 70))
    _water(draw, w, int(h * 0.8), h - int(h * 0.8), (58, 44, 110), 3)
    return img


def _fireworks_night(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (10, 14, 40), (50, 34, 96))
    draw = ImageDraw.Draw(img)
    _stars(draw, w, h, 160, 11)
    for (fx, fy, r, color) in [(0.2, 0.25, 90, (255, 200, 90)), (0.5, 0.15, 70, (140, 220, 255)), (0.78, 0.28, 100, (255, 120, 180)), (0.36, 0.4, 55, (190, 255, 160))]:
        _firework(draw, int(w * fx), int(h * fy), r, color, rays=28)
    _castle(draw, w // 2, int(h * 0.92), 1.0, (8, 10, 28))
    return img


def _lagoon_palms(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (64, 162, 196), (255, 196, 150))
    _glow(img, (int(w * 0.3), int(h * 0.58)), 44, (255, 236, 180))
    draw = ImageDraw.Draw(img)
    _water(draw, w, int(h * 0.62), int(h * 0.18), (30, 120, 160), 5)
    draw.rectangle([0, int(h * 0.8), w, h], fill=(238, 214, 170))
    longhouse = (60, 44, 36)
    draw.polygon([(w * 0.52, h * 0.62), (w * 0.94, h * 0.62), (w * 0.73, h * 0.36)], fill=longhouse)
    draw.rectangle([w * 0.56, h * 0.62, w * 0.9, h * 0.8], fill=(84, 60, 44))
    for x, height, lean in [(int(w * 0.08), 380, 0.3), (int(w * 0.18), 300, -0.2), (int(w * 0.46), 340, 0.15), (int(w * 0.97), 320, -0.35)]:
        _palm(draw, x, h, height, (28, 46, 40), lean)
    return img


def _pastel_island(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (120, 196, 236), (224, 244, 250))
    draw = ImageDraw.Draw(img)
    _row_of_buildings(draw, w, int(h * 0.68), [(250, 206, 120), (240, 150, 140), (150, 210, 200), (180, 200, 245)], (196, 72, 60), 4)
    _water(draw, w, int(h * 0.68), h - int(h * 0.68), (48, 150, 190), 9)
    _palm(draw, int(w * 0.12), int(h * 0.72), 330, (30, 70, 50), 0.25)
    _palm(draw, int(w * 0.9), int(h * 0.72), 300, (30, 70, 50), -0.3)
    return img


def _retro_pop(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (255, 214, 102), (255, 140, 120))
    draw = ImageDraw.Draw(img)
    for i, color in enumerate([(62, 180, 190), (240, 90, 120), (90, 110, 220), (255, 255, 255)]):
        cx = int(w * (0.18 + 0.22 * i))
        cy = int(h * (0.45 + 0.08 * (i % 2)))
        r = 110 - 12 * i
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=color)
        draw.ellipse([cx - r // 3, cy - r // 3, cx + r // 3, cy + r // 3], fill=(255, 240, 200))
    draw.rectangle([0, int(h * 0.8), w, h], fill=(80, 60, 140))
    for x in range(0, w, 60):
        draw.rectangle([x, int(h * 0.8), x + 30, h], fill=(110, 90, 170))
    return img


def _victorian(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (250, 190, 170), (255, 236, 210))
    draw = ImageDraw.Draw(img)
    base = int(h * 0.7)
    draw.rectangle([w * 0.12, base - 190, w * 0.88, base], fill=(252, 250, 246))
    for gx in (0.18, 0.34, 0.5, 0.66, 0.82):
        draw.polygon([(w * gx - 80, base - 190), (w * gx + 80, base - 190), (w * gx, base - 290)], fill=(186, 58, 54))
    for wy in range(base - 160, base - 20, 46):
        for wx in range(int(w * 0.15), int(w * 0.85), 44):
            draw.rectangle([wx, wy, wx + 20, wy + 28], fill=(120, 150, 190))
    _water(draw, w, base, h - base, (70, 140, 190), 12)
    return img


def _savanna(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (240, 120, 60), (255, 206, 120))
    _glow(img, (int(w * 0.5), int(h * 0.66)), 70, (255, 232, 170))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, int(h * 0.74), w, h], fill=(70, 36, 20))
    _acacia(draw, int(w * 0.2), int(h * 0.76), 1.3, (60, 28, 16))
    _giraffe(draw, int(w * 0.66), int(h * 0.76), 1.25, (60, 28, 16))
    _giraffe(draw, int(w * 0.8), int(h * 0.77), 0.95, (60, 28, 16))
    draw.polygon([(w * 0.36, h * 0.74), (w * 0.56, h * 0.74), (w * 0.46, h * 0.58)], fill=(60, 28, 16))
    return img


def _hacienda(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (92, 70, 150), (250, 170, 120))
    draw = ImageDraw.Draw(img)
    base = int(h * 0.7)
    draw.rectangle([w * 0.1, base - 110, w * 0.9, base], fill=(214, 128, 86))
    draw.rectangle([w * 0.44, base - 300, w * 0.56, base], fill=(226, 146, 100))
    draw.polygon([(w * 0.42, base - 300), (w * 0.58, base - 300), (w * 0.5, base - 350)], fill=(170, 70, 50))
    for wx in range(int(w * 0.13), int(w * 0.88), 52):
        draw.arc([wx, base - 80, wx + 34, base - 20], 180, 360, fill=(120, 60, 40), width=5)
    _water(draw, w, base, h - base, (60, 90, 150), 15)
    _palm(draw, int(w * 0.06), base + 10, 280, (40, 30, 60), 0.2)
    return img


def _boardwalk(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (140, 200, 240), (236, 246, 252))
    draw = ImageDraw.Draw(img)
    base = int(h * 0.68)
    _row_of_buildings(draw, w, base, [(170, 208, 236), (250, 250, 250), (200, 226, 244)], (70, 110, 160), 21)
    draw.rectangle([w * 0.82, base - 250, w * 0.86, base], fill=(250, 250, 250))
    draw.rectangle([w * 0.82, base - 200, w * 0.86, base - 180], fill=(200, 60, 60))
    _water(draw, w, base, h - base, (40, 120, 180), 18)
    return img


def _riverside(w: int, h: int) -> Image.Image:
    img = _gradient(w, h, (130, 180, 210), (240, 226, 200))
    draw = ImageDraw.Draw(img)
    base = int(h * 0.66)
    draw.rectangle([w * 0.2, base - 160, w * 0.8, base], fill=(250, 246, 236))
    for cx in range(int(w * 0.24), int(w * 0.78), 60):
        draw.rectangle([cx, base - 150, cx + 10, base], fill=(230, 222, 206))
    draw.polygon([(w * 0.17, base - 160), (w * 0.83, base - 160), (w * 0.5, base - 230)], fill=(90, 110, 90))
    _water(draw, w, base, h - base, (90, 130, 110), 22)
    _palm(draw, int(w * 0.1), base + 20, 260, (40, 70, 50), 0.15)
    return img


_SCENES = {
    "castle_sunset": _castle_sunset,
    "fireworks_night": _fireworks_night,
    "lagoon_palms": _lagoon_palms,
    "pastel_island": _pastel_island,
    "retro_pop": _retro_pop,
    "victorian": _victorian,
    "savanna": _savanna,
    "hacienda": _hacienda,
    "boardwalk": _boardwalk,
    "riverside": _riverside,
}


@lru_cache(maxsize=4)
def logo(size: int = 256) -> Image.Image:
    """The agency monogram: a gold compass rose inside a navy roundel."""
    img = Image.new("RGB", (size, size), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    c = size / 2
    draw.ellipse([4, 4, size - 4, size - 4], fill=NAVY)
    draw.ellipse([size * 0.1, size * 0.1, size * 0.9, size * 0.9], outline=GOLD, width=max(2, size // 64))
    for angle, length in [(0, 0.38), (90, 0.38), (180, 0.38), (270, 0.38), (45, 0.22), (135, 0.22), (225, 0.22), (315, 0.22)]:
        rad = math.radians(angle - 90)
        tip = (c + math.cos(rad) * size * length, c + math.sin(rad) * size * length)
        left = (c + math.cos(rad + 1.57) * size * 0.05, c + math.sin(rad + 1.57) * size * 0.05)
        right = (c + math.cos(rad - 1.57) * size * 0.05, c + math.sin(rad - 1.57) * size * 0.05)
        draw.polygon([tip, left, (c, c), right], fill=GOLD if length > 0.3 else (236, 214, 160))
    draw.ellipse([c - size * 0.05, c - size * 0.05, c + size * 0.05, c + size * 0.05], fill=(255, 255, 255))
    return img
