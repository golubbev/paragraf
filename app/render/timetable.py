"""Timetable card: liquid-glass rows on a graphite canvas, set in SF Pro.

One layout serves both the personal screen and the group digest. Rows are plain dicts:
number, time, subject, teacher, room, kind, status ("normal"/"cancelled"/"replaced") and an
optional ``mood`` ("featured", "current", "next", "done") plus ``chip`` text.
"""

from __future__ import annotations

import re

from app.render import glass as G
from app.render import holidays


WIDTH = 1280
MAX_HEIGHT = 960
MIN_HEIGHT = 440
MARGIN = 46
HEADER_TOP = 40
TILE = 108
LIST_TOP = HEADER_TOP + TILE + 36
GAP = 14
BOTTOM = 46

# x positions of the row columns
BADGE_X = MARGIN + 26
TIME_X = BADGE_X + 56 + 26
RULE_1 = 376
SUBJECT_X = 402
SUBJECT_RIGHT = 904
RULE_2 = 934
TEACHER_X = 966
TEACHER_RIGHT = WIDTH - MARGIN - 26

SUBJECT_ICONS = (
    (r"физкульт|спорт|физическ", "runner"),
    (r"информат|программ|информационн|компьют|цифров", "laptop"),
    (r"матем|алгебр|геометр|статистик", "calculator"),
    (r"физик|астроном|хим|лаборатор", "flask"),
    (r"эконом|бухгалт|финанс|менедж|статист", "chart"),
    (r"англ|немец|франц|испан|татар|иностран|язык|географ|окружающ", "globe"),
    (r"истори|обществ|краевед|политолог", "landmark"),
    (r"право|юрид|закон|уголов|граждан|администрат|кримин|правоохран|судопроиз|конституц", "scales"),
    (r"музык|пени|вокал", "music"),
)
KIND_ICONS = {"лекция": "book", "семинар": "book", "практика": "pencil", "лабораторная": "flask",
              "урок": "book", "занятие": "book"}


def icon_for(row):
    status = row.get("status") or "normal"
    if status == "cancelled":
        return "slash"
    if status == "replaced":
        return "swap"
    subject = (row.get("subject") or "").casefold()
    for pattern, name in SUBJECT_ICONS:
        if re.search(pattern, subject):
            return name
    return KIND_ICONS.get((row.get("kind") or "").casefold(), "book")


def room_label(room):
    room = (room or "").strip()
    if not room:
        return ""
    return f"ауд. {room}" if re.search(r"\d", room) else room


# --------------------------------------------------------------------------- layout

def _subject_lines(subject, size):
    """Biggest size (down to 27) at which the subject fits in two lines without a cut."""
    width = SUBJECT_RIGHT - SUBJECT_X
    for trial in range(size, 26, -1):
        lines, truncated = G.wrap_text(subject, "bold", trial, width, 2)
        if not truncated:
            return lines, trial
    return G.wrap_text(subject, "bold", 27, width, 2)[0], 27


def plan(rows):
    """Per-row geometry: subject lines/size and the natural height."""
    prepared = []
    for row in rows:
        lines, size = _subject_lines(row.get("subject", ""), 34)
        natural = 168 if len(lines) == 2 else 124
        prepared.append({"row": row, "lines": lines, "size": size, "natural": natural})
    return prepared


def card_height(prepared):
    gaps = GAP * (len(prepared) - 1)
    natural = sum(item["natural"] for item in prepared)
    room = MAX_HEIGHT - LIST_TOP - BOTTOM - gaps
    factor = max(0.84, min(1.2, room / natural)) if natural else 1.0
    for item in prepared:
        item["height"] = round(item["natural"] * factor)
    total = LIST_TOP + sum(item["height"] for item in prepared) + gaps + BOTTOM
    return max(MIN_HEIGHT, total)


# --------------------------------------------------------------------------- drawing

def date_left(day):
    return WIDTH - MARGIN - (34 + 16 + G.text_width(day, "medium", 30) + 2 * 28)


def draw_header(scene, group, day):
    y = HEADER_TOP
    scene.glass((MARGIN, y, MARGIN + TILE, y + TILE), 32, fill=(0.17, 0.06), rim=0.85, glow=0.22,
                sheen=0.10, hairline=0.7, shadow=0.5, shadow_blur=20, shadow_dy=12)
    scene.logo(MARGIN + TILE / 2, y + TILE / 2, 86)
    scene.rule(MARGIN + TILE + 30, y + 14, y + TILE - 14, alpha=0.30)
    title_x = MARGIN + TILE + 56
    scene.text((title_x, y + 32), "Расписание занятий", "bold", 46, G.WHITE)
    scene.text((title_x, y + 80), group, "regular", 30, G.MUTED)

    label_font = ("medium", 30)
    chip_h = 68
    right = WIDTH - MARGIN
    left = date_left(day)
    top = y + (TILE - chip_h) / 2
    scene.glass((left, top, right, top + chip_h), chip_h / 2, fill=(0.12, 0.05), rim=0.7, glow=0.16,
                shadow=0.34, shadow_blur=14, shadow_dy=8, hairline=0.5)
    scene.icon("calendar", left + 28 + 17, top + chip_h / 2, 34, G.TEXT_2, weight=1.6)
    scene.text((left + 28 + 34 + 16, top + chip_h / 2 + 1), day, *label_font, colour=G.TEXT)


def _chip(scene, x, cy, text, kind, height=36):
    """Small status capsule. Returns its right edge."""
    colours = {"now": (G.WHITE, None), "next": (G.TEXT_2, None),
               "cancelled": (G.RED, G.RED), "replaced": (G.AMBER, G.AMBER),
               "test": ((255, 215, 220), (235, 47, 74)),
               "eios": ((193, 230, 255), (76, 153, 241))}
    ink, tint = colours.get(kind, (G.TEXT_2, None))
    icon = {"test": "check", "eios": "laptop"}.get(kind)
    inset = 24 if icon else 16 if kind == "now" else 0
    width = G.text_width(text, "semibold", 20) + 30 + inset
    fill = {"test": (0.49, 0.28), "eios": (0.23, 0.10)}.get(kind, (0.14, 0.06) if tint else (0.16, 0.07))
    scene.glass((x, cy - height / 2, x + width, cy + height / 2), height / 2, fill=fill,
                tint=tint, rim=0.85, glow=0.2, shadow=0.0, blur=0, hairline=0.4, edge=tint or (255, 255, 255))
    if icon:
        scene.icon(icon, x + 23, cy, 19, ink, weight=1.6)
    if kind == "now":
        scene.glass((x + 14, cy - 4.5, x + 23, cy + 4.5), 4.5, fill=(0.95, 0.9), rim=0, glow=0.0, shadow=0.0, blur=0, hairline=0)
        scene.glass((x + 8, cy - 10.5, x + 29, cy + 10.5), 10.5, fill=(0.0, 0.0), tint=(255, 255, 255), rim=0.0, glow=0.5,
                    shadow=0.0, blur=0, hairline=0)
    scene.text((x + 15 + inset, cy + 1), text, "semibold", 20, ink)
    return x + width


def draw_row(scene, item, y):
    row = item["row"]
    height = item["height"]
    left, right = MARGIN, WIDTH - MARGIN
    status = row.get("status") or "normal"
    mood = row.get("mood") or ""
    featured = mood in {"featured", "current"} and status == "normal"
    dim = mood == "done"
    radius = 34 if height >= 120 else 28

    if status == "cancelled":
        style = dict(fill=(0.075, 0.03), tint=(255, 150, 150), rim=0.55, glow=0.12, edge=(255, 150, 150), hairline=0.3)
    elif status == "replaced":
        style = dict(fill=(0.08, 0.03), tint=(255, 205, 140), rim=0.55, glow=0.12, edge=(255, 205, 140), hairline=0.3)
    elif featured:
        style = dict(fill=(0.24, 0.085), rim=1.0, glow=0.30, warm=0.85, sheen=0.13, hairline=0.9, shadow=0.5)
    else:
        style = dict(fill=(0.078, 0.030), rim=0.50, glow=0.11, hairline=0.42)
    scene.glass((left, y, right, y + height), radius, **style)

    ink = G.TEXT if not dim else (170, 176, 188)
    ink_2 = G.TEXT_2 if not dim else (140, 146, 158)
    cy = y + height / 2

    # number badge
    badge = 56 if height >= 120 else 48
    scene.glass((BADGE_X, cy - badge / 2, BADGE_X + badge, cy + badge / 2), 17, fill=(0.14, 0.05), rim=0.7, glow=0.16,
                shadow=0.30, shadow_blur=8, shadow_dy=4, blur=0, hairline=0.5)
    scene.text((BADGE_X + badge / 2, cy + 1), str(row.get("number", "")), "bold", 28 if badge == 56 else 24, ink, anchor="mm")

    # time
    day = row.get("day")
    scene.text((TIME_X, cy - 12 if day else cy + 1), row.get("time", ""), "regular", 28, ink)
    if day:
        scene.text((TIME_X, cy + 19), day, "medium", 20, ink_2)
    scene.rule(RULE_1, y + 22, y + height - 22, alpha=0.20)

    # subject + pill/chip line
    lines, size = item["lines"], item["size"]
    line_h = round(size * 1.17)
    kind = row.get("kind") or ""
    chip = row.get("chip")
    test = row.get("test")
    has_tags = bool(kind or chip or test)
    pill_h = 40 if height >= 120 else 34
    tag_gap = 10
    block = line_h * len(lines) + (tag_gap + pill_h if has_tags else 0)
    top = cy - block / 2
    subject_ink = (206, 178, 178) if status == "cancelled" else ink
    for index, line in enumerate(lines):
        scene.text((SUBJECT_X, top + line_h * (index + 0.5)), line, "bold", size, subject_ink,
                   alpha=0.78 if status == "cancelled" else 1.0, strike=status == "cancelled")
    if has_tags:
        tag_cy = top + line_h * len(lines) + tag_gap + pill_h / 2
        x = SUBJECT_X
        if kind:
            label_size = 22 if pill_h == 40 else 20
            text_w = G.text_width(kind, "regular", label_size)
            icon_size = 26 if pill_h == 40 else 22
            width = 16 + icon_size + 10 + text_w + 22
            scene.glass((x, tag_cy - pill_h / 2, x + width, tag_cy + pill_h / 2), pill_h / 2, fill=(0.115, 0.045), rim=0.62,
                        glow=0.14, shadow=0.0, blur=0, hairline=0.4)
            scene.icon(icon_for(row), x + 16 + icon_size / 2, tag_cy, icon_size, ink_2, alpha=0.95, weight=1.6)
            scene.text((x + 16 + icon_size + 10, tag_cy + 1), kind, "regular", label_size, ink_2)
            x += width + 10
        if chip:
            tone = "cancelled" if status == "cancelled" else "replaced" if status == "replaced" else \
                "now" if mood == "current" else "next"
            x = _chip(scene, x, tag_cy, chip, tone) + 10
        if test:
            _chip(scene, x, tag_cy, "ТЕСТ", "test")

    # teacher + room
    teacher = row.get("teacher") or ""
    room = room_label(row.get("room"))
    eios = row.get("eios")
    if teacher or room or eios:
        scene.rule(RULE_2, y + 22, y + height - 22, alpha=0.20)
    max_w = TEACHER_RIGHT - TEACHER_X
    if eios:
        labels = [label for label in (teacher, room) if label]
        top = cy - 15 * len(labels)
        for index, label in enumerate(labels):
            name, size = G.fit_text(label, "regular", 22, max_w, 16)
            scene.text((TEACHER_X, top + index * 30), name, "regular", size, ink if label == teacher else ink_2)
        _chip(scene, TEACHER_X, top + len(labels) * 30, "С прим. ЭИОС", "eios", height=32)
        return
    if teacher:
        name, name_size = G.fit_text(teacher, "regular", 28, max_w, 19)
        if room:
            scene.text((TEACHER_X, cy - 15), name, "regular", name_size, ink)
            room_text, room_size = G.fit_text(room, "regular", 22, max_w, 16)
            scene.text((TEACHER_X, cy + 21), room_text, "regular", room_size, G.MUTED if not dim else (120, 126, 138))
        else:
            scene.text((TEACHER_X, cy + 1), name, "regular", name_size, ink)
    elif room:
        room_text, room_size = G.fit_text(room, "regular", 26, max_w, 16)
        scene.text((TEACHER_X, cy + 1), room_text, "regular", room_size, G.MUTED if not dim else (120, 126, 138))


def draw_more(scene, count, y):
    text = f"и ещё {count} {'пара' if count == 1 else 'пары' if 2 <= count <= 4 else 'пар'}"
    width = G.text_width(text, "medium", 24) + 56
    left = (WIDTH - width) / 2
    scene.glass((left, y, left + width, y + 48), 24, fill=(0.10, 0.04), rim=0.5, glow=0.12, shadow=0.0, blur=0, hairline=0.35)
    scene.text((WIDTH / 2, y + 25), text, "medium", 24, G.TEXT_2, anchor="mm")


def draw_empty(scene, title, subtitle, icon, top):
    box_h = 300
    scene.glass((MARGIN, top, WIDTH - MARGIN, top + box_h), 40, fill=(0.10, 0.04), rim=0.6, glow=0.14, hairline=0.5,
                warm=0.25)
    cx = WIDTH / 2
    scene.glass((cx - 48, top + 44, cx + 48, top + 140), 30, fill=(0.16, 0.06), rim=0.8, glow=0.2, shadow=0.35,
                shadow_blur=14, shadow_dy=8, blur=0, hairline=0.6)
    scene.icon(icon, cx, top + 92, 52, G.WHITE, weight=1.5)
    scene.text((cx, top + 190), title, "bold", 46, G.WHITE, anchor="mm")
    if subtitle:
        scene.text((cx, top + 242), subtitle, "regular", 27, G.MUTED, anchor="mm")


# --------------------------------------------------------------------------- entry points

def render_image(group, day, rows, *, limit=8, published=True, theme=""):
    """Returns the finished PIL image."""
    if not rows:
        height = LIST_TOP + 300 + BOTTOM
        scene = G.Scene(WIDTH, max(MIN_HEIGHT, height))
        draw_header(scene, group, day)
        empty = (("Пар нет", "", "coffee") if published else
                 ("Нет расписания", "В архиве пока нет данных на эту дату", "calendar"))
        draw_empty(scene, *empty, LIST_TOP)
        return scene.finish()

    visible = rows[:limit]
    hidden = len(rows) - len(visible)
    prepared = plan(visible)
    height = card_height(prepared) + (62 if hidden else 0)
    scene = G.Scene(WIDTH, height, track_text=bool(theme))
    edges = []
    y = LIST_TOP
    for item in prepared:
        edges.append((y, y + item["height"]))
        y += item["height"] + GAP
    title_x = MARGIN + TILE + 56
    title_right = title_x + max(G.text_width("Расписание занятий", "bold", 46), G.text_width(group, "regular", 30))
    behind, front = holidays.layers(theme, date_left(day), edges, WIDTH, height, MARGIN,
                                    zone=(title_right + 34, date_left(day) - 28))
    draw_header(scene, group, day)
    for item, (top, _) in zip(prepared, edges):
        draw_row(scene, item, top)
    if hidden:
        draw_more(scene, hidden, y + 2)
    image = scene.finish()
    protect = scene.text_protection()
    for placement, cover in behind:
        holidays.paste(image, placement, cover=cover, protect=protect)
    for placement in front:
        holidays.paste(image, placement, protect=protect)
    return image


def render_timetable(group, day, lessons, published=True, theme=""):
    """Personal screen: ``lessons`` are rows from ``schedule.present.timetable_row``."""
    rows = []
    for index, lesson in enumerate(lessons):
        row = dict(lesson)
        status = row.get("status") or "normal"
        row.setdefault("mood", "featured" if index == 0 and status == "normal" else "")
        row["chip"] = {"cancelled": "Отмена", "replaced": "Замена"}.get(status, row.get("chip", ""))
        rows.append(row)
    return holidays.encode(render_image(group, day, rows, published=published, theme=theme), theme if rows else "")
