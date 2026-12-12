from datetime import datetime, time
import re


MAX_PERIOD = 90 * 86400


def duration_seconds(value):
    match = re.fullmatch(r"(\d{1,5})\s*(мин(?:ут[аы]?)?|ч(?:ас(?:а|ов)?)?|д(?:ень|ня|ней)?)",
                         value.casefold().strip())
    if not match:
        raise ValueError("Укажите срок, например 30 мин, 2 ч или 3 дня.")
    units = {"м": 60, "ч": 3600, "д": 86400}
    seconds = int(match[1]) * units[match[2][0]]
    if not 60 <= seconds <= MAX_PERIOD:
        raise ValueError("Выберите срок от одной минуты до 90 дней.")
    return seconds


def local_timestamp(value, now, default_clock):
    match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?:\s+(\d{1,2}:\d{2}))?", value.strip())
    try:
        if not match:
            raise ValueError
        day, month = int(match[1]), int(match[2])
        year = int(match[3]) if match[3] else now.year + int((month, day) < (now.month, now.day))
        clock = datetime.strptime(match[4], "%H:%M").time() if match[4] else time.fromisoformat(default_clock)
        stamp = int(datetime(year, month, day, clock.hour, clock.minute, tzinfo=now.tzinfo).timestamp())
    except ValueError:
        raise ValueError("Введите дату и время, например 12.12 14:30.") from None
    if not 0 < stamp - now.timestamp() <= MAX_PERIOD:
        raise ValueError("Выберите дату в будущем, в пределах ближайших 90 дней.")
    return stamp
