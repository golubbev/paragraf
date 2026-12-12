from time import monotonic

from aiogram import BaseMiddleware

from app.core.traffic import TokenBuckets
from app.core.user_logs import actor as log_actor


class UpdateGuard(BaseMiddleware):
    def __init__(self, traffic, rate):
        self.traffic = traffic
        self.global_requests = TokenBuckets(rate * 2, rate, 1)
        self.users = TokenBuckets(12, 1.5, 8000)
        self.albums = TokenBuckets(12, 0.4, 8000)
        self.groups = TokenBuckets(15, 2, 4000)
        self.active = set()

    async def __call__(self, handler, event, data):
        callback = event.callback_query
        message = event.message or (callback.message if callback else None)
        member = event.my_chat_member or getattr(event, "chat_member", None)
        if member or (message and getattr(message, "pinned_message", None)):
            return await handler(event, data)
        actor = callback.from_user if callback else member.from_user if member else getattr(message, "from_user", None)
        chat = member.chat if member else getattr(message, "chat", None)
        if not actor or (actor.is_bot and not member) or not chat:
            return
        private = chat.type == "private"
        if callback and (not private or chat.id != actor.id):
            return
        now = monotonic()
        cancel = bool(callback and (callback.data or "").startswith("p:") and callback.data.endswith(":cancel"))
        active_key = actor.id if private else chat.id
        per_chat = private or self.groups.allow(chat.id, now)
        album = private and event.message and getattr(event.message, "media_group_id", None)
        limiter = self.albums if album else self.users
        if (not per_chat or not limiter.allow(actor.id, now)
                or not self.global_requests.allow(None, now) or (active_key in self.active and not cancel and not album)):
            self.traffic.count("throttled")
            return
        token = log_actor.set(actor.id if private else None)
        try:
            # Album parts take the per-user lock in TelegramApp and must all reach the handler.
            if cancel or album:
                return await handler(event, data)
            self.active.add(active_key)
            try:
                if private:
                    command = (event.message.text or "").split(maxsplit=1) if event.message else []
                    self.traffic.update(actor.id, bool(command and command[0].split("@")[0] == "/start"))
                return await handler(event, data)
            finally:
                self.active.discard(active_key)
        finally:
            log_actor.reset(token)
