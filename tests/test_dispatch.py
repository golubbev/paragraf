"""Private /start through the real aiogram dispatcher (filters, handler, error handler)."""

import asyncio
from datetime import datetime
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import EditMessageMedia, EditMessageText, SendMessage, SendPhoto
from aiogram.types import Update

from app.ai.router import AIRouter
from app.core.jobs import Jobs
from app.render.cards import Renderer
from app.schedule.service import Schedule
from app.telegram.bot import TelegramApp


class RecordingSession(BaseSession):
    def __init__(self, failures=None):
        super().__init__()
        self.calls = []
        self.failures = failures or {}  # method class -> Telegram error text

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if type(method) in self.failures:
            from aiogram.exceptions import TelegramBadRequest
            raise TelegramBadRequest(method=method, message=self.failures[type(method)])
        from aiogram.types import Message
        if not isinstance(method, (SendMessage, SendPhoto, EditMessageMedia, EditMessageText)):
            return True
        chat = {"id": method.chat_id, "type": "private"}
        message = {"message_id": len(self.calls), "date": int(time.time()), "chat": chat}
        if isinstance(method, (SendPhoto, EditMessageMedia)):
            message["photo"] = [{"file_id": "f", "file_unique_id": "u", "width": 1280, "height": 720}]
        else:
            message["text"] = method.text
        return Message.model_validate(message)

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""


def update(uid, text, chat_type="private"):
    return Update.model_validate({"update_id": 1, "message": {
        "message_id": 5, "date": int(time.time()), "text": text,
        "chat": {"id": uid, "type": chat_type}, "from": {"id": uid, "is_bot": False, "first_name": "T"},
        "entities": [{"type": "bot_command", "offset": 0, "length": 6}]}})


async def build(database, failures=None):
    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7", "pilot_ids": "8"})
    session = RecordingSession(failures)
    bot = Bot("123456:" + "A" * 35, session=session)
    client = httpx.AsyncClient()
    jobs = Jobs(bot, db, Schedule(db), None, settings)
    app = TelegramApp(bot, db, Schedule(db), None, AIRouter(db, settings, client), jobs, Renderer(), settings)
    dispatcher = Dispatcher()
    dispatcher.include_router(app.router)
    return bot, session, dispatcher, client


async def test_private_start_answers_with_banner_for_new_pilot(database):
    bot, session, dispatcher, client = await build(database)
    try:
        await dispatcher.feed_update(bot, update(8, "/start"))
    finally:
        await client.aclose()
    assert any(isinstance(call, SendPhoto) for call in session.calls), session.calls


async def test_private_start_for_stranger_requires_invitation(database):
    bot, session, dispatcher, client = await build(database)
    try:
        await dispatcher.feed_update(bot, update(999, "/start"))
    finally:
        await client.aclose()
    assert any(isinstance(call, SendMessage) and "Доступ по приглашениям" in call.text for call in session.calls)


async def test_repeated_start_sends_a_fresh_panel_instead_of_editing_the_old_one(database):
    bot, session, dispatcher, client = await build(database)
    try:
        await dispatcher.feed_update(bot, update(8, "/start"))
        first = len(session.calls)
        await dispatcher.feed_update(bot, update(8, "/start"))
    finally:
        await client.aclose()
    later = session.calls[first:]
    assert any(isinstance(call, (SendPhoto, SendMessage)) for call in later), later
    assert not any(isinstance(call, (EditMessageMedia, EditMessageText)) for call in later), later


async def _group_chat(database, failures):
    from app.core import groups
    bot, session, dispatcher, client = await build(database, failures)
    db, _ = database
    group_id = await groups.ensure_group(db, "06-кПДо26-4")
    await groups.upsert_chat(db, -1001, "ПД26-4")
    await groups.bind_chat(db, -1001, group_id)
    jobs = Jobs(bot, db, Schedule(db), None, database[1], renderer=Renderer())
    return jobs, session, client


async def test_group_schedule_is_sent_as_photo_and_pinned(database):
    from aiogram.methods import PinChatMessage
    jobs, session, client = await _group_chat(database, {})
    try:
        await jobs.send_chat_schedule(-1001)
    finally:
        await client.aclose()
    kinds = [type(call) for call in session.calls]
    assert SendPhoto in kinds and PinChatMessage in kinds


async def test_group_without_pin_right_gets_a_hint_instead_of_silence(database):
    from aiogram.methods import PinChatMessage
    jobs, session, client = await _group_chat(database, {PinChatMessage: "Bad Request: not enough rights to pin a message"})
    try:
        await jobs.send_chat_schedule(-1001)
    finally:
        await client.aclose()
    assert any(isinstance(call, SendMessage) and "Закреплять сообщения" in call.text for call in session.calls)


async def test_group_without_photo_right_falls_back_to_text_and_explains(database):
    jobs, session, client = await _group_chat(database, {SendPhoto: "Bad Request: not enough rights to send photos to the chat"})
    try:
        await jobs.send_chat_schedule(-1001)
    finally:
        await client.aclose()
    texts = [call.text for call in session.calls if isinstance(call, SendMessage)]
    assert any("ПД26-4" in text or "06-кПДо26-4" in text or "Пар нет" in text for text in texts)
    assert any("разрешено ли боту отправлять фотографии" in text for text in texts)


async def test_group_repaints_one_pin_across_evening_and_recovers_lost_id(database, monkeypatch):
    from aiogram.methods import DeleteMessage, PinChatMessage
    from app.core.groups import enqueue_chat, get_chat, update_chat_setting

    jobs, session, client = await _group_chat(database, {})
    tz = ZoneInfo("Europe/Moscow")
    now = datetime(2026, 12, 9, 19, 59, tzinfo=tz)
    await update_chat_setting(jobs.db, -1001, format="text")
    try:
        await asyncio.gather(*(jobs.send_chat_schedule(-1001, now=now) for _ in range(3)))
        old = (await get_chat(jobs.db, -1001))["pinned_message_id"]
        assert len([item for item in session.calls if isinstance(item, SendMessage)]) == 1
        evening = now.replace(hour=20, minute=0)
        stamp = int(evening.timestamp())
        await enqueue_chat(jobs.db, -1001, "day", "", "digest:test", due=stamp, date="2026-12-09")

        class EveningClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return evening.astimezone(tz)

        monkeypatch.setattr("app.core.jobs.datetime", EveningClock)
        await asyncio.gather(jobs.deliver_chats(stamp), jobs.send_chat_schedule(-1001))
        await jobs.send_chat_schedule(-1001, now=evening.replace(minute=10))
        edits = [item for item in session.calls if isinstance(item, EditMessageText)]
        assert len(edits) == 1 and edits[0].message_id == old and "ЗАВТРА" in edits[0].text
        await update_chat_setting(jobs.db, -1001, pinned_message_id=None)
        bot_user = SimpleNamespace(id=jobs.bot.id)
        recovered = SimpleNamespace(message_id=old, from_user=bot_user, text="ЗАВТРА\n📆 ПД26-4", caption=None)
        monkeypatch.setattr(jobs.bot, "get_chat", AsyncMock(return_value=SimpleNamespace(pinned_message=recovered)))
        monkeypatch.setattr(jobs.bot, "me", AsyncMock(return_value=bot_user))
        await jobs.send_chat_schedule(-1001, now=evening)
        last_pin = [item for item in session.calls if isinstance(item, PinChatMessage)][-1]
        deleted = [item for item in session.calls if isinstance(item, DeleteMessage)]
        assert last_pin.message_id != old
        assert len(deleted) == 1 and deleted[0].message_id == old
        assert session.calls.index(last_pin) < session.calls.index(deleted[0])
        assert (await get_chat(jobs.db, -1001))["previous_schedule_message_id"] is None
    finally:
        await client.aclose()
