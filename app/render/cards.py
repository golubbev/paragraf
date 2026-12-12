"""Generic info card (week view, lists) in the same liquid-glass style as the timetable."""

import asyncio
from pathlib import Path
import re

from app.render import glass as G
from app.render.glass import ASSETS
from app.render.timetable import BOTTOM, GAP as _GAP, MARGIN, TILE, WIDTH


BANNER = ASSETS / "brand" / "banner.jpg"
TOP = 40
LIST_TOP = TOP + TILE + 36
ROW_H = 98
GAP = _GAP - 2
ICONS = (
    (r"расписан|пара|занят", "calendar"),
    (r"задан|дз|домаш", "pencil"),
    (r"тест|опрос", "check"),
    (r"карточ", "layers"),
    (r"прогресс|итог|недел", "chart"),
    (r"событ|экзамен", "calendar"),
    (r"материал|конспект", "doc"),
    (r"фокус|таймер|напоминан|уведом", "clock"),
)
LINE = re.compile(r"^(?:(\d{2}\.\d{2}) · )?(\d{1,2})\. (.*)$")


def icon_for(line):
    lowered = line.casefold()
    for pattern, name in ICONS:
        if re.search(pattern, lowered):
            return name
    return "bookmark"


def render_image(title, lines):
    count = min(len(lines), 6)
    height = max(520, LIST_TOP + count * ROW_H + max(0, count - 1) * GAP + BOTTOM)
    scene = G.Scene(WIDTH, height)
    scene.glass((MARGIN, TOP, MARGIN + TILE, TOP + TILE), 32, fill=(0.17, 0.06), rim=0.85, glow=0.22, sheen=0.10,
                hairline=0.7, shadow=0.5, shadow_blur=20, shadow_dy=12)
    scene.logo(MARGIN + TILE / 2, TOP + TILE / 2, 86)
    scene.rule(MARGIN + TILE + 30, TOP + 14, TOP + TILE - 14, alpha=0.30)
    label, size = G.fit_text(title, "bold", 46, WIDTH - MARGIN - (MARGIN + TILE + 56), 30)
    scene.text((MARGIN + TILE + 56, TOP + TILE / 2), label, "bold", size, G.WHITE)

    for index, line in enumerate(lines[:count]):
        y = LIST_TOP + index * (ROW_H + GAP)
        featured = index == 0
        scene.glass((MARGIN, y, WIDTH - MARGIN, y + ROW_H), 32,
                    **(dict(fill=(0.22, 0.08), rim=1.0, glow=0.28, warm=0.75, sheen=0.12, hairline=0.9, shadow=0.5)
                       if featured else dict(fill=(0.078, 0.03), rim=0.5, glow=0.11, hairline=0.42)))
        cy = y + ROW_H / 2
        tile = 56
        scene.glass((MARGIN + 26, cy - tile / 2, MARGIN + 26 + tile, cy + tile / 2), 17, fill=(0.14, 0.05), rim=0.7,
                    glow=0.16, shadow=0.3, shadow_blur=8, shadow_dy=4, blur=0, hairline=0.5)
        match = LINE.match(line)
        date = ""
        if match:
            date, number, line = match[1] or "", match[2], match[3]
            scene.text((MARGIN + 26 + tile / 2, cy + 1), number, "bold", 28, G.TEXT, anchor="mm")
        else:
            scene.icon(icon_for(line), MARGIN + 26 + tile / 2, cy, 30, G.TEXT, weight=1.6)
        x = MARGIN + 26 + tile + 28
        room = WIDTH - MARGIN - 30 - x
        body, _ = G.wrap_text(line, "medium", 27, room, 2)
        if date and len(body) > 1:  # no room for a separate date line: fold it into the text
            body, _ = G.wrap_text(f"{date} · {line}", "medium", 27, room, 2)
            date = ""
        step = 33
        lines = ([date] if date else []) + body
        top = cy - step * len(lines) / 2
        for number, part in enumerate(lines):
            is_date = date and number == 0
            scene.text((x, top + step * (number + 0.5)), part, "regular" if is_date else "medium", 22 if is_date else 27,
                       G.MUTED if is_date else G.TEXT)
    return scene.finish()


def render(title, lines):
    return G.encode(render_image(title, lines))


def banner_bytes(name="banner"):
    return Path(BANNER).read_bytes()


def media_extension(data):
    if data[4:8] == b"ftyp":
        return "mp4"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    return "jpg"


class Renderer:
    def __init__(self):
        self.lock = asyncio.Lock()

    async def card(self, title, lines):
        async with self.lock:
            return await asyncio.to_thread(render, title, lines)

    async def timetable(self, group, day, lessons, published=True, theme=""):
        from app.render.timetable import render_timetable
        async with self.lock:
            return await asyncio.to_thread(render_timetable, group, day, lessons, published, theme)

    async def schedule_card(self, group, day_label, lessons, tz_name, now, published=True):
        from app.render.schedule_card import render_timetable
        async with self.lock:
            return await asyncio.to_thread(render_timetable, group, day_label, lessons, tz_name, now, published)

    async def banner(self, name="banner"):
        return await asyncio.to_thread(banner_bytes, name)
