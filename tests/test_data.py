from datetime import datetime, timedelta, time
from io import BytesIO
import sqlite3
from zoneinfo import ZoneInfo
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from app.core.db import backup, checked_copy, utc_now
from app.core.jobs import DEFAULTS, quiet_end
from app.homework.service import extract_due, next_lesson
from app.render.cards import render
from app.schedule.importers import read_import
from app.schedule.models import Lesson
from app.schedule.service import Schedule
from app.study.files import Fragment, InvalidFile, check_file
from app.study.service import delete_user, save_material, search, sm2


TZ = ZoneInfo("Europe/Moscow")


async def test_schedule_versions_next_lesson_and_change(database):
    db, _ = database
    group = await db.write("INSERT INTO groups(name) VALUES('Группа')")
    await db.write("INSERT INTO users(id,group_id,timezone,consent) VALUES(3,?,'Europe/Moscow',1)", (group,))
    day = datetime.now(TZ).date() + timedelta(days=1)
    item = Lesson.from_local(day, time(9), time(10), 1, "ТГП", TZ, room="81")
    schedule = Schedule(db)
    assert await schedule.publish(group, [item], "файл администратора") == 0
    assert await next_lesson(db, group, "ТГП") == item.starts
    cancelled = Lesson.from_local(day, time(9), time(10), 1, "ТГП", TZ, room="81", status="cancelled")
    assert await schedule.publish(group, [cancelled], "файл администратора") == 1
    assert await next_lesson(db, group, "ТГП") is None
    assert await schedule.publish(group, [cancelled], "файл администратора") == 0
    outbox = await db.rows("SELECT * FROM outbox")
    assert len(outbox) == 1


def test_relative_deadlines():
    monday = datetime(2026, 12, 7, 9, tzinfo=TZ)
    until_friday = extract_due("до пятницы", monday)
    assert datetime.fromtimestamp(until_friday, TZ).isoformat() == "2026-12-11T23:59:00+03:00"
    assert extract_due("К следующей паре", monday, 200) == 200
    assert extract_due("31.02.2026", monday) is None


def test_xlsx_recurring_odd():
    book = Workbook()
    sheet = book.active
    sheet.append(["from","to","weekday","parity","number","start","end","subject","teacher","room","status"])
    sheet.append(["2026-09-01","2026-09-27",2,"odd",1,"8:00","9:30","ТГП","","4","normal"])
    stream = BytesIO()
    book.save(stream)
    lessons = read_import("test.xlsx", stream.getvalue(), TZ)
    assert [datetime.fromtimestamp(row.starts,TZ).day for row in lessons] == [1,15]


def test_quiet_hours_and_sm2():
    night = datetime(2026, 12, 7, 23, 28, tzinfo=TZ)
    assert quiet_end(night, DEFAULTS).isoformat() == "2026-12-08T07:00:00+03:00"
    assert quiet_end(night.replace(hour=9), DEFAULTS) is None
    assert sm2(0,0,2.5,5).interval == 1
    assert sm2(1,1,2.6,4).interval == 6
    assert sm2(5,55,2.5,1).repetitions == 0


async def test_fts_privacy_delete_and_backup(database):
    db, settings = database
    for uid in (12, 13):
        await db.write("INSERT INTO users(id,timezone) VALUES(?,'Europe/Moscow')", (uid,))
    await save_material(db, 12, None, "Конституция", "Личный PDF", [Fragment("стр. 1","Редакция и источники права")])
    assert await search(db, 12, None, "Конститу")
    assert not await search(db, 13, None, "Конститу")
    await db.write("INSERT INTO ai_cache VALUES('test','user:12','{}',?)", (utc_now(),))
    path = backup(settings)
    await delete_user(db, 12)
    assert await db.one("SELECT * FROM users WHERE id=12") is None
    assert await db.one("SELECT * FROM ai_cache") is None
    assert await db.one("SELECT * FROM material_fts") is None
    recovered = settings.data_dir / "restored.sqlite"
    checked_copy(path, recovered)
    with sqlite3.connect(recovered) as conn:
        assert conn.execute("SELECT id FROM users WHERE id=12").fetchone() == (12,)


def test_render_and_reject_macro():
    image = render("Сегодня", ["Русский язык · 09:00", "Домашнее задание"])
    assert image.startswith(b"\xff\xd8") and len(image) < 600 * 1024
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("word/document.xml", "<xml/>")
        archive.writestr("word/vbaProject.bin", "fake")
    with pytest.raises(InvalidFile):
        check_file("malicious.docx", stream.getvalue())

def test_timetable_card_is_dark_glass_with_readable_text():
    from app.render.timetable import render_timetable
    from PIL import Image
    rows = [{"number": 1, "time": "09:40 – 11:10", "subject": "Теория права", "teacher": "Иванова Е. В.", "kind": "Лекция"}]
    image = Image.open(BytesIO(render_timetable("ПД26-4", "Вт, 8 декабря", rows)))
    assert image.size == (1280, 440)
    assert max(image.getpixel((20, 20))) < 60  # graphite background, not a light fill
    # the white subject text must exist on the card
    assert any(min(image.getpixel((x, y))) > 225 for x in range(402, 600, 2) for y in range(200, 280, 2))


def test_timetable_card_handles_long_text_empty_day_and_many_rows():
    from app.render.timetable import render_timetable
    from PIL import Image
    long = {"number": 1, "time": "08:30 – 10:00", "subject": "Теория государства и права и правотворчества " * 3,
            "teacher": "Абрамовский-Кузнецовский-Владимировский В. В.", "room": "214", "kind": "Лекция", "status": "cancelled"}
    assert Image.open(BytesIO(render_timetable("ПД26-4", "Пн, 7 декабря", [long]))).width == 1280
    assert Image.open(BytesIO(render_timetable("ПД26-4", "Сб, 13 декабря", []))).width == 1280
    many = [dict(long, number=index, status="normal", subject=f"Дисциплина {index}") for index in range(1, 10)]
    assert Image.open(BytesIO(render_timetable("ПД26-4", "Пн, 7 декабря", many))).height > 960


def test_group_card_marks_current_and_next_lesson():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.render.schedule_card import _moods
    tz = ZoneInfo("Europe/Moscow")
    ts = lambda h, m: int(datetime(2026, 12, 7, h, m, tzinfo=tz).timestamp())
    lessons = [{"starts": ts(8, 30), "ends": ts(10, 0), "status": "normal"},
               {"starts": ts(10, 10), "ends": ts(11, 40), "status": "normal"},
               {"starts": ts(12, 10), "ends": ts(13, 40), "status": "normal"}]
    assert _moods(lessons, ts(10, 30), True) == {0: ("done", ""), 1: ("current", "Сейчас"), 2: ("next", "Далее")}
    assert _moods(lessons, ts(10, 30), False) == {0: ("featured", "")}


def test_schedule_annotations_are_separate_from_subject_and_room():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from PIL import Image

    from app.core.jobs import Jobs
    from app.render.schedule_card import render_timetable
    from app.schedule.present import format_lesson, timetable_row
    from app.telegram.ui import Panel

    tz = ZoneInfo("Europe/Moscow")
    now = datetime(2026, 9, 9, 8, 20, tzinfo=tz)
    lesson = {
        "number": 1, "starts": int(now.timestamp()) - 1200, "ends": int(now.timestamp()) + 4200,
        "subject": "ТЕСТ ''История & право'", "teacher": "Иванов И. И.",
        "room": "109 · с прим ЭИОС", "status": "normal",
    }
    row = timetable_row(lesson, tz)
    assert row["subject"] == "История & право" and row["room"] == "109"
    assert row["test"] and row["eios"]
    text = format_lesson(lesson, tz)
    assert "'" not in text and text.splitlines()[0].endswith("🔴 ТЕСТ · 💻 ЭИОС")
    assert [part.type for part in Panel(None, None, None)._entities(text, True)] == ["bold", "italic"]
    html = Jobs._lesson_html(lesson, tz)
    assert "История &amp; право · 🔴 ТЕСТ · 💻 ЭИОС" in html
    assert "<i>Ауд. 109 · Иванов И. И.</i>" in html

    image = Image.open(BytesIO(render_timetable("Тестовая группа", "Ср, 9 сентября", [lesson], now=now)))
    assert any(r > g + 55 and r > b + 40 for r, g, b in image.crop((400, 184, 905, 335)).get_flattened_data())
    assert any(b > r + 30 for r, g, b in image.crop((966, 184, 1210, 335)).get_flattened_data())


def test_schedule_removes_stray_apostrophes_from_new_and_saved_subjects():
    from dataclasses import asdict
    from datetime import date, time
    from zoneinfo import ZoneInfo

    from app.schedule.models import Lesson
    from app.schedule.present import format_lesson, timetable_row

    tz = ZoneInfo("Europe/Moscow")
    title = "Английский язык · O'Connor"
    raw = "  ' ’ " + title
    lesson = Lesson.from_local(date(2026, 12, 9), time(8), time(9, 30), 1, raw, tz)
    assert lesson.subject == title
    saved = dict(asdict(lesson), subject=raw)
    assert timetable_row(saved, tz)["subject"] == title
    assert format_lesson(saved, tz).endswith(title)
