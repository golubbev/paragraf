from datetime import date, datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

from app.core.groups import ensure_group
from app.schedule.present import day_status
from app.study.attendance import add_names, get_month_attendance, list_students, set_attendance
from app.study.attendance_xlsx import make_register
from app.telegram.emoji import CustomEmoji
from app.telegram.ui import Panel


async def test_register_repeated_names_marks_and_month_end(database):
    db, _ = database
    gid = await ensure_group(db, "Тест")
    names = "\n".join(f"Студент {i:02}" for i in range(31))
    await add_names(db, gid, names)
    await add_names(db, gid, names.upper())
    students = await list_students(db, gid)
    assert len(students) == 31
    sid = students[0]["id"]
    await set_attendance(db, gid, sid, 2026, 12, 31, 1, "white")
    await set_attendance(db, gid, sid, 2026, 12, 31, 2, "gray")
    await set_attendance(db, gid, students[-1]["id"], 2026, 12, 1, 1, "white")
    marks = await get_month_attendance(db, gid, 2026, 12)
    assert len(marks) == 2
    group = await db.one("SELECT * FROM groups WHERE id=?", (gid,))
    book = load_workbook(BytesIO(make_register(group, students, marks, date(2026, 12, 31))))
    assert len(book.worksheets) == 1
    sheet = book.active
    assert sheet["AG3"].value == 31 and sheet["AG5"].value == "н"
    assert [sheet.cell(5, c).value for c in (34,35,36)] == [4,4,0]
    assert sheet["A35"].value == 31 and sheet["B35"].value == students[-1]["name"]
    assert sheet["C35"].value == "н"
    assert [sheet.cell(36, c).value for c in (34,35,36)] == [6,4,2]
    assert sheet["A36"].value is None and sheet["B36"].value is None
    assert sheet.page_setup.fitToWidth == sheet.page_setup.fitToHeight == 1
    assert sheet.print_area.endswith("$A$1:$AJ$38")

    extra = [dict(id=i, name=f"Участник {i}") for i in range(32, 63)]
    large = load_workbook(BytesIO(make_register(group, students + extra, marks, date(2026, 12, 31)))).active
    assert large["A66"].value == 62
    assert [item.id for item in large.row_breaks.brk] == [35]
    assert large.print_title_rows == "$1:$4"
    assert large.page_setup.fitToHeight == 0


def test_status_boundaries_and_telegram_entities():
    now = datetime(2026, 12, 9, 8, tzinfo=ZoneInfo("Europe/Moscow"))
    ts = now.timestamp()
    lessons = [dict(starts=ts, ends=ts+5400, status="replaced", number=1, subject="А & Б"),
               dict(starts=ts+6000, ends=ts+11400, status="normal", number=2, subject="В")]
    for seconds, expected in [(-1, "До начала"), (0, "Текущая пара"), (5400, "Перерыв"), (11400, "Пары закончились")]:
        assert day_status(lessons, now.date(), now+timedelta(seconds=seconds)).startswith(expected)
    assert not day_status(lessons, now.date()+timedelta(days=1), now)
    emoji = CustomEmoji()
    emoji.enabled, emoji.ids = True, {"📅": "123"}
    text = "📅 Группа\n\n1. 08:00–09:30 А < Б\n101"
    entities = Panel(None, None, None, emoji)._entities(text, True) + emoji.render(text)[1]
    assert {e.type for e in entities} == {"custom_emoji", "bold", "italic"}
    assert next(e for e in entities if e.type == "custom_emoji").length == 2
