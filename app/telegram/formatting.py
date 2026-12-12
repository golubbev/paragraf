import re

from aiogram.types import MessageEntity

from app.schedule.present import EIOS_NOTE, TEST_NOTE


LESSON = re.compile(r"^(?:\d{2}\.\d{2} · )?\d+\. \d{1,2}:\d{2}")
DETAIL_LABEL = re.compile(r"^(?:Группа|Формат|Доступ|Фото|Срок|Отправлено|В очереди|Не доставлено|Найдено ников)(?=[: ·—]+)")
DAY_STATUS = re.compile(r"^(?:Текущая пара|Пары закончились|До начала занятий|Перерыв|Все пары отменены)")


def utf16_units(text):
    return len(text.encode("utf-16-le")) // 2


def text_formatting(text, *, lessons=False, offset=0):
    entities = []
    detail = False
    for index, line in enumerate(text.split("\n")):
        length = utf16_units(line)
        lesson = lessons and bool(LESSON.match(line))
        note = lessons and line.startswith((TEST_NOTE, EIOS_NOTE))
        if length and (not index or lesson or note or (lessons and line.startswith("📌 "))):
            entities.append(MessageEntity(type="bold", offset=offset, length=length))
        elif lessons and DAY_STATUS.match(line):
            entities.append(MessageEntity(type="bold", offset=offset, length=length))
        elif length and detail and not line.startswith("• "):
            entities.append(MessageEntity(type="italic", offset=offset, length=length))
        elif match := DETAIL_LABEL.match(line):
            entities.append(MessageEntity(type="bold", offset=offset, length=utf16_units(match.group())))
        detail = lesson
        offset += length + 1
    return entities
