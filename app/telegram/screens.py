from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.schedule.present import (NO_SCHEDULE, WEEKDAYS, date_label, short_name, day_status, format_lesson,
                                  schedule_heading, text_day_status, timetable_row)
from app.render.holidays import theme_for
from app.render.schedule_card import _moods
from app.telegram.ui import Screen


async def group_name(app, user):
    group = await app.db.one("SELECT name FROM groups WHERE id=?", (user["group_id"],))
    return short_name(group["name"]) if group else "Группа"


async def day_screen(app, user, day, *, home=False, force_text=False, label=""):
    tz = ZoneInfo(user["timezone"])
    now = datetime.now(tz)
    today = now.date()
    name = await group_name(app, user)
    lessons = await app.schedule.period(user["group_id"], day, tz)
    published = bool(lessons) or await app.schedule.period_covered(user["group_id"], day, tz)
    label_text = date_label(day)
    prefix = f"{label} · " if label else ""
    title = f"{prefix}{name} · {label_text}"
    if home:
        buttons = [[("Завтра", f"day.{today + timedelta(days=1)}"), ("Неделя", "week")]]
    else:
        before, after = day - timedelta(days=1), day + timedelta(days=1)
        buttons = [[(f"‹ {WEEKDAYS[before.weekday()]}, {before.day}", f"day.{before}"),
                    (f"{WEEKDAYS[after.weekday()]}, {after.day} ›", f"day.{after}")]]
        second = [("Сегодня" if day != today else "Сегодня ↻", "today")]
        second.append(("Неделя", "week"))
        buttons.append(second)
        buttons.append([("Найти пару", "lesson_search")])
    moods = _moods(lessons, int(now.timestamp()), day == today)
    lines = [format_lesson(row, tz, moods.get(index, ("", ""))[1]) for index, row in enumerate(lessons)]
    if lines:
        body = "\n\n".join(lines)
    elif not published:
        body = NO_SCHEDULE
    elif day == today:
        body = "Сегодня пар нет ☕️"
    elif day == today + timedelta(days=1):
        body = "Завтра пар нет 🎉"
    else:
        body = "Пар на этот день нет."
    status = day_status(lessons, day, now)
    text = "\n\n".join(filter(None, (schedule_heading(name, day, today, label), text_day_status(status), body)))
    view = "card" if force_text else "text"
    switch = f"dayformat.{view}.{day}" + (".home" if home else "")
    toggle = [("Показать карточку" if force_text else "Показать текст", switch)]
    if not home:
        buttons.insert(0, toggle)
    rows = [timetable_row(row, tz) | dict(zip(("mood", "chip"), moods.get(index, ("", ""))))
            for index, row in enumerate(lessons)]
    theme = theme_for(day, any(row["status"] != "cancelled" for row in rows))
    timetable = None if force_text else (name, label_text, rows, published, theme)
    caption = "\n".join(filter(None, (f"📆 {title}", status or (body if not lessons else ""))))
    return Screen(text, buttons, timetable=timetable, caption=None if force_text else caption,
                  plain_text=force_text, show_back=not home, lesson_format=True,
                  schedule_target="home" if home else f"day.{day}")
