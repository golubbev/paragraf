from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo


def clean_subject(subject: str) -> str:
    return subject.strip().lstrip(" \t\r\n'‘’")


@dataclass(frozen=True)
class Lesson:
    slot: str
    starts: int
    ends: int
    number: int
    subject: str
    teacher: str = ""
    room: str = ""
    status: str = "normal"

    @classmethod
    def from_local(cls, date_: date, start: time, end: time, number: int, subject: str,
                   timezone: ZoneInfo, teacher="", room="", status="normal"):
        subject = clean_subject(subject)
        if end <= start or number < 1 or not subject or status not in {"normal", "cancelled", "replaced"}:
            raise ValueError("Проверьте время, номер, дисциплину и статус пары")
        return cls(f"{date_}:{number}", int(datetime.combine(date_, start, timezone).timestamp()),
                   int(datetime.combine(date_, end, timezone).timestamp()), number, subject,
                   teacher.strip(), room.strip(), status)


@dataclass(frozen=True)
class Event:
    external_id: str
    title: str
    starts: int
