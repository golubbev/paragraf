from dataclasses import dataclass
from datetime import datetime, time, timedelta
import re
from zoneinfo import ZoneInfo

from app.ai.adapters import ProviderError
from app.ai.privacy import UnsafeCloudInput
from app.ai.schemas import HomeworkDraft
from app.core.db import utc_now


WEEKDAYS = ("понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресень")
NEXT = re.compile(r"к следующ(?:ей паре|ему занятию|ему уроку)", re.I)
VISIBLE = """
    SELECT id,subject,body,due,kind,status,NULL AS file_id FROM homework WHERE user_id=:uid
    UNION ALL
    SELECT -h.id,h.subject,h.body,h.due,h.kind,coalesce(s.status,'new'),h.file_id
    FROM group_homework h LEFT JOIN group_homework_status s ON s.homework_id=h.id AND s.user_id=:uid
    WHERE h.group_id=(SELECT group_id FROM users WHERE id=:uid)
"""


@dataclass
class Draft:
    subject: str
    body: str
    due: int | None
    kind: str = "ДЗ"
    note: str = ""


def extract_due(body, now, next_start=None):
    if NEXT.search(body):
        return next_start
    lowered = body.casefold()
    local_date = None
    match = re.search(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?!\d)", body)
    if match:
        try:
            local_date = now.date().replace(day=int(match[1]), month=int(match[2]),
                                            year=int(match[3]) if match[3] else now.year)
            if not match[3] and local_date < now.date():
                local_date = local_date.replace(year=local_date.year + 1)
        except ValueError:
            return None
    elif re.search(r"\bпослезавтра\b", lowered):
        local_date = now.date() + timedelta(days=2)
    elif re.search(r"\bзавтра\b", lowered):
        local_date = now.date() + timedelta(days=1)
    elif re.search(r"\bсегодня\b", lowered):
        local_date = now.date()
    else:
        for index, stem in enumerate(WEEKDAYS):
            if re.search(r"\b(?:до|к|на|в)\s+" + stem + r"\w*\b", lowered):
                local_date = now.date() + timedelta(days=(index - now.weekday()) % 7)
                break
    if local_date is None:
        return None
    clock = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", body)
    deadline = time(int(clock[1]), int(clock[2])) if clock else time(23, 59)
    return int(datetime.combine(local_date, deadline, now.tzinfo).timestamp())


async def create_draft(db, ai, user, body, existing_subject=""):
    now = datetime.now(ZoneInfo(user["timezone"]))
    disciplines = await db.rows("SELECT id,name FROM disciplines WHERE group_id=? ORDER BY name", (user["group_id"],))
    named = [row for row in disciplines if row["name"].casefold() in body.casefold()]
    subject = existing_subject or (named[0]["name"] if len(named) == 1 else "")
    if not subject and ":" in body:
        prefix = body.split(":", 1)[0].strip()
        if 2 <= len(prefix) <= 45 and len(prefix.split()) <= 4 and prefix.isalpha():
            subject = prefix
    draft = Draft(subject, body, extract_due(body, now))
    consent = bool(user.get("ai_allowed"))
    if not (draft.subject and draft.due) and consent and list(ai.routes("json")):
        try:
            result = await ai.generate("homework_extract", [f"Дисциплины: {disciplines}", body],
                                       HomeworkDraft, scope=f"user:{user['id']}", consent=consent)
            mapped = next((row["name"] for row in disciplines if row["id"] == result.discipline_id), "")
            if result.confidence >= 0.75:
                draft.subject = draft.subject or mapped
                if draft.due is None and result.due_date and result.due_date >= now.date() and not NEXT.search(body):
                    draft.due = int(datetime.combine(result.due_date, time(23, 59), now.tzinfo).timestamp())
                draft.kind = result.type
            draft.note = result.clarification or ""
        except (ProviderError, UnsafeCloudInput):
            pass
    if NEXT.search(body):
        draft.due = await next_lesson(db, user["group_id"], draft.subject)
        if draft.due is None:
            draft.note = "Следующая пара пока отсутствует. Укажите срок вручную."
    if re.search(r"\bконтрольн", body, re.I):
        draft.kind = "Контрольная"
    return draft


async def next_lesson(db, group, subject):
    if not subject:
        return None
    row = await db.one("SELECT starts FROM lessons WHERE group_id=? AND subject=? COLLATE NOCASE "
                       "AND starts>? AND status!='cancelled' ORDER BY starts LIMIT 1", (group, subject, utc_now()))
    return row["starts"] if row else None
