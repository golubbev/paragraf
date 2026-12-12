from app.core.db import encode
from app.render import glass as G, holidays
from app.render.timetable import _chip, icon_for, room_label


SIZES = {"small": (380, 380), "medium": (780, 366), "large": (780, 816)}
WIDGET_LAYOUT_VERSION = 2
LAYOUT_MARKER = b"ParaGraph:"
STATUS = {"Текущая пара": "Сейчас идёт пара", "До начала занятий": "До начала занятий",
          "Перерыв": "Перерыв", "Пары закончились": "Пары закончились",
          "Все пары отменены": "Все пары отменены", "Пар нет": "Пар нет", "Ждём расписание": "Ждём расписание"}
ART = {"winter": "fir", "new_year": "ornament", "easter": "easter-egg", "victory": "carnations",
       "russia": "tricolor-bow", "unity": "tricolor-bow", "halloween": "jack-o-lantern", "hearts": "arrow-heart"}


def focus_rows(rows, count):
    visible = [row for row in rows if row["status"] != "cancelled"]
    if not visible:
        return []
    start = next((index for index, row in enumerate(visible) if row["mood"] in {"current", "next"}), len(visible)-1)
    if count > 1:
        start = min(start, max(0, len(visible)-count))
    return visible[start:start+count]


def label(scene, xy, text, size, width, colour=G.TEXT, weight="regular"):
    value, pixels = G.fit_text(text, weight, size, width, max(16, size-6))
    scene.text(xy, value, weight, pixels, colour)


def header(scene, group, day, status, compact):
    margin = 30
    tile = 58 if compact else 64
    scene.glass((margin, margin, margin+tile, margin+tile), 20, fill=(0.18, 0.06), rim=0.85, glow=0.22, shadow=0.3)
    scene.logo(margin+tile/2, margin+tile/2, tile-12)
    x = margin+tile+16
    label(scene, (x, 47), "Расписание", 35 if compact else 42, scene.width-x-26, G.WHITE, "bold")
    label(scene, (x, 80), group, 25 if compact else 29, scene.width-x-26, G.MUTED)
    scene.icon("calendar", margin+12, 118, 23, G.TEXT_2)
    label(scene, (margin+32, 118), day, 25, scene.width-margin-73, G.TEXT_2, "medium")
    if not compact:
        full = STATUS.get(status, status)
        if full:
            width = G.text_width(full, "medium", 23) + 32
            left = scene.width - margin - width
            scene.glass((left, 98, scene.width-margin, 137), 19, rim=.6, shadow=0, blur=0)
            scene.text((left+16, 118), full, "medium", 23, G.TEXT_2)


def draw_lesson(scene, item, top, height):
    left, right = 30, scene.width - 30
    active = item["mood"] == "current"
    cancelled = item["status"] == "cancelled"
    cy = top + height/2
    ink = G.MUTED if cancelled or item["mood"] == "done" else G.WHITE
    fill = (0.25, 0.12) if active else (0.11, 0.045)
    scene.glass((left, top, right, top+height), 25, fill=fill, rim=.9 if active else .55,
                warm=.5 if active else 0, glow=.2, shadow=.22)
    scene.glass((46, cy-21, 88, cy+21), 14, fill=(0.14, 0.055), shadow=0, blur=0)
    scene.text((67, cy), str(item["number"]), "bold", 25, ink, anchor="mm")
    scene.text((104, cy-15), item["time"].replace(" ", ""), "medium", 24, ink)
    if item["chip"]:
        label(scene, (104, cy+17), item["chip"], 22, 155, G.TEXT_2)
    x = 287
    flags = 0
    if item["test"]:
        flags += 104
        _chip(scene, right-111, cy-16, "ТЕСТ", "test", height=31)
    label(scene, (x, cy-17), item["subject"], 33,43 + right-x-flags-50, ink, "bold")
    detail = " · ".join(filter(None, (room_label(item["room"]), item["teacher"])))
    eios_x = right - 189
    if item["eios"]:
        _chip(scene, eios_x, cy+17, "ЭИОС", "eios", height=30)
    label(scene, (x, cy+17), detail, 25, (eios_x if item["eios"] else right)-x-14, G.TEXT_2)


def small_card(scene, item, status):
    scene.glass((30, 147, 350, 348), 32, fill=(0.21, 0.085), rim=.85, warm=.4, glow=.20)
    if item is None:
        scene.icon("calendar", 73, 208, 43, G.TEXT_2)
        label(scene, (50, 270), status, 34, 278, G.WHITE, "bold")
        return
    if item["mood"] in {"current", "next"}:
        chip = item["chip"] or "Далее"
    else:
        chip = status or "Последняя пара"
    label(scene, (49, 176), chip, 23, 235, G.TEXT_2, "semibold")
    scene.icon(icon_for(item), 321, 177, 29, G.MUTED)
    scene.text((49, 208), item["time"], "medium", 28, G.TEXT)
    lines, _ = G.wrap_text(item["subject"], "bold", 32, 282, 2)
    for index, line in enumerate(lines):
        scene.text((49, 246 + index*34), line, "bold", 32, G.WHITE)
    note = " · ".join(filter(None, (room_label(item["room"]), "ТЕСТ" if item["test"] else "",
                                   "ЭИОС" if item["eios"] else "")))
    label(scene, (49, 321), note or item["teacher"], 25, 280, G.TEXT_2)


def render_family(family, group, day, status, rows, theme):
    width, height = SIZES[family]
    scene = G.Scene(width, height, track_text=bool(theme))
    compact = family == "small"
    header(scene, group, day, status, compact)
    if compact:
        selected = focus_rows(rows, 1)
        small_card(scene, selected[0] if selected else None, status)
    else:
        large = family == "large"
        selected = rows[:8] if large else focus_rows(rows, 2)
        if not selected:
            scene.glass((30, 156, width-30, min(height-33, 330)), 30, fill=(.12, .045), shadow=.25)
            scene.icon("coffee", 69, 222, 42, G.TEXT_2)
            label(scene, (108, 222), status, 34, width-170, G.WHITE, "bold")
        for index, item in enumerate(selected):
            step = min(150, 596 // len(selected)) if large else 96
            draw_lesson(scene, item, 155+index*step, step-8)
        if large:
            more = len(rows)-len(selected)
            footer = f"Ещё {more} · открыть расписание" if more else "Открыть расписание"
            scene.text((31, height-34), footer, "medium", 24, G.MUTED)
    image = scene.finish()
    if theme in ART and rows:
        protect = scene.text_protection()
        accent = (ART[theme], width-65 if not compact else width-47, 66 if not compact else 116,
                  77 if not compact else 54, 75)
        holidays.paste(image, accent, protect=protect)
        if theme in holidays.SNOW:
            holidays.paste(image, ("snow-long", 164, 146 if compact else 153, 212, 25), protect=protect)
        if theme == "new_year" and not compact:
            holidays.paste(image, ("garland", width-158, 16, 243, 32), protect=protect)
    return G.encode(image)


def render_sizes(group, day, status, rows, theme):
    images = {}
    for family in SIZES:
        selected = rows[:8] if family == "large" else focus_rows(rows, 1 if family == "small" else 2)
        layout = {
            "version": WIDGET_LAYOUT_VERSION,
            "group": group,
            "day": day,
            "status": STATUS.get(status, status),
            "more": max(0, len(rows) - len(selected)) if family == "large" else 0,
            "rows": [{
                "number": row["number"],
                "time": row["time"][:32],
                "subject": row["subject"][:220],
                "detail": " · ".join(filter(None, (room_label(row["room"]), row["teacher"],
                                                    "ТЕСТ" if row["test"] else "",
                                                    "ЭИОС" if row["eios"] else "")))[:220],
                "chip": row["chip"],
                "mood": row["mood"],
            } for row in selected],
        }
        image = render_family(family, group, day, status, rows, theme)
        # A JPEG comment carries the native layout through relays that only store the original image payload.
        comment = LAYOUT_MARKER + encode(layout).encode("utf-8")
        images[family] = image[:2] + b"\xff\xfe" + (len(comment) + 2).to_bytes(2, "big") + comment + image[2:]
    return images
