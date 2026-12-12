"""Presentation helpers shared by screens and scheduled group messages."""

from datetime import datetime
import re

from app.schedule.archive import short_group
from app.schedule.models import clean_subject


MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
LESSON_TYPES = {"сем": "Семинар", "семинар": "Семинар", "лек": "Лекция", "л": "Лекция", "лекция": "Лекция",
                "практ": "Практика", "пр": "Практика", "п": "Практика", "практика": "Практика",
                "пз": "Практика", "урок": "Урок", "занятие": "Занятие", "лаб": "Лабораторная"}
TEST_NOTE = "🔴 ТЕСТ"
EIOS_NOTE = "💻 С применением ЭИОС"
NO_SCHEDULE = "В архиве пока нет расписания на эту дату."
TEST_PREFIX = re.compile(r"""^["“«]*ТЕСТ\b\s*[:–—-]?\s*""", re.I)
EIOS_PHRASE = r"(?:с\s+)?(?:прим(?:\.|енением)?|пр\.)\s+ЭИОС\b"
EIOS_MARK = re.compile(r"\(\s*" + EIOS_PHRASE + r"\s*\)|(?<!\w)" + EIOS_PHRASE, re.I)


def lesson_labels(subject, room=""):
    """Extract annotations from the archived text fields."""
    subject = clean_subject(subject)
    test = TEST_PREFIX.match(subject)
    if test:
        subject = subject[test.end():].strip(" \t'\"‘’“”«»") or "Тест"
    subject, subject_eios = EIOS_MARK.subn("", subject)
    room, room_eios = EIOS_MARK.subn("", room or "")
    if subject_eios:
        subject = subject.rstrip(" ,;·–—")
    if room_eios:
        room = room.strip(" ,;·–—'\"«»")
    return subject, room, bool(test), bool(subject_eios or room_eios)


def lesson_text_parts(row, tz, marker=""):
    start = datetime.fromtimestamp(row["starts"], tz)
    end = datetime.fromtimestamp(row["ends"], tz)
    subject, room, test, eios = lesson_labels(row["subject"], row["room"])
    flag = {"cancelled": "Отмена", "replaced": "Замена"}.get(row["status"], "")
    title = " · ".join(filter(None, (f"{row['number']}. {start:%H:%M}–{end:%H:%M}", subject,
                                      flag, TEST_NOTE if test else "", "💻 ЭИОС" if eios else "", marker)))
    if re.match(r"^\d", room):
        room = f"Ауд. {room}"
    detail = " · ".join(filter(None, (room, teacher_label(row["teacher"]))))
    return title, detail


def format_lesson(row, tz, marker=""):
    return "\n".join(filter(None, lesson_text_parts(row, tz, marker)))


def short_name(name):
    try:
        return short_group(name)
    except (ValueError, TypeError):
        return name or "Группа"


def date_label(day):
    return f"{WEEKDAYS[day.weekday()]}, {day.day} {MONTHS[day.month-1]}"


def schedule_heading(group, day, today, label=""):
    if not label:
        days = (day - today).days
        label = "Сегодня" if days == 0 else "Завтра" if days == 1 else ""
    heading = f"{label.upper()} · {group}" if label else group
    return f"📆 {heading} · {date_label(day)}"


def text_day_status(status):
    return status if status.startswith(("Перерыв", "Пары закончились", "Все пары отменены")) else ""


def teacher_label(value):
    names = (value or "").split()
    return names[0] + " " + " ".join(f"{word[0]}." for word in names[1:]) if len(names) == 3 else value


def timetable_row(lesson, tz):
    start = datetime.fromtimestamp(lesson["starts"], tz)
    end = datetime.fromtimestamp(lesson["ends"], tz)
    subject, room, test, eios = lesson_labels(lesson["subject"], lesson.get("room"))
    match = re.search(r"\s*\(([^()]*)\)$", subject)
    kind = LESSON_TYPES.get(match[1].strip(". ").lower()) if match else None
    if kind:
        subject = subject[:match.start()].strip()
    return {"number": lesson["number"], "time": f"{start:%H:%M} – {end:%H:%M}", "subject": subject,
            "teacher": teacher_label(lesson.get("teacher") or ""), "kind": kind or lesson.get("kind") or "",
            "room": room, "status": lesson.get("status", "normal"), "test": test, "eios": eios}


def day_status(lessons, day, now):
    if day != now.date() or not lessons:
        return ""
    active = [lesson for lesson in lessons if lesson["status"] != "cancelled"]
    if not active:
        return "Все пары отменены"
    stamp = now.timestamp()
    for index, lesson in enumerate(active):
        if lesson["starts"] <= stamp < lesson["ends"]:
            subject, _, _, _ = lesson_labels(lesson["subject"])
            return f"Текущая пара · {lesson['number']}. {subject}"
        if stamp < lesson["starts"]:
            clock = datetime.fromtimestamp(lesson["starts"], now.tzinfo)
            prefix = "Перерыв" if index else "До начала занятий"
            return f"{prefix} · пара №{lesson['number']} в {clock:%H:%M}"
    return "Пары закончились"
