import asyncio
import calendar
from contextlib import suppress
from datetime import date, datetime, time, timedelta
import hashlib
import io
import json
import logging
from secrets import token_hex
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from weakref import WeakValueDictionary

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile
import httpx

from app.ai.adapters import ProviderError
from app.core import beta, groups
from app.core.db import encode, utc_now
from app.core.groups import ensure_group
from app.core.group_storage import cache_material
from app.core.jobs import AFTER_QUESTION, prefs
from app.homework.calendar import import_assignments, read_assignments
from app.schedule.archive import find_group_code, group_key
from app.schedule.present import format_lesson, short_name, timetable_row
from app.study.files import Fragment
from app.study.service import delete_user, export_user, save_material
from app.telegram.admin import ADMIN_ACTIONS, CDZ_INPUT_MODES, Admin
from app.telegram.android_widget import user_screen as android_widget_screen
from app.telegram import grades as grade_ui
from app.telegram import group_roster
from app.telegram import schedule_search
from app.telegram.ios_widget import user_screen as ios_widget_screen
from app.telegram.learning import DEFERRED_AI_MODES, Homework, Learning
from app.telegram.media import document, download, study_input
from app.ai.schemas import FileCards, FileQuiz, SourceAnswer
from app.study.upload import prepare_upload, reference, upload_parts
from app.telegram.screens import day_screen, group_name
from app.telegram.ui import ROSTER_INPUT_MODES, Panel, Screen, error_screen, rows
from app.telegram.urgent import duration_seconds, local_timestamp


logger = logging.getLogger(__name__)
EIOS_URL = "https://study.rpa-mu.ru/"
NEWS_LINK = ("📰 Новости ПараГрафа", "https://t.me/glbbv")
NOTICES = {
    "morning": "Утро",
    "evening": "Вечер",
    "homework": "Сроки ДЗ",
    "after": "После пары",
    "schedule": "Замены",
    "weekly": "Итоги недели",
    "focus": "Фокус-таймер",
}
SLOW_ACTIONS = {
    "admin_refresh", "admin_backup", "file_summary", "file_cards", "file_quiz", "file_save",
    "admin_drive_check", "admin_gemini_check", "widget_pair", "widget_status",
    "widget_disconnect_yes", "widget_android_file", "widget_android_link",
    "widget_android_status", "widget_android_disconnect_yes", "admin_widget_check",
    "elder_chat_scan", "elder_chat_import",
}
SLOW_INPUT = DEFERRED_AI_MODES | CDZ_INPUT_MODES | {
    "group_find", "eios_import", "media", "hw_add", "ticket_answer", "admin_exams",
    "admin_upload", "material_add", "group_material", "study_file",
}
SLOW_PROGRESS = {
    "group_find": "Загружаю расписание из архива ВГУЮ (РПА Минюста России)…",
    "eios_import": "Добавляю задания из календаря…",
    "study_file": "Извлекаю текст из файла…",
    "file_cards": "Готовлю карточки…",
    "file_quiz": "Составляю тест…",
    "file_summary": "Готовлю конспект…",
    "widget_pair": "Готовлю расписание для iPhone…",
    "widget_status": "Проверяю подключение iPhone…",
    "widget_disconnect_yes": "Отключаю виджет…",
    "widget_android_file": "Готовлю файл для Android…",
    "widget_android_link": "Готовлю ссылку для Android…",
    "widget_android_status": "Проверяю подключение Android…",
    "widget_android_disconnect_yes": "Отключаю виджет Android…",
    "elder_chat_scan": "Проверяю участников чата…",
    "elder_chat_import": "Заполняю список группы…",
    "grade_collect": "Распознаю фото ведомости…",
}
SLOW_ERROR_BACK = {
    "group_find": "home",
    "eios_import": "eios",
    "study_file": "home",
    "file_summary": "file_menu",
    "file_cards": "file_menu",
    "file_quiz": "file_menu",
    "file_save": "file_menu",
    "widget_pair": "widget",
    "widget_status": "widget",
    "widget_disconnect_yes": "widget",
    "widget_android_file": "widget_android",
    "widget_android_link": "widget_android",
    "widget_android_status": "widget_android",
    "widget_android_disconnect_yes": "widget_android",
    "elder_chat_scan": "elder_chat_roster",
    "elder_chat_import": "elder_chat_roster",
    "grade_collect": "grade_home",
}
REPLACE_VIEW_ACTIONS = {
    "dayformat", "schedule_format", "hw_disc", "grade_skip", "material_delete_confirm",
    "elder_stat_delete_yes", "elder_stat_restore", "elder_stat_remove", "elder_stat_set",
    "file_part", "file_original", "quiz_answer", "quiz_next", "ticket_next", "card_answer", "rate",
}
NAV_VERSION = 4
STAGE3 = {
    "exam", "ticket", "ticket_add", "ticket_next", "ticket_answer", "exam_plan", "leader",
    "group_material", "group_event",
}


class TelegramApp:
    def __init__(self, bot, db, schedule, official, ai, jobs, renderer, settings, emoji=None):
        self.bot = bot
        self.db = db
        self.ai = ai
        self.schedule = schedule
        self.archive = jobs.archive
        self.jobs = jobs
        self.settings = settings
        self.panel = Panel(bot, db, renderer, emoji)
        self.admin = Admin(bot, db, schedule, official, ai, jobs, settings)
        self.homework = Homework(db, ai)
        self.learning = Learning(bot, db, ai, settings)
        self.locks = WeakValueDictionary()
        self.slow_slots = asyncio.Semaphore(settings.ai_workers + settings.ai_backlog + 4)
        self.file_slots = asyncio.Semaphore(2)
        self.work = {}
        self.router = Router()
        self.router.message.register(self.start, CommandStart(), F.chat.type == "private")
        self.router.callback_query.register(self.callback)
        self.router.message.register(self.message, F.chat.type == "private")
        self.router.my_chat_member.register(self.member)
        self.router.chat_member.register(self.chat_member)
        self.router.message.register(self.group_message, F.chat.type.in_({"group", "supergroup"}))

    def user_lock(self, uid):
        return self.locks.setdefault(uid, asyncio.Lock())

    async def user(self, uid):
        result = await self.db.one(
            "SELECT u.*,EXISTS(SELECT 1 FROM elder_deputies d JOIN groups g ON g.id=d.group_id "
            "AND g.elder_id=d.appointed_by WHERE d.group_id=u.group_id AND d.user_id=u.id) AS is_deputy,"
            "EXISTS(SELECT 1 FROM invites WHERE used_by=u.id AND revoked_at IS NULL) AS invited,"
            "EXISTS(SELECT 1 FROM invites WHERE used_by=u.id AND revoked_at IS NOT NULL) AS invite_revoked,"
            "EXISTS(SELECT 1 FROM user_bans WHERE user_id=u.id) AS banned "
            "FROM users u WHERE u.id=?", (uid,))
        if result:
            result["ai_allowed"] = bool(prefs(result)["ai"])
        return result

    async def ensure_user(self, uid, code):
        if await beta.banned(self.db, uid):
            return None
        if code and 1 <= len(code) <= 64:
            digest = hashlib.sha256(code.encode()).hexdigest()
            async with self.db.transaction() as conn:
                if (await conn.exec_driver_sql("SELECT 1 FROM user_bans WHERE user_id=?", (uid,))).first():
                    return None
                found = (await conn.exec_driver_sql(
                    "SELECT group_id FROM invites WHERE digest=? AND used_by IS NULL AND revoked_at IS NULL AND expires>?",
                    (digest, utc_now()))).mappings().first()
                if found:
                    user = (await conn.exec_driver_sql("SELECT * FROM users WHERE id=?", (uid,))).mappings().first()
                    fixed = (await conn.exec_driver_sql("SELECT group_id FROM invites WHERE used_by=? "
                                                         "AND revoked_at IS NULL AND group_id IS NOT NULL LIMIT 1", (uid,))).scalar()
                    target = found["group_id"]
                    if not (fixed and target and fixed != target):
                        if not user:
                            await conn.exec_driver_sql("INSERT INTO users(id,group_id,timezone) VALUES(?,?,?)",
                                                       (uid, target, self.settings.tz_default))
                        elif target and user["group_id"] != target:
                            await self.assign_group(conn, user, target)
                            await conn.exec_driver_sql("DELETE FROM ui_state WHERE user_id=?", (uid,))
                        await conn.exec_driver_sql("UPDATE invites SET used_by=? WHERE digest=?", (uid, digest))
        is_open = await beta.enabled(self.db)
        if is_open or uid in self.settings.allowed_users:
            await self.db.write("INSERT OR IGNORE INTO users(id,timezone) SELECT ?,? "
                                "WHERE NOT EXISTS(SELECT 1 FROM user_bans WHERE user_id=?)",
                                (uid, self.settings.tz_default, uid))
        user = await self.user(uid)
        return user if beta.admitted(user, self.settings, is_open) else None

    async def start(self, message):
        uid = message.from_user.id
        if task := self.work.get(uid):
            task.cancel()
        async with self.user_lock(uid):
            code = message.text.split(maxsplit=1)[-1] if " " in message.text else ""
            user = await self.ensure_user(uid, "" if code == "admin_cdz" else code)
            if not user:
                await self.bot.send_message(uid, beta.BANNED if await beta.banned(self.db, uid) else
                                            beta.closed_message(await self.user(uid)))
                return
            await self.remember_username(user, message.from_user)
            state = await self.panel.current(uid)
            state.pop("mode", None)
            state.pop("draft", None)
            state.pop("urgent_test", None)
            state.pop("nav_view", None)
            state.pop("nav_history", None)
            state["nav_scope"] = [self.user_role(user), user["group_id"], NAV_VERSION]
            previous = state.pop("message", None)
            state["media"] = False
            if code == "ios_schedule" and user["group_id"]:
                today = datetime.now(ZoneInfo(user["timezone"])).date()
                result = await day_screen(self, user, today, force_text=prefs(user).get("day_view") == "text")
            elif code == "ios_widget":
                result = await ios_widget_screen(self, user, "widget")
            elif code == "android_widget":
                result = await android_widget_screen(self, user, "widget_android")
            elif code == "admin_cdz" and uid in self.settings.admins:
                result = await self.dispatch(user, state, "admin_cdz")
            else:
                result = await self.home(user, state)
            await self.panel.show(uid, result, state)
            await self.panel.remove(uid, previous)

    async def remember_username(self, user, actor):
        if not hasattr(actor, "username"):
            return
        value = (actor.username or "").lower() or None
        if user.get("username") != value:
            async with self.db.transaction() as conn:
                await conn.exec_driver_sql("UPDATE users SET username=NULL WHERE username=? AND id!=?",
                                           (value, user["id"]))
                await conn.exec_driver_sql("UPDATE users SET username=? WHERE id=?", (value, user["id"]))
            user["username"] = value

    @staticmethod
    async def assign_group(conn, user, group_id):
        uid = user["id"]
        options = prefs(user)
        options.pop("leader_for", None)
        await conn.exec_driver_sql("DELETE FROM elder_deputies WHERE user_id=? OR appointed_by=?", (uid, uid))
        await conn.exec_driver_sql("UPDATE groups SET elder_id=NULL,elder_name=NULL,curator_name=NULL "
                                   "WHERE id=? AND elder_id=?", (user["group_id"], uid))
        await conn.exec_driver_sql("UPDATE users SET group_id=?, role='student',settings=? WHERE id=?",
                                   (group_id, encode(options), uid))

    async def on_error(self, event):
        """Write the traceback to the log and tell the person instead of staying silent."""
        logger.error("Необработанная ошибка в обработчике", exc_info=event.exception)
        message = event.update.message or (event.update.callback_query.message if event.update.callback_query else None)
        if message and message.chat.type == "private":
            with suppress(TelegramAPIError):
                await self.bot.send_message(message.chat.id, "Что-то пошло не так. Попробуйте ещё раз через минуту — "
                                                             "ошибка записана в журнал.")
        return True

    def group_setup_prompt(self):
        username = self.settings.bot_username
        command = f"/schedule@{username}" if username else "/schedule"
        return f"Чтобы подключить расписание, отправьте {command} ПД26-4 со своим кодом группы."

    async def bound_group(self, uid):
        if uid in self.settings.allowed_users:
            return None
        row = await self.db.one("SELECT group_id FROM invites WHERE used_by=? AND revoked_at IS NULL "
                                "AND group_id IS NOT NULL", (uid,))
        return row["group_id"] if row else None

    async def group_prompt(self, user, state):
        if await self.bound_group(user["id"]):
            return Screen("Группа закреплена приглашением.", back="home")
        state["mode"] = "group_find"
        buttons = [[("Администрирование", "admin")]] if user["id"] in self.settings.admins and not user["group_id"] else []
        buttons.append([("Расписание вуза", "university_schedule")])
        return Screen("Напишите код группы колледжа или вуза. Для колледжа подойдёт, например, ПД26-4.",
                      buttons, show_back=bool(user["group_id"]), art="group_find")

    async def select_group(self, user, state, query):
        if await self.bound_group(user["id"]):
            raise ValueError("Группа закреплена приглашением.")
        group_id = await self.resolve_group_schedule(query)
        if user["group_id"] != group_id:
            for key in ("study_upload", "draft", "urgent_test", "hw_publish_group", "upload_group"):
                state.pop(key, None)
            async with self.db.transaction() as conn:
                await self.assign_group(conn, user, group_id)
        refreshed = await self.user(user["id"])
        state["nav_scope"] = [self.user_role(refreshed), refreshed["group_id"], NAV_VERSION]
        return await self.home(refreshed, state)

    async def resolve_group_schedule(self, query):
        query = query.strip()
        group = await groups.find_group(self.db, query)
        try:
            group_key(query)
        except ValueError:
            if not group:
                raise ValueError("Такой группы пока нет. Проверьте код или попросите администратора создать группу вуза.")
            return group["id"]
        if not self.archive:
            if group:
                return group["id"]
            raise ValueError("Связь с архивом пока недоступна.")
        try:
            code, lessons = await self.archive.group(query)
        except (ValueError, httpx.HTTPError):
            if group:
                return group["id"]
            raise
        group_id = group["id"] if group else await ensure_group(self.db, code)
        await self.schedule.publish(group_id, lessons, "официальный источник")
        return group_id

    async def home(self, user, state):
        role = self.user_role(user)
        if role == "admin":
            return await self.admin_home(user, state)
        if role == "elder":
            return await self.elder_home(user, state)
        if user["group_id"] is None:
            return await self.group_prompt(user, state)
        today = datetime.now(ZoneInfo(user["timezone"])).date()
        return await self.student_home(user, state, today)

    async def student_home(self, user, state, day):
        screen = await day_screen(self, user, day, home=True, force_text=prefs(user).get("day_view") == "text")
        screen.buttons += [
            [("Задания", "homework"), ("Оценки", "grades")],
            [("Подготовка", "study"), ("Настройки", "settings")],
        ]
        screen.links.insert(0, [NEWS_LINK])
        screen.links_first = True
        return screen

    async def admin_home(self, user, state):
        from app.core.groups import admins_with_stats
        stats = await admins_with_stats(self.db)
        lines = [
            f"Всего пользователей: {stats['total_users']}",
            f"Активных групп: {stats['total_chats']}",
            "По ролям: " + ", ".join(f"{k} — {v}" for k, v in stats["by_role"].items()),
        ]
        buttons = [
            [("Статистика бота", "admin_stats")],
            [("Чаты с ботом", "admin_my_groups"), ("Администрирование", "admin")],
            [("Расписание", "today")],
        ]
        buttons.append([("Старостат", "elder_menu"), ("Настройки", "settings")])
        return Screen("Главное меню администратора\n" + "\n".join(lines), buttons, art="admin", show_back=False,
                      links=[[NEWS_LINK]], links_first=True)

    async def elder_home(self, user, state):
        if self.user_role(user) == "elder":
            buttons = [
                [("Отметить пропуск сегодня", "elder_stat_today")],
                [("Объявление группе", "elder_announcement")],
                [("Ведомость", "elder_stat"), ("Домашние задания", "elder_hw")],
                [("Участники чата", "elder_chat_roster"), ("Расписание", "today")],
                [("Материалы группы", "materials"), ("Другие действия", "elder_tools")],
            ]
            if not user.get("is_deputy") and await groups.is_elder_of(self.db, user["id"], user["group_id"]):
                buttons.insert(2, [("Оценки группы", "grade_home")])
            else:
                buttons.insert(2, [("Мои оценки", "grades")])
            title = "📝 Старостат · заместитель" if user.get("is_deputy") else "📝 Старостат"
            group = await self.db.one("SELECT name FROM groups WHERE id=?", (user["group_id"],))
            line = f"\n{short_name(group['name'])}" if group else ""
            guide = self.settings.elder_guide_url
            links = [[NEWS_LINK]]
            if guide:
                links.append([("Инструкция для старосты", guide)])
            return Screen(title + line, buttons, art="elder", show_back=False,
                          links=links, links_first=True)
        buttons = [
            [("Ведомость", "elder_stat"), ("Домашняя работа", "elder_hw")],
            [("Расписание группы", "today"), ("Настройки", "settings")],
            [("Срочный тест", "elder_test"), ("Работа с группой", "elder_tools")],
        ]
        return Screen("📝 Старостат", buttons, art="elder", show_back=self.user_role(user) == "admin")

    @staticmethod
    def attendance_label(student):
        fio = student["fio"] or "ФИО отсутствует"
        if student["alias"]:
            return f"{student['alias']} — {fio}"
        return student["fio"] or f"{student['name']} — {fio}"

    async def elder_stat_menu(self, user, state, page=0, *, quick=False, edit_names=False, archived=False, saved=""):
        if user["group_id"] is None:
            return Screen("Группа не привязана.", back="home")
        from app.study.attendance import list_students
        students = await list_students(self.db, user["group_id"], detailed=True, removed=archived)
        page = min(max(page, 0), max(0, (len(students) - 1) // 12))
        if archived:
            menu, item = "elder_stat_archive", "elder_stat_restore"
        elif quick:
            menu, item = "elder_stat_today", "elder_stat_pick"
        elif edit_names:
            menu, item = "elder_stat_names", "elder_stat_name"
        else:
            menu, item = "elder_stat", "elder_stat_view"
        suffix = ":list" if edit_names else ""
        buttons = [[(s["name"] if quick else self.attendance_label(s),
                     f"{item}:{s['id']}{suffix}")]
                   for s in students[12*page:12*(page+1)]]
        state["attendance_page"] = page
        pages = []
        if page:
            pages.append(("‹ Предыдущие", f"{menu}:{page-1}"))
        if len(students) > 12*(page+1):
            pages.append(("Следующие ›", f"{menu}:{page+1}"))
        if pages:
            buttons.append(pages)
        if quick:
            now = datetime.now(ZoneInfo(user["timezone"]))
            state["attendance_quick"] = now.date().isoformat()
            prompt = "Выберите студента." if students else "Список группы пока пуст."
            buttons.append([("Ведомость и другие даты", "elder_stat")])
            if not students:
                buttons.append([("Добавить студентов", "elder_roster")])
            text = f"Пропуски за сегодня · {now:%d.%m}\n{prompt}"
            return Screen(f"{saved}\n\n{text}" if saved else text, buttons,
                          back="elder_menu", plain_text=True)
        state.pop("attendance_quick", None)
        if archived:
            state["attendance_roster_group"] = user["group_id"]
            text = "Удалённые участники\n" + ("Выберите, кого вернуть в ведомость." if students else "Список пуст.")
            return Screen(f"{saved}\n\n{text}" if saved else text, buttons,
                          back="elder_roster", art="attendance", reopen_target=f"{menu}:{page}")
        if edit_names:
            title = "Изменить ФИО"
            prompt = "Выберите участника." if students else "Список группы пока пуст."
            text = f"{title}\n{prompt}"
            return Screen(f"{saved}\n\n{text}" if saved else text, buttons,
                          back=f"elder_stat:{page}", art="attendance", reopen_target=f"{menu}:{page}")
        roster = [("Добавить студентов", "elder_roster")]
        if self.user_role(user) == "elder":
            roster.append(("Подписи для Excel", "elder_signatures"))
        buttons += [roster, [("Скачать ведомость Excel", "elder_stat_export")]]
        if students:
            buttons.insert(0, [("Изменить ФИО", f"elder_stat_names:{page}")])
        title = "📝 Ведомость посещаемости"
        text = title + ("\nВыберите студента." if students else "\nСписок группы пока пуст.")
        return Screen(f"{saved}\n\n{text}" if saved else text, buttons, back="elder_menu",
                      art="attendance", reopen_target=f"{menu}:{page}")

    async def elder_dispatch(self, user, state, target):
        parts = target.split(":")
        action = parts[0]
        if action in {"elder_stat", "elder_stat_today", "elder_stat_names", "elder_stat_archive"}:
            return await self.elder_stat_menu(user, state, int(parts[1]) if len(parts) > 1 else 0,
                                             quick=action == "elder_stat_today", edit_names=action == "elder_stat_names",
                                             archived=action == "elder_stat_archive")
        if action == "elder_stat_view":
            return await self.elder_stat_view(user, state, int(parts[1]))
        if action == "elder_stat_delete":
            student_id = int(parts[1])
            student = await self.elder_student(user, student_id)
            state["attendance_roster_group"] = user["group_id"]
            return Screen(f"Удалить из ведомости?\n{self.attendance_label(student)}\n\n"
                          "Пропуски сохранятся. Строку можно вернуть из списка удалённых участников.",
                          [[("Удалить из ведомости", f"elder_stat_delete_yes:{student_id}")]],
                          back=f"elder_stat_view:{student_id}", plain_text=True)
        if action in {"elder_stat_delete_yes", "elder_stat_restore"}:
            from app.study.attendance import set_roster_excluded

            group_id = user["group_id"]
            if not group_id or state.get("attendance_roster_group") != group_id:
                raise ValueError("Откройте ведомость своей группы заново.")
            student_id = int(parts[1])
            restoring = action == "elder_stat_restore"
            await self.elder_student(user, student_id, removed=restoring)
            await set_roster_excluded(self.db, group_id, student_id, excluded=not restoring)
            history = state.get("nav_history", [])
            history[:] = [frame for frame in history
                          if frame["screen"].get("reopen_target") != f"elder_stat_view:{student_id}"]
            return await self.elder_stat_menu(user, state, state.get("attendance_page", 0), archived=restoring,
                                             saved="✅ Участник возвращён в ведомость." if restoring else
                                             "✅ Участник удалён из ведомости.")
        if action in {"elder_stat_name", "elder_stat_username"}:
            student_id = int(parts[1])
            student = await self.elder_student(user, student_id)
            from_list = parts[2:] == ["list"]
            state["attendance_name_target"] = [user["group_id"], student_id, from_list]
            state["mode"] = action
            page = state.get("attendance_page", 0)
            back = f"elder_stat_names:{page}" if from_list else f"elder_stat_view:{student_id}"
            prompt = ("Введите @username, например @student123." if action == "elder_stat_username"
                      else "Введите фамилию, имя и отчество, если оно есть.")
            return Screen(f"{self.attendance_label(student)}\n\n{prompt}",
                          back=back, art="attendance", plain_text=True)
        month = datetime.now(ZoneInfo(user["timezone"])).strftime("%Y-%m")
        quick_day = state.get("attendance_quick")
        if action == "elder_stat_pick":
            if not quick_day or quick_day[:7] != month:
                return await self.elder_stat_menu(user, state, quick=True)
            state["attendance_month"] = month
            return await self.elder_stat_day(user, state, int(parts[1]), date.fromisoformat(quick_day).day)
        if action in {"elder_stat_day", "elder_stat_pairs", "elder_stat_set", "elder_stat_remove"}:
            if state.get("attendance_month") != month:
                back = "elder_stat_today" if quick_day else f"elder_stat_mark:{parts[1]}"
                return Screen("Начался новый месяц. Выберите день отметки заново.", back=back)
        if action == "elder_stat_mark":
            state.pop("attendance_quick", None)
            state["attendance_month"] = month
            return await self.elder_stat_mark(user, state, int(parts[1]))
        if action == "elder_stat_day":
            return await self.elder_stat_day(user, state, int(parts[1]), int(parts[2]))
        if action == "elder_stat_pairs":
            return await self.elder_stat_pairs(user, state, int(parts[1]), int(parts[2]), int(parts[3]))
        if action == "elder_stat_set":
            return await self.elder_stat_set(user, state, int(parts[1]), int(parts[2]), int(parts[3]), parts[4])
        if action == "elder_stat_remove":
            return await self.elder_stat_remove(user, state, int(parts[1]), int(parts[2]))
        if action == "elder_stat_export":
            return await self.elder_stat_export(user, state)
        raise ValueError(f"Неизвестное действие старостата: {action}")

    async def elder_student(self, user, student_id, *, removed=False):
        from app.study.attendance import list_students
        student = next((s for s in await list_students(self.db, user["group_id"], detailed=True, removed=removed)
                        if s["id"] == student_id), None)
        if not student:
            raise ValueError("Студент отсутствует в списке группы.")
        return student

    async def elder_stat_view(self, user, state, student_id):
        from app.study.attendance import compute_student_hours, get_month_attendance, STATUS_LABELS, USERNAME
        now = datetime.now(ZoneInfo(user["timezone"]))
        student = await self.elder_student(user, student_id)
        records = await get_month_attendance(self.db, user["group_id"], now.year, now.month, student_id)
        hours = await compute_student_hours(self.db, user["group_id"], student_id, now.year, now.month)
        lines = [self.attendance_label(student)]
        if student["telegram_id"]:
            lines.append(f"🆔 Telegram ID · {student['telegram_id']}")
        elif student["alias"]:
            lines.append("🆔 Telegram ID пока не подтверждён. Попросите участника открыть бота, выбрать свою группу "
                         "или написать /checkin в подключённом чате.")
        lines += [f"Отметки за {now.month:02d}.{now.year}",
                  f"Всего: {hours['total']} ч · Уваж: {hours['excused']} ч · Неуваж: {hours['unexcused']} ч"]
        if records:
            lines.append("")
            by_day = {}
            for r in records:
                by_day[r["day"]] = r
            for d in sorted(by_day):
                r = by_day[d]
                lines.append(f"{d:02d}.{now.month:02d}: {r['pairs']} пар ({r['hours']} ч) — {STATUS_LABELS[r['status']]}")
        buttons = [
            [("Отметить пропуск", f"elder_stat_mark:{student_id}"),
             ("Изменить ФИО" if student["fio"] else "Добавить ФИО", f"elder_stat_name:{student_id}")],
            [("Изменить @username" if student["alias"] else "Добавить @username", f"elder_stat_username:{student_id}")],
            [("Удалить из ведомости", f"elder_stat_delete:{student_id}")],
            [("К ведомости", "elder_stat")],
        ]
        profile = ""
        username = student["profile_username"]
        if username and USERNAME.fullmatch("@" + username):
            profile = f"https://t.me/{username}?profile"
        elif student["telegram_id"]:
            profile = f"tg://user?id={student['telegram_id']}"
        links = [[("👤 Открыть профиль", profile)]] if profile else []
        return Screen("\n".join(lines), buttons, back="elder_stat", links=links,
                      reopen_target=f"elder_stat_view:{student_id}")

    @staticmethod
    def finish_roster_edit(state, student_id=None):
        state.pop("attendance_name_target", None)
        history = state.get("nav_history", [])
        closed = {"elder_roster", "elder_stat_names"}
        history[:] = [frame for frame in history
                      if frame["mode"] not in ROSTER_INPUT_MODES
                      and frame["screen"].get("reopen_target", "").partition(":")[0] not in closed
                      and frame["screen"].get("reopen_target") != f"elder_stat_view:{student_id}"]

    async def elder_stat_mark(self, user, state, student_id):
        # Дни месяца группами по 10 кнопок
        buttons = []
        row = []
        now = datetime.now(ZoneInfo(user["timezone"]))
        for d in range(1, calendar.monthrange(now.year, now.month)[1] + 1):
            row.append((str(d), f"elder_stat_day:{student_id}:{d}"))
            if len(row) == 5:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        if self.user_role(user) == "elder":
            student = await self.elder_student(user, student_id)
            return Screen(f"{student['name']}\nВыберите день · {now:%m.%Y}", buttons,
                          back=f"elder_stat_view:{student_id}", plain_text=True)
        return Screen("Старостат · выберите день месяца", buttons, back=f"elder_stat_view:{student_id}")

    async def elder_stat_day(self, user, state, student_id, day, *, saved=""):
        from app.study.attendance import STATUS_LABELS, get_attendance

        now = datetime.now(ZoneInfo(user["timezone"]))
        student = await self.elder_student(user, student_id)
        record = await get_attendance(self.db, user["group_id"], student_id, now.year, now.month, day)
        buttons = [
            [("1 пара (2 ч)", f"elder_stat_pairs:{student_id}:{day}:1"),
             ("2 пары (4 ч)", f"elder_stat_pairs:{student_id}:{day}:2")],
            [("3 пары (6 ч)", f"elder_stat_pairs:{student_id}:{day}:3"),
             ("4 пары (8 ч)", f"elder_stat_pairs:{student_id}:{day}:4")],
        ]
        lines = [f"{student['name']} · {day:02d}.{now.month:02d}"]
        if record:
            lines.append(f"Отметка · {record['hours']} ч · {STATUS_LABELS[record['status']]}")
            buttons.append([("Снять отметку", f"elder_stat_remove:{student_id}:{day}")])
        lines.append("Сколько пар пропущено?")
        back = (f"elder_stat_today:{state.get('attendance_page', 0)}" if state.get("attendance_quick")
                else f"elder_stat_mark:{student_id}")
        text = "\n".join(lines)
        return Screen(f"{saved}\n\n{text}" if saved else text, buttons, back=back, plain_text=True,
                      reopen_target=f"elder_stat_day:{student_id}:{day}")

    async def elder_stat_pairs(self, user, state, student_id, day, pairs):
        if self.user_role(user) == "elder":
            student = await self.elder_student(user, student_id)
            now = datetime.now(ZoneInfo(user["timezone"]))
            actions = [(label, f"elder_stat_set:{student_id}:{day}:{pairs}:{status}")
                       for label, status in (("Без уважительной причины", "white"),
                                             ("Уважительная причина", "gray"),
                                             ("Ждём справку или приказ", "yellow"))]
            return Screen(f"{student['name']} · {day:02d}.{now.month:02d}\nПропущено пар — {pairs}. Выберите причину.",
                          [[action] for action in actions], back=f"elder_stat_day:{student_id}:{day}", plain_text=True)
        buttons = [
            [("Белая Н (неуваж)", f"elder_stat_set:{student_id}:{day}:{pairs}:white"),
             ("Серая н (уваж)", f"elder_stat_set:{student_id}:{day}:{pairs}:gray")],
            [("Жёлтая Н (приказ в ожидании)", f"elder_stat_set:{student_id}:{day}:{pairs}:yellow")],
        ]
        return Screen(f"Старостат · день {day:02d}, {pairs} пара(ы): выберите статус", buttons,
                      back=f"elder_stat_day:{student_id}:{day}")

    async def elder_stat_set(self, user, state, student_id, day, pairs, status):
        from app.study.attendance import set_attendance, compute_student_hours, STATUS_LABELS
        now = datetime.now(ZoneInfo(user["timezone"]))
        await set_attendance(self.db, user["group_id"], student_id, now.year, now.month,
                             int(day), int(pairs), status)
        if state.get("attendance_quick"):
            student = await self.elder_student(user, student_id)
            return await self.elder_stat_menu(user, state, state["attendance_page"], quick=True,
                                             saved=f"Отметка сохранена · {student['name']}")
        hours = await compute_student_hours(self.db, user["group_id"], student_id, now.year, now.month)
        return Screen(
            f"Отметка сохранена.\nДень {int(day):02d}.{now.month:02d}: {pairs} пара(я) — {STATUS_LABELS[status]}\n"
            f"Итого за месяц: {hours['total']} ч (Уваж {hours['excused']} ч, Неуваж {hours['unexcused']} ч).",
            [[("Карточка студента", f"elder_stat_view:{student_id}"), ("К ведомости", "elder_stat")]],
            back=f"elder_stat_view:{student_id}")

    async def elder_stat_remove(self, user, state, student_id, day):
        from app.study.attendance import remove_attendance
        await self.elder_student(user, student_id)
        now = datetime.now(ZoneInfo(user["timezone"]))
        removed = await remove_attendance(self.db, user["group_id"], student_id, now.year, now.month, day)
        status = "✅ Отметка снята." if removed else "За этот день уже нет отметки."
        return await self.elder_stat_day(user, state, student_id, day, saved=status)

    async def elder_stat_export(self, user, state):
        from app.study.attendance import list_students, get_month_attendance
        from app.study.attendance_xlsx import make_register
        if not user["group_id"]:
            return await self.group_prompt(user, state)
        now = datetime.now(ZoneInfo(user["timezone"]))
        group = await self.db.one("SELECT * FROM groups WHERE id=?", (user["group_id"],))
        group_name = group["name"]
        students = await list_students(self.db, group["id"], export=True, detailed=True)
        total = len(await list_students(self.db, group["id"]))
        marks = await get_month_attendance(self.db, group["id"], now.year, now.month)
        data = await asyncio.to_thread(make_register, group, students, marks, now.date())
        await self.bot.send_document(user["id"], BufferedInputFile(
            data, filename=f"Ведомость_{group_name}_{now.month:02d}.{now.year}.xlsx"))
        text = "Ведомость отправлена файлом."
        if total > len(students):
            text += f" Строк без ФИО в списке: {total - len(students)}."
        if self.user_role(user) == "elder":
            return Screen(text, [[("Настроить подписи в Excel", "elder_signatures")]],
                          back="elder_stat", plain_text=True)
        return Screen(text, back="elder_stat")

    async def elder_notify_menu(self, user, state):
        # Заглушка меню уведомлений группы.
        options = prefs(user)
        tz = ZoneInfo(user["timezone"])
        return Screen(
            f"Уведомления группы (МСК)\n\n"
            f"Текущее время рассылки: {options.get('evening', '20:00')} МСК.\n"
            f"Изменить время можно в настройках рассылок.",
            [[("Время рассылки", "clock.evening")]], back="home")

    def leader(self, user):
        options = prefs(user)
        return bool(self.settings.stage3_enabled and user["group_id"] is not None
                    and options.get("leader_for") == user["group_id"])

    def user_role(self, user):
        """Определяет роль пользователя: admin / elder / student."""
        if user["id"] in self.settings.admins:
            return "admin"
        if user["group_id"] and (user.get("role") == "elder" or user.get("is_deputy")
                                 or prefs(user).get("leader_for") == user["group_id"]):
            return "elder"
        return "student"

    async def member(self, event):
        chat = event.chat
        if chat.type not in {"group", "supergroup"}:
            return
        status = event.new_chat_member.status
        if status in {"left", "kicked"}:
            await groups.deactivate_chat(self.db, chat.id)
            return
        if status not in {"member", "restricted", "administrator", "creator"}:
            return
        ready = status in {"administrator", "creator"}
        async with self.jobs.chat_schedule_locks[chat.id]:
            row = await groups.get_chat(self.db, chat.id)
            await groups.upsert_chat(self.db, chat.id, chat.title or "")
            await groups.set_chat_admin(self.db, chat.id, ready)
        if not ready:
            return
        if not (row and row["group_id"]) and not await self.can_use_group(getattr(event, "from_user", None)):
            with suppress(TelegramAPIError):
                await self.jobs._hint(chat.id, "Откройте ПараГраф в личке и затем отправьте команду /schedule с кодом группы.")
            return
        if row and row["group_id"]:
            with suppress(TelegramAPIError):
                # Promotion to admin is the moment pinning and photos start to work: redo both.
                await self.jobs.send_chat_schedule(chat.id, force=status in {"administrator", "creator"})
            return
        code = find_group_code(chat.title or "")
        if code:
            try:
                await self.bind_chat(chat.id, code)
            except (ValueError, TelegramAPIError) as error:
                self.log(error)
                with suppress(TelegramAPIError):
                    await self.bot.send_message(chat.id, str(error)[:300])
        else:
            with suppress(TelegramAPIError):
                await self.bot.send_message(chat.id, self.group_setup_prompt())

    async def bind_chat(self, chat_id, query):
        group_id = await self.resolve_group_schedule(query)
        await groups.bind_chat(self.db, chat_id, group_id)
        await self.jobs.send_chat_schedule(chat_id)

    async def can_use_group(self, actor):
        if not actor:
            return False
        user = await self.user(actor.id)
        return beta.admitted(user, self.settings, await beta.enabled(self.db))

    async def chat_member(self, event):
        if event.chat.type not in {"group", "supergroup"}:
            return
        member = event.new_chat_member
        present = member.status not in {"left", "kicked"} and (
            member.status != "restricted" or member.is_member)
        await groups.remember_chat_user(self.db, event.chat.id, member.user, present=present)

    async def group_message(self, message):
        chat = message.chat
        actor = getattr(message, "from_user", None)
        if pinned := getattr(message, "pinned_message", None):
            row = await groups.get_chat(self.db, chat.id)
            if not row or not row["active"]:
                return
            bot_id = getattr(self.bot, "id", None)
            if pinned.message_id == row["pinned_message_id"] or (bot_id and getattr(actor, "id", None) == bot_id):
                with suppress(TelegramAPIError):
                    await self.bot.delete_message(chat.id, message.message_id)
            elif row["auto_repin"] and row["bot_admin"] == 1 and row["pinned_message_id"]:
                await groups.update_chat_setting(self.db, chat.id, repin_due=max(utc_now(), row["last_repin"] + 60))
            return
        if actor and getattr(actor, "username", None):
            await groups.remember_chat_user(self.db, chat.id, actor)
        for joined in getattr(message, "new_chat_members", None) or ():
            await groups.remember_chat_user(self.db, chat.id, joined)
        if left := getattr(message, "left_chat_member", None):
            await groups.remember_chat_user(self.db, chat.id, left, present=False)
        if not message.text:
            return
        text = message.text.strip()
        username = self.settings.bot_username
        if not (text.startswith(("/start", "/schedule", "/raspisanie")) or find_group_code(text)
                or username and f"@{username.lower()}" in text.lower()):
            return
        if not await self.can_use_group(getattr(message, "from_user", None)):
            return
        async with self.user_lock(("chat", chat.id)):
            row = await groups.get_chat(self.db, chat.id)
            if row is None:
                await groups.upsert_chat(self.db, chat.id, chat.title or "")
                row = await groups.get_chat(self.db, chat.id)
            if row["bot_admin"] == 0:
                return
            command_message = text.startswith("/")
            if command_message:
                command, _, argument = text.partition(" ")
                name, _, recipient = command.lower().partition("@")
                if name not in {"/start", "/schedule", "/raspisanie"} or (recipient and recipient != username.lower()):
                    return
                if row["group_id"]:
                    with suppress(TelegramAPIError):
                        await self.jobs.send_chat_schedule(chat.id)
                    return
                code = find_group_code(argument)
                if not code and await groups.find_group(self.db, argument.strip()):
                    code = argument.strip()
            elif row["group_id"]:
                return
            else:
                code = find_group_code(text)
            if not code:
                if command_message or (username and f"@{username.lower()}" in text.lower()):
                    with suppress(TelegramAPIError):
                        await message.reply(self.group_setup_prompt())
                return
            try:
                await self.bind_chat(chat.id, code)
            except (ValueError, TelegramAPIError) as error:
                self.log(error)
                with suppress(TelegramAPIError):
                    await message.reply(str(error)[:300])

    async def callback(self, query):
        with suppress(TelegramAPIError):
            await query.answer()
        uid = query.from_user.id
        if not query.message or query.message.chat.id != uid or not query.data:
            return
        if query.data.startswith("p:") and query.data.endswith(":cancel"):
            state = await self.panel.current(uid)
            if (query.data == f"p:{state.get('nonce')}:cancel" and query.message.message_id == state.get("message")
                    and (task := self.work.get(uid))):
                task.cancel()
            return
        async with self.user_lock(uid):
            user = await self.user(uid)
            if not user:
                return
            state = await self.panel.current(uid)
            if not beta.admitted(user, self.settings, await beta.enabled(self.db)):
                if state.get("actions"):
                    await self.panel.show(uid, Screen(beta.closed_message(user), show_back=False, plain_text=True), state)
                return
            await self.remember_username(user, query.from_user)
            if query.data.startswith("n:"):
                await self.notice(query, user, state)
                return
            prefix = f"p:{state.get('nonce')}:"
            if not query.data.startswith(prefix) or query.message.message_id != state.get("message"):
                return
            target = query.data[len(prefix):]
            if target not in state.get("actions", ()):
                return
            action = target.split(".", 1)[0]
            remember = True
            try:
                scope = [self.user_role(user), user["group_id"], NAV_VERSION]
                previous_scope = state.get("nav_scope") or []
                fallback = state.get("nav_view", {}).get("screen", {}).get("back", "home")
                if previous_scope != scope:
                    state.pop("nav_view", None)
                    state.pop("nav_history", None)
                    state["nav_scope"] = scope
                    if previous_scope[:2] != scope[:2]:
                        fallback = "home"
                if action == "nav_back":
                    await self._navigate_back(uid, user, state, fallback)
                    return
                if action == "retry":
                    await self.retry(user, state)
                    return
                if action in SLOW_ACTIONS:
                    await self.run_slow(user, state, self.dispatch(user, state, target), target)
                    return
                result = await self.dispatch(user, state, target)
                remember = action.partition(":")[0] not in REPLACE_VIEW_ACTIONS
            except Exception as error:
                self.log(error)
                result = error_screen(error, "home")
            if result:
                updated = await self.user(uid)
                if updated:
                    await self.panel.show(uid, result, state, remember=remember, target=target)
                else:
                    await self.panel.remove(uid, state.get("message"))
                    for extra in state.get("extras", ()):
                        await self.panel.remove(uid, extra)
                    await self.bot.send_message(uid, result.text)

    async def _navigate_back(self, uid, user, state, fallback):
        if await self.panel.back(uid, state, lambda target: self.dispatch(user, state, target)):
            return
        try:
            screen = await self.dispatch(user, state, fallback)
        except ValueError:
            screen = None
        if not screen:
            state.pop("mode", None)
            screen = await self.home(user, state)
        await self.panel.show(uid, screen, state, remember=False, target=fallback)

    async def notice(self, query, user, state):
        if query.data.endswith(":grades"):
            await self.panel.show(user["id"], await self.dispatch(user, state, "grades"), state, target="grades")
            return
        try:
            _, record, command = query.data.split(":")
            if command not in {"no", "add"}:
                return
            row = await self.db.one("SELECT payload FROM outbox WHERE user_id=? AND id=? AND status='sent'",
                                    (user["id"], int(record)))
            if not row:
                return
        except ValueError:
            return
        item = json.loads(row["payload"])
        message = query.message
        delivered = getattr(message, "text", None) or item["text"]
        parts = delivered.split("\n\n")
        questions = [part for part in parts if part.startswith(AFTER_QUESTION)]
        if not questions:
            return
        uid = user["id"]
        if command == "add" and self.user_role(user) != "student":
            state["prompt_subject"] = questions[0].removeprefix(AFTER_QUESTION)
            await self.panel.show(uid, await self.homework.show(user, state, "hw_add", ""), state)
        await self.db.write("UPDATE outbox SET status='responded' WHERE id=? AND user_id=?", (record, uid))
        remaining = "\n\n".join(part for part in parts if part not in questions).strip()
        try:
            if remaining:
                await self.panel._text(uid, remaining, None, message=message.message_id, lessons=True)
            else:
                await self.bot.delete_message(uid, message.message_id)
        except TelegramAPIError:
            with suppress(TelegramAPIError):
                await message.edit_reply_markup(reply_markup=None)

    async def dispatch(self, user, state, target):
        screen = await self._dispatch(user, state, target)
        if screen and not screen.art:
            screen.art = state.get("mode") or target.split(".", 1)[0].split(":", 1)[0]
        return screen

    async def _dispatch(self, user, state, target):
        action, _, arg = target.partition(".")
        if action == "reopen" and arg in SLOW_INPUT:
            action, arg = arg, ""
        uid = user["id"]
        state.pop("mode", None)
        if action != "retry":
            state.pop("retry", None)
        if action == "allow_study_ai":
            options = prefs(user)
            options["ai"] = True
            await self.db.write("UPDATE users SET settings=? WHERE id=?", (encode(options), uid))
            if state.pop("ai_resume_file", False):
                return await self.study_file_action(user, state, "file_menu")
            return await self.learning.screen(await self.user(uid), state, "study", "")
        if action in {"home", "help", "help_file", "age_confirm", "age_decline"}:
            return await self.home(user, state)
        if action == "widget_android" or action.startswith("widget_android_"):
            return await android_widget_screen(self, user, action)
        if action == "widget" or action.startswith("widget_"):
            return await ios_widget_screen(self, user, action)
        if action == "grades" or action.startswith("grade_"):
            return await grade_ui.screen(self, user, state, action, arg)
        if action == "university_schedule":
            saved = await self.db.one("SELECT value FROM bot_settings WHERE key='university_links'")
            links = json.loads(saved["value"]) if saved else {}
            source = "https://kzn.rpa-mu.ru/raspisanie-zanyatij"
            buttons = [[(label, url)] for label, url in links.items()] or [[("Официальный архив ВГУЮ", source)]]
            return Screen("Расписание вуза\nБакалавриат, специалитет и магистратура.",
                          links=buttons, back="home", art="schedule")
        if action in STAGE3 and not self.settings.stage3_enabled:
            raise ValueError("Раздел пока выключен.")
        if action in ADMIN_ACTIONS:
            return await self.admin.screen(user, state, action, arg)
        role = self.user_role(user)
        if action in {"hw_group", "hw_group_items", "hw_edit_group"}:
            if role != "admin":
                raise ValueError("Раздел доступен администратору.")
            if action == "hw_edit_group":
                row = await self.db.one("SELECT group_id FROM group_homework WHERE id=?", (arg,))
                if not row:
                    raise ValueError("Задание недоступно.")
                state["hw_publish_group"] = row["group_id"]
                return await self.homework.show(user | {"group_id": row["group_id"]}, state, "hw_edit", f"-{arg}")
            if not await self.db.one("SELECT 1 FROM groups WHERE id=?", (arg,)):
                raise ValueError("Учебная группа не найдена.")
            if action == "hw_group_items":
                items = await self.db.rows("SELECT id,subject FROM group_homework WHERE group_id=? "
                                           "ORDER BY id DESC LIMIT 20", (arg,))
                buttons = [[("Новое задание", f"hw_group.{arg}")]]
                buttons += [[(item["subject"][:55], f"hw_edit_group.{item['id']}")] for item in items]
                return Screen("Задания группы", buttons, back=f"admin_group.{arg}")
            state["hw_publish_group"] = int(arg)
            user = user | {"group_id": int(arg)}
            screen = await self.homework.show(user, state, "hw_add", "")
            screen.back = f"admin_group.{arg}"
            return screen
        if role == "student" and action in {"hw_add", "hw_subject", "hw_due", "hw_preview", "hw_disc", "hw_save", "hw_edit", "hw_body",
                                             "eios", "eios_import", "recognized_hw"}:
            raise ValueError("Задания публикуют староста и администратор.")
        if action.startswith("file_"):
            return await self.study_file_action(user, state, action, arg)
        if action == "material_study":
            material = await self.db.one("SELECT * FROM materials WHERE id=? AND (user_id=? OR group_id=?)",
                                         (arg, uid, user["group_id"]))
            if not material:
                raise ValueError("Материал недоступен.")
            parts = await self.db.rows("SELECT location,body FROM material_chunks WHERE material_id=? ORDER BY id", (arg,))
            fragments = [Fragment(part["location"], part["body"]) for part in parts]
            state["study_upload"] = prepare_upload(material["title"], fragments, material["file_id"]) | {
                "back": f"material_open.{arg}.0", "shared": True}
            return await self.study_file_action(user, state, "file_menu")
        if action == "groups":
            return await self.group_prompt(user, state)
        if action.startswith("elder_") and self.user_role(user) not in {"elder", "admin"}:
            raise ValueError("Раздел доступен старосте группы.")
        if action.startswith("elder_announcement"):
            return await self.elder_announcement(user, state, action)
        if action in {"elder_chat_roster", "elder_chat_scan", "elder_chat_import"}:
            return await group_roster.show(self, user, action, arg)
        if action in {"elder_chat_settings", "elder_chat_repin"}:
            rooms = [chat for chat in await groups.bound_chats(self.db, user["group_id"]) if chat["chat_id"] < 0]
            if action == "elder_chat_repin":
                chat = next((room for room in rooms if room["chat_id"] == int(arg)), None)
                if not chat:
                    raise ValueError("Этот чат не относится к вашей группе.")
                await groups.update_chat_setting(self.db, chat["chat_id"], auto_repin=int(not chat["auto_repin"]),
                                                 repin_due=None)
                chat["auto_repin"] = int(not chat["auto_repin"])
            buttons = [[(f"{'Вкл' if room['auto_repin'] else 'Выкл'} · {room['title'][:45]}",
                         f"elder_chat_repin.{room['chat_id']}")] for room in rooms]
            return Screen("📌 Закреп расписания\n" + ("Выберите чат, чтобы изменить настройку." if rooms else
                          "Сначала подключите чат группы."), buttons, back="elder_tools", plain_text=True,
                          reopen_target="elder_chat_settings")
        if action.startswith("elder_deputies"):
            return await self.elder_deputies(user, state, action, arg)
        if action.startswith("elder_test"):
            return await self.elder_test(user, state, action)
        if action == "elder_menu":
            if not user["group_id"]:
                return await self.group_prompt(user, state)
            return await self.elder_home(user, state)
        if action == "elder_tools":
            buttons = [[("Общий материал", "elder_material"), ("Событие", "elder_event")],
                       [("Срочный тест", "elder_test"), ("Закреп расписания", "elder_chat_settings")],
                       [("Уведомления группы", "elder_notify")]]
            if self.user_role(user) == "elder":
                buttons.append([("Подготовка", "study"), ("Настройки", "settings")])
                if not user.get("is_deputy") and await groups.is_elder_of(self.db, user["id"], user["group_id"]):
                    buttons.append([("Заместители", "elder_deputies")])
            return Screen("Работа с группой", buttons, back="elder_menu")
        if action == "elder_signatures" and self.user_role(user) == "elder" and not user.get("is_deputy"):
            state["mode"] = action
            return Screen("Подписи для ведомости\nВведите ФИО старосты и ФИО куратора двумя строками.",
                          back="elder_stat", plain_text=True)
        if action.startswith("elder_roster"):
            if not user["group_id"]:
                return await self.group_prompt(user, state)
            if action == "elder_roster":
                group = await self.db.one("SELECT roster_mode FROM groups WHERE id=?", (user["group_id"],))
                label = "@username" if group["roster_mode"] == "username" else "ФИО"
                buttons = [
                    [("Добавить по ФИО", "elder_roster_names"), ("Добавить по @username", "elder_roster_users")],
                    [("Дополнить ФИО или связать аккаунт", "elder_roster_link")],
                    [("Сортировать по ФИО", "elder_roster_mode.name"),
                     ("Сортировать по @username", "elder_roster_mode.username")],
                ]
                if await self.db.one("SELECT 1 FROM attendance_roster_exclusions WHERE group_id=? LIMIT 1",
                                     (user["group_id"],)):
                    buttons.append([("Удалённые участники", "elder_stat_archive")])
                return Screen(f"Список группы · сортировка по {label}", buttons, back="elder_stat", plain_text=True,
                              reopen_target="elder_roster")
            if action == "elder_roster_mode" and arg in {"name", "username"}:
                await self.db.write("UPDATE groups SET roster_mode=? WHERE id=?", (arg, user["group_id"]))
                return await self.elder_stat_menu(user, state)
            prompts = {
                "elder_roster_names": "Введите ФИО студентов, каждое с новой строки.",
                "elder_roster_users": "Введите @username студентов, каждый с новой строки. ФИО можно дописать позже.",
                "elder_roster_link": "Введите @username и ФИО одной строкой. Если у студента нет @username, "
                                     "попросите его Telegram ID из раздела «Мои оценки» и введите ID и ФИО.",
            }
            if action in prompts:
                state["mode"] = action
                return Screen(prompts[action], back="elder_roster", plain_text=True)
        if action.startswith("elder_stat"):
            return await self.elder_dispatch(user, state, target)
        if action == "more":
            commands = [("Учить", "study"), ("Настройки", "settings")]
            if self.leader(user):
                commands.append(("Староста", "leader"))
            if user["id"] in self.settings.admins:
                commands.append(("Администрирование", "admin"))
            return Screen("Ещё", rows(commands))
        if action in {"settings", "notifications", "toggle", "clock", "export", "delete", "delete_confirm"}:
            return await self.settings_screen(user, state, action, arg)
        if user["group_id"] is None and not (role == "admin" and action.startswith("hw_") and state.get("hw_publish_group")):
            return await self.group_prompt(user, state)
        if action == "lesson_search":
            return schedule_search.prompt(state)
        if action == "lesson_search_page":
            query = state.get("lesson_search_query")
            return (await schedule_search.results(self.db, user, state, query, int(arg)) if query
                    else schedule_search.prompt(state))
        if action in {"today", "day", "daytext", "tomorrow", "dayformat"}:
            today = datetime.now(ZoneInfo(user["timezone"])).date()
            home = False
            if action == "dayformat":
                view, day_value, *context = arg.split(".")
                user = await self.set_schedule_view(user, view)
                target_day = date.fromisoformat(day_value)
                home = context == ["home"] and target_day == today
            elif action == "tomorrow":
                target_day = today + timedelta(days=1)
            else:
                target_day = date.fromisoformat(arg) if arg else today
                if action == "daytext":
                    user = await self.set_schedule_view(user, "text")
            if home and self.user_role(user) == "student":
                return await self.student_home(user, state, target_day)
            return await day_screen(self, user, target_day, home=home, force_text=prefs(user).get("day_view") == "text",
                                    label="Завтра" if action == "tomorrow" else "")
        if action == "schedule_format":
            view, page, index = arg.split(".")
            if page not in {"week", "month"}:
                raise ValueError("Откройте расписание заново.")
            return await self.schedule_screen(await self.set_schedule_view(user, view), page, index)
        if action == "eios":
            if self.user_role(user) != "admin":
                state["mode"] = "eios_import"
                return Screen("Импорт заданий из ЭИОС\nЕсли у календаря дисциплины есть экспорт, скачайте файл .ics "
                              "и прикрепите его прямо в этот чат.",
                              back="homework", plain_text=True, links=[[("Открыть ЭИОС", EIOS_URL)]])
            return Screen("В ЭИОС откройте нужную дисциплину. Если в календаре доступен экспорт, скачайте файл .ics и загрузите сюда. "
                          "Бот добавит задания со сроками в ваш список. Для обновления сроков загрузите свежий файл.", [[("Загрузить .ics", "eios_import")]],
                          back="homework", links=[[("Открыть личный кабинет", EIOS_URL)]])
        if action == "eios_import":
            state["mode"] = action
            return Screen("Прикрепите файл календаря .ics.", back="eios")
        if action in {"week", "month", "events"}:
            return await self.schedule_screen(user, action, arg)
        if action == "focus_cancel":
            await self.db.write("DELETE FROM jobs WHERE user_id=? AND kind='focus'", (uid,))
            await self.db.write("UPDATE outbox SET status='skipped' WHERE user_id=? AND key LIKE 'focus:%' AND status='pending'", (uid,))
            return Screen("Активные таймеры отменены.", back="study")
        if action in {"recognized_save", "recognized_hw"}:
            if role == "student":
                raise ValueError("Загружать материалы могут староста, заместители и администратор.")
            body = state.get("recognized")
            if not body:
                raise ValueError("Распознанный текст отсутствует.")
            if action == "recognized_save":
                count = await save_material(self.db, uid, None, "Общее", "Распознанный текст", [Fragment("текст", body)])
                state.pop("recognized", None)
                return Screen(f"Материал сохранён. Фрагментов: {count}.", back="materials")
            state["draft"] = {"subject": "", "body": body, "due": None, "kind": "ДЗ", "note": "", "key": token_hex(12)}
            return self.homework.preview(state, ZoneInfo(user["timezone"]))
        if action in {"leader", "group_material", "group_event"}:
            if not self.leader(user):
                raise ValueError("Роль старосты не назначена для этой группы.")
            if action == "leader":
                return Screen("Староста", rows([("Общий материал", "group_material"), ("Событие", "group_event")]))
            if action == "group_event":
                state["mode"] = action
                return Screen("Введите дата | время | название общего события.", back="leader")
        if action == "elder_hw":
            result = await self._dispatch(user, state, "homework")
            result.art = "homework"
            return result
        if action == "elder_notify":
            return await self.elder_notify_menu(user, state)
        if action == "elder_material":
            state["mode"] = "elder_material"
            return Screen("Общий материал группы\nВведите название материала.", back="home")
        if action == "elder_event":
            state["mode"] = "elder_event"
            return Screen("Событие группы\nВведите дата | время | название.", back="home")
        if action == "admin_stats":
            if user["id"] not in self.settings.admins:
                raise ValueError("Раздел только для администратора.")
            from app.core.groups import admins_with_stats
            stats = await admins_with_stats(self.db)
            lines = [
                f"Всего пользователей: {stats['total_users']}",
                f"Активных групп: {stats['total_chats']}",
                "По ролям: " + ", ".join(f"{k} — {v}" for k, v in stats["by_role"].items()),
            ]
            if stats["by_group"]:
                lines.append("")
                lines.append("По группам:")
                for row in stats["by_group"]:
                    lines.append(f"  {row['group_name'] or '—'}: {row['role']} — {row['n']}")
            return Screen("Статистика бота\n" + "\n".join(lines), back="admin")
        if action in {"hw_file", "hw_study"}:
            row = await self.homework.item(uid, arg)
            if not row or not row["file_id"]:
                raise ValueError("Вложение недоступно.")
            if action == "hw_file":
                await self.bot.send_document(uid, row["file_id"])
                return Screen("Учебный файл отправлен.", back=f"hw_item.{arg}", plain_text=True)
            state["study_upload"] = {"name": row["subject"], "text": row["body"],
                                     "back": f"hw_item.{arg}", "file_id": row["file_id"]}
            return await self.study_file_action(user, state, "file_menu")
        if action.startswith("hw_") or action == "homework":
            if action == "hw_add":
                state.pop("hw_publish_group", None)
            selected = state.get("hw_publish_group") if role == "admin" and action in {"hw_subject", "hw_disc", "hw_due"} else None
            screen = await self.homework.show(user | {"group_id": selected} if selected else user, state, action, arg)
            if action == "homework":
                if role == "admin":
                    screen.buttons.insert(1, [("Задания из ЭИОС", "eios")])
                else:
                    screen.links = [[("Открыть ЭИОС", EIOS_URL)]]
                    if role == "elder":
                        screen.buttons.append([("Импортировать мой календарь ЭИОС", "eios")])
                if role == "student":
                    screen.buttons = [row for row in screen.buttons if row[0][1] != "hw_add"]
                else:
                    screen.buttons[0] = [("Опубликовать задание", "hw_add")]
                screen.image = None
                screen.text = screen.text.replace("Домашка\n", "Задания\n", 1)
                screen.art = "homework_v2"
            if action in {"hw_add", "hw_item", "hw_status"} and role != "admin":
                screen.plain_text = True
            if action in {"hw_item", "hw_status"} and int(arg.split(".")[0]) < 0 and role in {"elder", "admin"}:
                screen.buttons.append([("Изменить задание", f"hw_edit.{arg.split('.')[0]}")])
            if action == "hw_save" and role == "elder":
                saved = screen.text
                screen = await self._dispatch(user, state, "homework")
                screen.text = saved + "\n\n" + screen.text
            return screen
        result = await self.learning.screen(user, state, action, arg)
        return result or await self.home(user, state)

    async def elder_deputies(self, user, state, action, arg=""):
        uid, group_id = user["id"], user["group_id"]
        if not await groups.is_elder_of(self.db, uid, group_id):
            raise ValueError("Заместителей назначает староста группы.")
        if action == "elder_deputies_add":
            state["mode"] = action
            return Screen("Введите Telegram ID участника вашей группы.", back="elder_deputies", plain_text=True)
        if action == "elder_deputies_remove":
            await groups.change_deputy(self.db, group_id, uid, int(arg), remove=True)
        deputies = await self.db.rows("SELECT user_id FROM elder_deputies WHERE group_id=? ORDER BY user_id", (group_id,))
        buttons = [[(f"Снять роль · {row['user_id']}", f"elder_deputies_remove.{row['user_id']}")] for row in deputies]
        if len(deputies) < 2:
            buttons.append([("Назначить заместителя", "elder_deputies_add")])
        return Screen(f"Заместители старосты · {len(deputies)} из 2", buttons, back="elder_menu", art="elder")

    async def elder_announcement(self, user, state, action):
        if self.user_role(user) != "elder":
            raise ValueError("Объявления отправляет староста группы.")
        group_id = user["group_id"]
        if action == "elder_announcement":
            state.pop("elder_announcement_draft", None)
            buttons = [[("Статус отправки", "elder_announcement_status")]] if state.get("elder_announcement_last") else []
            if not any(chat["chat_id"] < 0 and chat.get("bot_admin") != 0
                       for chat in await groups.bound_chats(self.db, group_id)):
                return Screen("К вашей учебной группе пока не подключён чат Telegram.",
                              buttons, back="elder_menu", plain_text=True)
            state["mode"] = action
            return Screen("📣 Объявление группе\nПришлите текст, фото, видео, файл или другое сообщение. "
                          "Перед отправкой бот покажет, куда оно уйдёт.",
                          buttons, back="elder_menu", plain_text=True)
        if action == "elder_announcement_send":
            draft = state.get("elder_announcement_draft")
            if not draft or draft["group_id"] != group_id:
                raise ValueError("Создайте объявление для своей текущей группы.")
            key = f"elder_announcement:{user['id']}:{draft['key']}"
            copy = {"copy": draft["copy"], "clean_copy": prefs(user)["clean"]} if draft.get("copy") else {}
            count = await groups.notify_group(self.db, group_id, draft["text"], key,
                                              kind="elder_announcement", ttl=7*86400, **copy)
            if not count:
                return Screen("В группе пока нет подключённых чатов Telegram.", back="elder_menu", plain_text=True)
            state["elder_announcement_last"] = key
            state.pop("elder_announcement_draft", None)
            return Screen(f"Объявление в очереди · чатов {count}.",
                          [[("Статус отправки", "elder_announcement_status")]], back="elder_menu", plain_text=True)
        key = state.get("elder_announcement_last")
        counts = {row["status"]: row["n"] for row in await self.db.rows(
            "SELECT status,count(*) AS n FROM chat_outbox WHERE key GLOB ? GROUP BY status",
            (f"{key}:*",))} if key else {}
        if not counts:
            return Screen("Нет данных о последнем объявлении.", back="elder_menu", plain_text=True)
        queued = counts.get("pending", 0) + counts.get("sending", 0)
        failed = counts.get("expired", 0) + counts.get("skipped", 0)
        text = (f"Объявление группе\nОтправлено — {counts.get('sent', 0)}\nВ очереди — {queued}"
                f"\nНе доставлено — {failed}")
        if counts.get("uncertain"):
            text += f"\nДоставка не подтверждена — {counts['uncertain']}"
        return Screen(text, [[("Обновить статус", "elder_announcement_status")]] if queued else [],
                      back="elder_menu", plain_text=True)

    def urgent_group(self, user):
        if self.user_role(user) not in {"elder", "admin"} or user["group_id"] is None:
            raise ValueError("Срочный тест публикует староста своей группы или администратор с выбранной группой.")
        return user["group_id"]

    def urgent_draft(self, user, state):
        group_id = self.urgent_group(user)
        draft = state.get("urgent_test")
        if not draft or draft["group_id"] != group_id:
            raise ValueError("Откройте «Срочный тест» и создайте предупреждение для своей группы.")
        return draft

    async def elder_test(self, user, state, action):
        group_id = self.urgent_group(user)
        if action == "elder_test":
            state.pop("urgent_test", None)
            buttons = [[("Последнее предупреждение", "elder_test_status")]] if state.get("urgent_test_last") else []
            if not any(chat["chat_id"] < 0 for chat in await groups.bound_chats(self.db, group_id)):
                return Screen("К вашей учебной группе пока не подключён чат Telegram.", buttons, back="elder_menu")
            state["mode"] = action
            return Screen("Срочный тест\nНапишите предмет и задание через |.\n"
                          "Например, История | Пройти тест по теме 3 в ЭИОС.", buttons, back="elder_menu", art="elder")
        if action == "elder_test_status":
            last = state.get("urgent_test_last", {})
            counts = {row["status"]: row["n"] for row in await self.db.rows(
                "SELECT status,count(*) AS n FROM chat_outbox WHERE key GLOB ? GROUP BY status",
                (f"{last['key']}:*",))} if last.get("group_id") == group_id else {}
            if not counts:
                return Screen("Нет данных о последнем предупреждении.", back="elder_test")
            pending = counts.get("pending", 0) + counts.get("sending", 0)
            failed = counts.get("skipped", 0) + counts.get("expired", 0)
            text = f"Срочный тест\nОтправлено · {counts.get('sent', 0)}\nВ очереди · {pending}\nНе доставлено · {failed}"
            if counts.get("uncertain"):
                text += f"\nДоставка не подтверждена · {counts['uncertain']}"
            return Screen(text, [[("Обновить статус", action)]] if pending else [], back="elder_test", art="elder")
        draft = self.urgent_draft(user, state)
        if action == "elder_test_term":
            return Screen("Срок прохождения теста", [[("На срок от публикации", "elder_test_duration")],
                                                     [("До даты", "elder_test_deadline")]],
                          back="elder_test", art="elder")
        prompts = {
            "elder_test_duration": "Сколько времени будет на тест? Например, 2 ч или 3 дня.",
            "elder_test_deadline": "До какой даты открыт тест? Например, 15.12 18:00. Без времени срок будет до 23:59.",
            "elder_test_publish_at": "Когда отправить предупреждение? Например, 12.12 14:30. Без времени отправлю в 08:00.",
        }
        if action in prompts:
            state["mode"] = action
            back = "elder_test_preview" if action == "elder_test_publish_at" else "elder_test_term"
            return Screen(prompts[action], back=back, art="elder")
        tz = ZoneInfo(self.settings.tz_default)
        if action in {"elder_test_preview", "elder_test_send_now", "elder_test_send_later"}:
            stamp = utc_now()
            due = draft.get("publish_at") if action in {"elder_test_preview", "elder_test_send_later"} else None
            if due is not None and due <= stamp:
                draft.pop("publish_at", None)
                return Screen("Время публикации уже прошло. Выберите новое время или отправьте сейчас.",
                              [[("Отправить сейчас", "elder_test_send_now")],
                               [("Выбрать дату отправки", "elder_test_publish_at")]], back="elder_test_term",
                              input_accepted=False)
            due = due if due is not None else stamp
            deadline = due + draft["duration"] if "duration" in draft else draft.get("deadline")
            if deadline is None:
                return await self.elder_test(user, state, "elder_test_term")
            if deadline <= due:
                return Screen("Срок теста должен закончиться после отправки предупреждения.",
                              [[("Изменить срок", "elder_test_term")], [("Выбрать дату отправки", "elder_test_publish_at")]],
                              back="elder_menu", input_accepted=False)
            end = datetime.fromtimestamp(deadline, tz)
            when = datetime.fromtimestamp(due, tz)
            timezone = "МСК" if tz.key == "Europe/Moscow" else tz.key
            text = f"🔴 Срочный тест · {draft['subject']}\n\n{draft['description']}\n\nДо {end:%d.%m.%Y %H:%M} ({timezone})"
            if action == "elder_test_preview":
                if draft.get("publish_at"):
                    buttons = [[("Запланировать отправку", "elder_test_send_later")],
                               [("Поменять дату отправки", "elder_test_publish_at")]]
                    heading = f"Отправка {when:%d.%m.%Y в %H:%M}"
                else:
                    buttons = [[("Отправить сейчас", "elder_test_send_now")],
                               [("Выбрать дату отправки", "elder_test_publish_at")]]
                    heading = "Предпросмотр"
                buttons.append([("Изменить срок теста", "elder_test_term")])
                return Screen(f"{heading}\n\n{text}", buttons, back="elder_test_term", plain_text=True)
            key = f"elder_test:{user['id']}:{draft['key']}"
            count = await groups.notify_group(
                self.db, group_id, text, key, kind="elder_test", due=due, ttl=deadline - due,
                event_key=key, event_title=f"Срочный тест · {draft['subject']}", deadline=deadline)
            if not count:
                return Screen("У группы нет подключённого чата Telegram.", back="elder_menu")
            state["urgent_test_last"] = {"key": key, "group_id": group_id}
            state.pop("urgent_test", None)
            title = "Предупреждение в очереди" if action == "elder_test_send_now" else f"Отправка {when:%d.%m.%Y в %H:%M}"
            return Screen(f"{title}\nЧатов группы · {count}", [[("Статус отправки", "elder_test_status")]],
                          back="elder_menu", art="elder")
        raise ValueError("Откройте «Срочный тест» заново.")

    async def urgent_input(self, user, state, mode, text):
        if mode == "elder_test":
            group_id = self.urgent_group(user)
            subject, _, description = text.partition("|")
            subject, description = " ".join(subject.split()), description.strip()
            if not (1 <= len(subject) <= 100 and 1 <= len(description) <= 3000):
                raise ValueError("Укажите предмет и описание через |. До 100 и 3000 символов соответственно.")
            state["urgent_test"] = {"key": token_hex(12), "group_id": group_id,
                                    "subject": subject, "description": description}
            return await self.elder_test(user, state, "elder_test_term")
        draft = self.urgent_draft(user, state)
        now = datetime.now(ZoneInfo(self.settings.tz_default))
        if mode == "elder_test_duration":
            draft["duration"] = duration_seconds(text)
            draft.pop("deadline", None)
        elif mode == "elder_test_deadline":
            draft["deadline"] = local_timestamp(text, now, "23:59")
            draft.pop("duration", None)
        elif mode == "elder_test_publish_at":
            draft["publish_at"] = local_timestamp(text, now, "08:00")
        return await self.elder_test(user, state, "elder_test_preview")

    async def study_file_action(self, user, state, action, arg=""):
        role = self.user_role(user)
        if action in {"file_upload", "file_upload_group"}:
            if self.user_role(user) == "student":
                raise ValueError("Файлы для группы загружают староста, заместители и администратор.")
            state.pop("upload_group", None)
            if action == "file_upload_group":
                if role != "admin" or not await self.db.one("SELECT 1 FROM groups WHERE id=?", (arg,)):
                    raise ValueError("Учебная группа недоступна.")
                state["upload_group"] = int(arg)
            state["mode"] = "study_file"
            return Screen("Подготовка по файлу\nПришлите PDF, презентацию PPTX, DOCX, XLSX или TXT.",
                          back=f"admin_group.{arg}" if action == "file_upload_group" else "study", art="file_actions_v2")
        uploaded = state.get("study_upload")
        if not uploaded:
            return Screen("Прикрепите учебный файл прямо в чат.", back="materials")
        parts = upload_parts(uploaded)
        group_id = uploaded.get("group_id") or user["group_id"]
        can_publish = bool(group_id and (role == "admin" or role == "elder" and group_id == user["group_id"]))
        index = uploaded.get("active", 0)
        if action == "file_part":
            index = int(arg)
            if not 0 <= index < len(parts):
                raise ValueError("Раздел файла отсутствует.")
            uploaded["active"] = index
        if action in {"file_menu", "file_part"}:
            buttons = [[("Карточки для запоминания", "file_cards"), ("Тест", "file_quiz")],
                       [("Конспект", "file_summary")]]
            if uploaded.get("file_id"):
                buttons.append([("Открыть исходный файл", "file_original")])
            if can_publish:
                if not uploaded.get("shared"):
                    buttons.append([("В материалы группы", "file_save")])
                buttons.append([("Сделать заданием для группы", "file_homework")])
            text = f"📄 {uploaded['name']}\nЧто сделать с файлом?"
            if len(parts) > 1:
                first, last = parts[index][0][0], parts[index][-1][0]
                locations = first if first == last else f"{first} · {last}"
                text += f"\nЧасть {index + 1} из {len(parts)} · {locations}"
                navigation = []
                if index:
                    navigation.append(("‹ Часть файла", f"file_part.{index - 1}"))
                if index + 1 < len(parts):
                    navigation.append(("Часть файла ›", f"file_part.{index + 1}"))
                buttons.insert(0, navigation)
            if uploaded.get("truncated"):
                text += "\nВ файле больше 100 000 знаков. Для оставшихся страниц загрузите отдельный файл."
            return Screen(text, buttons, back=uploaded.get("back", "home"), art="file_actions_v2",
                          reopen_target="file_menu")
        name, selected = uploaded["name"], parts[index]
        if action == "file_original" and uploaded.get("file_id"):
            await self.bot.send_document(user["id"], uploaded["file_id"])
            return await self.study_file_action(user, state, "file_menu")
        if action == "file_homework":
            if not can_publish:
                raise ValueError("Задания публикуют староста и администратор.")
            state.pop("hw_publish_group", None)
            if group_id != user["group_id"]:
                state["hw_publish_group"] = group_id
            now = datetime.now(ZoneInfo(user["timezone"]))
            body = "\n\n".join(text for _, text in selected)
            state["draft"] = {"key": token_hex(12), "subject": "", "body": body[:9000], "due": None,
                              "kind": "ДЗ", "note": "", "file_id": uploaded.get("file_id")}
            return self.homework.preview(state, now.tzinfo)
        if action == "file_save":
            if not can_publish or uploaded.get("shared"):
                raise ValueError("Файлы для группы загружают староста, заместители и администратор.")
            if not uploaded.get("saved"):
                fragments = [Fragment(location, body) for part in parts for location, body in part]
                file_id = uploaded.get("file_id")
                if file_id:
                    original = await download(self.bot, file_id, self.settings.max_file_bytes)
                    await asyncio.to_thread(cache_material, self.settings, group_id, file_id, original)
                await save_material(self.db, None, group_id, "Из файлов", name, fragments, file_id=file_id)
                uploaded["saved"] = True
            return Screen("✅ Файл опубликован в материалах группы.", [[("Открыть материалы", "materials")]], back="file_menu")
        task, schema = {"file_summary": ("summary", SourceAnswer), "file_cards": ("flashcards", FileCards),
                        "file_quiz": ("quiz", FileQuiz)}[action]
        source_text = "\n\n".join(f"[{i}] {text}" for i, (_, text) in enumerate(selected, 1))
        prompt = ("Составь учебные материалы только по фрагментам ниже. Укажи номер фрагмента "
                  "в source у каждого вопроса или карточки. Для конспекта укажи номера в sources.\n\n")
        generated = uploaded.setdefault("generated", {})
        key = f"{action}:{index}"
        old = generated.get(key)
        if old and action == "file_cards":
            state["card_deck"] = old
            return await self.learning.cards(user["id"], old)
        if old and action == "file_quiz":
            return Screen("📝 Тест по файлу", [[("Начать тест", f"quiz.{old}")]], back="file_menu")
        result = await self.ai.generate(task, [prompt + source_text], schema, deadline=65, scope=f"user:{user['id']}",
                                        consent=user["ai_allowed"])
        if action == "file_cards":
            references = [reference(selected, item.source) for item in result.cards]
            deck = await self.learning.save_cards(user["id"], name[:100], result.cards, references)
            generated[key] = deck
            state["card_deck"] = deck
            return Screen(f"🎓 Карточек готово — {len(result.cards)}.\n\n{result.cards[0].question}",
                          [[("Показать ответ", f"card_answer.{deck[0]}")]], back="file_menu")
        if action == "file_quiz":
            references = [reference(selected, item.source) for item in result.questions]
            record = await self.learning.save_quiz(user["id"], name[:100], result, references)
            generated[key] = record
            return Screen("✅ Тест готов.", [[("Начать тест", f"quiz.{record}")]], back="file_menu")
        sources = [reference(selected, i) for i in list(dict.fromkeys(result.sources))[:5]]
        details = "\n\n📄 Фрагменты файла\n\n" + "\n\n".join(sources) if sources else ""
        return Screen("📖 Конспект\n\n" + result.text + details, back="file_menu", plain_text=True, rich=True)

    async def set_schedule_view(self, user, view):
        if view not in {"card", "text"}:
            raise ValueError("Выберите формат расписания заново.")
        await self.db.write("UPDATE users SET settings=json_set(settings,'$.day_view',?) WHERE id=?", (view, user["id"]))
        return await self.user(user["id"])

    async def schedule_screen(self, user, page, arg):
        tz = ZoneInfo(user["timezone"])
        today = datetime.now(tz).date()
        if page == "events":
            events = await self.db.rows("SELECT * FROM events WHERE group_id=? AND starts>=? ORDER BY starts LIMIT 20",
                                        (user["group_id"], utc_now()))
            event_text = "\n".join(f"{datetime.fromtimestamp(row['starts'],tz):%d.%m %H:%M} · {row['title']}" for row in events)
            return Screen("События\n" + (event_text or "Ближайших событий нет."), back="week")
        part = max(0, int(arg or 0))
        title = {"today": "Сегодня", "week": "Неделя", "month": "Месяц"}[page]
        day = today if page == "today" else today-timedelta(days=today.weekday()) if page == "week" else today.replace(day=1)
        if page == "month":
            following = (day.replace(day=28)+timedelta(days=4)).replace(day=1)
            days = (following-day).days
        else:
            days = 1 if page == "today" else 7
        lessons = await self.schedule.period(user["group_id"], day, tz, days)
        visible = lessons[part*6:(part+1)*6]
        lines = []
        card_rows = []
        for lesson in visible:
            label = datetime.fromtimestamp(lesson["starts"], tz).strftime("%d.%m")
            lines.append(f"{label} · " + format_lesson(lesson, tz))
            card_rows.append(dict(timetable_row(lesson, tz), day=label))
        version = await self.db.one("SELECT stamp,label FROM schedule_versions WHERE group_id=? ORDER BY id DESC LIMIT 1",
                                    (user["group_id"],))
        info = "Источник ещё не загружен."
        if version:
            info = f"{version['label'].capitalize()} · обновлено {datetime.fromtimestamp(version['stamp'],tz):%d.%m %H:%M}"
        commands = []
        if part:
            commands.append(("←", f"{page}.{part-1}"))
        if len(lessons) > (part+1)*6:
            commands.append(("→", f"{page}.{part+1}"))
        if lessons:
            body = "\n\n".join(lines)
        elif await self.schedule.period_covered(user["group_id"], day, tz, days):
            body = "Пар в расписании нет."
        else:
            body = "В архиве пока нет расписания на этот период."
        text = f"{title}\n{body}\n\n{info}"
        show_text = prefs(user).get("day_view") == "text"
        timetable = (await group_name(self, user), title, card_rows) if card_rows and not show_text else None
        toggle = ("Показать карточку" if show_text else "Показать текст",
                  f"schedule_format.{'card' if show_text else 'text'}.{page}.{part}")
        return Screen(text, rows(commands) + [[toggle], [("Найти пару", "lesson_search")],
                                              [("Месяц", "month"), ("События", "events")],
                                              [("Расписание вуза", "university_schedule")]],
                      timetable=timetable, lesson_format=True, plain_text=show_text, schedule_target=f"{page}.{part}")

    async def settings_screen(self, user, state, action, arg):
        uid = user["id"]
        options = prefs(user)
        if action == "export":
            data = await export_user(self.db, uid)
            await self.bot.send_document(uid, BufferedInputFile(data, filename="my-data.json"), protect_content=True)
            return Screen("Экспорт отправлен файлом.", back="settings")
        if action == "delete":
            return Screen("Удалить ваши записи и персональный кэш? Старые резервные копии удаляются по сроку хранения.",
                          [[("Да, удалить", "delete_confirm")]], back="settings")
        if action == "delete_confirm":
            await delete_user(self.db, uid)
            return Screen("Данные удалены из рабочей базы.")
        if action == "toggle":
            if arg in NOTICES:
                current = set(options["notifications"])
                current.symmetric_difference_update({arg})
                options["notifications"] = sorted(current)
                action = "notifications"
            elif arg in {"clean", "ai"}:
                options[arg] = not options[arg]
            else:
                raise ValueError("Неизвестная настройка.")
            await self.db.write("UPDATE users SET settings=? WHERE id=?", (encode(options), uid))
        if action == "clock":
            fields = {"timezone": "Введите часовой пояс IANA, например Europe/Moscow.",
                      "morning": "Введите время рассылки в формате ЧЧ:ММ.",
                      "evening": "Введите время рассылки в формате ЧЧ:ММ.",
                      "quiet_start": "ЧЧ:ММ начала тихих часов.", "quiet_end": "ЧЧ:ММ конца тихих часов."}
            if arg not in fields:
                raise ValueError("Неизвестная настройка.")
            state["mode"] = f"clock_{arg}"
            return Screen(fields[arg], back="notifications")
        if action == "notifications":
            labels = [((("✓ " if item in options["notifications"] else "○ ") + description), f"toggle.{item}")
                      for item, description in NOTICES.items()]
            clocks = [("Часовой пояс", "clock.timezone"), (f"Утро {options['morning']}", "clock.morning"),
                      (f"Вечер {options['evening']}", "clock.evening"), (f"Тишина с {options['quiet_start']}", "clock.quiet_start"),
                      (f"Тишина до {options['quiet_end']}", "clock.quiet_end")]
            return Screen(f"Рассылки · {user['timezone']}", rows(clocks+labels), back="settings",
                          reopen_target="notifications")
        commands = [[("Настройка рассылок", "notifications")]]
        if self.jobs.ios_widget and self.jobs.ios_widget.enabled:
            commands.append([("Виджет iPhone", "widget"), ("Виджет Android", "widget_android")])
        if not await self.bound_group(uid):
            commands.append([("Поменять группу", "groups")])
        if uid in self.settings.admins:
            commands.append([("Чаты с ботом", "admin_my_groups")])
        links = []
        if self.user_role(user) == "student" and self.settings.student_guide_url:
            links.append([("Инструкция для студента", self.settings.student_guide_url)])
        return Screen("🧰 Настройки", commands, links=links, art="settings", reopen_target="settings")

    async def input(self, user, state, message, mode):
        if mode == "lesson_search":
            if not user["group_id"]:
                return await self.group_prompt(user, state)
            return await schedule_search.results(self.db, user, state, message.text or "")
        if mode.startswith("grade_"):
            return await grade_ui.input_grade(self, user, state, message, mode)
        if getattr(message, "document", None) and self.user_role(user) == "student":
            return Screen("Файлы загружают староста, заместители и администратор.",
                          [[("Материалы группы", "materials")]], back="study", input_accepted=False)
        if mode in {"elder_stat_name", "elder_stat_username"}:
            from app.study.attendance import rename_student, set_student_username

            target = state.get("attendance_name_target")
            if (not target or not user["group_id"] or target[0] != user["group_id"]
                    or self.user_role(user) not in {"elder", "admin"}):
                raise ValueError("Откройте ведомость своей группы заново.")
            group_id, student_id, from_list = target
            student = await self.elder_student(user, student_id)
            if mode == "elder_stat_name":
                saved_id = await rename_student(self.db, group_id, student_id, message.text or "")
                saved = "✅ ФИО сохранено."
            else:
                saved_id = await set_student_username(self.db, group_id, student_id, message.text or "", student["fio"])
                saved = "✅ @username сохранён."
            self.finish_roster_edit(state, student_id)
            if from_list:
                return await self.elder_stat_menu(user, state, state.get("attendance_page", 0), saved=saved)
            card = await self.elder_stat_view(user, state, saved_id)
            card.text = f"{saved}\n\n{card.text}"
            return card
        if mode == "elder_deputies_add":
            digits = (message.text or "").strip()
            if not digits.isascii() or not digits.isdigit() or len(digits) > 15:
                raise ValueError("Введите Telegram ID участника цифрами.")
            await groups.change_deputy(self.db, user["group_id"], user["id"], int(digits))
            return await self.elder_deputies(user, state, "elder_deputies")
        if mode.startswith("elder_test"):
            return await self.urgent_input(user, state, mode, message.text or "")
        if mode == "elder_announcement":
            if self.user_role(user) != "elder":
                raise ValueError("Объявления отправляет староста группы.")
            text = (message.text or "").strip()
            media = any(getattr(message, field, None) for field in ("photo", "video", "animation", "document", "audio",
                        "voice", "video_note", "sticker", "contact", "location", "venue", "poll", "dice"))
            if not text and not media:
                state["mode"] = mode
                return Screen("Пришлите текст или вложение для объявления.", back="elder_menu",
                              plain_text=True, input_accepted=False)
            group_id = user["group_id"]
            group = await self.db.one("SELECT name FROM groups WHERE id=?", (group_id,))
            chats = [chat for chat in await groups.bound_chats(self.db, group_id)
                     if chat["chat_id"] < 0 and chat.get("bot_admin") != 0]
            if not chats or not group:
                return Screen("К вашей учебной группе пока не подключён чат Telegram.", back="elder_menu",
                              plain_text=True, input_accepted=False)
            excerpt = text or (getattr(message, "caption", None) or "Вложение без подписи.")
            message_text = f"📢 Объявление старосты · {short_name(group['name'])}\n\n{excerpt}"
            state["elder_announcement_draft"] = {"key": token_hex(12), "group_id": group_id, "text": message_text}
            if media or len(message_text) > 4000 or getattr(message, "entities", None):
                state["elder_announcement_draft"]["copy"] = [user["id"], message.message_id]
            names = ", ".join(chat["title"] or str(chat["chat_id"]) for chat in chats)
            return Screen(f"Предпросмотр объявления\nЧаты · {names}\n\n{message_text}",
                          [[("Отправить в чаты группы", "elder_announcement_send")]],
                          back="elder_menu", plain_text=True)
        if self.user_role(user) == "student" and (mode.startswith("hw_") or mode == "eios_import"):
            raise ValueError("Задания публикуют староста и администратор.")
        if mode == "study_file":
            if self.user_role(user) == "student":
                return Screen("Материалы загружают староста, заместители и администратор.",
                              [[("Материалы группы", "materials")]], back="study", input_accepted=False)
            name, fragments = await study_input(self.bot, self.ai, message, user, self.settings.max_file_bytes)
            file_id = message.document.file_id if message.document else None
            state["study_upload"] = prepare_upload(name, fragments, file_id)
            selected = state.pop("upload_group", None)
            if selected and self.user_role(user) == "admin":
                state["study_upload"].update(group_id=selected, back=f"admin_group.{selected}")
            return await self.study_file_action(user, state, "file_menu")
        if mode == "elder_signatures":
            if self.user_role(user) != "elder" or user.get("is_deputy"):
                raise ValueError("Раздел доступен старосте группы.")
            names = [line.strip() for line in (message.text or "").splitlines() if line.strip()]
            if len(names) != 2 or any(not 3 <= len(name) <= 120 for name in names):
                state["mode"] = mode
                return Screen("Напишите ФИО старосты и куратора двумя строками.", back="elder_stat",
                              plain_text=True, input_accepted=False)
            await groups.set_elder(self.db, user["group_id"], user["id"], *names)
            return Screen("Подписи сохранены.", [[("Скачать ведомость Excel", "elder_stat_export")]],
                          back="elder_stat", plain_text=True)
        if mode.startswith("elder_roster") or mode in {"elder_name", "curator_name", "elder_event",
                                                      "elder_material", "material_body"}:
            if self.user_role(user) not in {"admin", "elder"}:
                raise ValueError("Раздел доступен старосте группы.")
        if mode.startswith("elder_roster"):
            from app.study.attendance import add_names, link_student, valid_fio, TELEGRAM_ID, USERNAME
            text = message.text or ""
            if mode in {"elder_roster", "elder_roster_names"}:
                if not all(valid_fio(line) for line in text.splitlines() if line.strip()):
                    raise ValueError("Введите фамилию и имя, при наличии — отчество.")
                await add_names(self.db, user["group_id"], text)
            else:
                entries = [line.split(maxsplit=1) for line in text.splitlines() if line.strip()]
                linking = mode == "elder_roster_link"
                if not entries or len(entries) > 100 or any(
                    not (USERNAME.fullmatch(entry[0]) or linking and TELEGRAM_ID.fullmatch(entry[0])) or
                    len(entry) == 2 and not valid_fio(entry[1]) or linking and len(entry) != 2 for entry in entries
                ):
                    raise ValueError("Проверьте @username или Telegram ID и ФИО. Одна запись на строку.")
                for entry in entries:
                    await link_student(self.db, user["group_id"], *entry)
            self.finish_roster_edit(state)
            return await self.elder_stat_menu(user, state, state.get("attendance_page", 0), saved="✅ Ведомость обновлена.")
        if mode == "group_find":
            return await self.select_group(user, state, message.text or "")
        if mode == "eios_import":
            ext, data, _ = await document(self.bot, message, self.settings.max_file_bytes)
            if ext != ".ics":
                raise ValueError("Нужен файл календаря .ics.")
            items = await asyncio.to_thread(read_assignments, data, ZoneInfo(user["timezone"]))
            count = await import_assignments(self.db, user["id"], items)
            if self.user_role(user) != "admin":
                screen = await self._dispatch(user, state, "homework")
                screen.text = f"Добавлено или обновлено заданий: {count}.\n\n{screen.text}"
                return screen
            return Screen(f"Добавлено или обновлено заданий: {count}.", [[("К заданиям", "homework")]], back="eios")
        if mode == "elder_name":
            name = (message.text or "").strip()
            if len(name) < 3:
                raise ValueError("Введите корректное ФИО.")
            state["elder_name"] = name
            state["mode"] = "curator_name"
            return Screen("Отлично.\nТеперь введите ФИО куратора / кураторши группы.", back="home", show_back=False)
        if mode == "curator_name":
            name = (message.text or "").strip()
            if len(name) < 3:
                raise ValueError("Введите корректное ФИО.")
            elder_name = state.pop("elder_name", "")
            await groups.set_elder(self.db, user["group_id"], user["id"], elder_name, name)
            await groups.set_user_role(self.db, user["id"], "elder")
            state.pop("mode", None)
            return Screen(f"Данные сохранены.\nСтароста: {elder_name}\nКуратор: {name}.",
                          back="home")
        if mode == "elder_material":
            subject = (message.text or "").strip()
            if not subject:
                raise ValueError("Введите название материала.")
            state["draft"] = {"subject": subject, "body": "", "due": None, "kind": "Материал", "note": "", "key": token_hex(12)}
            state["mode"] = "material_body"
            return Screen("Материал: " + subject + "\nВведите текст материала.", back="home", show_back=False)
        if mode == "elder_event":
            text = (message.text or "").strip()
            parts = [p.strip() for p in text.split("|")]
            if len(parts) != 3:
                raise ValueError("Формат: дата | время | название (например 15.12 | 14:00 | Консультация).")
            date_str, time_str, title = parts
            try:
                day, month = map(int, date_str.split("."))
                hour, minute = map(int, time_str.split(":"))
            except ValueError:
                raise ValueError("Неверный формат даты или времени.")
            year = datetime.now(ZoneInfo(self.settings.tz_default)).year
            import calendar
            stamp = int(datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(self.settings.tz_default)).timestamp())
            await self.db.write(
                "INSERT INTO events(group_id, external_id, title, starts) VALUES(?,?,?,?)",
                (user["group_id"], f"event:{utc_now()}", title, stamp))
            return Screen(f"Событие создано.\n{title}\n{date_str} {time_str}.", back="home")
        if mode == "material_body":
            body = (message.text or "").strip()
            draft = state.get("draft", {})
            draft["body"] = body
            count = await save_material(self.db, user["id"], user["group_id"],
                                        draft.get("subject", "Материал"), draft.get("subject", "Материал"),
                                        [Fragment("текст", body)])
            state.pop("draft", None)
            state.pop("mode", None)
            return Screen(f"Материал сохранён. Фрагментов: {count}.", back="home")
        if mode in STAGE3 and not self.settings.stage3_enabled:
            raise ValueError("Раздел пока выключен.")
        if mode in {"group_material", "group_event"} and not self.leader(user):
            raise ValueError("Требуется роль старосты.")
        if mode == "group_event":
            return await self.admin.event_input(user["group_id"], message.text or "",
                                                ZoneInfo(self.settings.tz_default), "leader")
        if mode.startswith("clock_"):
            field = mode.removeprefix("clock_")
            value = (message.text or "").strip()
            if field == "timezone":
                try:
                    ZoneInfo(value)
                except (ZoneInfoNotFoundError, ValueError):
                    raise ValueError("Такого часового пояса нет. Пример: Europe/Moscow.") from None
                await self.db.write("UPDATE users SET timezone=? WHERE id=?", (value, user["id"]))
            else:
                if len(value) != 5 or ":" not in value:
                    raise ValueError("Введите время в формате ЧЧ:ММ.")
                options = prefs(user)
                options[field] = time.fromisoformat(value).strftime("%H:%M")
                await self.db.write("UPDATE users SET settings=? WHERE id=?", (encode(options), user["id"]))
            return await self.settings_screen(await self.user(user["id"]), state, "notifications", "")
        if mode in ADMIN_ACTIONS:
            return await self.admin.input(user, state, message, mode)
        if mode.startswith("hw_"):
            group_id = state.get("hw_publish_group") if self.user_role(user) == "admin" else None
            return await self.homework.input(self, user | {"group_id": group_id} if group_id else user, state, message, mode)
        if self.user_role(user) == "student" and mode in {"material_add", "group_material"}:
            raise ValueError("Материалы загружают староста, заместители и администратор.")
        screen = await self.learning.input(user, state, message, mode)
        if mode == "media" and self.user_role(user) == "student":
            screen.buttons = [[item for item in row if item[1] not in {"recognized_hw", "recognized_save"}]
                              for row in screen.buttons]
        return screen

    async def message(self, message):
        uid = message.from_user.id
        async with self.user_lock(uid):
            user = await self.user(uid)
            is_open = await beta.enabled(self.db)
            if not user and (is_open or uid in self.settings.allowed_users):
                user = await self.ensure_user(uid, "")
            if not user:
                await self.bot.send_message(uid, beta.BANNED if await beta.banned(self.db, uid) else beta.CLOSED)
                return
            state = await self.panel.current(uid)
            if not beta.admitted(user, self.settings, is_open):
                if state.get("actions"):
                    await self.panel.show(uid, Screen(beta.closed_message(user), show_back=False, plain_text=True), state)
                else:
                    await self.bot.send_message(uid, beta.closed_message(user))
                return
            await self.remember_username(user, message.from_user)
            mode = state.pop("mode", None)
            if mode is None and "age_confirm" in state.get("actions", ()) and not message.document:
                await self.panel.show(uid, await self.home(user, state), state)
                return
            if message.document and mode in {None, "material_search"}:
                mode = "study_file"
            if not mode:
                if is_open:
                    await self.panel.show(uid, await self.home(user, state), state)
                return
            if mode in SLOW_INPUT or (mode == "grade_collect" and (message.photo or message.document)):
                await self.run_slow(user, state, self.input(user, state, message, mode), mode, message)
                return
            try:
                result = await self.input(user, state, message, mode)
            except Exception as error:
                self.log(error)
                state["mode"] = mode
                result = error_screen(error, "grade_home" if mode.startswith("grade_") else "home")
                result.input_accepted = False
            await self.show_input_result(user, state, result, mode, message)

    async def show_input_result(self, user, state, result, mode, message):
        uid = user["id"]
        remember = state.get("nav_view", {}).get("mode") != mode
        await self.panel.show(uid, result, state, remember=remember)
        if result.input_accepted and prefs(user)["clean"] and not (
            mode == "elder_announcement" and state.get("elder_announcement_draft", {}).get("copy")
        ):
            with suppress(TelegramAPIError):
                await self.panel.remove(uid, message.message_id)

    async def run_slow(self, user, state, operation, label, message=None):
        file_operation = label in {"study_file", "file_save", "admin_upload", "material_add",
                                   "group_material", "hw_add", "eios_import", "media", "grade_collect"} or (
                                       message and getattr(message, "document", None))
        if self.slow_slots.locked() or (file_operation and self.file_slots.locked()):
            operation.close()
            if message:
                state["mode"] = label
            if label == "grade_collect" and state.get("grade_draft"):
                result = grade_ui.collect(state, "Бот сейчас обрабатывает много запросов. Пришлите фото чуть позже.",
                                          accepted=False)
            else:
                result = Screen("Бот сейчас обрабатывает много запросов. Повторите чуть позже.",
                                back="file_menu" if label.startswith("file_") else "home")
            await self.panel.show(user["id"], result, state,
                                  remember=message is None or state.get("nav_view", {}).get("mode") != label)
            return
        async with self.slow_slots:
            if file_operation:
                async with self.file_slots:
                    await self._run_slow(user, state, operation, label, message)
            else:
                await self._run_slow(user, state, operation, label, message)

    async def _run_slow(self, user, state, operation, label, message=None):
        uid = user["id"]
        try:
            progress = SLOW_PROGRESS.get(label, "Думаю…")
            if label in CDZ_INPUT_MODES:
                progress = "Запрашиваю ответы к ЦДЗ…"
            await self.panel.show(uid, Screen(progress, [[("Отменить", "cancel")]], art="loading"), state, nav=False)
        except BaseException:
            operation.close()
            raise
        task = asyncio.create_task(operation)
        self.work[uid] = task
        state.pop("retry", None)
        try:
            result = await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            if label == "grade_collect" and state.get("grade_draft"):
                result = grade_ui.collect(state, "Распознавание отменено.", accepted=False)
            else:
                result = Screen("Действие отменено.", input_accepted=False)
        except Exception as error:
            self.log(error)
            if label in CDZ_INPUT_MODES:
                back = "admin_cdz"
            elif label in ADMIN_ACTIONS:
                back = "admin"
            else:
                back = SLOW_ERROR_BACK.get(label, "study")
            result = error_screen(error, back)
            result.input_accepted = False
            if back == "file_menu" and isinstance(error, ProviderError):
                if error.kind == "consent":
                    state["ai_resume_file"] = True
                elif error.kind in {"unavailable", "busy"}:
                    result.buttons = [[("Повторить", label)]]
            if message and isinstance(error, ProviderError) and error.kind in {"unavailable", "task_limit", "busy", "incomplete"}:
                if message.text and len(message.text) <= 4000:
                    state["retry"] = {"mode": label, "text": message.text, "message_id": message.message_id}
                else:
                    result.buttons = [[("Отправить файл снова", f"reopen.{label}")]]
            if message:
                state["mode"] = label
        finally:
            self.work.pop(uid, None)
        refreshed = await self.user(uid)
        if not beta.admitted(refreshed, self.settings, await beta.enabled(self.db)):
            result = Screen(beta.closed_message(refreshed), show_back=False, plain_text=True, input_accepted=False)
        if message:
            await self.show_input_result(user, state, result, label, message)
        else:
            await self.panel.show(uid, result, state, target=label)

    async def retry(self, user, state):
        from types import SimpleNamespace
        record = state.pop("retry", None)
        if not record:
            await self.panel.show(user["id"], Screen("Введите учебный запрос заново.", back="study"), state)
            return
        state.pop("mode", None)
        message = SimpleNamespace(text=record["text"], photo=None, voice=None, document=None,
                                  caption=None, message_id=record.get("message_id"))
        await self.run_slow(user, state, self.input(user, state, message, record["mode"]), record["mode"], message)

    @staticmethod
    def log(error):
        if isinstance(error, ValueError):
            logger.info("Handler input error: %s", error)
        elif isinstance(error, ProviderError):
            logger.warning("Provider error: %s", error)
        else:
            logger.error("Telegram handler failed: %s", type(error).__name__, exc_info=error)
