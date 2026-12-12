from datetime import date, timedelta
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from app.core.settings import ROOT
from app.render import glass, snowfall


DECOR = ROOT / "assets/brand/schedule-decor"
SNOW = {"winter", "new_year"}
TILT = {"easter-egg": -9, "egg-basket": 3, "spring-flowers": -10, "ghost": 8, "glass-pumpkin": -5,
        "carnations": -13, "medal": -8, "tricolor-flowers": -12, "tricolor-heart": -7, "roses": -15,
        "love-letter": 11}


def orthodox_easter(year):
    a = year % 4
    b = year % 7
    c = year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return date(year, month, day + 1) + timedelta(days=year // 100 - year // 400 - 2)


def theme_for(day, has_classes):
    if not has_classes:
        return ""
    fixed = (("victory", 5, 9), ("russia", 6, 12), ("hearts", 2, 14), ("halloween", 10, 31),
             ("unity", 11, 4))
    for theme, month, day_of_month in fixed:
        if abs((day - date(day.year, month, day_of_month)).days) <= 3:
            return theme
    if abs((day - orthodox_easter(day.year)).days) <= 3:
        return "easter"
    if (day.month == 12 and day.day >= 29) or (day.month == 1 and day.day <= 4):
        return "new_year"
    return "winter" if day.month in (12, 1, 2) else ""


def angle_for(name, x=0, width=1280):
    base = name.rstrip("~")
    if base.endswith("-bow"):
        return -15 if x > width / 2 else 13
    if base == "fir":
        return -8 if name.endswith("~") else 8
    return TILT.get(base, 0)


def mirrored(name, x=0, width=1280):
    base = name.rstrip("~")
    return name.endswith("~") or (base.endswith("-bow") and x > width / 2)


def perch(name, cx, bottom, width, height, canvas):
    """Placement whose visible bottom edge sits at ``bottom``."""
    tile = decoration(name.rstrip("~"), width, height, angle_for(name, cx, canvas), mirrored(name, cx, canvas))
    tile_h = tile.height if tile else height
    return (name, cx, bottom - tile_h / 2, width, height)


# theme -> (hero, top-left corner, bottom-right corner, bottom-left corner)
SETS = {
    "easter": ("easter-egg", "egg-basket", "spring-flowers", "easter-pair"),
    "halloween": ("jack-o-lantern", "", "glass-pumpkin", "ghost"),
    "victory": ("carnations", "victory-bow", "medal", ""),
    "russia": ("tricolor-flowers", "tricolor-bow", "tricolor-heart", ""),
    "unity": ("tricolor-flowers", "tricolor-bow", "tricolor-heart", ""),
    "hearts": ("arrow-heart", "love-letter", "roses", ""),
    "winter": ("fir", "", "fir~", ""),
    "new_year": ("clock", "ornament", "gift", ""),
}
CORNER = 116


def layers(theme, date_left, row_edges, width, height, margin, zone=None):
    """Placements in logical card pixels.

    Returns (behind, front). ``behind`` items are ``(sprite, cover)`` and are clipped by the
    glass they hide behind; ``front`` items are plain placements. The hero sprite lives in the free
    part of the header (``zone`` = x range between the title and the date chip) and peeks out of the
    first row; the other sprites hang on real row corners, never in empty canvas.
    """
    if not theme or not row_edges:
        return [], []
    behind, front = [], []
    first = row_edges[0][0]
    last_bottom = row_edges[-1][1]
    rows = len(row_edges)
    hero, top_left, bottom_right, bottom_left = SETS.get(theme, ("", "", "", ""))
    x0, x1 = zone or (700, date_left - 24)
    compact = min(bottom - top for top, bottom in row_edges) < 132
    corner = round(CORNER * (0.82 if compact else 1))

    if hero and x1 - x0 >= 60:
        box_w = min(x1 - x0, 190)
        sprite = perch(hero, (x0 + x1) / 2, first + 22, box_w, 150, width)
        cover = (margin, first, width - margin, row_edges[0][1], 34)
        behind.append((sprite, cover))
    if top_left:
        w = 118 if top_left in {"ornament", "egg-basket"} else corner + 8
        front.append(perch(top_left, margin + 6, first + 30, w, w, width))
    bottom = min(height - 8, last_bottom + 40)
    if bottom_right:
        front.append(perch(bottom_right, width - margin + 8, bottom, corner + 6, corner + 6, width))
    if bottom_left and rows > 1:
        front.append(perch(bottom_left, margin - 3, bottom, corner, corner, width))
    if theme == "new_year":
        front.append(("garland", width - 300, 30, 461, 65))
    if theme in SNOW:
        start = margin + (65 if theme == "new_year" else 15)
        front.append(("snow-small", date_left + 119, 59, 236, 29))
        front.append(("snow-long", start + 285, first - 5, 570, 60))
        if rows > 1:
            front.append(("snow-small", 801, row_edges[1][0] - 3, 450, 48))
        if rows > 4:
            front.append(("snow-small", 255, row_edges[3][0] - 3, 374, 43))
    return behind, front


@lru_cache(maxsize=96)
def decoration(name, width, height, angle, mirror):
    try:
        with Image.open(DECOR / f"{name}.webp") as image:
            tile = image.convert("RGBA")
    except FileNotFoundError:
        return None
    factor = min(width / tile.width, height / tile.height)
    tile = tile.resize((max(1, round(tile.width * factor)), max(1, round(tile.height * factor))),
                       Image.Resampling.LANCZOS)
    if mirror:
        tile = ImageOps.mirror(tile)
    if angle:
        tile = tile.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
        tile = tile.crop(tile.getchannel("A").getbbox())
    return tile


def visible_mask(alpha, left, top, cover, protect, under_alpha=0):
    if cover:
        x0, y0, x1, y1, radius = cover
        occlusion = Image.new("L", alpha.size)
        ImageDraw.Draw(occlusion).rounded_rectangle((x0-left, y0-top, x1-left, y1-top), radius,
                                                    fill=255 - under_alpha)
        alpha = ImageChops.multiply(alpha, ImageChops.invert(occlusion))
    if protect is not None:
        occupied = protect.crop((left, top, left+alpha.width, top+alpha.height))
        alpha = ImageChops.multiply(alpha, ImageChops.invert(occupied))
    return alpha


def paste(canvas, placement, cover=None, protect=None):
    name, x, y, width, height = placement
    base = name.rstrip("~")
    angle, mirror = angle_for(name, x, canvas.width), mirrored(name, x, canvas.width)
    tile = decoration(base, width, height, angle, mirror)
    if tile is None:
        return
    left = min(canvas.width - tile.width - 6, max(6, round(x - tile.width/2)))
    top = min(canvas.height - tile.height - 6, max(6, round(y - tile.height/2)))
    mask = tile.getchannel("A")
    if base not in {"snow-long", "snow-small", "garland"}:
        # Contact shadows follow the exposed silhouette and stop at the occluding glass.
        pad = 14
        shadow = Image.new("L", (tile.width + 2*pad, tile.height + 2*pad))
        shadow.paste(mask, (pad, pad))
        shadow = shadow.filter(ImageFilter.GaussianBlur(5)).point(lambda level: round(level * 0.38))
        shadow_left, shadow_top = left - pad + 3, top - pad + 5
        shadow = visible_mask(shadow, shadow_left, shadow_top, cover, protect)
        canvas.paste((4, 5, 9), (shadow_left, shadow_top, shadow_left+shadow.width, shadow_top+shadow.height), shadow)
    under_alpha = 35 if base == "easter-egg" else 5
    canvas.paste(tile, (left, top), visible_mask(mask, left, top, cover, protect, under_alpha))


def encode(image, theme):
    return snowfall.encode(image) if theme in SNOW else glass.encode(image)
