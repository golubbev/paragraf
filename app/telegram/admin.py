import asyncio
from dataclasses import asdict
from datetime import datetime, time, timedelta
import hashlib
import json
from secrets import token_hex, token_urlsafe
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError
import httpx

from app.ai.adapters import ProviderError
from app.core import beta
from app.core.db import backup_async, utc_now
from app.core.groups import DELETE_DEFAULTS, ensure_group, get_chat_settings
from app.schedule.importers import parse_clock, parse_day, read_import, row_lesson
from app.schedule.models import Event, Lesson
from app.schedule.present import day_status, date_label, format_lesson, timetable_row
from app.study.cdz import CDZRelay, CDZSettings, PROVIDERS as CDZ_PROVIDERS
from app.telegram.formatting import text_formatting
from app.telegram.media import document
from app.telegram.ui import Screen, rows
from app.telegram.ios_widget import admin_connect as connect_ios_widget, admin_screen as ios_widget_screen


CDZ_INPUT_MODES = {f"admin_cdz_{provider}" for provider in CDZ_PROVIDERS}
ADMIN_ACTIONS = CDZ_INPUT_MODES | {
    "admin", "admin_status", "admin_groups", "admin_group", "admin_upload", "admin_publish",
    "admin_refresh", "admin_override", "admin_invite", "admin_invite_open", "admin_invites", "admin_revoke", "admin_backup", "admin_feedback",
    "admin_providers", "admin_disable", "admin_exams", "admin_event", "admin_events_confirm", "admin_leader",
    "admin_my_groups", "admin_group_settings", "admin_group_format", "admin_group_set_format",
    "admin_group_deltime", "admin_group_set_deltime", "admin_group_force", "admin_group_restore", "admin_group_status",
    "admin_broadcast", "admin_broadcast_send", "admin_broadcast_status",
    "admin_cf_add", "admin_beta", "admin_beta_on", "admin_beta_off",
    "admin_groq_add", "admin_gemini_add", "admin_gemini_check", "admin_drive", "admin_drive_add", "admin_drive_check",
    "admin_group_create", "admin_group_repin",
    "admin_test", "admin_test_group", "admin_test_homework", "admin_test_tomorrow", "admin_test_styles",
    "admin_invite_manage",
    "admin_user_find", "admin_user", "admin_user_ban", "admin_user_unban",
    "admin_user_logs", "admin_user_confirm",
    "admin_widget", "admin_widget_files", "admin_widget_connect", "admin_widget_check",
    "admin_cdz",
}
ADMIN_PROMPTS = {
    "admin_group_create": "Введите код учебной группы так, как его знают студенты.",
    "admin_upload": "Пришлите XLSX, текстовый PDF или ICS.",
    "admin_override": "Введите дата | номер | начало | конец | дисциплина | преподаватель | аудитория | normal, replaced или cancelled.",
    "admin_exams": "Введите уникальную подстроку имени PDF из официальной папки экзаменов.",
    "admin_event": "Введите дата | время | название события.",
    "admin_leader": "Введите Telegram ID участника этой группы. Повторный ввод отзовёт роль.",
}
GEMINI_CHECK_ERRORS = {
    "access": "Google отклонил запрос. Проверьте доступ проекта к бесплатному Gemini API и права ключа.",
    "disabled": "Google не принял ключ. Проверьте, действует ли он в Google AI Studio.",
    "model": "Google не предоставил этому проекту доступ к используемой модели.",
    "quota": "Google сообщил об исчерпанной квоте или временном лимите проекта.",
    "region": "Google отклонил запрос из-за региона сервера.",
    "unavailable": "Этот аккаунт Gemini сейчас недоступен. Проверьте список подключений.",
}


class Admin:
    def __init__(self, bot, db, schedule, official, ai, jobs, settings):
        self.bot = bot
        self.db = db
        self.schedule = schedule
        self.official = official
        self.ai = ai
        self.jobs = jobs
        self.settings = settings
        self.cdz = CDZRelay()

    async def screen(self, user, state, action, arg):
        if user["id"] not in self.settings.admins:
            raise ValueError("Раздел доступен администратору.")
        if action == "admin":
            status = "включён" if await beta.enabled(self.db) else "выключен"
            return Screen("Администрирование", [[("Личная рассылка", "admin_broadcast"),
                                                  (f"Бета-тест · {status}", "admin_beta")]] +
                          rows([("Статус", "admin_status"), ("Группы и расписание", "admin_groups"),
                          ("Чаты с ботом", "admin_my_groups"),
                          ("Пригласить студента", "admin_invite_open"), ("Приглашения", "admin_invites"),
                          ("Пользователи", "admin_user_find"),
                          ("Провайдеры ИИ", "admin_providers"), ("Google Drive", "admin_drive"),
                          ("Виджеты iPhone и Android", "admin_widget"),
                          ("Тестовая вкладка", "admin_test"), ("Ответы к ЦДЗ", "admin_cdz"),
                          ("Резервная копия", "admin_backup"), ("Отзывы", "admin_feedback")]),
                          web_app_url=self.settings.mini_app_url)
        if action == "admin_cdz" or action in CDZ_INPUT_MODES:
            config = CDZSettings()
            if action == "admin_cdz":
                lines = ["Ответы к ЦДЗ", "Выберите сервис и пришлите ссылку на задание.", ""]
                buttons = []
                for provider, (title, _) in CDZ_PROVIDERS.items():
                    status = "аккаунт подключён" if config.connected(provider) else "нужен вход в Telegram"
                    lines.append(f"{title} · {status}")
                    buttons.append([(title, f"admin_cdz_{provider}")])
                return Screen("\n".join(lines), buttons, back="admin", plain_text=True, reopen_target="admin_cdz")
            provider = action.removeprefix("admin_cdz_")
            title, _ = CDZ_PROVIDERS[provider]
            if not config.connected(provider):
                return Screen(f"{title}\nПодключите аккаунт Telegram на компьютере с ПараГрафом.",
                              back="admin_cdz", plain_text=True)
            state["mode"] = action
            return Screen(f"{title}\nПришлите одну ссылку на задание. Она будет отправлена этому сервису.",
                          back="admin_cdz", plain_text=True)
        if action == "admin_user_find":
            state["mode"] = action
            return Screen("Пользователи\nВведите @username или числовой Telegram ID.", back="admin", plain_text=True)
        if action.startswith("admin_widget"):
            return await ios_widget_screen(self, user, state, action)
        if action in {"admin_user", "admin_user_ban", "admin_user_unban", "admin_user_logs", "admin_user_confirm"}:
            return await self.user_screen(action, arg)
        if action in {"admin_beta", "admin_beta_on", "admin_beta_off"}:
            if action != "admin_beta":
                await beta.set_enabled(self.db, action == "admin_beta_on")
            active = await beta.enabled(self.db)
            status = "включён" if active else "выключен"
            button = ("Выключить", "admin_beta_off") if active else ("Включить", "admin_beta_on")
            access = ("Вход без приглашения открыт." if active else
                      "Доступ есть у участников из .env и по приглашениям.")
            return Screen(f"Бета-тест {status}\n{access}",
                          [[button]], back="admin", art="admin", reopen_target="admin_beta")
        if action.startswith("admin_test"):
            return await self.test_screen(user, state, action, arg)
        if action == "admin_broadcast":
            state.pop("broadcast_draft", None)
            state["mode"] = action
            buttons = [[("Статус последней рассылки", "admin_broadcast_status")]] if state.get("last_broadcast") else []
            return Screen("Личная рассылка\nВведите текст сообщения для всех пользователей бота. До 4000 символов.",
                          buttons, back="admin")
        if action == "admin_broadcast_send":
            draft = state.get("broadcast_draft")
            if not draft:
                raise ValueError("Сначала напишите сообщение для рассылки.")
            await self.jobs.enqueue_broadcast(user["id"], draft["key"], draft["text"])
            state["last_broadcast"] = draft["key"]
            state.pop("broadcast_draft")
            return await self.broadcast_status(user, state, queued=True)
        if action == "admin_broadcast_status":
            return await self.broadcast_status(user, state)
        if action == "admin_status":
            latest = await self.db.one("SELECT max(stamp) AS stamp FROM schedule_versions")
            changes = await self.db.rows("SELECT kind,stamp FROM audit_events WHERE kind!='heartbeat' ORDER BY id DESC LIMIT 10")
            tz = ZoneInfo(user["timezone"])
            format_date = lambda stamp: datetime.fromtimestamp(stamp, tz).strftime("%d.%m %H:%M")
            age = format_date(latest["stamp"]) if latest["stamp"] else "нет версии"
            text = (f"Работает {max(0,(utc_now()-self.jobs.started)//60)} мин.\nРасписание обновлено: {age}\n"
                    + "\n".join(f"{format_date(row['stamp'])} · {row['kind']}" for row in changes))
            return Screen(text, back="admin")
        if action == "admin_groups":
            groups = await self.db.rows("SELECT * FROM groups ORDER BY name LIMIT 40")
            return Screen("Учебные группы", [[("Добавить группу", "admin_group_create")]] +
                          [[(row["name"][:35], f"admin_group.{row['id']}")] for row in groups], back="admin")
        if action == "admin_group_create":
            state["mode"] = action
            return Screen("Добавить группу\nВведите её точный код. Для группы вуза затем можно загрузить расписание XLSX или ICS.",
                          back="admin_groups")
        if action == "admin_group":
            group = await self.db.one("SELECT * FROM groups WHERE id=?", (arg,))
            if not group:
                raise ValueError("Группа отсутствует.")
            state["admin_group"] = group["id"]
            latest = await self.db.one("SELECT stamp,label FROM schedule_versions WHERE group_id=? ORDER BY id DESC LIMIT 1", (group["id"],))
            stamp = datetime.fromtimestamp(latest["stamp"], ZoneInfo(user["timezone"])).strftime("%d.%m %H:%M") if latest else "нет версии"
            commands = [("Загрузить файл", "admin_upload"),
                        ("Обновить сейчас", "admin_refresh"), ("Правка пары", "admin_override"), ("Пригласить", "admin_invite"),
                        ("Импорт экзаменов", "admin_exams"), ("Добавить событие", "admin_event")]
            commands.append(("Назначить старосту", "admin_leader"))
            commands.append(("Задания группы", f"hw_group_items.{group['id']}"))
            commands.append(("Загрузить материал", f"file_upload_group.{group['id']}"))
            return Screen(f"{group['name']}\nОбновление расписания: {stamp}", rows(commands), back="admin_groups")
        if action in ADMIN_PROMPTS:
            state["mode"] = action
            return Screen(ADMIN_PROMPTS[action], back=self.group_back(state))
        if action == "admin_publish":
            proposal = state.get("schedule_proposal")
            group = await self.group(state)
            if not proposal or proposal["group"] != group["id"]:
                raise ValueError("Загрузите новое расписание для предпросмотра.")
            changes = await self.schedule.publish(group["id"], [Lesson(**record) for record in proposal["lessons"]],
                                                  proposal["source"], binding=proposal["binding"])
            state.pop("schedule_proposal", None)
            return Screen(f"Расписание опубликовано. Изменений будущих пар: {changes}.", back=self.group_back(state))
        if action == "admin_events_confirm":
            group = await self.group(state)
            proposal = state.get("events_proposal")
            if not proposal or proposal["group"] != group["id"]:
                raise ValueError("Запустите импорт экзаменов заново.")
            await self.schedule.events(group["id"], [Event(**event) for event in proposal["events"]])
            state.pop("events_proposal", None)
            return Screen("События опубликованы.", back=self.group_back(state))
        if action == "admin_refresh":
            group = await self.group(state)
            size, count = await self.jobs.refresh_group(group)
            return Screen(f"Загружено занятий: {size}. Изменений: {count}.", back=self.group_back(state))
        if action in {"admin_invite", "admin_invite_open"}:
            group = await self.group(state) if action == "admin_invite" else None
            code = token_urlsafe(14)
            digest = hashlib.sha256(code.encode()).hexdigest()
            await self.db.write("INSERT INTO invites(digest,group_id,expires) VALUES(?,?,?)",
                                (digest, group["id"] if group else None, utc_now() + 7 * 86400))
            bot = await self.bot.get_me()
            return Screen(f"Одноразовое приглашение{' · ' + group['name'] if group else ''}\n"
                          f"https://t.me/{bot.username}?start={code}\nДействует 7 дней.",
                          back=self.group_back(state) if group else "admin")
        if action in {"admin_invites", "admin_invite_manage", "admin_revoke"}:
            return await self.invitation_screen(action, arg)
        if action == "admin_backup":
            path = await backup_async(self.settings)
            await self.db.write("INSERT INTO audit_events(stamp,kind) VALUES(?,'backup')", (utc_now(),))
            return Screen(f"Копия сохранена на ПК.\n{path.name}", back="admin")
        if action == "admin_feedback":
            records = await self.db.rows("SELECT body,stamp FROM feedback ORDER BY id DESC LIMIT 5")
            return Screen("\n\n".join(row["body"] for row in records) or "Отзывов пока нет.", back="admin")
        if action == "admin_disable":
            if arg not in self.ai.providers:
                raise ValueError("Неизвестный провайдер.")
            await self.db.write("INSERT INTO ai_provider_state(provider,disabled,reason) VALUES(?,1,'admin') "
                                "ON CONFLICT(provider) DO UPDATE SET disabled=1,reason='admin'", (arg,))
            action = "admin_providers"
        if action == "admin_providers":
            ready = list(self.ai.routes("text"))
            providers = {row["provider"]: row for row in await self.db.rows("SELECT * FROM ai_provider_state")}
            names = {"cloudflare": "Cloudflare Workers AI", "groq": "Groq", "gemini": "Gemini"}
            lines = ["Провайдеры ИИ"]
            gemini_index = 0
            checks = []
            for route in ready:
                account = providers.get(route.name, {})
                status = "нужна замена токена" if account.get("disabled") else (
                    "пауза" if account.get("until", 0) > utc_now() else "настроен")
                name = names.get(route.adapter.name, route.adapter.name)
                if account.get("reason") == "region":
                    status = "Google отклонил запрос из-за региона"
                if route.adapter.name == "cloudflare":
                    name += f" · ••••{route.adapter.account[-4:]}"
                if route.adapter.name == "gemini":
                    gemini_index += 1
                    name += f" #{gemini_index}"
                    if status != "настроен":
                        status = GEMINI_CHECK_ERRORS.get(account.get("reason"), status)
                    checks.append([(f"Проверить {name}", f"admin_gemini_check.{route.name}")])
                lines.append(f"{name} · {status}")
            if not ready:
                lines.append("Аккаунты пока не подключены.")
            if not any(route.adapter.name == "groq" for route in ready):
                lines.append("Groq · ожидает ключ бесплатного аккаунта")
            if not any(route.adapter.name == "gemini" for route in ready):
                lines.append("Gemini · ожидает ключ бесплатного аккаунта")
            buttons = [[("Ключ Groq · Free", "admin_groq_add"), ("Добавить Gemini", "admin_gemini_add")],
                       [("Аккаунт Cloudflare Workers AI", "admin_cf_add")], [("Google Drive", "admin_drive")]] + checks
            return Screen("\n".join(lines), buttons, back="admin")
        if action == "admin_cf_add":
            state["mode"] = action
            return Screen("Аккаунт Workers Free\nОтправьте Account ID и API Token Workers AI двумя строками. "
                          "Бот удалит сообщение и сохранит токен в локальном .env.",
                          back="admin_providers", plain_text=True)
        if action == "admin_gemini_add":
            state["mode"] = action
            return Screen("Добавить аккаунт Gemini\nСкопируйте ключ проекта на бесплатном тарифе из Google AI Studio "
                          "и отправьте одним сообщением. Бот удалит сообщение и сохранит ключ.",
                          links=[[("Открыть ключи в Google AI Studio", "https://aistudio.google.com/apikey")]],
                          back="admin_providers", plain_text=True)
        if action == "admin_gemini_check":
            try:
                await self.ai.check_gemini(arg)
                status = "Google ответил на тестовый запрос. Ключ работает."
            except ProviderError as error:
                status = GEMINI_CHECK_ERRORS.get(error.kind, "Gemini не ответил на тест. Повторите проверку позже.")
            return Screen(f"Проверка Gemini\n{status}", [[("К аккаунтам", "admin_providers")]],
                          back="admin_providers", plain_text=True)
        if action == "admin_groq_add":
            state["mode"] = action
            return Screen("Ключ Groq\nОтправьте ключ аккаунта Free одним сообщением. Бот удалит сообщение и запишет ключ в .env.",
                          back="admin_providers", plain_text=True)
        if action.startswith("admin_drive"):
            storage = getattr(self.jobs, "group_storage", None)
            if storage is None:
                raise ValueError("Сервис Google Drive недоступен.")
            if action == "admin_drive_add":
                state["mode"] = action
                return Screen("Подключение Google Drive\nОтправьте четыре строки одним сообщением.\n\n"
                              "1. Ссылка на папку или её ID\n2. OAuth Client ID\n3. Client Secret\n4. Refresh Token",
                              back="admin_drive", plain_text=True)
            status = "Подключён" if storage.drive else "Ожидает подключения"
            buttons = [[("Настроить Google Drive", "admin_drive_add")]]
            if storage.drive:
                buttons.append([("Проверить подключение", "admin_drive_check")])
                if action == "admin_drive_check":
                    try:
                        await storage.drive.verify_folder()
                        status = "Google Drive подтвердил доступ на запись."
                    except (httpx.HTTPError, ValueError, KeyError):
                        status = "Не удалось подтвердить доступ. Проверьте права на папку и OAuth."
            return Screen(f"Google Drive\n{status}", buttons, back="admin_providers", plain_text=True)
        if action == "admin_my_groups":
            return await self.my_groups(user)
        if action == "admin_group_settings":
            chat_id = int(arg)
            return await self.group_settings(user, chat_id)
        if action == "admin_group_repin":
            chat_id = int(arg)
            chat = await get_chat_settings(self.db, chat_id)
            if not chat:
                raise ValueError("Чат не найден.")
            from app.core.groups import update_chat_setting
            await update_chat_setting(self.db, chat_id, auto_repin=int(not chat["auto_repin"]), repin_due=None)
            return await self.group_settings(user, chat_id)
        if action == "admin_group_format":
            chat_id = int(arg)
            settings = await get_chat_settings(self.db, chat_id) or {}
            fmt = settings.get("format") or "image"
            return Screen("Формат расписания группы", [
                [("Изображение", f"admin_group_set_format.{chat_id}.image")],
                [("Текст", f"admin_group_set_format.{chat_id}.text")],
            ], back=f"admin_group_settings.{chat_id}")
        if action == "admin_group_set_format":
            chat_id, fmt = arg.rsplit(".", 1)
            if fmt not in {"image", "text"}:
                raise ValueError("Неизвестный формат.")
            await self.jobs.set_chat_format(int(chat_id), fmt)
            return await self.group_settings(user, int(chat_id))
        if action == "admin_group_deltime":
            chat_id, kind = arg.rsplit(".", 1)
            return await self.delete_time_menu(user, int(chat_id), kind)
        if action == "admin_group_set_deltime":
            chat_id, kind, secs = arg.rsplit(".", 2)
            await self.jobs.set_delete_times(int(chat_id), **{f"delete_{kind}_sec": int(secs)})
            return await self.delete_time_menu(user, int(chat_id), kind)
        if action == "admin_group_force":
            chat_id = int(arg)
            await self.jobs.force_refresh_group(await self._group_for_chat(chat_id))
            return await self.group_settings(user, chat_id)
        if action == "admin_group_restore":
            chat_id = int(arg)
            await self.jobs.restore_pinned_chat(chat_id)
            return await self.group_settings(user, chat_id)
        if action == "admin_group_status":
            chat_id = int(arg)
            return await self.group_status(user, chat_id)
        return None

    async def user_screen(self, action, arg):
        target, _, operation = arg.partition(".")
        if not (target.isascii() and target.isdigit() and 0 < int(target) < 10**16):
            raise ValueError("Нужен числовой Telegram ID.")
        uid = int(target)
        account = await self.db.one("SELECT username,role FROM users WHERE id=?", (uid,))
        name = f"@{account['username']} · {uid}" if account and account["username"] else str(uid)
        blocked = await beta.banned(self.db, uid)
        operations = {"ban": "Заблокировать доступ к боту", "unban": "Снять блокировку",
                      "logs": "Очистить записи журнала бота"}
        command = action.removeprefix("admin_user_")
        if command in operations:
            if command != "logs" and uid in self.settings.admins:
                raise ValueError("Telegram ID указан в списке администраторов.")
            return Screen(f"{operations[command]} для {name}?",
                          [[("Подтвердить", f"admin_user_confirm.{uid}.{command}")]],
                          back=f"admin_user.{uid}", plain_text=True)
        result = ""
        if action == "admin_user_confirm":
            if operation == "logs":
                from app.core.user_logs import clear

                count = await asyncio.to_thread(clear, self.settings.data_dir, uid)
                result = f"\nУдалено записей с Telegram ID: {count}."
            elif operation in {"ban", "unban"} and uid not in self.settings.admins:
                blocked = operation == "ban"
                if blocked:
                    await self.db.write("INSERT OR IGNORE INTO user_bans VALUES(?,?)", (uid, utc_now()))
                else:
                    await self.db.write("DELETE FROM user_bans WHERE user_id=?", (uid,))
            else:
                raise ValueError("Это действие недоступно.")
        buttons = [[("Очистить журнал пользователя", f"admin_user_logs.{uid}")]]
        if uid not in self.settings.admins:
            buttons.insert(0, [("Снять блокировку", f"admin_user_unban.{uid}") if blocked else
                               ("Заблокировать", f"admin_user_ban.{uid}")])
        status = "Заблокирован" if blocked else "Без блокировки"
        return Screen(f"{name}\n{status}{result}", buttons, back="admin_user_find", plain_text=True)

    async def invitation_screen(self, action, arg):
        if action == "admin_revoke":
            async with self.db.transaction() as conn:
                row = (await conn.exec_driver_sql(
                    "SELECT used_by FROM invites WHERE rowid=? AND revoked_at IS NULL", (arg,))).mappings().first()
                if not row:
                    raise ValueError("Приглашение уже отозвано или удалено.")
                uid = row["used_by"]
                if uid is None:
                    await conn.exec_driver_sql("UPDATE invites SET revoked_at=? WHERE rowid=?", (utc_now(), arg))
                else:
                    await conn.exec_driver_sql("UPDATE invites SET revoked_at=? WHERE used_by=? AND revoked_at IS NULL",
                                               (utc_now(), uid))
            message = "Приглашение отозвано." if uid is None else f"Доступ по приглашениям закрыт для ID {uid}."
            return Screen(message, back="admin_invites", plain_text=True)
        if action == "admin_invite_manage":
            row = await self.db.one("SELECT used_by FROM invites WHERE rowid=? AND revoked_at IS NULL", (arg,))
            if not row:
                raise ValueError("Приглашение уже отозвано или удалено.")
            uid = row["used_by"]
            if uid is None:
                text, label = "Эту ссылку ещё никто не использовал.", "Отозвать ссылку"
            else:
                text, label = f"Участник Telegram ID {uid}\nЗакрыть доступ по всем его приглашениям?", "Закрыть доступ"
                if uid in self.settings.allowed_users:
                    text += "\nУ участника также есть доступ через .env."
            return Screen(text, [[(label, f"admin_revoke.{arg}")]], back="admin_invites", plain_text=True)
        page = max(0, int(arg or 0))
        invites = await self.db.rows(
            "SELECT i.rowid,i.used_by,coalesce(g.name,'Без группы') AS name FROM invites i "
            "LEFT JOIN groups g ON g.id=i.group_id WHERE i.revoked_at IS NULL "
            "AND (i.used_by IS NOT NULL OR i.expires>?) ORDER BY i.rowid DESC LIMIT 21 OFFSET ?",
            (utc_now(), page * 20))
        buttons = []
        for item in invites[:20]:
            label = f"ID {item['used_by']}" if item["used_by"] else f"Ссылка №{item['rowid']}"
            buttons.append([(f"{label} · {item['name'][:25]}", f"admin_invite_manage.{item['rowid']}")])
        nav = []
        if page:
            nav.append(("‹ Назад по списку", f"admin_invites.{page-1}"))
        if len(invites) > 20:
            nav.append(("Вперёд ›", f"admin_invites.{page+1}"))
        if nav:
            buttons.append(nav)
        return Screen("Приглашения" if invites else "Активных приглашений пока нет.", buttons, back="admin")

    async def test_screen(self, user, state, action, arg):
        timezone = ZoneInfo(user["timezone"])
        day = datetime.now(timezone).date()
        if action == "admin_test":
            groups = await self.db.rows("SELECT id,name FROM groups ORDER BY name LIMIT 40")
            return Screen("Тестовая вкладка\nПробные сообщения приходят в вашу личку.", [
                [("ТЕСТ, ЭИОС и статусы пар", "admin_test_styles")],
                *[[(group["name"][:48], f"admin_test_group.{group['id']}")] for group in groups],
            ], back="admin", art="admin")
        if action == "admin_test_styles":
            lessons = [asdict(Lesson.from_local(day, time(9), time(10), 1, "ТЕСТ История", timezone,
                                                "Преподаватель", "305")),
                       asdict(Lesson.from_local(day, time(10, 15), time(11, 45), 2,
                                                "Практика (с прим. ЭИОС)", timezone, "Преподаватель"))]
            during = day_status(lessons, day, datetime.combine(day, time(9, 15), timezone))
            after = day_status(lessons, day, datetime.combine(day, time(12), timezone))
            content = "\n\n".join(format_lesson(lesson, timezone) for lesson in lessons)
            card = ("Учебная группа", date_label(day), [timetable_row(lesson, timezone) for lesson in lessons])
            return Screen(f"Пример расписания\n\n{during}\n\n{content}\n\n12:00 · {after}",
                          timetable=card, back="admin_test", lesson_format=True)
        group = await self.db.one("SELECT id,name FROM groups WHERE id=?", (arg,))
        if not group:
            raise ValueError("Группа недоступна.")
        group_id = group["id"]
        if action == "admin_test_group":
            return Screen(f"Тестовая вкладка · {group['name']}", [
                [("Прислать ДЗ сейчас", f"admin_test_homework.{group_id}")],
                [("Прислать расписание на завтра", f"admin_test_tomorrow.{group_id}")],
                [("ТЕСТ, ЭИОС и статусы пар", "admin_test_styles")],
            ], back="admin_test", art="admin")
        if action == "admin_test_tomorrow":
            tomorrow = day + timedelta(days=1)
            lessons = await self.schedule.period(group_id, tomorrow, timezone)
            published = bool(lessons) or await self.schedule.period_covered(group_id, tomorrow, timezone)
            empty = "Пар нет." if published else "Расписание на эту дату пока не опубликовано."
            text = f"Пробная отправка · Завтра\n{group['name']} · {date_label(tomorrow)}\n\n" + (
                "\n\n".join(format_lesson(lesson, timezone) for lesson in lessons) or empty
            )
        else:
            homework = await self.db.rows(
                "SELECT subject,body,due FROM group_homework WHERE group_id=? AND (due IS NULL OR due>=?) "
                "ORDER BY due IS NULL,due,id LIMIT 5", (group_id, utc_now()))
            entries = []
            for item in homework:
                date = datetime.fromtimestamp(item["due"], timezone).strftime("%d.%m %H:%M") if item["due"] else "без срока"
                entries.append(f"{item['subject']} · {date}\n{item['body'][:430]}")
            text = f"Пробная отправка · Задания\n{group['name']}\n\n" + ("\n\n".join(entries) or "Активных заданий нет.")
        await self.jobs._send(user["id"], text, formatting=text_formatting(text, lessons=action == "admin_test_tomorrow"))
        return Screen("Пробное сообщение отправлено в вашу личку.", back=f"admin_test_group.{group_id}", plain_text=True)

    @staticmethod
    def group_back(state):
        return f"admin_group.{state['admin_group']}" if state.get("admin_group") else "admin_groups"

    async def broadcast_status(self, user, state, *, queued=False):
        key = state.get("last_broadcast")
        counts = await self.jobs.broadcast_counts(user["id"], key) if key else {}
        if not counts:
            return Screen("Нет данных о последней рассылке.", back="admin_broadcast")
        pending = counts.get("pending", 0) + counts.get("sending", 0)
        failed = counts.get("skipped", 0) + counts.get("expired", 0)
        title = "Рассылка поставлена в очередь" if queued else "Статус личной рассылки"
        text = (f"{title}\n\nПолучателей — {sum(counts.values())}\n"
                f"В очереди — {pending}\nОтправлено — {counts.get('sent', 0)}\n"
                f"Не доставлено — {failed}\nДоставка не подтверждена — {counts.get('uncertain', 0)}")
        return Screen(text, [[("Обновить статус", "admin_broadcast_status")]], back="admin_broadcast")

    async def group(self, state):
        row = await self.db.one("SELECT * FROM groups WHERE id=?", (state.get("admin_group"),))
        if not row:
            raise ValueError("Сначала выберите группу.")
        return row

    async def _admin_chats(self, user):
        rows = await self.db.rows("SELECT * FROM chats WHERE active=1 AND group_id IS NOT NULL")
        result = []
        for row in rows:
            try:
                member = await self.bot.get_chat_member(row["chat_id"], user["id"])
            except TelegramAPIError:
                continue
            if member.status in {"administrator", "creator"}:
                result.append(row)
        return result

    async def my_groups(self, user):
        chats_rows = await self._admin_chats(user)
        if not chats_rows:
            return Screen("Чаты с ботом\nПока нет подключённых чатов, где вы администратор.", back="admin")
        buttons = []
        for row in chats_rows:
            group = await self.db.one("SELECT name FROM groups WHERE id=?", (row["group_id"],))
            name = group["name"] if group else str(row["group_id"])
            settings = await get_chat_settings(self.db, row["chat_id"]) or {}
            fmt = "🖼" if settings.get("format") == "image" else "📝"
            pinned = "· закреплено" if row["pinned_message_id"] and not row["schedule_needs_pin"] else ""
            title = row["title"] or name
            buttons.append([(f"{fmt} {title[:45]} {pinned}".strip(),
                             f"admin_group_settings.{row['chat_id']}")])
        return Screen("Чаты с ботом", buttons, back="admin")

    async def _group_for_chat(self, chat_id):
        row = await self.db.one("SELECT group_id FROM chats WHERE chat_id=?", (chat_id,))
        if not row or not row["group_id"]:
            raise ValueError("Чат не привязан к группе.")
        return await self.db.one("SELECT * FROM groups WHERE id=?", (row["group_id"],))

    async def group_settings(self, user, chat_id):
        chat = await self.db.one("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        if not chat:
            raise ValueError("Чат не найден.")
        group = await self.db.one("SELECT name FROM groups WHERE id=?", (chat["group_id"],))
        settings = await get_chat_settings(self.db, chat_id) or {}
        fmt = settings.get("format") or "image"
        pinned = "да" if chat["pinned_message_id"] and not chat["schedule_needs_pin"] else "нет"
        lines = [
            f"Группа: {group['name'] if group else chat['group_id']} (чат {chat_id})",
            f"Формат: {'изображение' if fmt == 'image' else 'текст'}",
            f"Закреплённое сообщение: {pinned}",
            f"Удаление подтверждений: {settings.get('delete_confirm_sec', DELETE_DEFAULTS['confirm'])} сек.",
            f"Удаление ошибок: {settings.get('delete_error_sec', DELETE_DEFAULTS['error'])} сек.",
            f"Удаление временных меню: {settings.get('delete_menu_sec', DELETE_DEFAULTS['menu']) // 60} мин.",
            f"Удаление разовых ответов: {settings.get('delete_reply_sec', DELETE_DEFAULTS['reply']) // 60} мин.",
        ]
        buttons = [
            [("Формат · изображение/текст", f"admin_group_format.{chat_id}")],
            [("Поднимать закреп · " + ("вкл" if settings.get("auto_repin") else "выкл"), f"admin_group_repin.{chat_id}")],
            [("Время удаления · подтверждения", f"admin_group_deltime.{chat_id}.confirm"),
             ("Время удаления · ошибки", f"admin_group_deltime.{chat_id}.error")],
            [("Время удаления · меню", f"admin_group_deltime.{chat_id}.menu"),
             ("Время удаления · ответы", f"admin_group_deltime.{chat_id}.reply")],
            [("Принудительное обновление", f"admin_group_force.{chat_id}")],
            [("Восстановить закреплённое", f"admin_group_restore.{chat_id}")],
            [("Состояние бота в группе", f"admin_group_status.{chat_id}")],
        ]
        return Screen(f"Настройки группы · {group['name'] if group else '—'}\n" + "\n".join(lines),
                      buttons, back="admin_my_groups")

    async def delete_time_menu(self, user, chat_id, kind):
        if kind not in DELETE_DEFAULTS:
            raise ValueError("Неизвестная категория.")
        settings = await get_chat_settings(self.db, chat_id) or {}
        current = settings.get(f"delete_{kind}_sec", DELETE_DEFAULTS[kind])
        label = {"confirm": "подтверждения", "error": "ошибки", "menu": "временные меню", "reply": "разовые ответы"}[kind]
        unit = "сек." if kind in ("confirm", "error") else "мин."
        values = (15, 30, 60, 120, 300, 600) if kind in ("confirm", "error") else (60, 300, 600, 900, 1800, 3600)
        if kind in ("confirm", "error"):
            options = [v for v in values if v <= 600]
        else:
            options = [v for v in values]
        buttons = []
        for secs in options:
            mark = "✓ " if secs == current else ""
            display = f"{mark}{secs} {unit}" if secs else f"{mark}выкл"
            buttons.append([(display, f"admin_group_set_deltime.{chat_id}.{kind}.{secs}")])
        buttons.append([(f"Выключить {label}", f"admin_group_set_deltime.{chat_id}.{kind}.0")])
        return Screen(f"Удаление · {label}\nСейчас: {current} {unit}", buttons,
                      back=f"admin_group_settings.{chat_id}")

    async def group_status(self, user, chat_id):
        try:
            me = await self.bot.get_me()
            member = await self.bot.get_chat_member(chat_id, me.id)
            permissions = (await self.bot.get_chat(chat_id)).permissions if member.status == "member" else None
        except TelegramAPIError:
            return Screen("Не удалось проверить права бота в Telegram.", back=f"admin_group_settings.{chat_id}")
        owner = member.status == "creator"
        can_send = (member.status in {"creator", "administrator"} or
                    (member.status == "member" and (permissions is None or permissions.can_send_messages)) or
                    (member.status == "restricted" and member.is_member and member.can_send_messages))
        rights = [
            ("Отправлять сообщения", can_send),
            ("Закреплять сообщения", owner or getattr(member, "can_pin_messages", False)),
            ("Удалять чужие сообщения", owner or getattr(member, "can_delete_messages", False)),
        ]
        roles = {"creator": "владелец", "administrator": "администратор", "member": "участник",
                 "restricted": "ограничен", "left": "вышел", "kicked": "заблокирован"}
        lines = [f"Роль бота · {roles[member.status]}"]
        lines += [f"{name}: {'да' if value else 'нет'}" for name, value in rights]
        return Screen("Статус бота\n" + "\n".join(lines), back=f"admin_group_settings.{chat_id}")

    async def input(self, user, state, message, mode):
        if user["id"] not in self.settings.admins:
            raise ValueError("Раздел доступен администратору.")
        text = (message.text or "").strip()
        if mode in CDZ_INPUT_MODES:
            provider = mode.removeprefix("admin_cdz_")
            body, link = await self.cdz.lookup(provider, text)
            title, _ = CDZ_PROVIDERS[provider]
            details = f"\n\n{body}" if body else ""
            return Screen(f"Ответ {title}{details}", back="admin_cdz", plain_text=True,
                          links=[[('Открыть ответы', link)]] if link else [])
        if mode == "admin_widget_connect":
            return await connect_ios_widget(self, user, state, message)
        if mode == "admin_user_find":
            if text.startswith("@"):
                found = await self.db.rows("SELECT id FROM users WHERE username=?", (text[1:].casefold(),))
                if len(found) != 1:
                    raise ValueError("Этот @username ещё не сохранён. Введите числовой Telegram ID.")
                text = str(found[0]["id"])
            return await self.user_screen("admin_user", text)
        if mode in {"admin_cf_add", "admin_groq_add", "admin_gemini_add", "admin_drive_add"}:
            try:
                await self.bot.delete_message(user["id"], message.message_id)
            except TelegramAPIError:
                state["mode"] = mode
                return Screen("Telegram не удалил сообщение. Удалите его перед повторной попыткой.",
                              back="admin_drive" if mode == "admin_drive_add" else "admin_providers",
                              plain_text=True, input_accepted=False)
            parts = text.split()
            try:
                if mode == "admin_drive_add":
                    storage = getattr(self.jobs, "group_storage", None)
                    if not storage:
                        raise ValueError("Сервис Google Drive недоступен.")
                    if len(parts) != 4:
                        raise ValueError("Отправьте ID папки, Client ID, Client Secret и Refresh Token.")
                    await storage.connect(*parts)
                    return Screen("Google Drive подключён. Следующая синхронизация запустится по расписанию.",
                                  [[("Настройки Google Drive", "admin_drive")]], back="admin_drive", plain_text=True)
                if mode == "admin_cf_add":
                    if len(parts) != 2:
                        raise ValueError("Отправьте Account ID и API Token двумя строками.")
                    account, token = parts
                    self.settings.add_workers_account(account, token)
                    provider = f"cloudflare:{hashlib.sha256(account.lower().encode()).hexdigest()[:16]}"
                else:
                    if len(parts) != 1:
                        raise ValueError("Отправьте только API-ключ.")
                    provider = self.settings.add_free_ai_key("groq" if mode == "admin_groq_add" else "gemini", parts[0])
            except ValueError as error:
                state["mode"] = mode
                return Screen(str(error), back="admin_drive" if mode == "admin_drive_add" else "admin_providers",
                              plain_text=True, input_accepted=False)
            except (httpx.HTTPError, KeyError, OSError):
                state["mode"] = mode
                return Screen("Не удалось сохранить подключение. Проверьте данные и повторите.",
                              back="admin_drive" if mode == "admin_drive_add" else "admin_providers",
                              plain_text=True, input_accepted=False)
            await self.db.write("DELETE FROM ai_provider_state WHERE provider=?", (provider,))
            if mode == "admin_gemini_add":
                return Screen("Ключ Gemini сохранён. Проверьте ответ Google или добавьте ещё один аккаунт.",
                              [[("Проверить ключ", f"admin_gemini_check.{provider}")],
                               [("Добавить ещё один", "admin_gemini_add"), ("К аккаунтам", "admin_providers")]],
                              back="admin_providers", plain_text=True)
            return Screen("Аккаунт сохранён.", [[("К аккаунтам", "admin_providers")]], back="admin")
        if mode == "admin_group_create":
            if not 2 <= len(text) <= 60 or not text.isprintable():
                state["mode"] = mode
                return Screen("Введите код группы от 2 до 60 символов.", back="admin_groups", input_accepted=False)
            identifier = await ensure_group(self.db, text)
            return await self.screen(user, state, "admin_group", str(identifier))
        if mode == "admin_broadcast":
            if not text or len(text) > 4000:
                state["mode"] = mode
                return Screen("Введите от 1 до 4000 символов одним сообщением.", back="admin", input_accepted=False)
            count = await self.jobs.broadcast_audience_count()
            state["broadcast_draft"] = {"key": token_hex(12), "text": text}
            return Screen(f"Предпросмотр личной рассылки\nПолучателей — {count}\n\n{text}",
                          [[("Отправить всем в личку", "admin_broadcast_send")]],
                          back="admin_broadcast", plain_text=True)
        group = await self.group(state)
        tz = ZoneInfo(self.settings.tz_default)
        back = self.group_back(state)
        if mode == "admin_override":
            lesson = row_lesson(text.split("|"), tz)
            await self.schedule.override(group["id"], lesson)
            return Screen("Правка сохранена. Она имеет приоритет при следующих обновлениях.", back=back)
        if mode == "admin_event":
            return await self.event_input(group["id"], text, tz, back)
        if mode == "admin_leader":
            identifier = int(text)
            target = await self.db.one("SELECT * FROM users WHERE id=? AND group_id=?", (identifier, group["id"]))
            if not target:
                raise ValueError("Участник не входит в эту группу.")
            async with self.db.transaction() as conn:
                members = (await conn.exec_driver_sql("SELECT id,role,settings FROM users WHERE group_id=?",
                                                       (group["id"],))).mappings().all()
                assigned = False
                for member in members:
                    options = json.loads(member["settings"])
                    elder = member["role"] == "elder" or options.get("leader_for") == group["id"]
                    if member["id"] == identifier or elder:
                        assign = member["id"] == identifier and not elder
                        assigned |= assign
                        options["leader_for"] = group["id"] if assign else None
                        await conn.exec_driver_sql("UPDATE users SET role=?,settings=? WHERE id=?",
                                                   ("elder" if assign else "student", json.dumps(options), member["id"]))
                await conn.exec_driver_sql("UPDATE groups SET elder_id=?,elder_name=NULL,curator_name=NULL WHERE id=?",
                                           (identifier if assigned else None, group["id"]))
                await conn.exec_driver_sql("DELETE FROM elder_deputies WHERE group_id=?", (group["id"],))
            return Screen("Роль старосты обновлена.", back=back)
        if mode == "admin_exams":
            events = await self.official.exams(text, group['name'])
            state["events_proposal"] = {"group": group["id"], "events": [asdict(event) for event in events]}
            caption = "\n".join(f"{datetime.fromtimestamp(event.starts,tz):%d.%m %H:%M} · {event.title}" for event in events[:15])
            return Screen(f"Предпросмотр экзаменов\n{caption}", [[("Опубликовать", "admin_events_confirm")]], back=back)
        if mode == "admin_upload":
            _, raw, name = await document(self.bot, message, self.settings.max_file_bytes)
            lesson_rows = await asyncio.to_thread(read_import, name, raw, tz, group["name"])
            binding, source = None, "файл администратора"
        else:
            raise ValueError("Действие отсутствует.")
        state["schedule_proposal"] = {"group": group["id"], "source": source, "binding": binding,
                                      "lessons": [asdict(lesson) for lesson in lesson_rows]}
        lines = [f"{datetime.fromtimestamp(lesson.starts,tz):%d.%m} · {format_lesson(asdict(lesson),tz)}" for lesson in lesson_rows[:12]]
        preview = "\n\n".join(lines)
        return Screen(f"Предпросмотр · {group['name']} · занятий {len(lesson_rows)}\n\n{preview}",
                      [[("Опубликовать", "admin_publish")]], back=back)

    async def event_input(self, group_id, text, tz, back):
        day, start, title = map(str.strip, text.split("|", 2))
        if not title or len(title) > 160:
            raise ValueError("Введите название события до 160 символов.")
        stamp = int(datetime.combine(parse_day(day), parse_clock(start), tz).timestamp())
        identifier = hashlib.sha256(f"{stamp}:{title}".encode()).hexdigest()
        await self.schedule.events(group_id, [Event(identifier, title, stamp)])
        return Screen("Событие опубликовано.", back=back)
