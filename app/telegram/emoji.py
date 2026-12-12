"""Optional animated (custom) emoji from a Telegram emoji pack.

Telegram delivers custom emoji as a message entity that references a sticker id.
The visible text stays the plain Unicode emoji, so clients without support and
any API failure degrade to the normal emoji.
"""

import logging
import re

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import MessageEntity


logger = logging.getLogger(__name__)


class CustomEmoji:
    def __init__(self):
        self.ids = {}
        self.packs = {}
        self.enabled = False
        self.reported = set()
        self._pattern = None

    async def load(self, bot, name, *, prefer=False):
        if not name:
            return
        try:
            sticker_set = await bot.get_sticker_set(name)
        except Exception as error:  # network, permissions, unknown set
            logger.info("Custom emoji set unavailable: %s", type(error).__name__)
            return
        added = {}
        for sticker in sticker_set.stickers:
            if sticker.custom_emoji_id and sticker.emoji and (sticker.is_animated or sticker.is_video):
                added.setdefault(sticker.emoji.rstrip("\ufe0f"), sticker.custom_emoji_id)
        self.packs["news" if prefer else "menu"] = added
        self.ids = self.ids | added if prefer else added | self.ids
        self.enabled = bool(self.ids)
        self._pattern = None
        logger.info("Animated custom emoji loaded: %s symbols", len(self.ids))

    def icon(self, symbol, *, news=False):
        primary = self.packs.get("news" if news else "menu", {})
        return primary.get(symbol) or self.ids.get(symbol)

    def render(self, text):
        """Return text unchanged plus custom emoji entities."""
        if not self.enabled or not text:
            return text, None
        if self._pattern is None:
            keys = sorted(self.ids, key=len, reverse=True)
            self._pattern = re.compile("(?:" + "|".join(re.escape(key) for key in keys) + ")\\ufe0f?")
        entities = []
        offset = previous = 0
        news = any(word in text.split("\n", 1)[0].casefold()
                   for word in ("объявлени", "оценки за неделю", "новости", "напоминание"))
        for match in self._pattern.finditer(text):
            offset += len(text[previous:match.start()].encode("utf-16-le")) // 2
            length = len(match.group(0).encode("utf-16-le")) // 2
            entities.append(MessageEntity(type="custom_emoji", offset=offset, length=length,
                                          custom_emoji_id=self.icon(match.group(0).rstrip("\ufe0f"), news=news)))
            offset += length
            previous = match.end()
        return text, entities or None


async def send_with_emoji(emoji, text, send, *, formatting=(), caption=False):
    """Retry this message with its original formatting if custom emoji are rejected."""
    custom = emoji.render(text)[1] if emoji else None
    if not custom:
        return await send(list(formatting))
    entities = sorted([*formatting, *custom], key=lambda item: (item.offset, -item.length))
    try:
        message = await send(entities)
    except TelegramBadRequest as error:
        if "message is not modified" in error.message.lower():
            raise
        message = await send(list(formatting))
        outcome = "Telegram rejected animated emoji; sent Unicode fallback"
    else:
        field = "caption_entities" if caption else "entities"
        sent = {(item.offset, item.length, item.custom_emoji_id) for item in (getattr(message, field, None) or ())
                if item.type == "custom_emoji"}
        if all((item.offset, item.length, item.custom_emoji_id) in sent for item in custom):
            return message
        outcome = "Telegram omitted animated emoji in the response; check bot custom emoji permissions"
    if outcome not in emoji.reported:
        emoji.reported.add(outcome)
        logger.warning(outcome)
    return message
