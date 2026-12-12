import re


class UnsafeCloudInput(ValueError):
    pass


PATTERNS = (
    r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
    r"(?<!\w)(?:\+7|8)[\s(.-]*\d{3}[\s).\-]*\d{3}[\s.\-]*\d{2}[\s.\-]*\d{2}\b",
    r"(?<!\w)@[\w]{5,32}\b",
    r"(?i)\b(?:https?://)?t\.me/[^\s]+",
    r"(?i)\b(?:telegram[_ ]?id|телеграм[_ ]?id|user[_ ]?id)\s*[:=]?\s*\d+",
    r"(?m)\b[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+(?:вич|вна|ична)\b",
)
BLOCK = re.compile(
    r"(?i)(?:\b(?:паспорт|снилс|инн|фио|адрес проживания|дата рождения|api[_ -]?key|bot_token)\s*[:=№]"
    r"|\b\d{3}-\d{3}-\d{3}[ -]\d{2}\b|\b\d{7,12}:[\w-]{25,}\b|\b(?:gsk_|sk-or-|csk-)[\w-]{12,}"
    r"|\bAIza[A-Z0-9_-]{20,}|\bAQ\.[A-Z0-9_.-]{20,})"
)


def sanitize(text: str) -> str:
    if BLOCK.search(text):
        raise UnsafeCloudInput("Удалите персональные поля и секреты перед отправкой")
    for pattern in PATTERNS:
        text = re.sub(pattern, "[удалено]", text)
    return text
