from datetime import datetime, time, timedelta
import json
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.ai.router import AIRouter
from app.core.db import encode, utc_now
from app.core.jobs import Jobs, Notice
from app.render.cards import Renderer
from app.schedule.models import Lesson
from app.schedule.service import Schedule
from app.telegram.bot import TelegramApp
import httpx


class FakeBot:
    def __init__(self):
        self.counter = 0
        self.markup = {}
        self.sent = []
        self.deleted = set()

    async def send_message(self, uid, text, reply_markup=None, **kwargs):
        self.counter += 1
        self.sent.append((uid, text))
        self.markup[self.counter] = reply_markup
        return SimpleNamespace(message_id=self.counter)

    async def edit_message_text(self, text, chat_id, message_id, reply_markup, **kwargs):
        self.markup[message_id] = reply_markup
        return SimpleNamespace(message_id=message_id)

    async def send_photo(self, uid, photo, caption, reply_markup, **kwargs):
        message = await self.send_message(uid, caption, reply_markup)
        message.photo = [SimpleNamespace(file_id="photo_mock")]
        return message

    async def send_animation(self, uid, animation, caption, reply_markup, **kwargs):
        message = await self.send_message(uid, caption, reply_markup)
        message.animation = SimpleNamespace(file_id="animation_mock")
        return message

    async def edit_message_media(self, chat_id, message_id, media, reply_markup, **kwargs):
        message = await self.edit_message_text(media.caption, chat_id, message_id, reply_markup)
        message.photo = [SimpleNamespace(file_id="photo_mock")]
        return message

    async def delete_message(self, uid, message):
        self.deleted.add(message)

    async def pin_chat_message(self, chat_id, message_id, disable_notification=False):
        self.pinned = (chat_id, message_id)
        return SimpleNamespace(message_id=message_id)

    async def unpin_chat_message(self, chat_id, message_id):
        if getattr(self, "pinned", None) == (chat_id, message_id):
            self.pinned = None


def incoming(uid, text):
    return SimpleNamespace(from_user=SimpleNamespace(id=uid), text=text, document=None,
                           photo=None, voice=None, caption=None, message_id=10001)


async def tap(app, uid, action, saved=None):
    state = saved or await app.panel.current(uid)
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=uid), message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=state["message"]),
        data=f"p:{state['nonce']}:{action}", answer=AsyncMock(),
    )
    await app.callback(callback)
    callback.answer.assert_awaited_once()


async def confirmed(db, *ids):
    for uid in ids:
        await db.write("UPDATE users SET adult_confirmed_at=1,consent=1 WHERE id=?", (uid,))
        await db.write("INSERT INTO invites(digest,expires,used_by) VALUES(?,0,?)", (f"confirmed-fixture-{uid}", uid))


async def test_invited_panel_homework_and_stale_callbacks(database):
    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7", "pilot_ids": "8"})
    bot = FakeBot()
    schedule = Schedule(db)
    async with httpx.AsyncClient() as client:
        router = AIRouter(db, settings, client)
        jobs = Jobs(bot, db, schedule, None, settings)
        app = TelegramApp(bot, db, schedule, None, router, jobs, Renderer(), settings)
        tz = ZoneInfo("Europe/Moscow")
        day = datetime.now(tz).date()
        lesson = Lesson.from_local(day, time(9), time(10), 1, "ТГП", tz)
        find = AsyncMock(return_value=("06-кПДо26-4", [lesson]))
        app.archive = SimpleNamespace(group=find)
        await app.start(incoming(8, "/start"))
        state = await app.panel.current(8)
        assert state["mode"] == "group_find" and state["actions"] == ["university_schedule"]
        await app.message(incoming(8, "ПД26-4"))
        find.assert_awaited_once_with("ПД26-4")
        assert (await db.one("SELECT name FROM groups"))["name"] == "06-кПДо26-4"
        old = await app.panel.current(8)
        assert old["actions"] == [f"day.{day + timedelta(days=1)}", "week", "homework", "grades", "study", "settings"]
        assert old["media"] is True
        assert bot.markup[old["message"]].inline_keyboard[0][0].url == "https://t.me/glbbv"
        await tap(app, 8, "admin")
        assert await app.panel.current(8) == old
        await tap(app, 8, "week")
        await tap(app, 8, "schedule_format.text.week.0")
        await tap(app, 8, "nav_back")
        plain = await app.panel.current(8)
        assert not plain["media"] and "homework" in plain["actions"]
        assert bot.markup[plain["message"]].inline_keyboard[0][0].url == "https://t.me/glbbv"
        assert "ТГП" in bot.sent[-1][1]
        await tap(app, 8, "week")
        await tap(app, 8, "schedule_format.card.week.0")
        await tap(app, 8, "nav_back")
        assert (await app.panel.current(8))["media"]
        await tap(app, 8, "homework")
        list_panel = await app.panel.current(8)
        assert "eios" not in list_panel["actions"] and "hw_add" not in list_panel["actions"]
        await tap(app, 8, "hw_add")
        assert await app.panel.current(8) == list_panel
        assert not await db.rows("SELECT * FROM group_homework")
        for _ in range(10):
            home = await app.panel.current(8)
            await tap(app, 8, "homework")
            await tap(app, 8, "nav_back")
            assert (await app.panel.current(8))["nonce"] != home["nonce"]
        await app.start(incoming(9, "/start"))
        assert await db.one("SELECT id FROM users WHERE id=9") is None


async def test_outbox_deduplicates_across_workers(database):
    db, settings = database
    bot = FakeBot()
    schedule = Schedule(db)
    await db.write("INSERT INTO users(id,timezone,settings) VALUES(7,'Europe/Moscow',?)",
                   (encode({"quiet_start": "00:00", "quiet_end": "00:00"}),))
    await confirmed(db, 7)
    first = Jobs(bot, db, schedule, None, settings)
    stamp = utc_now()
    for _ in range(2):
        await first.enqueue(7, Notice("homework", "same", stamp, "Срок ДЗ"))
    await first.deliver(stamp)
    again = Jobs(bot, db, schedule, None, settings)
    await again.deliver(stamp + 30)
    assert bot.sent == [(7, "Срок ДЗ")]


async def test_answered_homework_notice_cleans_only_the_question(database):
    from app.core.groups import ensure_group

    db, settings = database
    gid = await ensure_group(db, "ПД26-4")
    await db.write("INSERT INTO users(id,group_id,timezone,role) VALUES(8,?,'Europe/Moscow','elder')", (gid,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    await app.start(incoming(8, "/start"))

    async def answer(notices, choice):
        stamp = utc_now()
        for kind, key, body in notices:
            await jobs.enqueue(8, Notice(kind, key, stamp, body))
        rows = await db.rows("SELECT * FROM outbox WHERE user_id=8 AND status='pending' ORDER BY id")
        await jobs.send_batch(8, [(row, json.loads(row["payload"])) for row in rows], stamp)
        message_id = bot.counter
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=8), answer=AsyncMock(),
            message=SimpleNamespace(chat=SimpleNamespace(id=8), message_id=message_id, text=bot.sent[-1][1]),
            data=f"n:{rows[0]['id']}:{choice}",
        )
        await app.callback(query)
        await app.callback(query)
        row = await db.one("SELECT status FROM outbox WHERE id=?", (rows[0]["id"],))
        assert row["status"] == "responded"
        return message_id

    standalone = await answer([("after", "after:1", "Задали ДЗ? · Литература")], "no")
    assert standalone in bot.deleted
    edits = AsyncMock(wraps=bot.edit_message_text)
    bot.edit_message_text = edits
    digest = await answer([("homework", "reminder:2", "Срок ДЗ"),
                           ("after", "after:2", "Задали ДЗ? · Литература")], "add")
    assert digest not in bot.deleted
    assert any(call.args == ("Срок ДЗ",) and call.kwargs["message_id"] == digest
               for call in edits.await_args_list)
    state = await app.panel.current(8)
    assert state["mode"] == "hw_add" and state["prompt_subject"] == "Литература"


async def test_group_binds_from_title_and_sends_schedule(database):
    db, settings = database
    await db.write("INSERT INTO users(id,timezone) VALUES(7,'Europe/Moscow')")
    await confirmed(db, 7)
    bot = FakeBot()
    schedule = Schedule(db)
    async with httpx.AsyncClient() as client:
        router = AIRouter(db, settings, client)
        jobs = Jobs(bot, db, schedule, None, settings)
        app = TelegramApp(bot, db, schedule, None, router, jobs, Renderer(), settings)
        tz = ZoneInfo("Europe/Moscow")
        day = datetime.now(tz).date()
        lesson = Lesson.from_local(day, time(9), time(10), 1, "ТГП", tz)
        app.archive = SimpleNamespace(group=AsyncMock(return_value=("06-кПДо26-4", [lesson])))
        event = SimpleNamespace(chat=SimpleNamespace(id=-1001, type="supergroup", title="ПД26-4 · юристы"),
                                new_chat_member=SimpleNamespace(status="member"), from_user=SimpleNamespace(id=7))
        await app.member(event)
        row = await db.one("SELECT * FROM chats WHERE chat_id=-1001")
        assert not row["group_id"] and row["active"] == 1 and row["bot_admin"] == 0
        assert not bot.sent
        event.new_chat_member.status = "administrator"
        await app.member(event)
        row = await db.one("SELECT * FROM chats WHERE chat_id=-1001")
        assert row["group_id"] and row["bot_admin"] == 1
        assert bot.pinned == (-1001, 1)
        assert "ПД26-4" in bot.sent[-1][1]
        await app.member(SimpleNamespace(chat=SimpleNamespace(id=-1001, type="supergroup", title="ПД26-4"),
                                         new_chat_member=SimpleNamespace(status="left")))
        assert (await db.one("SELECT active FROM chats WHERE chat_id=-1001"))["active"] == 0
        jobs.archive = SimpleNamespace(group=AsyncMock(return_value=("06-кПДо26-4", [lesson])))
        await jobs.refresh_due()
        jobs.archive.group.assert_not_awaited()
        await app.member(event)
        await jobs.refresh_due()
        jobs.archive.group.assert_awaited_once_with("06-кПДо26-4")


async def test_falls_back_to_text_on_render_error(database):
    from app.telegram.ui import Panel, Screen
    db, _ = database
    await db.write("INSERT INTO users(id,timezone) VALUES(8,'Europe/Moscow')")
    bot = FakeBot()
    renderer = SimpleNamespace(card=AsyncMock(side_effect=OSError))
    panel = Panel(bot, db, renderer)
    await panel.show(8, Screen("Текстовое расписание", image=("Сегодня", ["Пара"])), {})
    assert (await panel.current(8))["media"] is False
    assert bot.sent == [(8, "Текстовое расписание")]

async def test_homework_reminder_without_morning_digest(database):
    db, settings = database
    group = await db.write("INSERT INTO groups(name) VALUES('Проверочная группа')")
    options = {"notifications": ["homework"], "morning": "07:30"}
    await db.write("INSERT INTO users(id,group_id,timezone,settings) VALUES(8,?,'Europe/Moscow',?)",
                   (group, encode(options)))
    tz = ZoneInfo("Europe/Moscow")
    stamp = int(datetime(2026, 12, 8, 7, 45, tzinfo=tz).timestamp())
    due = int(datetime(2026, 12, 9, 10, tzinfo=tz).timestamp())
    await db.write("INSERT INTO homework(user_id,subject,body,due) VALUES(8,'Право','Практикум',?)", (due,))
    jobs = Jobs(FakeBot(), db, Schedule(db), None, settings)
    user = await db.one("SELECT * FROM users WHERE id=8")
    await jobs.prepare(user, stamp)
    await jobs.prepare(user, stamp)
    records = await db.rows("SELECT payload FROM outbox")
    assert len(records) == 1 and "Практикум" in records[0]["payload"]


async def test_group_card_failure_preserves_schedule_text(database):
    from app.core.groups import ensure_group, upsert_chat, bind_chat
    db, settings = database
    import asyncio
    identifiers = await asyncio.gather(*(ensure_group(db, "06-кПДо26-4") for _ in range(3)))
    assert len(set(identifiers)) == 1
    group = identifiers[0]
    await upsert_chat(db, -200, "ПД26-4")
    await bind_chat(db, -200, group)
    tz = ZoneInfo("Europe/Moscow")
    day = datetime.now(tz).date()
    lesson = Lesson.from_local(day, time(9), time(10), 1, "ТГП", tz)
    schedule = Schedule(db)
    await schedule.publish(group, [lesson], "проверка")
    bot = FakeBot()
    renderer = SimpleNamespace(timetable=AsyncMock(side_effect=OSError))
    jobs = Jobs(bot, db, schedule, None, settings, renderer=renderer)
    await jobs.send_chat_schedule(-200, day)
    assert bot.sent and "ТГП" in bot.sent[-1][1]


async def test_elder_can_record_attendance_and_download_template(database):
    from io import BytesIO
    from openpyxl import load_workbook
    from app.core.groups import ensure_group
    from app.study.attendance import get_attendance, set_attendance

    db, settings = database
    gid = await ensure_group(db, "Учебная группа")
    await db.write("INSERT INTO users(id,group_id,timezone,settings,consent) VALUES(8,?,'Europe/Moscow',?,1)",
                   (gid, encode({"leader_for": gid})))
    await db.write("UPDATE groups SET elder_name='Яковлева Ирина Олеговна' WHERE id=?", (gid,))
    await confirmed(db, 8)
    bot = FakeBot()
    bot.send_document = AsyncMock()
    schedule = Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(8, "/start"))
    for action in ("elder_stat", "elder_roster", "elder_roster_names"):
        await tap(app, 8, action)
    await app.message(incoming(8, "Студент А"))
    for action in ("elder_stat_view:-1", "elder_stat_mark:-1", "elder_stat_day:-1:1",
                   "elder_stat_pairs:-1:1:2", "elder_stat_set:-1:1:2:gray", "elder_stat_view:-1",
                   "elder_stat", "elder_stat_export"):
        assert action in (await app.panel.current(8))["actions"]
        await tap(app, 8, action)
        if action == "elder_stat_view:-1":
            panel = await app.panel.current(8)
            assert not any(button.url for row in bot.markup[panel["message"]].inline_keyboard for button in row)
    book = load_workbook(BytesIO(bot.send_document.await_args.args[1].data))
    assert book.active["B5"].value == "Студент А"
    assert book.active["C5"].value == "н"
    assert book.active["B6"].value == "Яковлева Ирина Олеговна"

    now = datetime.now(ZoneInfo("Europe/Moscow"))
    await set_attendance(db, gid, -1, now.year, now.month, 2, 1, "yellow")
    await app.start(incoming(8, "/start"))
    for action in ("elder_stat", "elder_stat_view:-1", "elder_stat_mark:-1", "elder_stat_day:-1:1",
                   "elder_stat_remove:-1:1"):
        assert action in (await app.panel.current(8))["actions"]
        await tap(app, 8, action)
    removed = await app.panel.current(8)
    assert "Отметка снята" in removed["nav_view"]["screen"]["text"]
    assert "elder_stat_remove:-1:1" not in removed["actions"]
    assert await get_attendance(db, gid, -1, now.year, now.month, 1) is None
    await tap(app, 8, "nav_back")
    await tap(app, 8, "elder_stat_day:-1:1")
    assert "elder_stat_remove:-1:1" not in (await app.panel.current(8))["actions"]
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_stat")
    await tap(app, 8, "elder_stat_export")
    book = load_workbook(BytesIO(bot.send_document.await_args.args[1].data))
    assert book.active["C5"].value is None
    assert book.active["D5"].value == "Н"


async def test_elder_updates_roster_names_from_attendance_list(database):
    from io import BytesIO
    import pytest
    from openpyxl import load_workbook
    from app.core.groups import ensure_group
    from app.study.attendance import add_names, get_attendance, link_student, list_students, rename_student, set_attendance

    db, settings = database
    gid = await ensure_group(db, "Учебная группа")
    other_gid = await ensure_group(db, "Другая группа")
    await db.write("INSERT INTO users(id,group_id,timezone,role,username) VALUES"
                   "(8,?,'Europe/Moscow','elder',NULL),(9,?,'Europe/Moscow','student','sample_user')", (gid, gid))
    await confirmed(db, 8)
    await link_student(db, gid, "@imported_user")
    await add_names(db, other_gid, "Тестова Ирина Олеговна")
    await set_attendance(db, gid, 9, 2026, 12, 1, 2, "gray")
    with pytest.raises(ValueError, match="Студент отсутствует"):
        await rename_student(db, other_gid, -1, "Тестов Иван Сергеевич")

    bot, schedule = FakeBot(), Schedule(db)
    bot.send_document = AsyncMock()
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)

    async def labels():
        frame = (await app.panel.current(8))["nav_view"]["screen"]
        return [label for row in frame["buttons"] for label, _ in row]

    async def profile_links():
        panel = await app.panel.current(8)
        return [(button.text, button.url)
                for row in bot.markup[panel["message"]].inline_keyboard for button in row if button.url]

    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_stat")
    assert "elder_stat_view:8" in (await app.panel.current(8))["actions"]
    assert "@imported_user — ФИО отсутствует" in await labels()
    assert "@sample_user — ФИО отсутствует" in await labels()
    await tap(app, 8, "elder_stat_view:-1")
    assert await profile_links() == [("👤 Открыть профиль", "https://t.me/imported_user?profile")]
    await tap(app, 8, "nav_back")
    await tap(app, 8, "elder_stat_names:0")
    await tap(app, 8, "elder_stat_name:-1:list")
    await app.message(incoming(8, "@wrong"))
    assert 10001 not in bot.deleted
    assert (await app.panel.current(8))["mode"] == "elder_stat_name"
    await app.message(incoming(8, "Яковлев Иван Иванович"))
    assert "@imported_user — Яковлев Иван Иванович" in await labels()
    await tap(app, 8, "nav_back")
    assert "elder_stat" in (await app.panel.current(8))["actions"]
    await tap(app, 8, "elder_stat")
    await tap(app, 8, "elder_stat_view:9")
    assert await profile_links() == [("👤 Открыть профиль", "https://t.me/sample_user?profile")]
    await tap(app, 8, "elder_stat_name:9")
    await app.message(incoming(8, "Абрамова Анна Юрьевна"))
    assert "@sample_user — Абрамова Анна Юрьевна" in (await app.panel.current(8))["nav_view"]["screen"]["text"]
    students = await list_students(db, gid, detailed=True)
    student_id = next(student["id"] for student in students if student["telegram_id"] == 9)
    assert (await get_attendance(db, gid, student_id, 2026, 12, 1))["status"] == "gray"
    assert not await get_attendance(db, gid, 9, 2026, 12, 1)

    await tap(app, 8, "nav_back")
    await tap(app, 8, "elder_stat_export")
    book = load_workbook(BytesIO(bot.send_document.await_args.args[1].data))
    assert [book.active.cell(row, 2).value for row in (5, 6)] == ["Абрамова Анна Юрьевна", "Яковлев Иван Иванович"]
    await db.write("UPDATE users SET username=NULL WHERE id=9")
    await tap(app, 8, "nav_back")
    await tap(app, 8, f"elder_stat_view:{student_id}")
    assert await profile_links() == [("👤 Открыть профиль", "tg://user?id=9")]
    await tap(app, 8, "nav_back")
    await tap(app, 8, "elder_stat_view:8")
    await tap(app, 8, "elder_stat_name:8")
    await app.message(incoming(8, "Иванова Анна Олеговна"))
    assert "Иванова Анна Олеговна" in (await app.panel.current(8))["nav_view"]["screen"]["text"]
    elders = [student for student in await list_students(db, gid, detailed=True) if student["telegram_id"] == 8]
    assert len(elders) == 1 and elders[0]["fio"] == "Иванова Анна Олеговна"


async def test_elder_can_edit_username_on_named_roster_row_and_return_to_roster(database):
    import pytest
    from app.core import groups
    from app.study import grades
    from app.study.attendance import bind_pending_usernames, get_attendance, link_student, list_students, set_attendance

    db, settings = database
    gid = await groups.ensure_group(db, "Учебная группа")
    other_gid = await groups.ensure_group(db, "Другая группа")
    await db.write("INSERT INTO users(id,group_id,timezone,role,username) VALUES "
                   "(8,?,'Europe/Moscow','elder',NULL),(9,?,'Europe/Moscow','student','checked_user'),"
                   "(10,?,'Europe/Moscow','student','other_user'),(11,?,'Europe/Moscow','student','new_account'),"
                   "(12,?,'Europe/Moscow','student','renamed_user')", (gid, gid, gid, gid, other_gid))
    await confirmed(db, 8, 9, 10, 11)
    await groups.set_elder(db, gid, 8, None, None)
    await link_student(db, gid, "@checked_user", observed_id=9)
    await link_student(db, gid, "@other_user", "Петров Олег Юрьевич")
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(8, "/start"))
    for action in ("elder_stat", "elder_roster", "elder_roster_names"):
        await tap(app, 8, action)
    await app.message(incoming(8, "Иванова Анна Олеговна"))
    await tap(app, 8, "nav_back")
    assert "elder_stat" in (await app.panel.current(8))["actions"]
    await tap(app, 8, "elder_stat")

    roster = await list_students(db, gid, detailed=True)
    named_id = next(student["id"] for student in roster if student["fio"] == "Иванова Анна Олеговна")
    imported_id = next(student["id"] for student in roster if student["telegram_id"] == 9)
    await set_attendance(db, gid, named_id, 2026, 12, 1, 2, "gray")
    await set_attendance(db, gid, imported_id, 2026, 12, 2, 1, "white")
    await tap(app, 8, f"elder_stat_view:{named_id}")
    await tap(app, 8, f"elder_stat_username:{named_id}")
    await app.message(incoming(8, "checked_user"))
    card = (await app.panel.current(8))["nav_view"]["screen"]
    assert card["reopen_target"] == f"elder_stat_view:{named_id}"
    assert "Telegram ID · 9" in card["text"]
    assert (await get_attendance(db, gid, named_id, 2026, 12, 1))["status"] == "gray"
    assert (await get_attendance(db, gid, named_id, 2026, 12, 2))["status"] == "white"
    previous_grade = grades.photo_rows(["Иванова Анна Олеговна 5"], await list_students(db, gid, detailed=True))
    await tap(app, 8, f"elder_stat_username:{named_id}")
    conflict = incoming(8, "@other_user")
    conflict.message_id = 10002
    await app.message(conflict)
    assert conflict.message_id not in bot.deleted
    assert (await app.panel.current(8))["mode"] == "elder_stat_username"
    await app.message(incoming(8, "@new_account"))
    assert "Telegram ID · 11" in (await app.panel.current(8))["nav_view"]["screen"]["text"]
    with pytest.raises(ValueError, match="Аккаунт участника изменился"):
        await grades.publish(db, await app.user(8),
                             {"id": "stale-draft", "subject": "История", "rows": previous_grade},
                             await app.jobs.access_parameters())
    assert not await db.rows("SELECT id FROM grade_records")
    await tap(app, 8, f"elder_stat_username:{named_id}")
    await app.message(incoming(8, "@renamed_user"))
    assert "Telegram ID пока не подтверждён" in (await app.panel.current(8))["nav_view"]["screen"]["text"]
    await bind_pending_usernames(db)
    assert (await db.one("SELECT telegram_id FROM attendance_roster WHERE id=?", (-named_id,)))["telegram_id"] is None

    await groups.upsert_chat(db, -200, "Учебный чат")
    await groups.bind_chat(db, -200, gid)
    await groups.set_chat_admin(db, -200, True)
    await groups.remember_chat_user(db, -200, SimpleNamespace(id=13, username="renamed_user"))
    await bind_pending_usernames(db)
    roster = await list_students(db, gid, detailed=True)
    linked = [student for student in roster if student["telegram_id"] == 13]
    assert [(student["id"], student["alias"], student["fio"]) for student in linked] == [
        (named_id, "@renamed_user", "Иванова Анна Олеговна"),
    ]
    assert linked[0]["profile_username"] is None

    await tap(app, 8, "nav_back")
    state = await app.panel.current(8)
    assert "mode" not in state and state["nav_view"]["screen"]["reopen_target"] == "elder_stat:0"
    await tap(app, 8, "nav_back")
    assert "elder_stat" in (await app.panel.current(8))["actions"]


async def test_elder_can_remove_and_restore_a_telegram_account_in_the_roster(database):
    import pytest
    from app.core import groups
    from app.study.attendance import get_attendance, link_student, list_students, set_attendance, set_roster_excluded

    db, settings = database
    gid = await groups.ensure_group(db, "Учебная группа")
    other_gid = await groups.ensure_group(db, "Другая группа")
    await db.write("INSERT INTO users(id,group_id,timezone,role,username) VALUES "
                   "(8,?,'Europe/Moscow','elder',NULL),(9,?,'Europe/Moscow','student','sample_user')", (gid, gid))
    await confirmed(db, 8, 9)
    await set_attendance(db, gid, 9, 2026, 12, 1, 2, "gray")
    await link_student(db, other_gid, "@sample_user")
    with pytest.raises(ValueError, match="Студент отсутствует"):
        await set_roster_excluded(db, other_gid, 9, excluded=True)

    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_stat")
    await tap(app, 8, "elder_stat_view:9")
    await tap(app, 8, "elder_stat_delete:9")
    await tap(app, 8, "nav_back")
    assert {row["id"] for row in await list_students(db, gid)} == {8, 9}

    await tap(app, 8, "elder_stat_delete:9")
    pending = await app.panel.current(8)
    buttons = bot.markup[pending["message"]].inline_keyboard
    assert buttons[0][0].style == "danger" and buttons[0][0].text.startswith("🗑")
    await tap(app, 8, "elder_stat_delete_yes:9")
    await tap(app, 8, "elder_stat_delete_yes:9", saved=pending)
    assert [row["id"] for row in await list_students(db, gid)] == [8]
    assert [row["id"] for row in await list_students(db, gid, removed=True)] == [9]
    assert (await app.user(9))["group_id"] == gid
    assert (await get_attendance(db, gid, 9, 2026, 12, 1))["status"] == "gray"
    assert await list_students(db, other_gid)
    assert not await link_student(db, gid, "@sample_user", observed_id=9)
    assert [row["id"] for row in await list_students(db, gid)] == [8]

    await tap(app, 8, "elder_roster")
    await tap(app, 8, "elder_stat_archive")
    await tap(app, 8, "elder_stat_restore:9")
    assert {row["id"] for row in await list_students(db, gid)} == {8, 9}
    assert not await list_students(db, gid, removed=True)
    await tap(app, 8, "nav_back")
    assert "elder_stat_archive" not in (await app.panel.current(8))["actions"]


async def test_elder_publishes_reviewed_grades_in_private_and_admin_bans(database, monkeypatch):
    from app.core.groups import ensure_group, set_elder
    from app.core.db import utc_now
    from app.study.attendance import link_student
    from app.telegram import grades

    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7"})
    gid = await ensure_group(db, "ТГ-4")
    for uid, role in ((7, "admin"), (8, "elder"), (9, "student"), (10, "student")):
        await db.write("INSERT INTO users(id,group_id,role,timezone) VALUES(?,?,?,'Europe/Moscow')", (uid, gid, role))
    await confirmed(db, 7, 8, 9, 10)
    await set_elder(db, gid, 8, None, None)
    bot = FakeBot()
    schedule = Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    student = incoming(9, "/start")
    student.from_user.username = "test_student"
    await app.start(student)
    await link_student(db, gid, "@test_student", "Тестова Анна Олеговна")
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "grade_home")
    await tap(app, 8, "grade_start")
    await app.message(incoming(8, "История"))
    monkeypatch.setattr(grades, "download", AsyncMock(return_value=b"test-image"))
    ocr = AsyncMock(side_effect=[[], [
        {"text": "Тестова Анна Олеговна 5 4", "x": 1, "y": 2, "h": 20},
    ]])
    monkeypatch.setattr(grades.grades, "windows_ocr", ocr)
    photo = incoming(8, None)
    photo.photo = [SimpleNamespace(file_unique_id="testphoto")]
    photo.message_id += 1
    await app.message(photo)
    state = await app.panel.current(8)
    assert state["mode"] == "grade_collect" and not state["grade_draft"]["photos"]
    assert "Строки не распознаны" in state["nav_view"]["screen"]["text"]
    assert photo.message_id not in bot.deleted
    await app.message(photo)
    assert (await app.panel.current(8))["grade_draft"]["photos"] == ["testphoto"]
    await app.message(photo)
    assert ocr.await_count == 2
    assert not await db.rows("SELECT * FROM outbox")
    await tap(app, 8, "grade_review")
    state = await app.panel.current(8)
    assert "grade_publish" not in state["actions"]
    assert "В строке найдено несколько оценок" in state["nav_view"]["screen"]["text"]
    await tap(app, 8, "grade_collect")
    await tap(app, 8, "nav_back")
    assert "grade_review" in (await app.panel.current(8))["actions"]
    assert "grade_edit.0" not in (await app.panel.current(8))["actions"]
    await tap(app, 8, "grade_review")
    await tap(app, 8, "grade_edit.0")
    await app.message(incoming(8, "5"))
    await tap(app, 8, "grade_publish")
    sent_before = len(bot.sent)
    await jobs.deliver(utc_now())
    assert bot.sent[sent_before:] == [(9, "Появились новые оценки. Выберите предмет в разделе «Мои оценки».")]
    await tap(app, 9, "grades")
    assert "grade_subject.1" in (await app.panel.current(9))["actions"]

    await app.start(incoming(7, "/start"))
    await tap(app, 7, "admin")
    await tap(app, 7, "admin_user_find")
    await app.message(incoming(7, "@test_student"))
    await tap(app, 7, "admin_user_ban.9")
    await tap(app, 7, "admin_user_confirm.9.ban")
    await tap(app, 9, "grade_subject.1")
    assert not (await app.panel.current(9))["actions"]
    assert await db.one("SELECT 1 FROM grade_records WHERE user_id=9")


async def test_student_opens_and_searches_group_materials_from_home(database):
    from app.core.groups import ensure_group
    from app.study.files import Fragment
    from app.study.service import save_material

    db, settings = database
    group_id = await ensure_group(db, "Тестовая группа")
    await db.write("INSERT INTO users(id,group_id,timezone,consent) VALUES(8,?,'Europe/Moscow',1)", (group_id,))
    await db.write("INSERT INTO users(id,timezone,consent) VALUES(9,'Europe/Moscow',1)")
    await confirmed(db, 8)
    await save_material(db, None, group_id, "Биология", "Клетка", [Fragment("стр. 1", "Мембрана клетки")])
    await save_material(db, 9, None, "Биология", "Чужой материал", [Fragment("стр. 1", "Мембрана")])
    bot = FakeBot()
    schedule = Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "study")
    await tap(app, 8, "materials")
    state = await app.panel.current(8)
    assert state["mode"] == "material_search"
    assert "material_open.1.0" in state["actions"] and "material_open.2.0" not in state["actions"]
    await tap(app, 8, "material_open.1.0")
    assert "Мембрана клетки" in bot.sent[-1][1]
    await tap(app, 8, "nav_back")
    await app.message(incoming(8, "Мембрана"))
    state = await app.panel.current(8)
    assert state["mode"] == "material_search"
    assert "material_open.1.0" in state["actions"] and "material_open.2.0" not in state["actions"]


async def test_elder_marks_today_without_signatures_or_date_picker(database):
    from app.core.groups import ensure_group
    from app.study.attendance import add_names

    db, settings = database
    group_id = await ensure_group(db, "Тестовая группа")
    await db.write("INSERT INTO users(id,group_id,timezone,role,consent) VALUES(8,?,'Europe/Moscow','elder',1)",
                   (group_id,))
    await add_names(db, group_id, "Студент А\nСтудент Б")
    await confirmed(db, 8)
    bot = FakeBot()
    schedule = Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(8, "/start"))
    state = await app.panel.current(8)
    assert state["actions"][0] == "elder_stat_today"
    assert state.get("mode") is None
    day = datetime.now(ZoneInfo("Europe/Moscow")).day
    for action in ("elder_stat_today", "elder_stat_pick:-1", f"elder_stat_pairs:-1:{day}:2",
                   f"elder_stat_set:-1:{day}:2:yellow"):
        assert action in (await app.panel.current(8))["actions"]
        await tap(app, 8, action)
    record = await db.one("SELECT day,pairs,status FROM attendance WHERE group_id=?", (group_id,))
    assert record == {"day": day, "pairs": 2, "status": "yellow"}
    assert "elder_stat_pick:-2" in (await app.panel.current(8))["actions"]


async def test_group_assignment_is_visible_to_new_students_and_progress_is_private(database):
    from app.core.groups import ensure_group

    db, settings = database
    group = await ensure_group(db, "Учебная группа")
    await db.write("INSERT INTO users(id,group_id,timezone,role,consent) VALUES(8,?,'Europe/Moscow','elder',1)", (group,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_hw")
    await tap(app, 8, "hw_add")
    await app.message(incoming(8, "Английский: повторите тему https://quizlet.com/123/test"))
    preview = await app.panel.current(8)
    assert preview["draft"]["subject"] == "Английский"
    await tap(app, 8, "hw_save")
    await tap(app, 8, "hw_save", preview)
    for uid in (12, 13):
        await db.write("INSERT INTO users(id,group_id,timezone,consent) VALUES(?,?,'Europe/Moscow',1)", (uid, group))
        await confirmed(db, uid)
        await app.start(incoming(uid, "/start"))
        await tap(app, uid, "homework")
        state = await app.panel.current(uid)
        assert "hw_item.-1" in state["actions"] and "hw_add" not in state["actions"]
        await tap(app, uid, "hw_item.-1")
        markup = bot.markup[(await app.panel.current(uid))["message"]]
        assert any(item.url == "https://quizlet.com/123/test" for row in markup.inline_keyboard for item in row)
    await tap(app, 12, "hw_status.-1.done")
    marks = await db.rows("SELECT user_id,status FROM group_homework_status")
    assert marks == [{"user_id": 12, "status": "done"}]


async def test_document_menu_builds_cards_and_rich_summary(database):
    from io import BytesIO
    from zipfile import ZipFile
    from app.ai.schemas import FileCard, FileCards, SourceAnswer
    from app.core.groups import ensure_group

    db, settings = database
    group = await ensure_group(db, "Учебная группа")
    await db.write("INSERT INTO users(id,group_id,timezone,consent,settings) VALUES(8,?,'Europe/Moscow',1,?)",
                   (group, encode({"ai": True})))
    await confirmed(db, 8)
    content = BytesIO()
    with ZipFile(content, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
        archive.writestr("ppt/slides/slide1.xml",
                         '<slide xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                         '<a:p><a:r><a:t>Атом состоит из ядра.</a:t></a:r></a:p></slide>')

    async def download(doc, destination, timeout):
        destination.write(content.getvalue())

    bot, schedule = FakeBot(), Schedule(db)
    bot.download = download
    bot.send_rich_message = AsyncMock(return_value=SimpleNamespace(message_id=300))
    ai = SimpleNamespace(generate=AsyncMock(side_effect=[
        FileCards(cards=[FileCard(question="Из чего состоит атом?", answer="Есть ядро.", source=1)]),
        SourceAnswer(text="Ядро <атом>", sources=[1])]))
    app = TelegramApp(bot, db, schedule, None, ai, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(8, "/start"))
    message = incoming(8, None)
    message.document = SimpleNamespace(file_name="Учебный.pptx", file_id="test-document",
                                       file_size=len(content.getvalue()), mime_type=None)
    await app.message(message)
    menu = await app.panel.current(8)
    assert menu["actions"] == ["materials", "nav_back"]
    await db.write("UPDATE users SET role='elder' WHERE id=8")
    await app.message(message)
    menu = await app.panel.current(8)
    assert "file_homework" in menu["actions"] and "file_cards" in menu["actions"]
    ai.generate.assert_not_awaited()
    await tap(app, 8, "file_cards")
    assert ai.generate.await_args.args[0] == "flashcards"
    assert "[1] Атом состоит из ядра." in ai.generate.await_args.args[1][0]
    saved = await db.one("SELECT answer,source FROM cards WHERE user_id=8")
    assert saved == {"answer": "Есть ядро.", "source": "слайд 1\nАтом состоит из ядра."}
    await tap(app, 8, "nav_back")
    assert "file_summary" in (await app.panel.current(8))["actions"]
    await tap(app, 8, "file_summary")
    assert "&lt;атом&gt;" in bot.send_rich_message.await_args.kwargs["rich_message"].html


async def test_edit_homework_quiz_and_delete_material_enforce_scope(database):
    import pytest
    from app.ai.schemas import Question, Quiz
    from app.core.groups import ensure_group
    from app.study.files import Fragment
    from app.study.service import save_material

    db, settings = database
    group = await ensure_group(db, "Анонимная группа")
    for uid, role in ((11, "elder"), (12, "student")):
        await db.write("INSERT INTO users(id,group_id,timezone,role,consent) VALUES(?,?,'Europe/Moscow',?,1)",
                       (uid, group, role))
    homework = await db.write("INSERT INTO group_homework(group_id,subject,body,kind,draft_key) VALUES(?,?,?,?,?)",
                              (group, "История", "Старый текст", "ДЗ", "fixture"))
    await save_material(db, None, group, "История", "Учебный текст", [Fragment("стр. 1", "Документ")])
    material = (await db.one("SELECT id FROM materials"))["id"]
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    elder, student = await app.user(11), await app.user(12)
    with pytest.raises(ValueError):
        await app.dispatch(student, {}, f"hw_edit.-{homework}")
    state = {}
    await app.dispatch(elder, state, f"hw_edit.-{homework}")
    await app.dispatch(elder, state, "hw_body")
    await app.input(elder, state, incoming(11, "Новый текст"), "hw_body")
    await app.dispatch(elder, state, "hw_save")
    assert (await db.one("SELECT body FROM group_homework WHERE id=?", (homework,)))["body"] == "Новый текст"
    with pytest.raises(ValueError):
        await app.dispatch(student, {}, f"material_delete_confirm.{material}")
    await app.dispatch(elder, {}, f"material_delete_confirm.{material}")
    assert not await db.rows("SELECT rowid FROM material_fts")
    quiz_id = await app.learning.save_quiz(12, "Тест", Quiz(questions=[
        Question(question="До правки?", options=["А", "Б"], correct=0, explanation="Ответ А")]))
    with pytest.raises(ValueError):
        await app.dispatch(elder, {}, f"quiz_edit.{quiz_id}")
    state = {}
    await app.dispatch(student, state, f"quiz_edit_question.{quiz_id}.0")
    await app.input(student, state, incoming(12, "После правки? | А | Б | 2 | Ответ Б"), "quiz_edit_question")
    updated = await db.one("SELECT payload FROM quizzes WHERE id=?", (quiz_id,))
    assert Quiz.model_validate_json(updated["payload"]).questions[0].correct == 1
    own_quiz = await app.learning.save_quiz(11, "Общий тест", Quiz(questions=[
        Question(question="Первый вопрос?", options=["А", "Б"], correct=0, explanation="Ответ А")]))
    await app.dispatch(elder, {}, f"quiz_share.{own_quiz}")
    quiz = await app.dispatch(student, {}, f"quiz.{own_quiz}")
    assert "Первый вопрос?" in quiz.text
    assert all(action != f"quiz_edit.{own_quiz}" for row in quiz.buttons for _, action in row)
    with pytest.raises(ValueError):
        await app.dispatch(student, {}, f"quiz_edit.{own_quiz}")


async def test_admin_broadcast_preview_confirmation_and_private_delivery(database):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage

    from app.core import groups

    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7"})
    group_id = await groups.ensure_group(db, "Тестовая группа")
    await groups.upsert_chat(db, -1001, "Тестовый чат")
    await groups.bind_chat(db, -1001, group_id)
    for uid in (7, 8, 9):
        await db.write("INSERT INTO users(id,group_id,timezone,settings,consent) VALUES(?,?,'Europe/Moscow',?,1)",
                       (uid, group_id, encode({"notifications": []})))
    await confirmed(db, 7, 8, 9)
    bot = FakeBot()
    schedule = Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    body = "Уроки по расписанию.\nВозьмите тетради."

    await app.start(incoming(8, "/start"))
    await tap(app, 8, "admin_broadcast_send")
    assert not await db.rows("SELECT id FROM outbox")
    await app.start(incoming(7, "/start"))
    await tap(app, 7, "admin")
    await tap(app, 7, "admin_broadcast")
    await app.message(incoming(7, body))
    preview = await app.panel.current(7)
    assert "admin_broadcast_send" in preview["actions"]
    assert bot.sent[-1][1].endswith(body)
    assert not await db.rows("SELECT id FROM outbox")
    await tap(app, 7, "admin_broadcast_send")
    await tap(app, 7, "admin_broadcast_send", preview)
    assert len(await db.rows("SELECT id FROM outbox")) == 3

    attempted = []

    async def send_private(uid, text, reply_markup=None, **kwargs):
        attempted.append((uid, text))
        if uid == 9:
            raise TelegramForbiddenError(method=SendMessage(chat_id=uid, text=text), message="bot was blocked")
        return SimpleNamespace(message_id=200)

    send_message = bot.send_message
    bot.send_message = send_private
    await jobs.deliver(utc_now())
    await jobs.deliver(utc_now())
    bot.send_message = send_message
    assert attempted == [(7, body), (8, body), (9, body)]
    assert not await db.rows("SELECT id FROM chat_outbox")
    bot.edit_message_media = AsyncMock(wraps=bot.edit_message_media)
    await tap(app, 7, "admin_broadcast_status")
    status = bot.edit_message_media.await_args.kwargs["media"].caption
    assert "Отправлено — 2" in status
    assert "Не доставлено — 1" in status


async def test_broadcast_retries_wait_after_telegram_rate_limit(database):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    db, settings = database
    for uid in (7, 8):
        await db.write("INSERT INTO users(id,timezone) VALUES(?,'Europe/Moscow')", (uid,))
    await confirmed(db, 7, 8)
    bot = FakeBot()
    jobs = Jobs(bot, db, Schedule(db), None, settings)
    await jobs.enqueue_broadcast(7, "test_key", "Учебное объявление")
    await jobs.enqueue_broadcast(7, "test_key", "Учебное объявление")
    refused = TelegramRetryAfter(method=SendMessage(chat_id=7, text="Проверка"), message="Too Many Requests", retry_after=60)
    bot.send_message = AsyncMock(side_effect=[refused, SimpleNamespace(message_id=1), SimpleNamespace(message_id=2)])
    stamp = utc_now()
    await jobs.deliver(stamp)
    await jobs.deliver(stamp + 30)
    assert bot.send_message.await_count == 1
    assert await jobs.broadcast_counts(7, "test_key") == {"pending": 2}
    await jobs.deliver(stamp + 61)
    assert bot.send_message.await_count == 3
    assert await jobs.broadcast_counts(7, "test_key") == {"sent": 2}


async def test_tomorrow_digest_bolds_heading_and_lessons_and_italicizes_details(database):
    from app.core.groups import ensure_group
    from app.telegram.formatting import utf16_units

    db, settings = database
    gid = await ensure_group(db, "Учебная группа")
    await db.write("INSERT INTO users(id,group_id,timezone,settings) VALUES(8,?,'Europe/Moscow',?)",
                   (gid, encode({"notifications": ["evening"]})))
    await confirmed(db, 8)
    tz = ZoneInfo("Europe/Moscow")
    today = datetime.now(tz).date()
    tomorrow = today + timedelta(days=1)
    stamp = int(datetime.combine(today, time(20, 5), tz).timestamp())
    lessons = [Lesson.from_local(tomorrow, time(8), time(9, 30), 1, "Информатика", tz),
               Lesson.from_local(tomorrow, time(9, 40), time(11, 10), 2, "История", tz, "Иванов И. И.", "305")]
    schedule = Schedule(db)
    await schedule.publish(gid, lessons, "учебный импорт")
    bot = FakeBot()
    bot.send_message = AsyncMock(wraps=bot.send_message)
    jobs = Jobs(bot, db, schedule, None, settings)
    await jobs.prepare(await db.one("SELECT * FROM users WHERE id=8"), stamp)
    await jobs.deliver(stamp)
    text = bot.sent[-1][1]
    assert text.startswith("📆 ЗАВТРА · Учебная группа")
    assert "\n\n1. 08:00–09:30 · Информатика" in text
    assert [entity.type for entity in bot.send_message.await_args.kwargs["entities"]] == [
        "bold", "bold", "bold", "italic"]
    detail = bot.send_message.await_args.kwargs["entities"][-1]
    assert detail.offset == utf16_units(text.rsplit("\n", 1)[0]) + 1
    assert detail.length == utf16_units("Ауд. 305 · Иванов И. И.")


async def test_morning_schedule_omits_material_suggestion_in_new_and_queued_messages(database):
    from app.core.groups import ensure_group

    db, settings = database
    gid = await ensure_group(db, "Учебная группа")
    await db.write("INSERT INTO users(id,group_id,timezone,settings) VALUES(8,?,'Europe/Moscow',?)",
                   (gid, encode({"notifications": ["morning"]})))
    await confirmed(db, 8)
    tz = ZoneInfo("Europe/Moscow")
    today = datetime.now(tz).date()
    stamp = int(datetime.combine(today, time(7, 45), tz).timestamp())
    schedule = Schedule(db)
    await schedule.publish(gid, [Lesson.from_local(today, time(11, 50), time(13, 20), 3, "Биология", tz)],
                           "учебный импорт")
    bot = FakeBot()
    jobs = Jobs(bot, db, schedule, None, settings)
    await jobs.prepare(await db.one("SELECT * FROM users WHERE id=8"), stamp)
    notice = await db.one("SELECT id,payload FROM outbox WHERE key LIKE 'morning:%'")
    assert notice is not None
    payload = json.loads(notice["payload"])
    assert "📆 СЕГОДНЯ" in payload["text"]
    assert "3. 11:50–13:20 · Биология · Далее" in payload["text"]
    assert "Просмотреть материалы" not in payload["text"]
    payload["text"] += "\n\n• Просмотреть материалы к паре «Биология»"
    await db.write("UPDATE outbox SET payload=? WHERE id=?", (encode(payload), notice["id"]))
    await jobs.deliver(stamp)
    assert bot.sent[-1][1] == payload["text"].split("\n\n• Просмотреть материалы")[0]


async def test_elder_announcement_stays_in_bound_group_chats(database):
    import pytest
    from app.core import groups

    db, settings = database
    own = await groups.ensure_group(db, "ПД26-4")
    other = await groups.ensure_group(db, "ПД26-5")
    for chat_id, group_id in ((-1001, own), (-1002, own), (-1003, other)):
        await groups.upsert_chat(db, chat_id, "Тестовый чат")
        await groups.bind_chat(db, chat_id, group_id)
    await db.write("INSERT INTO users(id,group_id,timezone,role,consent) VALUES(8,?,'Europe/Moscow','elder',1)", (own,))
    await db.write("INSERT INTO users(id,group_id,timezone,consent) VALUES(9,?,'Europe/Moscow',1)", (own,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    with pytest.raises(ValueError):
        await app.dispatch(await app.user(9), {}, "elder_announcement")
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_announcement")
    await app.message(incoming(8, "Завтра занимаемся в 305 аудитории."))
    preview = await app.panel.current(8)
    assert not await db.rows("SELECT id FROM chat_outbox")
    await tap(app, 8, "elder_announcement_send")
    await tap(app, 8, "elder_announcement_send", preview)
    assert len(await db.rows("SELECT id FROM chat_outbox")) == 2
    await groups.bind_chat(db, -1002, other)
    bot.sent.clear()
    await jobs.deliver_chats(utc_now())
    await jobs.deliver_chats(utc_now())
    assert bot.sent == [(-1001, "📢 Объявление старосты · ПД26-4\n\nЗавтра занимаемся в 305 аудитории.")]
    assert not await db.rows("SELECT id FROM outbox")
    assert not await db.rows("SELECT id FROM chat_delete_queue")


async def test_announcement_with_attachment_keeps_source_until_all_chats_receive_it(database):
    from app.core import groups

    db, settings = database
    gid = await groups.ensure_group(db, "ПД26-4")
    for chat_id in (-1001, -1002):
        await groups.upsert_chat(db, chat_id, "Тестовый чат")
        await groups.bind_chat(db, chat_id, gid)
    await db.write("INSERT INTO users(id,group_id,timezone,role) VALUES(8,?,'Europe/Moscow','elder')", (gid,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    message = incoming(8, None)
    message.photo = [SimpleNamespace(file_id="photo_mock")]

    async def copy(chat_id, from_chat_id, message_id):
        assert from_chat_id == 8 and message_id == message.message_id
        assert not await db.rows("SELECT id FROM chat_delete_queue")

    bot.copy_message = AsyncMock(side_effect=copy)
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_announcement")
    await app.message(message)
    await tap(app, 8, "elder_announcement_send")
    assert message.message_id not in bot.deleted
    await jobs.deliver_chats(utc_now())
    assert bot.copy_message.await_count == 2
    await jobs.process_deletions()
    assert message.message_id in bot.deleted
    await tap(app, 8, "nav_back")
    state = await app.panel.current(8)
    assert "mode" not in state and "elder_announcement_send" not in state["actions"]


async def test_beta_warning_only_in_private_and_admin_controls_it(database):
    import pytest
    from app.core import beta, groups

    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7", "pilot_ids": "8"})
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    await app.start(incoming(7, "/start"))
    await app.start(incoming(8, "/start"))
    await tap(app, 7, "admin")
    await tap(app, 7, "admin_beta")
    assert not await beta.enabled(db)
    with pytest.raises(ValueError):
        await app.dispatch(await app.user(8), {}, "admin_beta_on")
    await tap(app, 7, "admin_beta_on")
    assert await beta.enabled(db)
    await app.start(incoming(8, "/start"))
    assert bot.sent[-1][0] == 8 and beta.NOTICE in bot.sent[-1][1]
    group = await groups.ensure_group(db, "ПД26-4")
    await groups.upsert_chat(db, -1001, "Тестовый чат")
    await groups.bind_chat(db, -1001, group)
    await jobs.send_chat_schedule(-1001)
    assert all(beta.NOTICE not in text for uid, text in bot.sent if uid < 0)
    await tap(app, 7, "admin_beta_off")
    await app.start(incoming(8, "/start"))
    assert not await beta.enabled(db) and beta.NOTICE not in bot.sent[-1][1]


async def test_chat_status_handles_distinct_telegram_member_shapes(database):
    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7"})
    bot, schedule = FakeBot(), Schedule(db)
    bot.get_me = AsyncMock(return_value=SimpleNamespace(id=12))
    bot.get_chat = AsyncMock(return_value=SimpleNamespace(permissions=SimpleNamespace(can_send_messages=False)))
    bot.get_chat_member = AsyncMock(side_effect=[
        SimpleNamespace(status="administrator", can_pin_messages=True, can_delete_messages=True),
        SimpleNamespace(status="member"),
    ])
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    admin = {"id": 7}
    screen = await app.dispatch(admin, {}, "admin_group_status.-1001")
    assert "Закреплять сообщения: да" in screen.text and "Отправлять сообщения: да" in screen.text
    screen = await app.dispatch(admin, {}, "admin_group_status.-1001")
    assert "Закреплять сообщения: нет" in screen.text and "Отправлять сообщения: нет" in screen.text


async def test_urgent_test_uses_one_deadline_mode_and_sends_only_when_due(database):
    import pytest
    from app.core import groups

    db, settings = database
    own = await groups.ensure_group(db, "ПД26-4")
    other = await groups.ensure_group(db, "ПД26-5")
    for chat_id, group_id in ((-1001, own), (-1002, other)):
        await groups.upsert_chat(db, chat_id, "Тестовый чат")
        await groups.bind_chat(db, chat_id, group_id)
    await db.write("INSERT INTO users(id,group_id,timezone,role,consent) VALUES(8,?,'Europe/Moscow','elder',1)", (own,))
    await db.write("INSERT INTO users(id,group_id,timezone,consent) VALUES(9,?,'Europe/Moscow',1)", (own,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    with pytest.raises(ValueError):
        await app.dispatch(await app.user(9), {}, "elder_test")
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_tools")
    await tap(app, 8, "elder_test")
    await app.message(incoming(8, "История | Учебное задание"))
    await tap(app, 8, "elder_test_deadline")
    future = datetime.now(ZoneInfo("Europe/Moscow")) + timedelta(days=1)
    await app.message(incoming(8, future.strftime("%d.%m.%Y %H:%M")))
    await tap(app, 8, "elder_test_term")
    await tap(app, 8, "elder_test_duration")
    await app.message(incoming(8, "2 ч"))
    assert "deadline" not in (await app.panel.current(8))["urgent_test"]
    await tap(app, 8, "elder_test_publish_at")
    await app.message(incoming(8, future.strftime("%d.%m.%Y %H:%M")))
    preview = await app.panel.current(8)
    await tap(app, 8, "elder_test_send_later")
    await tap(app, 8, "elder_test_send_later", preview)
    pending = await db.rows("SELECT chat_id,due,expires FROM chat_outbox")
    assert len(pending) == 1 and pending[0]["chat_id"] == -1001
    due = pending[0]["due"]
    assert pending[0]["expires"] - due == 7200
    bot.sent.clear()
    await jobs.deliver_chats(due - 1)
    assert not bot.sent and not await db.rows("SELECT id FROM events")
    await jobs.deliver_chats(due)
    await jobs.deliver_chats(due + 1)
    assert len(bot.sent) == 1 and bot.sent[0][0] == -1001 and "Учебное задание" in bot.sent[0][1]
    assert (await db.one("SELECT starts FROM events"))["starts"] == due + 7200


async def test_group_without_code_prompts_and_accepts_explicit_command(database):
    db, settings = database
    settings = settings.model_copy(update={"bot_username": "test_schedule_bot"})
    await db.write("INSERT INTO users(id,timezone) VALUES(7,'Europe/Moscow')")
    await confirmed(db, 7)
    bot = FakeBot()
    schedule = Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    tz = ZoneInfo("Europe/Moscow")
    lesson = Lesson.from_local(datetime.now(tz).date(), time(9), time(10), 1, "ТГП", tz)
    app.archive = SimpleNamespace(group=AsyncMock(return_value=("06-кПДо26-4", [lesson])))
    chat = SimpleNamespace(id=-1002, type="supergroup", title="Учебный чат")
    actor = SimpleNamespace(id=7)
    await app.member(SimpleNamespace(chat=chat, new_chat_member=SimpleNamespace(status="member"), from_user=actor))
    assert not bot.sent
    await app.member(SimpleNamespace(chat=chat, new_chat_member=SimpleNamespace(status="administrator"), from_user=actor))
    assert "/schedule@test_schedule_bot ПД26-4" in bot.sent[-1][1]
    incoming = SimpleNamespace(chat=chat, text="/schedule@test_schedule_bot", reply=AsyncMock(), from_user=actor)
    await app.group_message(incoming)
    assert incoming.reply.await_args.args[0] == bot.sent[-1][1]
    incoming.text += " ПД26-4"
    await app.group_message(incoming)
    app.archive.group.assert_awaited_once_with("ПД26-4")
    assert (await db.one("SELECT group_id FROM chats WHERE chat_id=?", (chat.id,)))["group_id"]
    assert bot.pinned[0] == chat.id


async def test_group_waits_five_minutes_then_removes_one_reminder(database, monkeypatch):
    from app.core import groups, jobs as jobs_module

    db, settings = database
    gid = await groups.ensure_group(db, "ПД26-4")
    cid = -1001
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    stamp = utc_now()
    await groups.upsert_chat(db, cid, "ПД26-4")
    await groups.bind_chat(db, cid, gid)
    await groups.set_chat_admin(db, cid, False, stamp)
    assert not await jobs.send_chat_schedule(cid)
    await jobs.maintain_groups(stamp + 299)
    assert not bot.sent
    await jobs.maintain_groups(stamp + 300)
    await jobs.maintain_groups(stamp + 315)
    assert len(bot.sent) == 1 and "права администратора" in bot.sent[0][1]
    monkeypatch.setattr(jobs_module, "utc_now", lambda: stamp + 359)
    await jobs.process_deletions()
    assert not bot.deleted
    monkeypatch.setattr(jobs_module, "utc_now", lambda: stamp + 360)
    await jobs.process_deletions()
    assert bot.deleted == {1}
    await groups.set_chat_admin(db, cid, True)
    assert await jobs.send_chat_schedule(cid)


async def test_only_own_pin_notice_is_deleted_and_repin_can_be_disabled(database):
    from app.core import groups

    db, settings = database
    gid = await groups.ensure_group(db, "ПД26-4")
    cid = -1001
    await groups.upsert_chat(db, cid, "ПД26-4")
    await groups.bind_chat(db, cid, gid)
    await groups.set_chat_admin(db, cid, True)
    bot, schedule = FakeBot(), Schedule(db)
    bot.pin_chat_message = AsyncMock(wraps=bot.pin_chat_message)
    bot.unpin_chat_message = AsyncMock(wraps=bot.unpin_chat_message)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    await jobs.send_chat_schedule(cid)
    own = bot.pinned[1]
    chat = SimpleNamespace(id=cid, type="supergroup")
    actor = SimpleNamespace(id=9)
    await app.group_message(SimpleNamespace(chat=chat, from_user=actor, message_id=10,
                                            pinned_message=SimpleNamespace(message_id=own)))
    external = SimpleNamespace(chat=chat, from_user=actor, message_id=11,
                               pinned_message=SimpleNamespace(message_id=99))
    await app.group_message(external)
    await jobs.maintain_groups(utc_now() + 1)
    assert bot.deleted == {10}
    bot.unpin_chat_message.assert_awaited_once_with(cid, message_id=own)
    assert bot.pin_chat_message.await_count == 2 and bot.pinned == (cid, own)
    await groups.update_chat_setting(db, cid, auto_repin=0)
    await app.group_message(external)
    await jobs.maintain_groups(utc_now() + 90)
    assert bot.pin_chat_message.await_count == 2


async def test_removal_queue_moves_on_after_a_chat_migrates(database):
    from aiogram.exceptions import TelegramMigrateToChat
    from aiogram.methods import DeleteMessage
    from app.core import groups

    db, settings = database
    bot, schedule = FakeBot(), Schedule(db)
    bot.delete_message = AsyncMock(side_effect=[
        TelegramMigrateToChat(DeleteMessage(chat_id=-12, message_id=1), "upgraded", -10034), None,
    ])
    jobs = Jobs(bot, db, schedule, None, settings)
    now = utc_now()
    await groups.enqueue_delete(db, -12, 1, now - 2)
    await groups.enqueue_delete(db, -56, 2, now - 1)
    await jobs.process_deletions()
    assert [call.args for call in bot.delete_message.await_args_list] == [(-12, 1), (-56, 2)]
    assert not await groups.due_deletions(db, now)


async def test_elder_imports_usernames_and_announces_in_group_only(database):
    from app.core import groups
    from app.study.attendance import list_students

    db, settings = database
    group_id = await groups.ensure_group(db, "ПД26-4")
    another_group = await groups.ensure_group(db, "ПД26-5")
    for cid, gid in ((-1001, group_id), (-1002, another_group)):
        await groups.upsert_chat(db, cid, "Учебный чат")
        await groups.bind_chat(db, cid, gid)
        await groups.set_chat_admin(db, cid, True)
    await db.write("INSERT INTO users(id,group_id,role,timezone) VALUES(8,?,'elder','Europe/Moscow')", (group_id,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    bot.copy_message = AsyncMock(return_value=SimpleNamespace(message_id=100))
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    chat = SimpleNamespace(id=-1001, type="supergroup")
    actor = SimpleNamespace(id=9, username="Student9", is_bot=False)
    await app.group_message(SimpleNamespace(chat=chat, from_user=actor, text="/checkin"))
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_chat_roster")
    await tap(app, 8, "elder_chat_import")
    assert {(row["username"], row["telegram_id"]) for row in
            await list_students(db, group_id, detailed=True)} == {("student9", 9), (None, 8)}
    await app.chat_member(SimpleNamespace(chat=chat, new_chat_member=SimpleNamespace(status="left", user=actor)))
    assert not await groups.roster_contacts(db, group_id)
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "elder_announcement")
    attachment = incoming(8, None)
    attachment.photo = [SimpleNamespace(file_id="photo")]
    await app.message(attachment)
    assert attachment.message_id not in bot.deleted
    preview = await app.panel.current(8)
    await tap(app, 8, "elder_announcement_send")
    await tap(app, 8, "elder_announcement_send", preview)
    await jobs.deliver_chats(utc_now())
    bot.copy_message.assert_awaited_once_with(-1001, from_chat_id=8, message_id=attachment.message_id)
    assert not await db.rows("SELECT * FROM chat_outbox WHERE chat_id=-1002")
    await jobs.process_deletions()
    assert attachment.message_id in bot.deleted
    assert not await groups.due_deletions(db, utc_now() + 86400)


async def test_friday_grade_reminder_mentions_elder_once(database):
    from app.core import groups

    db, settings = database
    gid = await groups.ensure_group(db, "ПД26-4")
    await db.write("INSERT INTO users(id,group_id,timezone) VALUES(8,?,'Europe/Moscow')", (gid,))
    await groups.set_elder(db, gid, 8, "Староста", "")
    await groups.upsert_chat(db, -1001, "ПД26-4")
    await groups.bind_chat(db, -1001, gid)
    await groups.set_chat_admin(db, -1001, True)
    bot = FakeBot()
    bot.send_message = AsyncMock(wraps=bot.send_message)
    jobs = Jobs(bot, db, Schedule(db), None, settings)
    due = int(datetime(2026, 12, 11, 18, tzinfo=ZoneInfo(settings.tz_default)).timestamp())
    await jobs.prepare_chats(due - 1)
    assert not await db.rows("SELECT id FROM chat_outbox WHERE key LIKE 'elderweekly:%'")
    await jobs.prepare_chats(due)
    await jobs.prepare_chats(due + 30)
    await jobs.deliver_chats(due + 30)
    await jobs.deliver_chats(due + 60)
    reminders = [call for call in bot.send_message.await_args_list if "Оценки за неделю" in call.args[1]]
    assert len(reminders) == 1 and reminders[0].args[0] == -1001
    assert any(entity.url == "tg://user?id=8" for entity in reminders[0].kwargs["entities"])


async def test_cdz_links_are_processed_only_in_admin_panel(database, monkeypatch):
    import pytest
    from app.telegram import admin as admin_ui

    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7"})
    for uid in (7, 8):
        await db.write("INSERT INTO users(id,timezone) VALUES(?,'Europe/Moscow')", (uid,))
    await confirmed(db, 7, 8)
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    monkeypatch.setattr(admin_ui, "CDZSettings", lambda: SimpleNamespace(connected=lambda provider: True))
    relay = AsyncMock(return_value=("Ответы готовы.", "https://example.test/answers"))
    monkeypatch.setattr(app.admin.cdz, "lookup", relay)
    with pytest.raises(ValueError, match="администратору"):
        await app.dispatch(await app.user(8), {}, "admin_cdz")
    link = "https://example.test/assignment"
    with pytest.raises(ValueError, match="администратору"):
        await app.input(await app.user(8), {}, incoming(8, link), "admin_cdz_answers")
    relay.assert_not_awaited()

    await app.start(incoming(7, "/start"))
    await tap(app, 7, "admin")
    await tap(app, 7, "admin_cdz")
    for provider in ("answers", "freecdz"):
        await tap(app, 7, f"admin_cdz_{provider}")
        await app.message(incoming(7, link))
        relay.assert_awaited_with(provider, link)
        state = await app.panel.current(7)
        assert state["nav_view"]["screen"]["links"] == [[['Открыть ответы', 'https://example.test/answers']]]
        await tap(app, 7, "nav_back")
    assert relay.await_count == 2


async def test_admin_opens_miniapp_and_cdz_link_without_exposing_admin_menu_to_students(database):
    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7", "mini_app_url": "https://example.test/admin-app/"})
    for uid in (7, 8):
        await db.write("INSERT INTO users(id,timezone) VALUES(?,'Europe/Moscow')", (uid,))
    await confirmed(db, 7, 8)
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(7, "/start"))
    await tap(app, 7, "admin")
    panel = await app.panel.current(7)
    row = bot.markup[panel["message"]].inline_keyboard[0]
    assert row[0].web_app.url == "https://example.test/admin-app/"

    await app.start(incoming(7, "/start admin_cdz"))
    assert "admin_cdz_answers" in (await app.panel.current(7))["actions"]
    await app.start(incoming(8, "/start admin_cdz"))
    panel = await app.panel.current(8)
    assert "admin_cdz_answers" not in panel["actions"]
    assert not any(key.web_app for row in bot.markup[panel["message"]].inline_keyboard for key in row)


async def test_miniapp_reuses_bot_actions_and_supplies_the_in_progress_screen_to_telegram(database):
    import pytest
    from app.core.groups import ensure_group
    from app.miniapp.panel import WebWorkflow

    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7", "bot_username": "example_bot"})
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    workflow = WebWorkflow(app)
    view = await workflow.run(7, {"kind": "open"})
    assert {action for row in view["buttons"] for _, action in row} >= {"admin", "today", "elder_menu", "homework", "study"}

    async def key(action):
        nonlocal view
        view = await workflow.run(7, {"kind": "button", "value": action, "nonce": view["nonce"]})

    group = await ensure_group(db, "Учебная группа")
    await db.write("UPDATE users SET group_id=? WHERE id=7", (group,))
    await workflow.run(7, {"kind": "home"})
    view = await workflow.run(7, {"kind": "open"})
    await key("today")
    assert view["card"]
    jpeg, kind = await workflow.card(7, view["nonce"])
    assert jpeg.startswith(b"\xff\xd8") and kind == "image/jpeg"
    await key("nav_back")
    with pytest.raises(ValueError, match="недоступна"):
        await key("admin_beta_on")
    stale = view["nonce"]
    await key("admin")
    with pytest.raises(ValueError, match="Экран обновился"):
        await workflow.run(7, {"kind": "button", "value": "admin_beta", "nonce": stale})
    await key("admin_beta")
    await key("admin_beta_on")
    from app.core import beta
    assert await beta.enabled(db)
    await key("nav_back")
    await key("admin_widget")
    await key("admin_widget_connect")
    assert view["telegram_input"] and not view["input"]
    assert await app.panel.current(7) == {}
    with pytest.raises(ValueError, match="продолжите действие"):
        await workflow.run(7, {"kind": "input", "value": "fixture", "nonce": view["nonce"]})
    assert await workflow.run(7, {"kind": "telegram", "nonce": view["nonce"]}) == {
        "telegram_url": "https://t.me/example_bot",
    }
    assert (await app.panel.current(7))["mode"] == "admin_widget_connect"


async def test_back_returns_to_the_previous_menu(database):
    from app.core.groups import ensure_group

    db, settings = database
    gid = await ensure_group(db, "ПД26-4")
    await db.write("INSERT INTO users(id,group_id,timezone) VALUES(8,?,'Europe/Moscow')", (gid,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "settings")
    await tap(app, 8, "notifications")
    menu = await app.panel.current(8)
    await tap(app, 8, "clock.timezone")
    assert (await app.panel.current(8))["mode"] == "clock_timezone"
    await tap(app, 8, "nav_back")
    returned = await app.panel.current(8)
    assert returned["actions"] == menu["actions"] and "mode" not in returned
    await tap(app, 8, "nav_back")
    assert "notifications" in (await app.panel.current(8))["actions"]
    await tap(app, 8, "nav_back")
    assert "homework" in (await app.panel.current(8))["actions"]

    await tap(app, 8, "settings")
    await tap(app, 8, "notifications")
    for _ in range(12):
        await tap(app, 8, "toggle.morning")
    await tap(app, 8, "nav_back")
    assert "notifications" in (await app.panel.current(8))["actions"]
    await tap(app, 8, "nav_back")
    assert "homework" in (await app.panel.current(8))["actions"]

    await tap(app, 8, "settings")
    await tap(app, 8, "notifications")
    legacy = await app.panel.current(8)
    legacy["nav_scope"][-1] = 3
    await app.panel.put(8, legacy)
    await tap(app, 8, "nav_back")
    assert "notifications" in (await app.panel.current(8))["actions"]
    await tap(app, 8, "nav_back")
    assert "homework" in (await app.panel.current(8))["actions"]


async def test_completed_input_is_removed_after_saving_and_back_skips_its_prompt(database):
    from app.core.groups import ensure_group

    db, settings = database
    gid = await ensure_group(db, "ПД26-4")
    await db.write("INSERT INTO users(id,group_id,timezone) VALUES(8,?,'Europe/Moscow')", (gid,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    invalid, valid = incoming(8, "wrong"), incoming(8, "Europe/Samara")
    invalid.message_id, valid.message_id = 10001, 10002
    delete = bot.delete_message

    async def delete_after_save(uid, message_id):
        if message_id == valid.message_id:
            assert (await app.user(uid))["timezone"] == "Europe/Samara"
            assert "mode" not in await app.panel.current(uid)
        await delete(uid, message_id)

    bot.delete_message = delete_after_save
    await app.start(incoming(8, "/start"))
    await tap(app, 8, "settings")
    await tap(app, 8, "notifications")
    await tap(app, 8, "clock.timezone")
    await app.message(invalid)
    assert invalid.message_id not in bot.deleted
    assert (await app.panel.current(8))["mode"] == "clock_timezone"
    await app.message(valid)
    assert valid.message_id in bot.deleted
    for _ in range(2):
        await tap(app, 8, "nav_back")
        assert "mode" not in await app.panel.current(8)


async def test_lesson_search_finds_future_classes_across_groups_and_filters_teachers(database):
    from app.core.groups import ensure_group

    db, settings = database
    own = await ensure_group(db, "Учебная группа А")
    other = await ensure_group(db, "Учебная группа Б")
    await db.write("INSERT INTO users(id,group_id,timezone) VALUES(8,?,'Europe/Moscow')", (own,))
    await confirmed(db, 8)
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    tz = ZoneInfo("Europe/Moscow")
    tomorrow = datetime.now(tz).date() + timedelta(days=1)

    def lesson(day, number, subject, teacher, room="305", status="normal"):
        return Lesson.from_local(day, time(8 + number), time(9 + number), number, subject, tz, teacher, room, status)

    subject = "Теория государства и права (сем.)"
    await schedule.publish(own, [
        lesson(tomorrow, 1, subject, "Васильева Анна Олеговна"),
        lesson(tomorrow, 2, "Информатика", "Соколова Татьяна Игоревна"),
        lesson(tomorrow, 3, subject, "Отменённая Пара", status="cancelled"),
        lesson(tomorrow - timedelta(days=2), 1, subject, "Прошедшая Пара"),
        lesson(tomorrow + timedelta(days=40), 1, subject, "Дальняя Пара"),
    ], "Тест расписания")
    await schedule.publish(other, [
        lesson(tomorrow + timedelta(days=offset), 1, subject, "Смирнов Павел Ильич", "109Б")
        for offset in range(1, 8)
    ], "Тест расписания")

    async def current():
        return await app.panel.current(8)

    await app.start(incoming(8, "/start"))
    await tap(app, 8, "week")
    await tap(app, 8, "lesson_search")
    await app.message(incoming(8, "Т.Г.П."))
    panel = await current()
    text = panel["nav_view"]["screen"]["text"]
    assert "Найдено пар: 8" in text
    assert "Учебная группа А · Ауд. 305 · Васильева Анна Олеговна" in text
    assert "Учебная группа Б · Ауд. 109Б · Смирнов Павел Ильич" in text
    assert not any(name in text for name in ("Отменённая", "Прошедшая", "Дальняя"))
    await tap(app, 8, "lesson_search_page.1")
    text = (await current())["nav_view"]["screen"]["text"]
    assert "7–8" in text and "Васильева" not in text

    await app.message(incoming(8, "тгп, васил"))
    text = (await current())["nav_view"]["screen"]["text"]
    assert "Найдено пар: 1" in text and "Васильева Анна Олеговна" in text and "Смирнов" not in text
    await app.message(incoming(8, "инфа"))
    assert "Соколова Татьяна Игоревна" in (await current())["nav_view"]["screen"]["text"]
    await tap(app, 8, "nav_back")
    assert "month" in (await current())["actions"] and "mode" not in await current()


async def test_schedule_format_survives_back_and_restart_for_one_student(database):
    from app.core.groups import ensure_group

    db, settings = database
    gid = await ensure_group(db, "ПД26-4")
    other_gid = await ensure_group(db, "ПД26-5")
    for uid, group_id in ((8, gid), (9, other_gid)):
        await db.write("INSERT INTO users(id,group_id,timezone) VALUES(?,?,'Europe/Moscow')", (uid, group_id))
    await confirmed(db, 8, 9)
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    tomorrow = today + timedelta(days=1)
    await app.start(incoming(8, "/start"))
    await tap(app, 8, f"day.{tomorrow}")
    later = tomorrow + timedelta(days=1)
    await tap(app, 8, f"day.{later}")
    await tap(app, 8, f"dayformat.text.{later}")
    await tap(app, 8, "nav_back")
    assert "homework" in (await app.panel.current(8))["actions"]
    assert not (await app.panel.current(8))["media"]
    await tap(app, 8, "week")
    assert "schedule_format.card.week.0" in (await app.panel.current(8))["actions"]
    await tap(app, 8, "month")
    await tap(app, 8, "nav_back")
    assert "schedule_format.card.week.0" in (await app.panel.current(8))["actions"]
    relaunched = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    await relaunched.start(incoming(8, "/start"))
    await relaunched.start(incoming(9, "/start"))
    assert not (await relaunched.panel.current(8))["media"]
    assert (await relaunched.panel.current(9))["media"]
    await tap(relaunched, 8, "week")
    await tap(relaunched, 8, "schedule_format.card.week.0")
    await relaunched.start(incoming(8, "/start"))
    assert (await relaunched.panel.current(8))["media"]


async def test_guide_links_use_the_current_role(database):
    from app.core.groups import ensure_group

    db, settings = database
    settings = settings.model_copy(update={"student_guide_url": "https://example.test/student",
                                           "elder_guide_url": "https://example.test/elder"})
    gid = await ensure_group(db, "ПД26-4")
    for uid, role in ((8, "student"), (9, "elder")):
        await db.write("INSERT INTO users(id,group_id,role,timezone) VALUES(?,?,?,'Europe/Moscow')", (uid, gid, role))
    await confirmed(db, 8, 9)
    bot, schedule = FakeBot(), Schedule(db)
    app = TelegramApp(bot, db, schedule, None, None, Jobs(bot, db, schedule, None, settings), Renderer(), settings)
    for uid, role in ((8, "student"), (9, "elder")):
        await app.start(incoming(uid, "/start"))
        message = (await app.panel.current(uid))["message"]
        keys = bot.markup[message].inline_keyboard
        urls = [key.url for row in keys for key in row if key.url]
        if role == "student":
            assert urls == ["https://t.me/glbbv"]
            await tap(app, uid, "settings")
            message = (await app.panel.current(uid))["message"]
            assert [key.url for row in bot.markup[message].inline_keyboard for key in row if key.url] == [
                "https://example.test/student",
            ]
        else:
            assert urls == ["https://t.me/glbbv", "https://example.test/elder"]


async def test_menu_and_announcements_use_different_animated_packs():
    from app.telegram.emoji import CustomEmoji
    from app.telegram.ui import button

    bot = SimpleNamespace(get_sticker_set=AsyncMock(side_effect=[
        SimpleNamespace(stickers=[SimpleNamespace(emoji=symbol, custom_emoji_id=ident, is_animated=True, is_video=False)
                                  for symbol, ident in (("🧰", "10"), ("📣", "11"))]),
        SimpleNamespace(stickers=[SimpleNamespace(emoji="📣", custom_emoji_id="12", is_animated=True, is_video=False)]),
    ]))
    emoji = CustomEmoji()
    await emoji.load(bot, "RestrictedEmoji")
    await emoji.load(bot, "NewsEmoji", prefer=True)
    assert button("Настройки", "p:panel:settings", emoji).icon_custom_emoji_id == "10"
    assert button("Объявление группе", "p:panel:elder_announcement", emoji).icon_custom_emoji_id == "12"
    assert emoji.render("📣 Объявление группе")[1][0].custom_emoji_id == "12"
    assert emoji.render("📣 Старостат")[1][0].custom_emoji_id == "11"


async def test_emoji_failure_keeps_formatting_and_retries_animation_on_next_message(database, caplog):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage
    from app.telegram.emoji import CustomEmoji
    from app.telegram.ui import Panel, Screen

    db, settings = database
    await db.write("INSERT INTO users(id,timezone) VALUES(8,'Europe/Moscow')")
    emoji = CustomEmoji()
    emoji.enabled, emoji.ids = True, {"📆": "123"}
    bot = FakeBot()
    bot.send_message = AsyncMock(side_effect=[
        TelegramBadRequest(method=SendMessage(chat_id=-1002, text="📆"), message="Custom emoji not allowed"),
        SimpleNamespace(message_id=1),
    ])
    jobs = Jobs(bot, db, Schedule(db), None, settings, emoji=emoji)
    await jobs._send(-1002, "📆 Расписание")
    assert bot.send_message.await_args.kwargs["entities"] is None
    bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=2, photo=[], caption_entities=[]))
    panel = Panel(bot, db, Renderer(), emoji)
    await panel.show(8, Screen("📆 Расписание", art="home"), {})
    sent = bot.send_photo.await_args.kwargs["caption_entities"]
    assert [entity.type for entity in sent] == ["bold", "custom_emoji"]
    assert "Telegram omitted animated emoji" in caplog.text

    bot.send_message.reset_mock(side_effect=True, return_value=True)
    bot.send_message.side_effect = [
        TelegramBadRequest(method=SendMessage(chat_id=8, text="📆"), message="Custom emoji not allowed"),
        SimpleNamespace(message_id=3),
    ]
    await panel.show(8, Screen("📆 Расписание", plain_text=True), {})
    assert [entity.type for entity in bot.send_message.await_args.kwargs["entities"]] == ["bold"]
