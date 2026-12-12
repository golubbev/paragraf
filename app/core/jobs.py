import asyncio
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import hashlib
import json
import logging
from html import escape
from zoneinfo import ZoneInfo

from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.types import (BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaAnimation,
                          InputMediaPhoto, MessageEntity)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core import beta, groups as chats
from app.core.db import backup_async, encode, utc_now
from app.homework.service import VISIBLE
from app.schedule.archive import Archive, group_key
from app.schedule.present import (NO_SCHEDULE, day_status, date_label, format_lesson, lesson_labels, lesson_text_parts,
                                  schedule_heading, short_name, text_day_status)
from app.schedule.service import window
from app.study.attendance import bind_pending_usernames
from app.study.service import priorities
from app.render.cards import Renderer, media_extension
from app.render.schedule_card import _moods
from app.telegram.emoji import send_with_emoji
from app.telegram.formatting import text_formatting, utf16_units


logger = logging.getLogger(__name__)
DEFAULTS = {
    "morning": "07:30", "evening": "20:00", "quiet_start": "22:00", "quiet_end": "07:00",
    "notifications": ["morning", "evening", "homework", "after", "schedule", "weekly", "focus"],
    "clean": True, "ai": False,
}
CHAT_LIMIT = 10
AFTER_QUESTION = "Задали ДЗ? · "


def prefs(user):
    return DEFAULTS | json.loads(user["settings"])


def local_stamp(day, clock, tz):
    return int(datetime.combine(day, time.fromisoformat(clock), tz).timestamp())


def quiet_end(now, options):
    start, end = (time.fromisoformat(options[key]) for key in ("quiet_start", "quiet_end"))
    current = now.time()
    if start == end:
        return None
    if start < end and start <= current < end:
        return now.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if start > end and (current >= start or current < end):
        day = now.date() + timedelta(days=int(current >= start))
        return datetime.combine(day, end, now.tzinfo)
    return None


@dataclass(frozen=True)
class Notice:
    kind: str
    key: str
    due: int
    text: str
    expires: int = 0


class Jobs:
    def __init__(self, bot, db, schedule, official, settings, renderer=None, emoji=None):
        self.bot = bot
        self.db = db
        self.schedule = schedule
        self.official = official
        self.settings = settings
        self.renderer = renderer or Renderer()
        self.emoji = emoji
        self.archive = Archive(official) if official else None
        self.group_storage = None
        self.ios_widget = None
        self.chat_schedule_locks = defaultdict(asyncio.Lock)
        self.scheduler = AsyncIOScheduler(timezone="UTC", job_defaults={"coalesce": True, "max_instances": 1})
        self.started = utc_now()
        self.scheduler.add_job(self.tick, "interval", seconds=30, next_run_time=datetime.now(ZoneInfo("UTC")))
        self.scheduler.add_job(bind_pending_usernames, "interval", seconds=30, args=[self.db],
                               next_run_time=datetime.now(ZoneInfo("UTC")))
        self.scheduler.add_job(self.refresh_due, "interval", hours=1,
                               next_run_time=datetime.now(ZoneInfo("UTC")) + timedelta(seconds=5))
        self.scheduler.add_job(self.repaint_chats, "interval", minutes=settings.schedule_minutes,
                               next_run_time=datetime.now(ZoneInfo("UTC")) + timedelta(seconds=20))
        self.scheduler.add_job(self.process_deletions, "interval", seconds=15,
                               next_run_time=datetime.now(ZoneInfo("UTC")) + timedelta(seconds=10))
        self.scheduler.add_job(self.maintain_groups, "interval", seconds=15)
        self.scheduler.add_job(self.backup_due, "interval", minutes=30,
                               next_run_time=datetime.now(ZoneInfo("UTC")))

    # ------------------------------------------------------------------ admin surface

    async def force_refresh_group(self, group):
        size, count = await self.refresh_group(group)
        await self.repaint_chats()
        return size, count

    async def restore_pinned_chat(self, chat_id):
        return await self.send_chat_schedule(chat_id, force=True, hint=True)

    async def set_chat_format(self, chat_id, fmt):
        await chats.update_chat_setting(self.db, chat_id, format=fmt)
        await self.send_chat_schedule(chat_id, force=True)

    async def set_delete_times(self, chat_id, **times):
        await chats.update_chat_setting(self.db, chat_id, **times)

    # ------------------------------------------------------------------ schedule refresh

    async def report_problem(self, kind, message=None):
        now = utc_now()
        async with self.db.transaction() as conn:
            result = await conn.exec_driver_sql(
                "INSERT INTO audit_events(stamp,kind) SELECT ?,? "
                "WHERE NOT EXISTS(SELECT 1 FROM audit_events WHERE kind=? AND stamp>?)",
                (now, kind, kind, now - 1800))
            if not result.rowcount:
                return
        for admin in self.settings.admins:
            await self.enqueue(admin, Notice("admin", f"{kind}:{now}:{admin}", now,
                                             message or f"Нужна проверка: {kind}.", now + 86400))

    async def refresh_due(self):
        if not self.archive:
            return
        stamp = utc_now()
        rows = await self.db.rows("SELECT key,value FROM bot_settings WHERE key GLOB 'schedule_checked:*'")
        checked = {item["key"]: int(item["value"]) for item in rows}

        async def mark(key):
            await self.db.write("INSERT INTO bot_settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (key, str(stamp)))

        if stamp - checked.get("schedule_checked:university", 0) >= 7 * 86400:
            try:
                links = await self.official.university_links()
                await self.db.write("INSERT INTO bot_settings VALUES('university_links',?) "
                                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (encode(links),))
                await mark("schedule_checked:university")
            except Exception as error:
                logger.warning("University schedule index was not refreshed: %s", type(error).__name__)
        groups = await self.db.rows("SELECT g.* FROM groups g WHERE g.id IN "
                                    "(SELECT group_id FROM users WHERE group_id IS NOT NULL "
                                    "UNION SELECT group_id FROM chats WHERE group_id IS NOT NULL AND active=1) "
                                    "OR NOT EXISTS (SELECT 1 FROM chats WHERE group_id=g.id)")
        for group in groups:
            key = f"schedule_checked:{group['id']}"
            if stamp - checked.get(key, 0) < 7 * 86400:
                continue
            try:
                group_key(group["name"])
            except ValueError:
                continue
            try:
                await self.refresh_group(group)
                await mark(key)
            except Exception as error:
                logger.warning("Schedule refresh failed: %s", type(error).__name__)
                await self.report_problem("обновление расписания")

    async def refresh_group(self, group):
        _, lessons = await self.archive.group(group["name"])
        count = await self.schedule.publish(group["id"], lessons, "официальный источник")
        return len(lessons), count

    async def backup_due(self):
        last = await self.db.one("SELECT stamp FROM audit_events WHERE kind='backup' ORDER BY id DESC LIMIT 1")
        if not last or utc_now() - last["stamp"] >= 86400:
            try:
                await backup_async(self.settings)
                await self.db.write("INSERT INTO audit_events(stamp,kind) VALUES(?,'backup')", (utc_now(),))
            except Exception as error:
                logger.warning("Backup failed: %s", type(error).__name__)
                await self.report_problem("резервное копирование")

    # ------------------------------------------------------------------ pinned group schedule

    def chat_markup(self):
        if not self.settings.bot_username:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Перейти в бота", url=f"https://t.me/{self.settings.bot_username}")]])

    @staticmethod
    def _lesson_html(lesson, tz, marker=""):
        title, detail = lesson_text_parts(lesson, tz, marker)
        return f"<b>{escape(title)}</b>" + (f"\n<i>{escape(detail)}</i>" if detail else "")

    def _render_state_key(self, chat_settings, day, lessons, now_ts, heading):
        current, nxt = self._current_next(lessons, now_ts)
        format_ = chat_settings.get("format", "image")
        payload = {
            "format": format_,
            "day": day.isoformat(),
            "lessons": lessons,
            "layout": 10,
            "heading": heading,
            "current": current["slot"] if current else None,
            "next": nxt["slot"] if nxt else None,
        }
        return hashlib.sha256(encode(payload).encode()).hexdigest()

    @staticmethod
    def _current_next(lessons, now_ts):
        upcoming = [l for l in lessons if l.get("status") != "cancelled" and l["starts"] > now_ts]
        running = [l for l in lessons if l.get("status") != "cancelled" and l["starts"] <= now_ts < l["ends"]]
        return (running[0] if running else None), (upcoming[0] if upcoming else None)

    async def _cached_photo(self, chat_id, render_hash, data):
        key = f"chat:{chat_id}:{render_hash}"
        cached = await self.db.one("SELECT file_id FROM render_cache WHERE key=?", (key,))
        if cached:
            return cached["file_id"], True
        return BufferedInputFile(data, filename=f"schedule.{media_extension(data)}"), False

    async def _store_photo(self, chat_id, render_hash, file_id):
        key = f"chat:{chat_id}:{render_hash}"
        await self.db.write("INSERT OR REPLACE INTO render_cache VALUES(?,?,?)",
                            (key, file_id, utc_now()))

    async def send_chat_schedule(self, chat_id, day=None, now=None, force=False, hint=False):
        async with self.chat_schedule_locks[chat_id]:
            return await self._update_chat_schedule(chat_id, day, now, force, hint)

    async def _update_chat_schedule(self, chat_id, day, now, force, hint):
        chat = await chats.get_chat(self.db, chat_id)
        if not chat or not chat["active"] or not chat["group_id"] or chat.get("bot_admin") == 0:
            return None
        group = await self.db.one("SELECT name FROM groups WHERE id=?", (chat["group_id"],))
        if not group:
            return None
        settings = await chats.get_chat_settings(self.db, chat_id) or {}
        fmt = settings.get("format") or "image"
        tz = ZoneInfo(self.settings.tz_default)
        now = now.astimezone(tz) if now else datetime.now(tz)
        now_ts = int(now.timestamp())
        if day is None:
            is_evening = now.time() >= time.fromisoformat(self.settings.group_digest)
            day = now.date() + timedelta(days=int(is_evening))
        lessons = await self.schedule.period(chat["group_id"], day, tz)
        published = bool(lessons) or await self.schedule.period_covered(chat["group_id"], day, tz)
        name = short_name(group["name"])
        label = date_label(day)
        caption = f"📆 {name} · {label}"
        text_title = schedule_heading(name, day, now.date())
        status = day_status(lessons, day, now)
        if not published:
            status = NO_SCHEDULE
        if status:
            caption += "\n" + status
        status_line = text_day_status(status) if published else status
        text_intro = f"<b>{escape(text_title)}</b>" + (f"\n\n<b>{escape(status_line)}</b>" if status_line else "")
        markup = self.chat_markup()

        render_hash = self._render_state_key(settings, day, lessons, now_ts, text_intro)
        pinned = chat.get("pinned_message_id")
        previous = chat.get("previous_schedule_message_id")
        needs_pin = chat.get("schedule_needs_pin")
        if (not force) and pinned and chat.get("last_render_hash") == render_hash:
            if needs_pin or previous:
                await self._finish_pin(chat_id, pinned, previous, needs_pin, hint)
            return chat["group_id"]

        if not previous and (not pinned or force or needs_pin):
            visible = await self._find_old_schedule(chat_id)
            if visible and visible != pinned:
                previous = visible
                if pinned:
                    await chats.update_chat_setting(self.db, chat_id, previous_schedule_message_id=previous)

        moods = _moods(lessons, now_ts, day == now.date())
        body = "\n\n".join(self._lesson_html(lesson, tz, moods.get(index, ("", ""))[1])
                           for index, lesson in enumerate(lessons))
        if not lessons and published:
            body = "Пар нет ☕️"
        schedule_text = "\n\n".join(filter(None, (text_intro, body)))
        photo = None
        from_cache = False
        animation = False
        if fmt == "image":
            try:
                data = await self.renderer.schedule_card(name, label, lessons, self.settings.tz_default, now, published)
                animation = media_extension(data) in {"mp4", "gif"}
                photo, from_cache = await self._cached_photo(chat_id, render_hash, data)
            except Exception as error:  # pragma: no cover - renderer fallback
                logger.warning("Schedule card unavailable; sending text: %s", type(error).__name__)
                photo = None

        async def submit_photo(entities):
            if editing:
                media_type = InputMediaAnimation if animation else InputMediaPhoto
                return await self.bot.edit_message_media(
                    chat_id=chat_id, message_id=pinned,
                    media=media_type(media=photo, caption=caption, caption_entities=entities),
                    reply_markup=markup)
            send = self.bot.send_animation if animation else self.bot.send_photo
            return await send(chat_id, photo, caption=caption, caption_entities=entities, reply_markup=markup)

        async def send_photo():
            nonlocal photo, from_cache
            try:
                return await send_with_emoji(self.emoji, caption, submit_photo, caption=True)
            except TelegramBadRequest as error:
                if not from_cache or not any(marker in str(error).lower() for marker in
                                             ("file identifier", "file reference", "file_id")):
                    raise
                photo = BufferedInputFile(data, filename=f"schedule.{media_extension(data)}")
                from_cache = False
                return await send_with_emoji(self.emoji, caption, submit_photo, caption=True)

        async def cache_media(message):
            if not photo or from_cache:
                return
            sizes = getattr(message, "photo", None)
            file = getattr(message, "animation", None) if animation else sizes[-1] if sizes else None
            if file:
                await self._store_photo(chat_id, render_hash, file.file_id)

        editing = bool(pinned)
        if editing:
            message = None
            try:
                message = await send_photo() if photo else await self.bot.edit_message_text(
                    schedule_text, parse_mode="HTML", chat_id=chat_id, message_id=pinned, reply_markup=markup)
            except TelegramBadRequest as error:
                reason = str(error).lower()
                if any(marker in reason for marker in (
                    "message to edit not found", "message can't be edited", "unsuitable media",
                    "there is no text in the message", "there is no media in the message",
                )):
                    editing = False
                elif "message is not modified" not in reason:
                    raise
            if editing:
                await cache_media(message)
                await chats.update_chat_setting(self.db, chat_id, last_render_hash=render_hash)
                await self._finish_pin(chat_id, pinned, previous, needs_pin or force, hint)
                return chat["group_id"]
            if previous and await self._unpin_delete(chat_id, previous):
                previous = None
            if previous:
                return chat["group_id"]
            previous = pinned

        message = None
        photo_rejected = False
        if photo:
            try:
                message = await send_photo()
            except (TelegramBadRequest, TelegramForbiddenError) as error:
                logger.warning("Schedule photo unavailable in chat %s: %s", chat_id, type(error).__name__)
                photo = None
                photo_rejected = True
        if message is None:
            message = await self.bot.send_message(chat_id, schedule_text, parse_mode="HTML", reply_markup=markup)
        await chats.update_chat_setting(
            self.db, chat_id, last_render_hash=render_hash, pinned_message_id=message.message_id,
            previous_schedule_message_id=previous, schedule_needs_pin=1)
        await self._finish_pin(chat_id, message.message_id, previous, True, hint or not pinned)
        await cache_media(message)
        if photo_rejected and not pinned:
            await self._hint(chat_id, "Фото расписания не отправилось. Уточните у администратора группы, "
                                      "разрешено ли боту отправлять фотографии.")
        return chat["group_id"]

    async def _find_old_schedule(self, chat_id):
        if not hasattr(self.bot, "get_chat"):
            return None
        try:
            info = await self.bot.get_chat(chat_id)
        except TelegramBadRequest:
            return None
        message = getattr(info, "pinned_message", None)
        if not message or not message.from_user:
            return None
        author = await self.bot.me()
        text = message.text or message.caption or ""
        if message.from_user.id == author.id and text.startswith(("📆 ", "ЗАВТРА\n📆 ")):
            return message.message_id
        return None

    async def _finish_pin(self, chat_id, message_id, previous, pin, hint):
        if pin:
            if not await self._pin(chat_id, message_id, hint):
                await chats.update_chat_setting(self.db, chat_id, schedule_needs_pin=1)
                return
            await chats.update_chat_setting(self.db, chat_id, schedule_needs_pin=0)
        if previous and previous != message_id and await self._unpin_delete(chat_id, previous):
            await chats.update_chat_setting(self.db, chat_id, previous_schedule_message_id=None)

    async def _pin(self, chat_id, message_id, hint):
        """Pin the schedule. Failure is almost always missing admin rights, so say so in the chat."""
        try:
            await self.bot.pin_chat_message(chat_id, message_id, disable_notification=True)
            return True
        except (TelegramBadRequest, TelegramForbiddenError) as error:
            logger.warning("Schedule was not pinned in chat %s: %s", chat_id, error)
            if "message to pin not found" in str(error).lower():
                await chats.update_chat_setting(self.db, chat_id, last_render_hash=None)
                return False
            if hint:
                await self._hint(chat_id, "Не получилось закрепить расписание: у меня нет права «Закреплять сообщения». "
                                          "Сделайте меня администратором группы и включите это право — "
                                          "я закреплю сообщение сам.")
            return False

    async def _hint(self, chat_id, text):
        try:
            await self.temp_message(chat_id, text, "reply", disable_notification=True)
        except (TelegramBadRequest, TelegramForbiddenError) as error:
            logger.warning("Hint was not sent to chat %s: %s", chat_id, error)

    async def _unpin_delete(self, chat_id, message_id):
        unpinned = False
        try:
            await self.bot.unpin_chat_message(chat_id, message_id=message_id)
            unpinned = True
        except TelegramBadRequest as error:
            unpinned = any(reason in str(error).lower() for reason in ("not pinned", "message to unpin not found"))
        except TelegramForbiddenError:
            pass
        try:
            await self.bot.delete_message(chat_id, message_id)
        except TelegramBadRequest as error:
            reason = str(error).lower()
            return "message to delete not found" in reason or (unpinned and "message can't be deleted" in reason)
        except TelegramForbiddenError:
            return False
        return True

    async def repaint_chat(self, chat_id, force=False):
        return await self.send_chat_schedule(chat_id, force=force)

    async def repaint_chats(self):
        rows = await self.db.rows("SELECT chat_id FROM chats WHERE active=1 AND group_id IS NOT NULL "
                                  "AND coalesce(bot_admin,1)=1")
        for row in rows:
            try:
                await self.send_chat_schedule(row["chat_id"])
            except Exception as error:  # keep one chat failure from breaking others
                logger.warning("Repaint failed for chat %s: %s", row["chat_id"], type(error).__name__)

    # ------------------------------------------------------------------ temporary messages

    async def temp_message(self, chat_id, text, kind="reply", *, parse_mode=None, reply_markup=None, formatting=(),
                           disable_notification=False):
        """Send a temporary service message with an auto-delete warning and persist the deletion."""
        settings = await chats.get_chat_settings(self.db, chat_id) or {}
        disabled = settings.get("disabled_categories") or {}
        if disabled.get(kind):
            return None
        secs = settings.get(f"delete_{kind}_sec") or chats.DELETE_DEFAULTS[kind]
        suffix = (
            f"\n\nЭто сообщение будет удалено через {secs} сек."
            if kind in ("confirm", "error") else
            f"\n\nЭто сообщение будет удалено через {secs // 60} мин."
        )
        async def send(entities):
            return await self.bot.send_message(chat_id, text + suffix, reply_markup=reply_markup,
                                               disable_notification=disable_notification, entities=entities or None,
                                               parse_mode=parse_mode)

        message = await send_with_emoji(self.emoji if not parse_mode else None, text, send, formatting=formatting)
        due = utc_now() + secs
        await chats.enqueue_delete(self.db, chat_id, message.message_id, due, kind)
        return message

    async def maintain_groups(self, stamp=None):
        stamp = utc_now() if stamp is None else stamp
        if getattr(self.bot, "id", None):
            unknown = await self.db.rows("SELECT chat_id FROM chats WHERE active=1 AND chat_id<0 AND bot_admin IS NULL LIMIT 20")
            for row in unknown:
                try:
                    summary = await self.bot.get_chat_member(row["chat_id"], self.bot.id)
                    if summary.status in {"left", "kicked"}:
                        await chats.deactivate_chat(self.db, row["chat_id"])
                    else:
                        await chats.set_chat_admin(self.db, row["chat_id"], summary.status in {"creator", "administrator"},
                                                   stamp)
                except (TelegramBadRequest, TelegramForbiddenError):
                    await chats.deactivate_chat(self.db, row["chat_id"])
        pending = await self.db.rows(
            "SELECT chat_id FROM chats WHERE active=1 AND chat_id<0 AND bot_admin=0 AND admin_reminded=0 "
            "AND admin_wait_since<=? LIMIT 20", (stamp - 300,))
        for row in pending:
            cid = row["chat_id"]
            async with self.chat_schedule_locks[cid]:
                latest = await chats.get_chat(self.db, cid)
                if not latest or not latest["active"] or latest["bot_admin"] != 0 or latest["admin_reminded"]:
                    continue
                try:
                    text = ("🔔 ПараГраф ждёт права администратора\n"
                            "Назначьте бота администратором и разрешите закреплять и удалять сообщения.")
                    reminder = await self._send(cid, text, formatting=text_formatting(text))
                except (TelegramBadRequest, TelegramForbiddenError):
                    await self.db.write("UPDATE chats SET admin_reminded=1 WHERE chat_id=?", (cid,))
                    continue
                await chats.enqueue_delete(self.db, cid, reminder.message_id, stamp + 60, "admin_wait")
                await self.db.write("UPDATE chats SET admin_reminded=1 WHERE chat_id=?", (cid,))
        due = await self.db.rows("SELECT chat_id FROM chats WHERE active=1 AND bot_admin=1 AND auto_repin=1 "
                                 "AND repin_due<=? LIMIT 20", (stamp,))
        for row in due:
            cid = row["chat_id"]
            async with self.chat_schedule_locks[cid]:
                chat = await chats.get_chat(self.db, cid)
                if not chat or not chat["active"] or chat["bot_admin"] != 1 or not chat["auto_repin"]:
                    continue
                mid = chat["pinned_message_id"]
                if mid:
                    with suppress(TelegramBadRequest, TelegramForbiddenError):
                        await self.bot.unpin_chat_message(cid, message_id=mid)
                    pinned = await self._pin(cid, mid, False)
                    await chats.update_chat_setting(self.db, cid, schedule_needs_pin=int(not pinned))
                await chats.update_chat_setting(self.db, cid, repin_due=None, last_repin=stamp)

    async def process_deletions(self):
        stamp = utc_now()
        due = await chats.due_deletions(self.db, stamp)
        for row in due:
            try:
                await self.bot.delete_message(row["chat_id"], row["message_id"])
            except (TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat):
                pass
            await chats.ack_delete(self.db, row["id"])

    # ------------------------------------------------------------------ existing delivery logic

    async def _send(self, chat_id, text, reply=None, *, formatting=()):
        async def send(entities):
            return await self.bot.send_message(chat_id, text, reply_markup=reply, entities=entities or None)

        return await send_with_emoji(self.emoji, text, send, formatting=formatting)

    async def send_chat(self, chat_id, payload):
        kind = payload.get("kind")
        if kind in {"elder_announcement", "elder_test", "elder_weekly"}:
            chat = await chats.get_chat(self.db, chat_id)
            if chat_id >= 0 or not chat or not chat["active"] or chat.get("bot_admin") == 0 or chat["group_id"] != payload["group_id"]:
                return "skipped"
            text = payload["text"]
            if kind == "elder_weekly":
                elder = await chats.get_elder(self.db, chat["group_id"])
                if not elder or not elder["elder_id"]:
                    return "skipped"
                offset = utf16_units(text.partition("\n")[0]) + 1
                anchor = MessageEntity(type="text_link", offset=offset, length=utf16_units("Староста"),
                                       url=f"tg://user?id={elder['elder_id']}")
                await self._send(chat_id, text, formatting=[*text_formatting(text), anchor])
            elif payload.get("copy"):
                await self.bot.copy_message(chat_id, from_chat_id=payload["copy"][0], message_id=payload["copy"][1])
            else:
                from app.telegram.ui import split_message
                for part in split_message(text):
                    await self._send(chat_id, part, formatting=text_formatting(part))
            if kind == "elder_test":
                await self.db.write("INSERT OR IGNORE INTO events(group_id,external_id,title,starts) VALUES(?,?,?,?)",
                                    (payload["group_id"], payload["event_key"], payload["event_title"], payload["deadline"]))
            return "sent"
        if kind == "day":
            return "sent" if await self.send_chat_schedule(chat_id) else "skipped"
        if kind == "lesson":
            chat = await chats.get_chat(self.db, chat_id)
            row = await self.db.one("SELECT * FROM lessons WHERE group_id=? AND slot=?",
                                    (chat["group_id"] if chat else None, payload.get("slot")))
            if not row or row["status"] == "cancelled" or row["starts"] <= utc_now():
                return "skipped"
            tz = ZoneInfo(self.settings.tz_default)
            text = f"⏰ Через {self.settings.group_lead_minutes} мин\n\n{format_lesson(row, tz)}"
            await self.temp_message(chat_id, text, kind="reply", reply_markup=self.chat_markup(),
                                    formatting=text_formatting(text, lessons=True))
            return "sent"
        if kind == "schedule":
            await self.temp_message(chat_id, payload.get("text") or "Расписание обновилось.", kind="reply")
            return "sent"
        return "skipped"

    async def enqueue(self, uid, notice):
        await self.db.write(
            "INSERT OR IGNORE INTO outbox(user_id,due,expires,key,payload) SELECT id,?,?,?,? FROM users WHERE id=?",
            (notice.due, notice.expires or notice.due + 7200, notice.key,
             encode({"kind": notice.kind, "text": notice.text}), uid))

    async def enqueue_broadcast(self, admin_id, key, text):
        prefix = f"broadcast:{admin_id}:{key}:"
        stamp = utc_now()
        audience = await self.access_parameters()
        async with self.db.transaction() as conn:
            existing = await conn.exec_driver_sql("SELECT 1 FROM outbox WHERE key GLOB ? LIMIT 1", (prefix + "*",))
            if existing.first():
                return
            await conn.exec_driver_sql(
                "INSERT INTO outbox(user_id,due,expires,key,payload) "
                f"SELECT u.id,?,?,? || u.id,? FROM users u WHERE u.id>0 AND {beta.AUDIENCE}",
                (stamp, stamp + 86400, prefix, encode({"kind": "broadcast", "text": text}), *audience))

    async def access_parameters(self):
        return await beta.enabled(self.db), encode(sorted(self.settings.allowed_users))

    async def broadcast_audience_count(self):
        row = await self.db.one(f"SELECT count(*) AS n FROM users u WHERE u.id>0 AND {beta.AUDIENCE}",
                                await self.access_parameters())
        return row["n"]

    async def broadcast_counts(self, admin_id, key):
        rows = await self.db.rows("SELECT status,count(*) AS n FROM outbox WHERE key GLOB ? GROUP BY status",
                                  (f"broadcast:{admin_id}:{key}:*",))
        return {row["status"]: row["n"] for row in rows}

    async def tick(self):
        stamp = utc_now()
        await self.db.write("INSERT INTO audit_events(stamp,kind) SELECT ?,'heartbeat' "
                            "WHERE NOT EXISTS(SELECT 1 FROM audit_events WHERE kind='heartbeat' AND stamp>?)",
                            (stamp, stamp - 59))
        await self.db.write("DELETE FROM audit_events WHERE stamp<?", (stamp - 30 * 86400,))
        await self.db.write("DELETE FROM outbox WHERE expires<?", (stamp - 8 * 86400,))
        await self.db.write("DELETE FROM chat_outbox WHERE expires<?", (stamp - 8 * 86400,))
        await self.db.write("DELETE FROM ai_cache WHERE stamp<?", (stamp - 30 * 86400,))
        for user in await self.db.rows(f"SELECT * FROM users u WHERE group_id IS NOT NULL AND {beta.AUDIENCE}",
                                       await self.access_parameters()):
            try:
                await self.prepare(user, stamp)
            except Exception as error:
                logger.warning("Preparing notifications failed: %s", type(error).__name__)
        try:
            await self.prepare_chats(stamp)
        except Exception as error:
            logger.warning("Preparing group notifications failed: %s", type(error).__name__)
        await self.promote_jobs(stamp)
        await self.deliver(stamp)
        try:
            await self.deliver_chats(stamp)
        except Exception as error:
            logger.warning("Group delivery failed: %s", type(error).__name__)
        try:
            await self.process_deletions()
        except Exception as error:
            logger.warning("Processing deletions failed: %s", type(error).__name__)

    async def prepare(self, user, stamp):
        uid = user["id"]
        options = prefs(user)
        tz = ZoneInfo(user["timezone"])
        now = datetime.fromtimestamp(stamp, tz)
        day = now.date()
        kinds = set(options["notifications"])
        morning_due = local_stamp(day, options["morning"], tz)
        evening_due = local_stamp(day, options["evening"], tz)
        homework_due = "homework" in kinds and morning_due <= stamp < morning_due + 7200
        morning = "morning" in kinds and morning_due <= stamp < min(morning_due + 7200, local_stamp(day, "12:00", tz))
        evening = "evening" in kinds and evening_due <= stamp < evening_due + 7200
        weekly = "weekly" in kinds and day.weekday() == 6 and evening_due <= stamp < evening_due + 7200
        can_assign = user["id"] in self.settings.admins or user["role"] == "elder" or options.get("leader_for") == user["group_id"]
        after = can_assign and "after" in kinds and 6 <= now.hour <= 23
        if not (morning or evening or weekly or after or homework_due):
            return
        keys = {row["key"] for row in await self.db.rows(
            "SELECT key FROM outbox WHERE user_id=? AND due>=?", (uid, stamp - 86400))}

        for kind, day_delta, active in (("morning", 0, morning), ("evening", 1, evening)):
            key = f"{kind}:{uid}:{day}"
            if not active or key in keys:
                continue
            due = morning_due if kind == "morning" else evening_due
            expires = min(due + 7200, local_stamp(day, "12:00", tz)) if kind == "morning" else due + 7200
            date = day + timedelta(days=day_delta)
            lessons = await self.schedule.period(user["group_id"], date, tz)
            group = await self.db.one("SELECT name FROM groups WHERE id=?", (user["group_id"],))
            heading = schedule_heading(short_name(group["name"] if group else ""), date, day)
            moods = _moods(lessons, stamp, date == day)
            status = text_day_status(day_status(lessons, date, now))
            lines = [heading] + ([status] if status else [])
            lines.extend(format_lesson(row, tz, moods.get(index, ("", ""))[1]) for index, row in enumerate(lessons))
            if not lessons:
                lines.append("Пар в расписании нет ☕️")
            if kind == "morning":
                reminders = await priorities(self.db, user, now)
                if reminders:
                    lines.append("\n".join(["📌 Напоминания", *("• " + item for item in reminders)]))
            await self.enqueue(uid, Notice(kind, key, due, "\n\n".join(lines), expires))

        if weekly:
            from app.study.service import progress
            key = f"weekly:{uid}:{day}"
            if key not in keys:
                report = await progress(self.db, uid, stamp - 7 * 86400)
                await self.enqueue(uid, Notice("weekly", key, evening_due, f"Итоги недели\n{report}"))

        if homework_due:
            _, right = window(day, tz, 3)
            homework = await self.db.rows(
                f"SELECT * FROM ({VISIBLE}) WHERE status!='done' AND due BETWEEN :start AND :end",
                {"uid": uid, "start": stamp, "end": right})
            for row in homework:
                deadline = datetime.fromtimestamp(row["due"], tz)
                offset = (deadline.date() - day).days
                if offset in (0, 1, 2):
                    await self.enqueue(uid, Notice("homework", f"hw:{uid}:{row['id']}:{row['due']}:{offset}",
                                                   morning_due,
                                                   f"ДЗ · {row['subject']} до {deadline:%d.%m %H:%M}\n{row['body'][:260]}",
                                                   min(morning_due + 7200, row["due"])))

        if after:
            lessons = await self.db.rows(
                "SELECT * FROM lessons WHERE group_id=? AND ends BETWEEN ? AND ? AND status!='cancelled'",
                (user["group_id"], stamp - 7200, stamp))
            for row in lessons:
                await self.enqueue(uid, Notice("after", f"after:{uid}:{row['slot']}", row["ends"],
                                               AFTER_QUESTION + lesson_labels(row["subject"])[0]))

    # ---- group chats ----

    async def prepare_chats(self, stamp):
        tz = ZoneInfo(self.settings.tz_default)
        now = datetime.fromtimestamp(stamp, tz)
        now_ts = stamp
        digest_due = local_stamp(now.date(), self.settings.group_digest, tz)
        midnight = local_stamp(now.date(), "00:00", tz)
        lead = self.settings.group_lead_minutes * 60
        rows = await self.db.rows("SELECT chats.*,groups.elder_id FROM chats JOIN groups ON groups.id=chats.group_id "
                                  "WHERE active=1 AND coalesce(bot_admin,1)=1")
        repaint_chats = set()
        for chat in rows:
            cid = chat["chat_id"]
            key = f"chatday:{cid}:{now.date()}"
            if cid < 0 and chat["elder_id"] and now.weekday() == 4 and now.hour >= 18:
                await chats.enqueue_chat(self.db, cid, "elder_weekly",
                                         "📊 Оценки за неделю\nСтароста, проверьте ведомости и отправьте оценки "
                                         "через «Старостат → Оценки группы».",
                                         f"elderweekly:{cid}:{now.date()}", due=stamp, expires=midnight + 86400,
                                         group_id=chat["group_id"])
            if digest_due <= stamp < digest_due + 10800:
                if not await self.db.one("SELECT id FROM chat_outbox WHERE key=?", (key,)):
                    await chats.enqueue_chat(self.db, cid, "day", "", key, due=stamp, expires=digest_due + 12600)
            if midnight <= stamp < midnight + 60:
                await chats.enqueue_chat(self.db, cid, "day", "", f"{key}:midnight", due=stamp, expires=midnight + 1800)
            lessons = await self.db.rows(
                "SELECT slot FROM lessons WHERE group_id=? AND starts BETWEEN ? AND ? AND status!='cancelled'",
                (chat["group_id"], stamp + lead - 45, stamp + lead + 45))
            for lesson in lessons:
                key = f"chatlesson:{cid}:{lesson['slot']}"
                if not await self.db.one("SELECT id FROM chat_outbox WHERE key=?", (key,)):
                    await chats.enqueue_chat(self.db, cid, "lesson", "", key, due=stamp,
                                             expires=stamp + lead, slot=lesson["slot"])
            # Immediate repaint when a lesson starts or ends right now.
            boundary = await self.db.rows(
                "SELECT slot FROM lessons WHERE group_id=? AND (starts BETWEEN ? AND ? OR ends BETWEEN ? AND ?) "
                "AND status!='cancelled'",
                (chat["group_id"], stamp - 40, stamp + 40, stamp - 40, stamp + 40))
            if boundary:
                repaint_chats.add(cid)
        for cid in repaint_chats:
            try:
                await self.send_chat_schedule(cid)
            except Exception as error:
                logger.warning("Immediate repaint failed for chat %s: %s", cid, type(error).__name__)

    async def deliver_chats(self, stamp):
        await self.db.write("UPDATE chat_outbox SET status='expired' WHERE status='pending' AND expires<=?", (stamp,))
        chats_ready = await self.db.rows(
            "SELECT DISTINCT chat_id FROM chat_outbox WHERE due<=? AND expires>? AND status='pending' LIMIT 50",
            (stamp, stamp))
        for item in chats_ready:
            cid = item["chat_id"]
            chat = await chats.get_chat(self.db, cid)
            if not chat or not chat["active"]:
                await self.db.write("UPDATE chat_outbox SET status='skipped' WHERE chat_id=? AND status='pending'", (cid,))
                continue
            if chat.get("bot_admin") == 0:
                continue
            sent = await self.db.one(
                "SELECT count(*) AS n FROM chat_outbox WHERE chat_id=? AND status IN ('sent','sending','uncertain') "
                "AND due>=? AND json_extract(payload,'$.kind') NOT IN ('day','elder_test','elder_announcement','elder_weekly')",
                (cid, stamp - 86400))
            slots = max(0, CHAT_LIMIT - sent["n"])
            pending = await self.db.rows(
                "SELECT * FROM chat_outbox WHERE chat_id=? AND due<=? AND expires>? AND status='pending' "
                "ORDER BY json_extract(payload,'$.kind') NOT IN ('day','elder_test','elder_announcement','elder_weekly'),"
                "due,id LIMIT 30", (cid, stamp, stamp))
            for row in pending:
                payload = json.loads(row["payload"])
                counts_towards_limit = payload.get("kind") not in {"day", "elder_test", "elder_announcement", "elder_weekly"}
                if counts_towards_limit and slots <= 0:
                    await self.db.write("UPDATE chat_outbox SET status='skipped' WHERE id=? AND status='pending'",
                                        (row["id"],))
                    continue
                async with self.db.transaction() as conn:
                    claim = await conn.exec_driver_sql(
                        "UPDATE chat_outbox SET status='sending' WHERE id=? AND status='pending' AND due<=? AND expires>?",
                        (row["id"], stamp, stamp))
                    if not claim.rowcount:
                        continue
                try:
                    status = await self.send_chat(cid, payload)
                except TelegramRetryAfter as error:
                    await self.db.write("UPDATE chat_outbox SET status='pending',due=? WHERE id=?",
                                        (stamp + error.retry_after, row["id"]))
                    break
                except TelegramForbiddenError:
                    await chats.deactivate_chat(self.db, cid)
                    status = "skipped"
                except TelegramBadRequest:
                    status = "skipped"
                except (TelegramNetworkError, TelegramServerError, TimeoutError):
                    status = "uncertain"
                    await self.report_problem("доставка в группу")
                async with self.db.transaction() as conn:
                    await conn.exec_driver_sql("UPDATE chat_outbox SET status=? WHERE id=?", (status, row["id"]))
                    if status == "sent" and payload.get("clean_copy") and (source := payload.get("copy")):
                        await conn.exec_driver_sql(
                            "INSERT INTO chat_delete_queue(chat_id,message_id,due,kind) "
                            "SELECT ?,?,?,'announcement_source' WHERE NOT EXISTS ("
                            "SELECT 1 FROM chat_outbox WHERE key GLOB ? AND status!='sent')",
                            (*source, stamp, row["key"].rsplit(":", 1)[0] + ":*"))
                if status in {"sent", "uncertain"} and counts_towards_limit:
                    slots -= 1

    async def promote_jobs(self, stamp):
        rows = await self.db.rows("SELECT * FROM jobs WHERE due<=? ORDER BY due LIMIT 100", (stamp,))
        for row in rows:
            async with self.db.transaction() as conn:
                await conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO outbox(user_id,due,expires,key,payload) "
                    "SELECT user_id,due,due+7200,key,payload FROM jobs WHERE id=? AND user_id IS NOT NULL", (row["id"],))
                await conn.exec_driver_sql("DELETE FROM jobs WHERE id=?", (row["id"],))

    async def deliver(self, stamp):
        await self.db.write("UPDATE outbox SET status='expired' WHERE status='pending' AND expires<=?", (stamp,))
        grade_notices = await self.db.rows(
            "SELECT o.* FROM outbox o JOIN users u ON u.id=o.user_id WHERE o.key GLOB 'grade:*' "
            "AND o.status='pending' AND o.due<=? AND o.expires>? "
            "AND json_extract(o.payload,'$.group')=u.group_id "
            f"AND {beta.AUDIENCE} ORDER BY o.id LIMIT 40", (stamp, stamp, *await self.access_parameters()))
        for notice in grade_notices:
            if not await self.send_batch(notice["user_id"], [(notice, json.loads(notice["payload"]))], stamp):
                return
        users = await self.db.rows(
            "SELECT DISTINCT o.user_id FROM outbox o JOIN users u ON u.id=o.user_id "
            "WHERE o.due<=? AND o.expires>? AND o.status='pending' "
            f"AND o.key NOT GLOB 'broadcast:*' AND o.key NOT GLOB 'grade:*' AND {beta.AUDIENCE} LIMIT 100",
            (stamp, stamp, *await self.access_parameters()))
        for item in users:
            uid = item["user_id"]
            user = await self.db.one("SELECT * FROM users WHERE id=?", (uid,))
            if not user:
                continue
            now = datetime.fromtimestamp(stamp, ZoneInfo(user["timezone"]))
            options = prefs(user)
            pending = await self.db.rows(
                "SELECT * FROM outbox WHERE user_id=? AND due<=? AND expires>? AND status='pending' "
                "AND key NOT GLOB 'broadcast:*' AND key NOT GLOB 'grade:*' ORDER BY due,id",
                (uid, stamp, stamp))
            allowed = []
            for row in pending:
                payload = json.loads(row["payload"])
                if payload["kind"] not in options["notifications"] and payload["kind"] != "admin":
                    await self.db.write("UPDATE outbox SET status='skipped' WHERE id=?", (row["id"],))
                else:
                    allowed.append((row, payload))
            if not allowed:
                continue
            quiet = quiet_end(now, options)
            if quiet:
                await self.db.write("UPDATE outbox SET due=max(due,?) WHERE user_id=? AND status='pending' "
                                    "AND key NOT GLOB 'broadcast:*' AND key NOT GLOB 'grade:*'",
                                    (int(quiet.timestamp()), uid))
                continue
            start, end = window(now.date(), now.tzinfo)
            sent = await self.db.one(
                "SELECT count(*) AS n FROM outbox WHERE user_id=? AND status IN ('sent','sending','uncertain','responded') "
                "AND due>=? AND due<? AND key NOT GLOB 'broadcast:*' AND key NOT GLOB 'grade:*'", (uid, start, end))
            slots = 5 - sent["n"]
            if slots <= 0:
                await self.db.write("UPDATE outbox SET status='skipped' WHERE user_id=? AND status='pending' AND due<=? "
                                    "AND key NOT GLOB 'broadcast:*' AND key NOT GLOB 'grade:*'", (uid, stamp))
                continue
            for batch in [[record] for record in allowed[:slots-1]] + ([allowed[slots-1:]] if len(allowed) >= slots else []):
                if not await self.send_batch(uid, batch, stamp):
                    break
        await self.deliver_broadcasts(stamp)

    async def deliver_broadcasts(self, stamp):
        pending = await self.db.rows(
            "SELECT o.* FROM outbox o JOIN users u ON u.id=o.user_id "
            "WHERE o.due<=? AND o.expires>? AND o.status='pending' "
            f"AND o.key GLOB 'broadcast:*' AND {beta.AUDIENCE} ORDER BY o.due,o.id LIMIT 100",
            (stamp, stamp, *await self.access_parameters()))
        for row in pending:
            if not await self.send_batch(row["user_id"], [(row, json.loads(row["payload"]))], stamp):
                break
            await asyncio.sleep(0.06)

    async def send_batch(self, uid, batch, stamp):
        first = batch[0][0]["id"]
        ids = [row["id"] for row, _ in batch]
        texts = []
        formatting = []
        offset = 0
        for _, item in batch:
            part = item["text"]
            if item["kind"] == "morning":
                # Pending notifications may still contain the old automatic material suggestion.
                part = "\n".join(line for line in part.split("\n")
                                 if not line.startswith("• Просмотреть материалы к паре")).rstrip()
            if item["kind"] in {"morning", "evening"}:
                formatting.extend(text_formatting(part, lessons=True, offset=offset))
            texts.append(part)
            offset += utf16_units(part) + 2
        text = "\n\n".join(texts)
        if len(text) > 4000:
            text = text[:3930]
            length = utf16_units(text)
            formatting = [item for item in formatting if item.offset + item.length <= length]
            text += "\n… Откройте /start для просмотра остальных событий."
        reply = None
        if batch[0][1]["kind"] == "grade":
            reply = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Мои оценки", callback_data=f"n:{first}:grades"),
            ]])
        if any(item["kind"] == "after" for _, item in batch):
            reply = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Нет", callback_data=f"n:{first}:no"),
                InlineKeyboardButton(text="Добавить", callback_data=f"n:{first}:add"),
            ]])
        marker = ",".join("?" for _ in ids)
        audience = await self.access_parameters()
        async with self.db.transaction() as conn:
            eligible = await conn.exec_driver_sql(
                f"SELECT count(*) FROM outbox o JOIN users u ON u.id=o.user_id WHERE o.id IN ({marker}) "
                "AND o.status='pending' AND o.due<=? AND o.expires>? "
                "AND (o.key NOT GLOB 'grade:*' OR json_extract(o.payload,'$.group')=u.group_id) "
                f"AND {beta.AUDIENCE}",
                (*ids, stamp, stamp, *audience))
            if eligible.scalar_one() != len(ids):
                return True
            await conn.exec_driver_sql(f"UPDATE outbox SET status='sending',due=? WHERE id IN ({marker})", (stamp, *ids))
        try:
            await self._send(uid, text, reply, formatting=formatting)
        except TelegramRetryAfter as error:
            if batch[0][1]["kind"] == "broadcast":
                await self.db.write("UPDATE outbox SET due=max(due,?),status='pending' "
                                    "WHERE key GLOB 'broadcast:*' AND (status='pending' OR id=?)",
                                    (max(stamp, utc_now()) + error.retry_after, first))
            else:
                await self.db.write(f"UPDATE outbox SET due=?,status='pending' WHERE id IN ({marker})",
                                    (stamp + error.retry_after, *ids))
            return False
        except (TelegramForbiddenError, TelegramBadRequest):
            status = "skipped"
        except (TelegramNetworkError, TelegramServerError, TimeoutError):
            status = "uncertain"
            await self.report_problem("доставка Telegram")
        else:
            status = "sent"
        await self.db.write("UPDATE outbox SET status=? WHERE id=?", (status, first))
        if len(ids) > 1:
            await self.db.write(f"UPDATE outbox SET status='bundled' WHERE id IN ({marker}) AND id!=?",
                                (*ids, first))
        return True
