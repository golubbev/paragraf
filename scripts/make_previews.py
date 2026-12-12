"""Render preview cards and animations into previews/schedule."""
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from app.render.cards import media_extension
from app.render.schedule_card import render_timetable

TZ = ZoneInfo("Europe/Moscow")
DAY = datetime(2026, 12, 7).date()  # Monday


def mk(number, sh, sm, eh, em, subject, teacher="", room="", kind="", status="normal"):
    s = int(datetime.combine(DAY, time(sh, sm), TZ).timestamp())
    e = int(datetime.combine(DAY, time(eh, em), TZ).timestamp())
    return {"number": number, "starts": s, "ends": e, "subject": subject, "teacher": teacher,
            "room": room, "kind": kind, "status": status}


BASE = [
    mk(1, 8, 30, 10, 0, "Теория государства и права", "Смирнов А. В.", "214", "Лекция"),
    mk(2, 10, 10, 11, 40, "Математика", "Иванова Е. С.", "105", "Практика"),
    mk(3, 12, 10, 13, 40, "Информатика", "Петров Д. И.", "310", "Лабораторная"),
    mk(4, 14, 0, 15, 30, "Физическая культура", "Орлов К. Н.", "Спортзал", "Практика"),
    mk(5, 15, 40, 17, 10, "История государства и права", "Фёдорова М. А.", "208", "Лекция"),
    mk(6, 17, 20, 18, 50, "Английский язык", "Козлова Н. П.", "402", "Семинар"),
]

OUT = Path(__file__).resolve().parent.parent / "previews" / "schedule"
OUT.mkdir(parents=True, exist_ok=True)

def save(name, lessons, now=None, group="ПД26-4", label="Пн, 7 декабря"):
    data = render_timetable(group, label, lessons, tz_name="Europe/Moscow", now=now)
    filename = f"{name}.{media_extension(data)}"
    (OUT / filename).write_bytes(data)
    print(f"  {filename}  ({len(data)} bytes)")

now = lambda h, m: datetime(2026, 12, 7, h, m, tzinfo=TZ)

print("Generating preview images...")
save("one_pair", [BASE[0]], now=now(9, 0))
save("two_pairs", BASE[:2], now=now(11, 0))
save("four_pairs", BASE[:4], now=now(15, 0))
save("six_pairs", BASE, now=now(16, 0))
save("eight_pairs", BASE + [
    mk(7, 19, 0, 20, 30, "Правоведение", "Васильева Т. Р.", "112", "Семинар"),
    mk(8, 20, 40, 22, 10, "Философия", "Денисов С. М.", "5", "Лекция"),
], now=now(20, 0))
# Very long subject name
long_subj = mk(1, 8, 30, 10, 0, "Теория государства и права и правотворчества в современных условиях Российской Федерации", "Смирнов А. В.", "214", "Лекция")
save("long_subject", [long_subj], now=now(9, 0))
# Very long teacher surname
long_teacher = mk(1, 8, 30, 10, 0, "Математика", "Абрамовский-Кузнецовский-Владимировский В. В.", "105", "Практика")
save("long_teacher", [long_teacher], now=now(9, 0))
# Missing teacher
no_teacher = mk(1, 8, 30, 10, 0, "Математика", "", "105", "Практика")
save("no_teacher", [no_teacher], now=now(9, 0))
# Missing room
no_room = mk(1, 8, 30, 10, 0, "Математика", "Иванова Е. С.", "", "Практика")
save("no_room", [no_room], now=now(9, 0))
# Cancelled pair
cancelled = [mk(1, 8, 30, 10, 0, "Математика", "Иванова Е. С.", "105", "Практика", "cancelled")]
save("cancelled", cancelled, now=now(9, 0))
# Current pair (lesson 2 in progress)
save("current", BASE, now=now(10, 50))
# Break (between lesson 1 end 10:00 and lesson 2 start 10:10)
save("break", BASE, now=now(10, 5))
# Finished day (all lessons completed)
save("finished", BASE, now=now(19, 0))
# Day without lessons
save("empty", [], now=now(10, 0))
# Replaced pair
replaced = [mk(1, 8, 30, 10, 0, "Математика (семинар)", "Иванова Е. С.", "105", "", "replaced")]
save("replaced", replaced, now=now(9, 0))
# Mixed types
mixed = [
    mk(1, 8, 30, 10, 0, "Теория государства и права", "Смирнов А. В.", "214", "Лекция"),
    mk(2, 10, 10, 11, 40, "Математический анализ", "Иванова Е. С.", "105", "Практика"),
    mk(3, 12, 10, 13, 40, "Информатика", "", "310", "Лабораторная"),
    mk(4, 14, 0, 15, 30, "Физическая культура", "Орлов К. Н.", "", "Практика"),
    mk(5, 15, 40, 17, 10, "История права", "Фёдорова М. А.", "208", "Лекция"),
]
save("mixed", mixed, now=now(15, 0))

print("Done. Previews in", OUT)
