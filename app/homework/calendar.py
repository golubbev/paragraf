from datetime import datetime, time
import hashlib
import re

from icalendar import Calendar
from bs4 import BeautifulSoup


def read_assignments(data, zone):
    calendar = Calendar.from_ical(data)
    assignments = {}
    for item in calendar.walk():
        if item.name not in {"VTODO", "VEVENT"}:
            continue
        category = " ".join(str(item.get(key, "")) for key in ("CATEGORIES", "X-MOODLE-EVENTTYPE", "X-MOODLE-MODULENAME")).lower()
        title = str(item.get("SUMMARY", "")).strip()
        assignment = re.search(r"assign|quiz|deadline|due|задани|срок\s+сдачи|контрольн", category + " " + title.lower())
        module_url = re.search(r"/mod/(?:assign|quiz)/", str(item.get("URL", "")), re.I)
        if item.name == "VEVENT" and not (assignment or module_url):
            continue
        if str(item.get("STATUS", "")).upper() in {"CANCELLED", "COMPLETED"} or not title:
            continue
        field = "DUE" if "DUE" in item else "DTSTART"
        if field not in item:
            continue
        if item.get("RRULE") or item.get("RECURRENCE-ID"):
            continue
        moment = item.decoded(field)
        if not isinstance(moment, datetime):
            moment = datetime.combine(moment, time(23, 59), zone)
        elif moment.tzinfo is None:
            moment = moment.replace(tzinfo=zone)
        stamp = int(moment.timestamp())
        subject = str(item.get("X-MOODLE-COURSENAME") or item.get("X-MOODLE-COURSE-NAME") or "").strip() or "ЭИОС"
        # Calendar bodies can contain markup and links with personal calendar tokens.
        desc = BeautifulSoup(str(item.get("DESCRIPTION", "")), "html.parser")
        for link in desc.find_all("a"):
            link.replace_with(link.get_text(" ", strip=True))
        details = re.sub(r"https?://\S+", "", desc.get_text(" ", strip=True))
        body = title + ("\n" + details if details and details != title else "")
        identity = str(item.get("UID", "")).strip() or f"{title}:{stamp}"
        key = "eios:" + hashlib.sha256(identity.encode()).hexdigest()
        assignments[key] = (subject[:100], body[:5000], stamp)
        if len(assignments) > 500:
            raise ValueError("Разделите календарь: за раз можно добавить до 500 заданий.")
    if not assignments:
        raise ValueError("В календаре нет заданий с указанным сроком.")
    return [(key, *row) for key, row in assignments.items()]


async def import_assignments(db, uid, assignments):
    async with db.transaction() as conn:
        result = await conn.exec_driver_sql(
            "INSERT INTO homework(user_id,subject,body,due,kind,draft_key) VALUES(?,?,?,?,'ЭИОС',?) "
            "ON CONFLICT(user_id,draft_key) DO UPDATE SET subject=excluded.subject,body=excluded.body,due=excluded.due "
            "WHERE homework.subject IS NOT excluded.subject OR homework.body IS NOT excluded.body "
            "OR homework.due IS NOT excluded.due",
            [(uid, subject, body, due, key) for key, subject, body, due in assignments])
        return result.rowcount
