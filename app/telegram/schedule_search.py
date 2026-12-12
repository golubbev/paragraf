from datetime import datetime
from zoneinfo import ZoneInfo

from app.core.db import utc_now
from app.schedule.present import lesson_text_parts, short_name
from app.schedule.search import find_lessons
from app.telegram.ui import Screen


PAGE_SIZE = 6
SEARCH_DAYS = 30


def prompt(state):
    state["mode"] = "lesson_search"
    state.pop("lesson_search_query", None)
    return Screen("🔎 Найти пару\nНапишите название предмета или сокращение, например «инф» или «ТГП». "
                  "Для поиска по преподавателю добавьте фамилию через запятую.",
                  back="week", plain_text=True)


async def results(db, user, state, query, page=0):
    query = " ".join(query.split())
    stamp = utc_now()
    lessons = await find_lessons(db, query, stamp, stamp + SEARCH_DAYS * 86400)
    state["mode"] = "lesson_search"
    state["lesson_search_query"] = query
    title = f"🔎 Найти пару · {query}"
    if not lessons:
        return Screen(f"{title}\n\nВ загруженных расписаниях на ближайшие {SEARCH_DAYS} дней совпадений нет.",
                      [[("Новый поиск", "lesson_search")]], back="week", plain_text=True,
                      reopen_target="lesson_search_page.0")

    page = max(0, min(page, (len(lessons) - 1) // PAGE_SIZE))
    start = page * PAGE_SIZE
    tz = ZoneInfo(user["timezone"])
    lines = []
    for lesson in lessons[start:start + PAGE_SIZE]:
        day = datetime.fromtimestamp(lesson["starts"], tz)
        heading, room = lesson_text_parts(lesson | {"teacher": ""}, tz)
        teacher = lesson["teacher"] or "Преподаватель не указан"
        detail = f"{short_name(lesson['group_name'])} · {room or 'Аудитория не указана'} · {teacher}"
        lines.append(f"{day:%d.%m} · {heading}\n{detail}")

    arrows = []
    if page:
        arrows.append(("‹ Предыдущие", f"lesson_search_page.{page - 1}"))
    if start + PAGE_SIZE < len(lessons):
        arrows.append(("Следующие ›", f"lesson_search_page.{page + 1}"))
    buttons = [arrows] if arrows else []
    buttons.append([("Новый поиск", "lesson_search")])
    total = f"Найдено пар: {len(lessons)}"
    if arrows:
        total += f" · {start + 1}–{min(start + PAGE_SIZE, len(lessons))}"
    return Screen("\n\n".join([f"{title}\n{total}", *lines]), buttons, back="week", plain_text=True,
                  lesson_format=True, reopen_target=f"lesson_search_page.{page}")
