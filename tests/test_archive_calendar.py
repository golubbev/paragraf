from datetime import date, time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from app.homework.calendar import read_assignments, import_assignments
from app.schedule.archive import Archive, group_key, published_window, short_group
from app.schedule.importers import merge_published_schedules, split_days
from app.schedule.models import Lesson


def test_group_alias_and_academic_year():
    assert group_key("ПД26-4") == group_key("06-кПДо26-04")
    assert short_group("06-кЮРо26-11") == "ЮР26-11"
    assert published_window("СПО 30.11-30.12.pdf PDF", 2026) == (date(2026, 11, 30), date(2026, 12, 30))
    assert published_window("СПО 20.12-10.01.pdf PDF", 2026) == (date(2026, 12, 20), date(2027, 1, 10))


async def test_calendar_tasks_private_idempotent(database):
    db, _ = database
    for uid in (12, 13):
        await db.write("INSERT INTO users(id,timezone) VALUES(?,'Europe/Moscow')", (uid,))
    raw = "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VTODO", "UID:mock-work",
        "DUE;VALUE=DATE:20261214", "SUMMARY:Практикум",
        "X-MOODLE-COURSENAME:Теория права", "DESCRIPTION:<p>Прочитать текст</p> https://example.org/token",
        "END:VTODO", "BEGIN:VEVENT", "UID:mock-meeting", "DTSTART:20261215T130000Z",
        "SUMMARY:Встреча", "END:VEVENT", "BEGIN:VEVENT", "UID:moodle-assignment",
        "DTSTART:20261215T130000Z", "CATEGORIES:assign", "SUMMARY:Задача 2", "END:VEVENT", "END:VCALENDAR", "",
    ]).encode()
    records = read_assignments(raw, ZoneInfo("Europe/Moscow"))
    assert len(records) == 2 and "example.org" not in records[0][2]
    assert await import_assignments(db, 12, records) == 2
    assert await import_assignments(db, 12, records) == 0
    await db.write("UPDATE homework SET status='done' WHERE user_id=12 AND subject='Теория права'")
    changed = read_assignments(raw.replace(b"20261214", b"20261217"), ZoneInfo("Europe/Moscow"))
    assert await import_assignments(db, 12, changed) == 1
    row = await db.one("SELECT status,due FROM homework WHERE user_id=12 AND subject='Теория права'")
    assert row == {"status": "done", "due": changed[0][3]}
    assert await db.rows("SELECT * FROM homework WHERE user_id=13") == []


def test_pdf_glued_numbers_belong_to_separate_rows():
    from types import SimpleNamespace
    from app.schedule.importers import numbered_rows
    boxes = [(68, 153, 71, 157), (68, 140, 71, 144), (320, 140, 323, 144)]
    text = SimpleNamespace(get_charbox=boxes.__getitem__)
    assert numbered_rows(text, "512", 67) == [(155, 5), (142, 1)]


def test_pdf_date_band_accepts_two_row_heights_after_rotated_label():
    first, second = date(2026, 12, 1), date(2026, 12, 2)
    rows = [(650, 1), (637, 2), (621, 3), (608, 1), (595, 2)]
    assert split_days([(640, first), (595, second)], rows) == [rows[:3], rows[3:]]


def test_published_schedule_retains_extra_day_and_prefers_its_own_file():
    tz = ZoneInfo("Europe/Moscow")
    first, last, extension = (date(2026, 12, day) for day in (7, 12, 14))
    old = Lesson.from_local(first, time(9), time(10), 1, "Практикум", tz)
    spillover = Lesson.from_local(extension, time(9), time(10), 1, "Семинар", tz)
    canonical = Lesson.from_local(extension, time(10), time(11), 2, "Лекция", tz)
    assert merge_published_schedules([(first, last, [old, spillover])], tz) == [old, spillover]
    assert merge_published_schedules([(first, last, [old, spillover]),
                                      (extension, extension, [canonical])], tz) == [old, canonical]


async def test_archive_uses_latest_older_files_if_a_course_has_no_current_schedule():
    listing = {
        "root": {"major": "40.02.04 Юриспруденция Shared folder"},
        "major": {"course": "3 курс Shared folder"},
        "course": {"older": "СПО 05.10-31.10.pdf PDF", "a": "2 поток 02.11-23.11.pdf PDF",
                   "b": "1 поток 02.11-23.11.pdf PDF"},
    }
    official = SimpleNamespace(roots=AsyncMock(return_value={"9": "root"}),
                               listing=AsyncMock(side_effect=listing.__getitem__))
    archive = Archive(official)
    files = await archive.files("40.02.04", 3, date(2026, 12, 9), 2026)
    assert {item[0] for item in files} == {"a", "b"}


async def test_schedule_distinguishes_unpublished_day_from_gap_between_published_days(database):
    from app.schedule.service import Schedule

    db, _ = database
    group = await db.write("INSERT INTO groups(name) VALUES('Тестовая группа')")
    tz = ZoneInfo("Europe/Moscow")
    schedule = Schedule(db)
    start, gap, end, unknown = (date(2026, 12, day) for day in (7, 8, 9, 10))
    await schedule.publish(group, [
        Lesson.from_local(day, time(9), time(10), 1, "Практикум", tz) for day in (start, end)
    ], "проверка")
    assert await schedule.period_covered(group, gap, tz)
    assert not await schedule.period_covered(group, unknown, tz)
