from datetime import date
from io import BytesIO

from openpyxl import load_workbook
from PIL import Image
import pytest

from app.core import beta, groups
from app.core.db import encode, utc_now
from app.core.user_logs import clear
from app.render.holidays import orthodox_easter, theme_for
from app.render.timetable import render_timetable
from app.study import grades
from app.study.attendance import add_names, link_student, list_students, set_attendance, get_month_attendance
from app.study.attendance_xlsx import make_register


async def test_username_roster_alphabetical_excel_preserves_attendance(database):
    db, _ = database
    group_id = await groups.ensure_group(db, "ТГ-1")
    await db.write("INSERT INTO users(id,group_id,username,adult_confirmed_at,timezone) "
                   "VALUES(41,?,'sample_user',1,'Europe/Moscow')", (group_id,))
    await set_attendance(db, group_id, 41, 2026, 12, 1, 2, "gray")
    await add_names(db, group_id, "Яковлев Олег Степанович")
    await link_student(db, group_id, "@only_username")
    await link_student(db, group_id, "@sample_user", "Абрамова Анна Юрьевна")
    await db.write("UPDATE groups SET roster_mode='username' WHERE id=?", (group_id,))
    roster = await list_students(db, group_id)
    assert [row["name"] for row in roster] == ["@only_username", "@sample_user", "Яковлев Олег Степанович"]
    students = await list_students(db, group_id, export=True)
    marks = await get_month_attendance(db, group_id, 2026, 12)
    group = await db.one("SELECT * FROM groups WHERE id=?", (group_id,))
    book = load_workbook(BytesIO(make_register(group, students, marks, date(2026, 12, 10))))
    assert [book.active.cell(row, 2).value for row in (5, 6, 7)] == [
        "Абрамова Анна Юрьевна", "Яковлев Олег Степанович", None]
    assert book.active["C5"].value == "н"


async def test_grades_are_published_once_and_scoped_to_recipient(database):
    db, _ = database
    gid = await groups.ensure_group(db, "ТГ-2")
    other_gid = await groups.ensure_group(db, "ТГ-3")
    for uid in (30, 31, 32):
        await db.write("INSERT INTO users(id,group_id,username,adult_confirmed_at,timezone) VALUES(?,?,?,1,'Europe/Moscow')",
                       (uid, gid, f"sample_{uid}"))
    await groups.set_elder(db, gid, 30, None, None)
    await link_student(db, gid, "@sample_31", "Тестова Анна Олеговна")
    await db.write("UPDATE users SET username=NULL WHERE id=32")
    await add_names(db, gid, "Примерова Ирина Юрьевна")
    await link_student(db, gid, "32", "Примерова Ирина Юрьевна")
    roster = await list_students(db, gid, detailed=True)
    entries = grades.photo_rows(["1. Тестова Анна Олеговна 5", "2. Примерова Ирина Юрьевна 4 5"], roster)
    assert [(row["uid"], row["grade"]) for row in entries] == [(31, "5"), (32, "")]
    draft = {"id": "testbatch", "subject": "Русский язык", "rows": entries}
    elder = {"id": 30, "group_id": gid}
    with pytest.raises(ValueError):
        await grades.publish(db, elder, draft, (True, "[]"))
    assert not await db.rows("SELECT * FROM outbox")
    entries[1]["grade"] = "4"
    await db.write("INSERT INTO user_bans VALUES(32,?)", (utc_now(),))
    with pytest.raises(ValueError):
        await grades.publish(db, elder, draft, (True, "[]"))
    assert not await db.rows("SELECT * FROM grade_records")
    await db.write("DELETE FROM user_bans WHERE user_id=32")
    assert await grades.publish(db, elder, draft, (True, "[]")) == 2
    assert await grades.publish(db, elder, draft, (True, "[]")) == 2
    assert len(await db.rows("SELECT * FROM outbox")) == 2
    first = {"id": 31, "group_id": gid}
    second = {"id": 32, "group_id": gid}
    subject = (await grades.subjects(db, first))[0]["id"]
    assert [row["grade"] for row in await grades.by_subject(db, first, subject)] == ["5"]
    assert not await grades.by_subject(db, second, subject)
    assert not await grades.by_subject(db, first | {"group_id": other_gid}, subject)


def test_ocr_grades_keep_row_numbers_and_table_labels_out_of_marks():
    roster = [{"id": 11, "telegram_id": 11, "fio": "Тестова Анна Олеговна", "alias": "@test_anna", "name": "Анна"}]
    entries = grades.photo_rows([
        "Ведомость по предмету Математика", "Оценки 2 3 4 5", "Итого студентов 5",
        "№ 3 Тестова Анна Олеговна не зачёт", "4. Тестова Анна Олеговна 13 . 4 . 2026",
        "(@test_anna) (5−)", "Тестова Анна Олеговна 3 4", "5. Тестова А. О. 5",
        "Тестова Анна Олеговна н / а",
    ], roster)
    assert [(row["uid"], row["grade"]) for row in entries] == [
        (11, "незачёт"), (11, ""), (11, "5-"), (11, ""), (None, "5"), (11, "н/а"),
    ]
    assert "несколько оценок" in entries[3]["issue"]
    assert not grades.photo_rows(["Ведомость", "Оценки 5"], roster)


async def test_ban_takes_precedence_over_allowlist_and_beta(database):
    db, settings = database
    await db.write("INSERT INTO users(id,adult_confirmed_at,timezone) "
                   "VALUES(41,1,'Europe/Moscow'),(42,1,'Europe/Moscow')")
    await db.write("INSERT INTO user_bans VALUES(41,?)", (utc_now(),))
    settings = settings.model_copy(update={"allowed_user_ids": "41"})
    assert not beta.admitted({"id": 41, "banned": True, "invited": True}, settings, True)
    assert await db.rows(f"SELECT id FROM users u WHERE {beta.AUDIENCE}", (True, encode([41]))) == [{"id": 42}]


def test_log_cleanup_is_scoped_and_preserves_legacy_records(tmp_path):
    keeper = "2026-12-10 12:00:00,000 INFO sample [tg_user=411] Keep\n"
    legacy = "2026-12-10 12:00:00,000 INFO sample Legacy record 41\n"
    remove = "2026-12-10 12:00:00,000 ERROR sample [tg_user=41] Delete\n Exception detail\n"
    (tmp_path / "bot.log").write_text(keeper + remove + legacy, encoding="utf-8")
    (tmp_path / "bot.log.1").write_text(remove + keeper, encoding="utf-8")
    assert clear(tmp_path, 41) == 2
    assert (tmp_path / "bot.log").read_text(encoding="utf-8") == keeper + legacy
    assert (tmp_path / "bot.log.1").read_text(encoding="utf-8") == keeper


def test_holidays_use_class_date_and_render_real_winter_frames(monkeypatch):
    from app.render import snowfall

    monkeypatch.setattr(snowfall, "which", lambda _: None)
    day = date(2026, 12, 10)
    assert theme_for(day, True) == "winter"
    assert theme_for(day, False) == ""
    assert theme_for(date(2027, 5, 9), True) == "victory"
    assert theme_for(date(2027, 2, 17), True) == "hearts"
    assert theme_for(date(2027, 2, 18), True) == "winter"
    assert theme_for(date(2027, 6, 12), False) == ""
    assert orthodox_easter(2027) == date(2027, 5, 2)
    assert theme_for(orthodox_easter(2027), True) == "easter"
    lessons = [{"number": 1, "time": "09:40–11:10", "subject": "История", "teacher": "Примеров Иван",
                "room": "2", "kind": "занятие", "status": "normal"}]
    image = Image.open(BytesIO(render_timetable("ТГ-2", "10.12", lessons, True, "winter")))
    assert image.format == "GIF" and image.n_frames > 125 and image.info["duration"] == 20
    image = Image.open(BytesIO(render_timetable("ТГ-2", "10.12", [], True, "winter")))
    assert image.format == "JPEG"


def test_snow_video_has_60_fps(tmp_path):
    import json
    from shutil import which
    import subprocess

    from app.render import snowfall

    probe = which("ffprobe")
    if not probe or not which("ffmpeg"):
        pytest.skip("FFmpeg and ffprobe are needed to verify the MP4")
    target = tmp_path / "snow.mp4"
    target.write_bytes(snowfall.encode(Image.new("RGB", (480, 300), (31, 35, 44))))
    metadata = subprocess.check_output(
        [probe, "-v", "error", "-show_entries", "stream=codec_name,avg_frame_rate,nb_frames", "-of", "json", str(target)],
        timeout=10)
    assert json.loads(metadata)["streams"] == [{"codec_name": "h264", "avg_frame_rate": "60/1", "nb_frames": "180"}]
