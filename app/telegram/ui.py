from contextlib import suppress
from dataclasses import asdict, dataclass, field
import hashlib
from html import escape
import json
import re
from secrets import token_hex

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNotFound
from aiogram.types import (BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaAnimation,
                          InputMediaPhoto, InputRichMessage, WebAppInfo)
from pydantic import ValidationError

from app.ai.adapters import ProviderError
from app.ai.answer_policy import public_answer
from app.ai.privacy import UnsafeCloudInput
from app.ai.router import DEGRADED
from app.ai.study_request import BOT_SUPPORT, MAX_ITEMS, STUDY_ONLY
from app.core import beta
from app.core.db import encode, utc_now
from app.render.cards import BANNER, media_extension
from app.render.holidays import SNOW
from app.telegram.emoji import send_with_emoji
from app.telegram.formatting import text_formatting


@dataclass
class Screen:
    text: str
    buttons: list = field(default_factory=list)
    image: tuple | None = None
    back: str = "home"
    timetable: tuple | None = None
    links: list = field(default_factory=list)
    caption: str | None = None
    show_back: bool = True
    banner: bool = False
    art: str = ""
    lesson_format: bool = False
    plain_text: bool = False
    rich: bool = False
    links_first: bool = False
    schedule_target: str = ""
    input_accepted: bool = True
    reopen_target: str = ""
    web_app_url: str = ""


ICONS = {
    "homework": "📝", "elder_hw": "📝", "hw_add": "📝", "hw_save": "✅", "materials": "📚",
    "study": "🎓", "file_save": "📚", "file_cards": "🎓", "file_quiz": "✅", "file_summary": "📖",
    "elder_stat_today": "📝", "elder_stat": "📊", "elder_stat_export": "📊",
    "elder_stat_name": "✏️", "elder_stat_names": "✏️", "elder_stat_username": "👤", "elder_stat_delete": "🗑",
    "elder_stat_delete_yes": "🗑", "elder_stat_archive": "📁", "elder_stat_restore": "↩️",
    "today": "📆", "settings": "🧰", "admin_broadcast": "📢", "card_answer": "💡",
    "quizzes": "✅", "cards": "🎓", "admin_groups": "👥", "admin_providers": "🧠",
    "elder_menu": "📝", "hw_file": "📄", "hw_study": "📖", "material_add": "📚",
    "elder_announcement": "📣", "elder_announcement_send": "📣", "elder_test": "🔴",
    "elder_deputies_add": "➕", "material_delete": "🗑", "file_original": "📎", "quiz_edit": "✏️",
    "day": "📆", "week": "🗓", "grades": "⭐", "grade_home": "📊", "elder_chat_roster": "👥",
    "elder_chat_scan": "🔎", "elder_tools": "🧰", "elder_chat_settings": "⚙️", "widget": "📱",
    "lesson_search": "🔎",
    "notifications": "🔔", "groups": "👥", "admin_my_groups": "👥", "admin": "⚙️", "help": "❓",
}
PRIMARY = {"today", "file_cards", "elder_stat_today", "hw_save", "admin_broadcast_send", "elder_announcement_send"}
DANGER = {"elder_test_send_now", "elder_test_send_later", "material_delete_confirm", "admin_revoke",
          "elder_stat_delete_yes"}
VIEW_CONTEXT = ("admin_group", "attendance_page", "attendance_month", "attendance_quick",
                "attendance_name_target", "attendance_roster_group",
                "grade_row", "hw_publish_group", "prompt_subject", "upload_group", "lesson_search_query")
ROSTER_INPUT_MODES = {"elder_stat_name", "elder_stat_username", "elder_roster", "elder_roster_names",
                      "elder_roster_users", "elder_roster_link"}
DRAFT_ACTIONS = {
    "draft": {"hw_save", "hw_disc", "hw_subject", "hw_due", "hw_body"},
    "grade_draft": {"grade_collect", "grade_review", "grade_edit", "grade_skip", "grade_publish", "grade_discard_yes"},
    "urgent_test": {"elder_test_duration", "elder_test_deadline", "elder_test_publish_at", "elder_test_send_now",
                    "elder_test_send_later", "elder_test_term"},
    "elder_announcement_draft": {"elder_announcement_send"},
    "broadcast_draft": {"admin_broadcast_send"},
}
PAGED_VIEWS = {"day", "week", "month", "homework", "materials", "grades",
               "grade_review", "elder_stat", "elder_stat_today", "elder_stat_names", "elder_stat_archive",
               "admin_invites"}
PAGED_ITEMS = {"material_open", "grade_subject"}


def view_key(frame):
    screen = frame["screen"]
    target = screen.get("reopen_target") or screen.get("schedule_target") or frame.get("target", "")
    action, _, args = target.replace(":", ".").partition(".")
    if action == "lesson_search_page":
        return "lesson_search"
    if action in PAGED_VIEWS:
        return action
    if action in PAGED_ITEMS:
        return f"{action}.{args.partition('.')[0]}"
    return target


def available_frame(frame, state):
    if frame["mode"] in ROSTER_INPUT_MODES:
        return False
    actions = {target.partition(".")[0] for row in frame["screen"]["buttons"] for _, target in row}
    actions.add(frame["mode"])
    return all(state.get(key) or not actions.intersection(required) for key, required in DRAFT_ACTIONS.items())


def button(text, target, emoji=None):
    action = target.split(":", 2)[-1].split(".", 1)[0].split(":", 1)[0]
    symbol = ICONS.get(action, "").rstrip("\ufe0f")
    icon = emoji.icon(symbol, news=action in {"elder_announcement", "elder_announcement_send", "notifications",
                                             "admin_broadcast"}) if emoji and emoji.enabled else None
    if symbol and not icon:
        text = f"{symbol} {text}"
    style = "danger" if action in DANGER else "primary" if action in PRIMARY else None
    return InlineKeyboardButton(text=text, callback_data=target, icon_custom_emoji_id=icon,
                                style=style)


async def send_with_buttons(send, markup):
    try:
        return await send(markup)
    except TelegramBadRequest as error:
        if ("message is not modified" in error.message.lower() or not markup
                or not any(item.icon_custom_emoji_id for row in markup.inline_keyboard for item in row)):
            raise
        plain = []
        for row in markup.inline_keyboard:
            buttons = []
            for item in row:
                action = (item.callback_data or "").split(":", 2)[-1].split(".", 1)[0].split(":", 1)[0]
                symbol = ICONS.get(action) if item.icon_custom_emoji_id else None
                label = f"{symbol} {item.text}" if symbol else item.text
                buttons.append(item.model_copy(update={"icon_custom_emoji_id": None, "text": label}))
            plain.append(buttons)
        return await send(InlineKeyboardMarkup(inline_keyboard=plain))


def split_message(text, limit=4000):
    chunks = []
    remaining = text
    while len(encoded := remaining.encode("utf-16-le")) > limit * 2:
        boundary = len(encoded[:limit * 2].decode("utf-16-le", errors="ignore"))
        cut = remaining.rfind("\n", 0, boundary)
        if cut < boundary // 2:
            cut = remaining.rfind(" ", 0, boundary)
        if cut < boundary // 2:
            cut = boundary
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n ")
    return chunks + [remaining]


def rows(items, n=2):
    return [items[index:index+n] for index in range(0, len(items), n)]


class Panel:
    def __init__(self, bot, db, renderer, emoji=None):
        self.bot = bot
        self.db = db
        self.renderer = renderer
        self.emoji = emoji

    async def current(self, uid):
        stored = await self.db.one("SELECT payload FROM ui_state WHERE user_id=?", (uid,))
        return json.loads(stored["payload"]) if stored else {}

    async def put(self, uid, state):
        await self.db.write("INSERT INTO ui_state VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET payload=excluded.payload",
                            (uid, encode(state)))

    async def remove(self, uid, message):
        if message:
            with suppress(TelegramBadRequest, TelegramForbiddenError):
                await self.bot.delete_message(uid, message)

    def _entities(self, text, lessons=False):
        return text_formatting(text, lessons=lessons)

    async def _text(self, uid, text, reply_markup, message=None, lessons=False):
        async def send(entities):
            async def submit(markup):
                options = dict(reply_markup=markup, parse_mode=None, entities=entities)
                if message:
                    return await self.bot.edit_message_text(text, chat_id=uid, message_id=message, **options)
                return await self.bot.send_message(uid, text, **options)
            return await send_with_buttons(submit, reply_markup)
        return await send_with_emoji(self.emoji, text, send, formatting=self._entities(text, lessons))

    async def back(self, uid, state, reopen):
        history = state.get("nav_history", [])
        while history:
            frame = history.pop()
            if not available_frame(frame, state):
                continue
            state.pop("mode", None)
            for key in VIEW_CONTEXT:
                state.pop(key, None)
            state.update(frame.get("context", {}))
            if frame["mode"]:
                state["mode"] = frame["mode"]
            screen = Screen(**frame["screen"])
            if target := screen.reopen_target or screen.schedule_target:
                try:
                    screen = await reopen(target)
                except ValueError:
                    continue
            if screen:
                await self.show(uid, screen, state, remember=False, target=frame.get("target", ""))
                return True
        return False

    def remember_screen(self, screen, state, remember, target):
        frame = {"screen": asdict(screen), "mode": state.get("mode"), "target": target,
                 "context": {key: state[key] for key in VIEW_CONTEXT if key in state}}
        # One-time connection links should live only on the current screen.
        frame["screen"]["links"] = [[(label, url) for label, url in row
                                    if not (url.startswith("https://script.google.com/") and "#" in url)]
                                   for row in screen.links]
        frame["screen"]["links"] = [row for row in frame["screen"]["links"] if row]
        if screen.links and not frame["screen"]["links"]:
            frame["screen"]["buttons"].insert(0, [("Получить новую ссылку", "widget_pair")])
        frame = json.loads(encode(frame))
        history = state.setdefault("nav_history", [])
        previous = state.get("nav_view")
        key = view_key(frame)
        if not screen.show_back:
            history.clear()
        elif remember and previous and previous != frame and (not key or key != view_key(previous)):
            history.append(previous)
        history[:] = [item for item in history if available_frame(item, state)][-10:]
        for index in range(len(history) - 1, -1, -1):
            if history[index] == frame or key and view_key(history[index]) == key:
                del history[index:]
                break
        state["nav_view"] = frame

    async def show(self, uid, screen: Screen, state, *, nav=True, remember=True, target=""):
        if nav:
            self.remember_screen(screen, state, remember, target)
        nonce = token_hex(4)
        matrix = list(screen.buttons)
        keyboard = [[button(label, f"p:{nonce}:{action}", self.emoji) for label, action in row] for row in matrix]
        links = [[InlineKeyboardButton(text=label, url=url) for label, url in row] for row in screen.links]
        keyboard = links + keyboard if screen.links_first else keyboard + links
        if screen.web_app_url:
            keyboard.insert(0, [InlineKeyboardButton(text="Открыть Mini App", web_app=WebAppInfo(url=screen.web_app_url))])
        if nav and screen.show_back:
            matrix.append([("‹ Назад", "nav_back")])
            keyboard.append([button("‹ Назад", f"p:{nonce}:nav_back")])
        inline = InlineKeyboardMarkup(inline_keyboard=keyboard) if keyboard else None
        text = screen.text or " "
        caption_override = screen.caption
        if await beta.enabled(self.db):
            text = f"{text.rstrip()}\n\n{beta.NOTICE}"
            if caption_override is not None:
                caption_override = f"{caption_override.rstrip()}\n\n{beta.NOTICE}"
                if len(caption_override.encode("utf-16-le")) // 2 > 1024:
                    caption_override = None
        old = state.get("message")
        extras = []
        photo = None
        from_cache = False
        animation = False
        key = None
        art = screen.art or state.get("mode") or screen.back.partition(":")[0].partition(".")[0]
        if not re.fullmatch(r"[a-z0-9_]+", art):
            art = "home"
        folder = BANNER.parent.parent / "screens"
        path = folder / f"{art}.png"
        if not path.is_file() and not (screen.image or screen.timetable):
            shared = folder / ("attendance.png" if art.startswith("elder_stat") else "home.png")
            path = shared if shared.is_file() and art != "welcome" else BANNER
        use_art = path.is_file() and not screen.timetable
        if not screen.plain_text and (use_art or screen.image or screen.timetable):
            render_input = screen.timetable or screen.image or ("banner",)
            layout = "timetable-v8" if screen.timetable else "card-v4" if screen.image else "banner-v1"
            animation = bool(screen.timetable and len(screen.timetable) == 5 and screen.timetable[4] in SNOW)
            if use_art:
                layout = str(path) + str(path.stat().st_mtime_ns)
                render_input = ()
            key = f"{uid}:" + hashlib.sha256(encode([layout, render_input]).encode()).hexdigest()
            cached = await self.db.one("SELECT file_id FROM render_cache WHERE key=?", (key,))
            try:
                if cached:
                    photo = cached["file_id"]
                    from_cache = True
                elif use_art:
                    photo = BufferedInputFile(path.read_bytes(), filename=path.name)
                else:
                    render = (self.renderer.timetable if screen.timetable else self.renderer.card if screen.image
                              else self.renderer.banner)
                    data = await render(*render_input)
                    extension = media_extension(data)
                    animation = extension in {"mp4", "gif"}
                    photo = BufferedInputFile(data, filename=f"card.{extension}")
            except (OSError, ValueError):
                photo = None
        for message in state.get("extras", ()):
            await self.remove(uid, message)
        message = None
        if photo:
            overflow = caption_override is None and len(text.encode("utf-16-le")) // 2 > 1024
            caption = caption_override if caption_override is not None else text.splitlines()[0][:500] if overflow else text
            media_markup = None if overflow else inline
            try:
                async def send_photo(entities):
                    async def submit(markup):
                        options = dict(caption=caption, parse_mode=None, caption_entities=entities)
                        if old and state.get("media"):
                            media_type = InputMediaAnimation if animation else InputMediaPhoto
                            return await self.bot.edit_message_media(
                                chat_id=uid, message_id=old, media=media_type(media=photo, **options),
                                reply_markup=markup)
                        send = self.bot.send_animation if animation else self.bot.send_photo
                        return await send(uid, photo, reply_markup=markup, **options)
                    return await send_with_buttons(submit, media_markup)

                message = await send_with_emoji(self.emoji, caption, send_photo, caption=True,
                                                formatting=self._entities(caption, screen.lesson_format))
                file = getattr(message, "animation", None) if animation else (message.photo or [None])[-1]
                if file and not from_cache:
                    await self.db.write("INSERT OR REPLACE INTO render_cache VALUES(?,?,?)",
                                        (key, file.file_id, utc_now()))
                if overflow:
                    parts = split_message(text)
                    for index, part in enumerate(parts):
                        extras.append(message.message_id)
                        message = await self._text(uid, part, inline if index == len(parts)-1 else None,
                                                   lessons=screen.lesson_format)
                    photo = None
            except TelegramBadRequest:
                if from_cache:
                    await self.db.write("DELETE FROM render_cache WHERE key=?", (key,))
                message = None
        if screen.rich and message is None and hasattr(self.bot, "send_rich_message"):
            heading, _, body = text.partition("\n")
            paragraphs = "".join(f"<p>{escape(line)}</p>" for line in body.splitlines() if line.strip())
            rich = InputRichMessage(html=f"<h2>{escape(heading)}</h2>{paragraphs}", skip_entity_detection=True)
            with suppress(TelegramBadRequest, TelegramNotFound):
                async def submit(markup):
                    return await self.bot.send_rich_message(uid, rich_message=rich, reply_markup=markup)
                message = await send_with_buttons(submit, inline)
        if message is None:
            photo = None
            parts = split_message(text)
            if old and not state.get("media") and len(parts) == 1:
                with suppress(TelegramBadRequest):
                    message = await self._text(uid, parts[-1], inline, message=old, lessons=screen.lesson_format)
            if message is None:
                message = await self._text(uid, parts[-1] if len(parts) == 1 else parts[0],
                                           inline if len(parts) == 1 else None, lessons=screen.lesson_format)
                if len(parts) > 1:
                    extras.append(message.message_id)
                    for index, part in enumerate(parts[1:]):
                        message = await self._text(uid, part, inline if index == len(parts)-2 else None, lessons=screen.lesson_format)
                        if index < len(parts)-2:
                            extras.append(message.message_id)
            else:
                for part in parts[:-1]:
                    fragment = await self._text(uid, part, None, lessons=screen.lesson_format)
                    extras.append(fragment.message_id)
        if old != message.message_id and old not in extras:
            await self.remove(uid, old)
        state.update(message=message.message_id, nonce=nonce, media=bool(photo), extras=extras,
                     actions=[action for row in matrix for _, action in row])
        await self.put(uid, state)


def error_screen(error, back):
    if isinstance(error, ProviderError):
        if error.kind in {"identity", "taiwan"}:
            return Screen(public_answer(error.kind), back=back, plain_text=True)
        descriptions = {
            "busy": "Очередь ИИ заполнена. Повторите через несколько секунд.",
            "consent": "Для этой задачи нужно разрешение на обработку учебного запроса в облаке.",
            "safety": "Провайдер отклонил запрос. Уточните учебную задачу.",
            "input": "Провайдер не принял формат запроса. Проверьте текст или файл.",
            "off_topic": STUDY_ONLY,
            "support": BOT_SUPPORT,
            "study_topic": "Укажите предмет и пришлите само задание или учебный вопрос.",
            "count_limit": f"Можно запросить от 1 до {MAX_ITEMS} пунктов за раз.",
            "incomplete": "Не удалось получить все пункты. Повторите запрос или отправьте вопросы несколькими сообщениями.",
        }
        buttons = [[("Повторить позже", "retry")]] if error.kind in {"unavailable", "task_limit", "busy", "incomplete"} else []
        if error.kind == "consent":
            buttons = [[("Разрешить обработку", "allow_study_ai")]]
        return Screen(descriptions.get(error.kind, DEGRADED), buttons, back=back)
    if isinstance(error, ValidationError):
        return Screen("Проверьте структуру файла и поля.", back=back)
    if isinstance(error, (ValueError, UnsafeCloudInput)):
        return Screen(str(error)[:350] or "Проверьте ввод.", back=back)
    return Screen("Не удалось выполнить действие. Проверьте сеть или повторите позже.", back=back)
