"""Schedule card for group chats (digest, reminders, pinned message).

Same liquid-glass layout as the personal screen; on top of it the card knows what time it is:
the running pair is lit and marked «Сейчас», the next one «Далее», finished pairs are dimmed.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from app.render import holidays
from app.render.timetable import render_image
from app.schedule.present import timetable_row


def _moods(lessons, now_ts, today_on_card):
    """Mood and chip per lesson, by index."""
    normal = [index for index, lesson in enumerate(lessons) if lesson.get("status", "normal") != "cancelled"]
    if not today_on_card:
        return {normal[0]: ("featured", "")} if normal else {}
    moods = {}
    upcoming = None
    for index in normal:
        lesson = lessons[index]
        if lesson["ends"] <= now_ts:
            moods[index] = ("done", "")
        elif lesson["starts"] <= now_ts:
            moods[index] = ("current", "Сейчас")
        elif upcoming is None:
            upcoming = index
            moods[index] = ("next", "Далее")
    return moods


def render_timetable(group, day_label, lessons, tz_name="Europe/Moscow", now=None, published=True):
    """JPEG or animation bytes, depending on the lesson date."""
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz) if now is None else now.astimezone(tz)
    now_ts = int(now.timestamp())
    if not day_label and lessons:
        day_label = datetime.fromtimestamp(lessons[0]["starts"], tz).strftime("%d.%m")
    today_on_card = bool(lessons) and datetime.fromtimestamp(lessons[0]["starts"], tz).date() == now.date()
    moods = _moods(lessons, now_ts, today_on_card)

    rows = []
    for index, lesson in enumerate(lessons):
        row = timetable_row(lesson, tz)
        mood, chip = moods.get(index, ("", ""))
        row["mood"] = mood
        row["chip"] = {"cancelled": "Отмена", "replaced": "Замена"}.get(row["status"], chip)
        rows.append(row)
    day = datetime.fromtimestamp(lessons[0]["starts"], tz).date() if lessons else now.date()
    theme = holidays.theme_for(day, any(row["status"] != "cancelled" for row in rows))
    return holidays.encode(render_image(group, day_label, rows, published=published, theme=theme), theme)
