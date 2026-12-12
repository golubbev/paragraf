"""Liquid-glass drawing engine.

Everything the bot draws (schedule card, info cards) is composed from the primitives here:
SF Pro text, a graphite background with light sweeps, frosted-glass panels with a lit rim,
and SF-Symbols-like line icons. Only Pillow is needed.

All public coordinates are *logical* pixels. A scene is drawn at ``S`` times that size and
scaled down at the end, which gives smooth edges without any per-shape anti-aliasing code.
"""

from __future__ import annotations

import math
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from app.core.settings import ROOT


ASSETS = ROOT / "assets"
FONT_DIR = ASSETS / "fonts"
LOGO = ASSETS / "brand" / "logo.png"

S = 2    # scene supersampling
MS = 2   # extra supersampling for shape masks

WHITE = (247, 248, 251)
TEXT = (244, 246, 250)
TEXT_2 = (214, 219, 228)
MUTED = (150, 157, 170)
WARM = (255, 229, 196)
RED = (255, 112, 112)
AMBER = (255, 190, 98)


# ----------------------------------------------------------------------------- fonts

# SF Pro ships in two weights in assets/fonts (Regular, Medium). Heavier weights are made from
# Medium with a hair of outline, which keeps the SF Pro letterforms instead of falling back to
# a different typeface.
_FILES = {
    "regular": ("SFPro-Regular.otf", "SFPro-Regular.ttf", "SF-Pro-Text-Regular.otf",
                "sf-pro-text-regular-opentype-1_ufonts.com.otf", "Inter-Regular.ttf"),
    "medium": ("SFPro-Medium.otf", "SFPro-Medium.ttf", "SF-Pro-Text-Medium.otf", "font.ttf",
               "Inter-Medium.ttf", "Inter-Regular.ttf"),
}
_SYSTEM = (
    "C:/Windows/Fonts/segoeui.ttf",
    "/System/Library/Fonts/SFNS.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
# weight -> (file family, outline as a fraction of the font size)
WEIGHTS = {
    "regular": ("regular", 0.0),
    "medium": ("medium", 0.0),
    "semibold": ("medium", 0.0075),
    "bold": ("medium", 0.0155),
}


@lru_cache(maxsize=4)
def _font_path(kind):
    for name in _FILES[kind]:
        path = FONT_DIR / name
        if path.is_file():
            return str(path)
    for name in _SYSTEM:
        if Path(name).is_file():
            return name
    return None


@lru_cache(maxsize=256)
def font(weight, size):
    """Font for a logical ``size`` (already multiplied by the scene scale)."""
    path = _font_path(WEIGHTS[weight][0])
    if path:
        return ImageFont.truetype(path, size=size * S)
    return ImageFont.load_default(size=size * S)


def text_width(text, weight, size):
    """Logical width of ``text``."""
    return font(weight, size).getlength(text) / S + 2 * WEIGHTS[weight][1] * size


def fit_text(text, weight, size, max_width, minimum=None):
    """Shrink the font until the text fits; ellipsise only at the minimum size."""
    minimum = minimum or max(12, round(size * 0.68))
    current = size
    while current > minimum and text_width(text, weight, current) > max_width:
        current -= 1
    if text_width(text, weight, current) > max_width:
        while len(text) > 1 and text_width(text.rstrip() + "…", weight, current) > max_width:
            text = text[:-1]
        text = text.rstrip() + "…"
    return text, current


def wrap_text(text, weight, size, max_width, max_lines=2):
    """Greedy word wrap. Returns (lines, truncated)."""
    words = text.split()
    if not words:
        return [""], False
    lines = [words[0]]
    for word in words[1:]:
        trial = f"{lines[-1]} {word}"
        if text_width(trial, weight, size) <= max_width:
            lines[-1] = trial
        else:
            lines.append(word)
    if len(lines) <= max_lines:
        return lines, False
    kept = lines[:max_lines]
    tail = " ".join(lines[max_lines - 1:])
    while tail and text_width(tail + "…", weight, size) > max_width:
        tail = tail[:-1]
    kept[-1] = tail.rstrip() + "…"
    return kept, True


# ----------------------------------------------------------------------------- masks & light

def _shape(size, box, radius, ss=MS):
    """Anti-aliased rounded-rectangle mask. Everything in scene pixels."""
    width, height = size
    big = Image.new("L", (width * ss, height * ss), 0)
    ImageDraw.Draw(big).rounded_rectangle([v * ss for v in box], radius=max(0, radius * ss), fill=255)
    return big.resize((width, height), Image.Resampling.BOX) if ss > 1 else big


@lru_cache(maxsize=1)
def _disc():
    """Radial falloff table: 255 at the centre, 0 at the inscribed circle."""
    source = Image.radial_gradient("L")
    return source.point(lambda v: max(0, 255 - round(v * 255 / 181)))


def spot(size, cx, cy, rx, ry, power=2.0):
    """Soft elliptical light mask (255 in the middle, 0 at the edge)."""
    rx, ry = max(2, int(rx)), max(2, int(ry))
    tile = _disc().resize((rx * 2, ry * 2), Image.Resampling.BILINEAR)
    if power != 1.0:
        tile = tile.point(lambda v: round(255 * (v / 255) ** power))
    out = Image.new("L", size, 0)
    out.paste(tile, (int(cx - rx), int(cy - ry)))
    return out


def ramp(size, top, bottom, y0=0.0, y1=None):
    """Vertical ``L`` gradient from value ``top`` (at y0) to ``bottom`` (at y1), 0..255."""
    width, height = size
    y1 = height if y1 is None else y1
    span = max(1.0, y1 - y0)
    column = Image.new("L", (1, height))
    column.putdata([round(top + (bottom - top) * min(1.0, max(0.0, (y - y0) / span))) for y in range(height)])
    return column.resize((width, height), Image.Resampling.NEAREST)


def scale(mask, factor):
    factor = max(0.0, min(1.0, factor))
    return mask.point(lambda v: round(v * factor))


def _gradient_swatch(size, top, bottom):
    """RGB image with a vertical gradient between two colours."""
    mask = ramp(size, 0, 255)
    return Image.composite(Image.new("RGB", size, bottom), Image.new("RGB", size, top), mask)


# ----------------------------------------------------------------------------- background

@lru_cache(maxsize=6)
def background(width, height):
    """Graphite canvas with soft haze and thin light sweeps (scene resolution)."""
    w, h = width * S, height * S
    # Smooth base at low resolution, scaled up: cheap and band-free once the grain is added.
    lw, lh = max(2, w // 8), max(2, h // 8)
    base = Image.new("RGB", (lw, lh), (10, 11, 14))
    layers = (
        ((68, 72, 80), (0.02, -0.02), (0.75, 0.62), 0.55, 2.0),     # haze, top-left
        ((92, 94, 100), (0.98, 0.34), (0.55, 0.50), 0.26, 2.0),     # mist on the right
        ((52, 55, 62), (0.12, 1.02), (0.70, 0.45), 0.34, 2.0),      # bottom-left
        ((96, 92, 88), (0.96, 1.0), (0.55, 0.40), 0.30, 2.0),       # bottom-right
        ((130, 120, 108), (0.90, -0.04), (0.42, 0.34), 0.34, 2.0),  # warm light, top-right
    )
    for colour, (cx, cy), (rx, ry), alpha, power in layers:
        light = scale(spot((lw, lh), cx * lw, cy * lh, rx * lw, ry * lh, power), alpha)
        base.paste(colour, mask=light)
    image = base.resize((w, h), Image.Resampling.BICUBIC)

    streaks = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(streaks)
    draw.line((w * 0.50, -h * 0.20, w * 1.10, h * 0.36), fill=(255, 255, 255, 14), width=max(60, w // 9))
    draw.line((-w * 0.08, h * 0.82, w * 0.46, h * 1.10), fill=(255, 255, 255, 11), width=max(44, w // 13))
    streaks = streaks.filter(ImageFilter.GaussianBlur(max(20, w // 30)))
    image.paste(streaks.convert("RGB"), mask=streaks.getchannel("A"))

    # Thin luminous arcs, like the edges of glass plates catching light.
    for centre, radius, where, colour, alpha in (
        ((1.05, -1.00), 1012 / 1280, (0.93, 0.00, 0.34, 0.30), (255, 240, 220), 235),
        ((1.15, 2.10), 1190 / 1280, (0.93, 0.98, 0.30, 0.20), (255, 248, 238), 170),
        ((-0.95, 2.35), 1560 / 1280, (0.03, 1.00, 0.34, 0.24), (230, 238, 255), 80),
    ):
        arc = Image.new("L", (w, h), 0)
        cx, cy, r = centre[0] * w, centre[1] * h, radius * w
        ImageDraw.Draw(arc).ellipse((cx - r, cy - r, cx + r, cy + r), outline=255, width=max(2, round(w / 900)))
        fade = spot((w, h), where[0] * w, where[1] * h, where[2] * w, where[3] * h, 1.4)
        line = ImageChops.multiply(arc, fade)
        glow = line.filter(ImageFilter.GaussianBlur(max(6, w // 160)))
        image.paste(colour, mask=scale(glow, 0.55 * alpha / 255))
        image.paste(colour, mask=scale(line, alpha / 255))
    return image


# ----------------------------------------------------------------------------- icons

def _arc(cx, cy, rx, ry, a0, a1, steps=18):
    return [(cx + rx * math.cos(math.radians(a0 + (a1 - a0) * i / steps)),
             cy + ry * math.sin(math.radians(a0 + (a1 - a0) * i / steps))) for i in range(steps + 1)]


def _bez(p0, p1, p2, p3, steps=16):
    out = []
    for i in range(steps + 1):
        t = i / steps
        u = 1 - t
        out.append((u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0],
                    u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1]))
    return out


def _page(mirror=False):
    pts = [(2.2, 3.4), (8, 3.4)] + _arc(8, 7.2, 3.8, 3.8, -90, 0)[1:] + [(11.8, 20.6)]
    pts += _arc(8.9, 20.6, 2.9, 2.9, 0, -90)[1:] + [(2.2, 17.7)]
    return [(24 - x, y) for x, y in pts] if mirror else pts


# primitives: ("l", x1, y1, x2, y2) | ("p", pts) open | ("pc", pts) closed | ("rr", x0, y0, x1, y1, r)
#             ("c", cx, cy, r) | ("d", cx, cy, r) filled dot | ("e", cx, cy, rx, ry, a0, a1)
ICONS = {
    "calendar": [("rr", 3.4, 5, 20.6, 20.8, 3.8), ("l", 3.4, 10.3, 20.6, 10.3), ("l", 8.2, 2.6, 8.2, 6.6),
                 ("l", 15.8, 2.6, 15.8, 6.6)],
    "book": [("pc", _page()), ("pc", _page(True))],
    "laptop": [("p", [(20, 15.8), (20, 7.2)] + _arc(18, 7.2, 2, 2, 0, -90)[1:] + [(6, 5.2)]
                + _arc(6, 7.2, 2, 2, -90, -180)[1:] + [(4, 15.8)]),
               ("pc", [(4, 15.8), (20, 15.8), (21.5, 18.7), (21, 19.8), (3, 19.8), (2.5, 18.7)])],
    "runner": [("c", 15.6, 4.3, 1.9),
               ("p", [(13.4, 8.4), (10.3, 13.4)]),
               ("p", [(13.3, 8.6), (17.2, 10.6), (19.6, 9.4)]),
               ("p", [(12.6, 9.5), (8.6, 9.8), (6.2, 12.8)]),
               ("p", [(10.3, 13.4), (14.2, 15.9), (12.6, 20.8)]),
               ("p", [(10.3, 13.4), (7.6, 17.4), (4.2, 18.4)])],
    "scales": [("l", 12, 3.2, 12, 20.4), ("l", 7.6, 20.6, 16.4, 20.6),
               ("p", [(3, 7), (5.2, 7)] + _bez((5.2, 7), (8, 6.8), (10, 5.8), (12, 5)) [1:]
                + _bez((12, 5), (14, 5.8), (16, 6.8), (18.8, 7))[1:] + [(21, 7)]),
               ("p", [(2.4, 15.6), (5, 8.6), (7.6, 15.6)] + _arc(5, 15.6, 2.6, 1.5, 0, 180)[1:]),
               ("p", [(16.4, 15.6), (19, 8.6), (21.6, 15.6)] + _arc(19, 15.6, 2.6, 1.5, 0, 180)[1:])],
    "landmark": [("pc", [(12, 2.8), (20.6, 7.8), (3.4, 7.8)]), ("l", 6.6, 11.2, 6.6, 17.4),
                 ("l", 10.2, 11.2, 10.2, 17.4), ("l", 13.8, 11.2, 13.8, 17.4), ("l", 17.4, 11.2, 17.4, 17.4),
                 ("l", 3.4, 20.8, 20.6, 20.8)],
    "globe": [("c", 12, 12, 9.2), ("e", 12, 12, 4.2, 9.2, 0, 360), ("l", 2.8, 12, 21.2, 12)],
    "calculator": [("rr", 5, 2.8, 19, 21.2, 2.8), ("rr", 8.2, 6, 15.8, 9.6, 1), ("d", 9, 13.6, 0.95),
                   ("d", 12, 13.6, 0.95), ("d", 15, 13.6, 0.95), ("d", 9, 17.4, 0.95), ("d", 12, 17.4, 0.95),
                   ("d", 15, 17.4, 0.95)],
    "flask": [("p", [(9.6, 3.2), (9.6, 9.6), (4.4, 18.2), (5.4, 20.4), (18.6, 20.4), (19.6, 18.2),
                     (14.4, 9.6), (14.4, 3.2)]), ("l", 8, 3.2, 16, 3.2), ("l", 7, 15, 17, 15)],
    "chart": [("p", [(3.6, 3.4), (3.6, 20.4), (20.6, 20.4)]),
              ("p", [(7.4, 15.6), (11.4, 11), (14.6, 13.6), (19.8, 7.6)]), ("p", [(16, 7.4), (19.8, 7.6), (19.6, 11.2)])],
    "pencil": [("pc", [(16.6, 3.6), (20.4, 7.4), (8, 19.8), (3.2, 20.8), (4.2, 16)]), ("l", 14, 6.2, 17.8, 10)],
    "music": [("p", [(9, 17.2), (9, 5.6), (19, 3.8), (19, 15.2)]), ("c", 6.5, 17.6, 2.5), ("c", 16.5, 15.6, 2.5),
              ("l", 9, 9.4, 19, 7.6)],
    "clock": [("c", 12, 12, 9.2), ("p", [(12, 6.4), (12, 12), (15.8, 14.2)])],
    "check": [("c", 12, 12, 9.2), ("p", [(7.8, 12.4), (10.8, 15.2), (16.4, 9.2)])],
    "slash": [("c", 12, 12, 9.2), ("l", 5.6, 5.6, 18.4, 18.4)],
    "swap": [("l", 4, 8, 19.4, 8), ("p", [(15.6, 4.4), (19.4, 8), (15.6, 11.6)]),
             ("l", 20, 16, 4.6, 16), ("p", [(8.4, 12.4), (4.6, 16), (8.4, 19.6)])],
    "doc": [("rr", 5, 2.8, 19, 21.2, 2.6), ("l", 8.6, 8.4, 15.4, 8.4), ("l", 8.6, 12.4, 15.4, 12.4),
            ("l", 8.6, 16.4, 12.6, 16.4)],
    "layers": [("pc", [(12, 3), (21.4, 8), (12, 13), (2.6, 8)]), ("p", [(2.8, 12.2), (12, 17.2), (21.2, 12.2)]),
               ("p", [(2.8, 16.2), (12, 21.2), (21.2, 16.2)])],
    "bookmark": [("pc", [(6.6, 3.4), (17.4, 3.4), (17.4, 20.6), (12, 16.4), (6.6, 20.6)])],
    "coffee": [("rr", 3.8, 9.4, 16.2, 19.4, 3.6), ("e", 16.2, 13.8, 3.4, 3.1, -90, 90),
               ("l", 2.6, 21.8, 17.4, 21.8),
               ("p", _bez((7, 6.6), (6, 5.4), (8, 4.2), (7, 2.8))), ("p", _bez((10.8, 6.6), (9.8, 5.4), (11.8, 4.2), (10.8, 2.8)))],
}


@lru_cache(maxsize=256)
def _icon_mask(name, size, weight):
    """Mask for an icon on a 24-unit grid, rendered 4x then scaled to ``size`` scene pixels."""
    ss = 4
    side = size * ss
    unit = side / 24
    line = max(2, round(weight * unit))
    mask = Image.new("L", (side, side), 0)
    draw = ImageDraw.Draw(mask)

    def pt(p):
        return (p[0] * unit, p[1] * unit)

    def cap(p):
        x, y = pt(p)
        r = line / 2
        draw.ellipse((x - r, y - r, x + r, y + r), fill=255)

    for item in ICONS.get(name, ICONS["bookmark"]):
        kind = item[0]
        if kind == "l":
            a, b = (item[1], item[2]), (item[3], item[4])
            draw.line([pt(a), pt(b)], fill=255, width=line)
            cap(a), cap(b)
        elif kind in {"p", "pc"}:
            pts = list(item[1]) + ([item[1][0]] if kind == "pc" else [])
            draw.line([pt(p) for p in pts], fill=255, width=line, joint="curve")
            cap(pts[0]), cap(pts[-1])
        elif kind == "rr":
            draw.rounded_rectangle((item[1] * unit, item[2] * unit, item[3] * unit, item[4] * unit),
                                   radius=item[5] * unit, outline=255, width=line)
        elif kind == "c":
            cx, cy, r = item[1:4]
            draw.ellipse(((cx - r) * unit, (cy - r) * unit, (cx + r) * unit, (cy + r) * unit), outline=255, width=line)
        elif kind == "d":
            cx, cy, r = item[1:4]
            draw.ellipse(((cx - r) * unit, (cy - r) * unit, (cx + r) * unit, (cy + r) * unit), fill=255)
        elif kind == "e":
            cx, cy, rx, ry, a0, a1 = item[1:7]
            pts = _arc(cx, cy, rx, ry, a0, a1, 40)
            draw.line([pt(p) for p in pts], fill=255, width=line, joint="curve")
            if abs(a1 - a0) < 360:
                cap(pts[0]), cap(pts[-1])
    return mask.resize((size, size), Image.Resampling.BOX)


# ----------------------------------------------------------------------------- scene

class Scene:
    """A canvas of logical size ``width`` x ``height`` that is drawn at ``S`` times that."""

    def __init__(self, width, height, *, track_text=False):
        self.width, self.height = width, height
        self.img = background(width, height).copy()
        self.text_mask = Image.new("L", self.img.size) if track_text else None

    # -- low level -----------------------------------------------------------------------------
    def _px(self, value):
        return value * S

    def fill_mask(self, mask, origin, colour, alpha=1.0):
        mask = scale(mask, alpha) if alpha < 1.0 else mask
        self.img.paste(colour, (int(origin[0]), int(origin[1]), int(origin[0]) + mask.width,
                                int(origin[1]) + mask.height), mask)

    # -- text ----------------------------------------------------------------------------------
    def text(self, xy, text, weight="regular", size=28, colour=TEXT, alpha=1.0, anchor="lm", strike=False):
        if not text:
            return 0.0
        fnt = font(weight, size)
        outline = WEIGHTS[weight][1] * size * S
        x, y = xy[0] * S, xy[1] * S
        left, top, right, bottom = fnt.getbbox(text, anchor=anchor, stroke_width=outline)
        pad = 3
        mask = Image.new("L", (int(right - left) + pad * 2, int(bottom - top) + pad * 2), 0)
        ImageDraw.Draw(mask).text((pad - left, pad - top), text, font=fnt, fill=255, anchor=anchor,
                                  stroke_width=outline, stroke_fill=255)
        if strike:
            line_y = pad - top - size * S * 0.04
            ImageDraw.Draw(mask).line((pad, line_y, mask.width - pad, line_y), fill=255, width=max(2, round(size * S * 0.07)))
        origin = x + left - pad, y + top - pad
        self.fill_mask(mask, origin, colour, alpha)
        if self.text_mask is not None:
            self.text_mask.paste(255, (int(origin[0]), int(origin[1])), mask)
        return fnt.getlength(text) / S

    # -- icons ---------------------------------------------------------------------------------
    def icon(self, name, cx, cy, size, colour=TEXT, alpha=1.0, weight=1.75):
        side = round(size * S)
        mask = _icon_mask(name, side, weight)
        self.fill_mask(mask, (cx * S - side / 2, cy * S - side / 2), colour, alpha)

    def logo(self, cx, cy, size):
        if not LOGO.is_file():
            return
        side = round(size * S)
        tile = _logo_tile(str(LOGO), side)
        self.img.paste(tile, (int(cx * S - side / 2), int(cy * S - side / 2)), tile)

    def rule(self, x, y0, y1, alpha=0.2, colour=(255, 255, 255)):
        """Thin vertical divider that fades out at both ends."""
        height = round((y1 - y0) * S)
        width = max(2, S)
        column = Image.new("L", (1, height))
        fade = max(1, height // 5)
        column.putdata([round(255 * min(1.0, y / fade, (height - 1 - y) / fade)) for y in range(height)])
        mask = scale(column.resize((width, height), Image.Resampling.NEAREST), alpha)
        self.fill_mask(mask, (x * S - width / 2, y0 * S), colour)

    # -- glass ---------------------------------------------------------------------------------
    def glass(self, box, radius, *, fill=(0.085, 0.035), tint=None, rim=0.55, glow=0.16, shadow=0.42,
              shadow_blur=18, shadow_dy=10, blur=10, warm=0.0, sheen=0.0, hairline=0.55, rim_width=1.5,
              edge=(255, 255, 255)):
        """Frosted glass: blurred backdrop, gradient tint, lit rim, inner glow, soft shadow."""
        x0, y0, x1, y1 = (v * S for v in box)
        margin = int((shadow_blur * 2 + shadow_dy + 4) * S) if shadow else 6 * S
        rx0, ry0 = max(0, int(x0 - margin)), max(0, int(y0 - margin))
        rx1, ry1 = min(self.img.width, int(x1 + margin) + 1), min(self.img.height, int(y1 + margin) + 1)
        patch = self.img.crop((rx0, ry0, rx1, ry1))
        size = patch.size
        local = (x0 - rx0, y0 - ry0, x1 - rx0, y1 - ry0)
        r = radius * S
        mask = _shape(size, local, r)
        width, height = local[2] - local[0], local[3] - local[1]

        backdrop = patch.filter(ImageFilter.GaussianBlur(max(1, blur * S))) if blur else patch.copy()
        backdrop = backdrop.point(lambda v: min(255, round(v * 1.10 + 2)))

        if shadow:
            shade = _shape(size, (local[0], local[1] + shadow_dy * S, local[2], local[3] + shadow_dy * S), r, ss=1)
            shade = shade.filter(ImageFilter.GaussianBlur(shadow_blur * S / 2))
            shade = ImageChops.multiply(shade, ImageChops.invert(mask))
            patch.paste((0, 0, 0), mask=scale(shade, shadow))

        patch.paste(backdrop, mask=mask)

        # Tint: lighter at the top, almost clear at the bottom.
        top_alpha, bottom_alpha = fill
        wash = ramp(size, 255 * top_alpha, 255 * bottom_alpha, local[1], local[3])
        patch.paste(tint or (236, 241, 250), mask=ImageChops.multiply(mask, wash))

        if sheen:
            sweep = spot(size, local[0] + width * 0.22, local[1] - height * 0.15, width * 0.55, height * 1.05, 1.6)
            patch.paste((255, 255, 255), mask=scale(ImageChops.multiply(sweep, mask), sheen))

        # Light falling on the edges.
        light = Image.new("L", size, 0)
        base = ramp(size, 255, 0, local[1], local[1] + height * 0.62).point(lambda v: round(255 * (v / 255) ** 1.4))
        light = ImageChops.add(light, scale(base, 0.80))
        light = ImageChops.add(light, scale(ramp(size, 0, 255, local[3] - height * 0.4, local[3]), 0.30))
        light = ImageChops.add(light, spot(size, local[0] + 8, local[1] + 4, width * 0.20, height * 0.9, 1.5))
        light = ImageChops.add(light, scale(spot(size, local[2] - 4, local[3] - 2, width * 0.16, height * 0.9, 1.5), 0.55))
        light = ImageChops.add(light, Image.new("L", size, 56))

        inner = _shape(size, (local[0] + rim_width * S, local[1] + rim_width * S, local[2] - rim_width * S,
                              local[3] - rim_width * S), max(0, r - rim_width * S))
        ring = ImageChops.subtract(mask, inner)
        inner_glow = ImageChops.subtract(mask, mask.filter(ImageFilter.GaussianBlur(7 * S)))
        edge_colour = edge
        patch.paste(edge_colour, mask=scale(ImageChops.multiply(inner_glow, light), glow * 2))
        patch.paste(edge_colour, mask=scale(ImageChops.multiply(ring, light), rim))

        if hairline:
            crest = ImageChops.subtract(mask, ImageChops.offset(mask, 0, round(2.2 * S)))
            fade = spot(size, (local[0] + local[2]) / 2, local[1] + height * 0.05, width * 0.50, height * 0.9, 0.7)
            patch.paste((255, 255, 255), mask=scale(ImageChops.multiply(crest, fade), hairline))

        if warm:
            glowing = ImageChops.add(scale(inner_glow, 0.55), ring)
            lamp = spot(size, local[2] - width * 0.07, local[1], width * 0.34, height * 1.25, 1.3)
            patch.paste(WARM, mask=scale(ImageChops.multiply(glowing, lamp), warm))

        self.img.paste(patch, (rx0, ry0))

    # -- output --------------------------------------------------------------------------------
    def finish(self):
        final = self.img.resize((self.width, self.height), Image.Resampling.LANCZOS)
        # Light grain keeps the dark gradients from banding in Telegram's recompression.
        grain = Image.effect_noise((self.width, self.height), 2.4).convert("RGB")
        return ImageChops.add(final, grain, scale=1.0, offset=-128)

    def text_protection(self):
        if self.text_mask is None:
            return None
        return self.text_mask.resize((self.width, self.height), Image.Resampling.LANCZOS).filter(ImageFilter.MaxFilter(3))


@lru_cache(maxsize=16)
def _logo_tile(path, side):
    with Image.open(path) as source:
        icon = source.convert("RGBA")
    icon.thumbnail((side, side), Image.Resampling.LANCZOS)
    # The chrome artwork is dark in the shadows; lift it so it reads as bright silver on glass.
    red, green, blue, alpha = icon.split()
    lift = lambda v: min(255, round(255 * (v / 255) ** 0.62 * 1.08))
    icon = Image.merge("RGBA", (red.point(lift), green.point(lift), blue.point(lift),
                                alpha.point(lambda v: round(255 * (v / 255) ** 0.8))))
    tile = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    tile.paste(icon, ((side - icon.width) // 2, (side - icon.height) // 2), icon)
    return tile


def encode(image, limit=1_500_000):
    """JPEG at high quality: smooth gradients compress far better than palette PNG."""
    out = BytesIO()
    image.save(out, "JPEG", quality=93, subsampling=0, optimize=True)
    data = out.getvalue()
    if len(data) > limit:
        raise ValueError("Размер карточки превышает лимит")
    return data
