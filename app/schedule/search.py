import re

from app.schedule.present import LESSON_TYPES, lesson_labels


STOP_WORDS = {"в", "во", "для", "и", "к", "на", "о", "об", "по", "с", "со"}
ALIASES = {
    "инфа": ("информатика",),
    "литра": ("литература",),
    "матан": ("математический", "анализ"),
    "физра": ("физическая", "культура"),
    "физкульт": ("физическая", "культура"),
}


def words(text):
    return tuple(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))


def matches(parts, query):
    return any(all(word.startswith(prefix) for word, prefix in zip(parts[index:index + len(query)], query))
               for index in range(len(parts) - len(query) + 1))


def subject_matches(subject, query):
    name = lesson_labels(subject)[0]
    parts = tuple(word for word in words(name) if word not in STOP_WORDS)
    if matches(parts, query):
        return True
    compact = "".join(query)
    if alternative := ALIASES.get(compact):
        if matches(parts, alternative):
            return True
    # Lesson-type suffixes in brackets aren't part of the subject abbreviation.
    if parts and name.endswith(")") and parts[-1] in LESSON_TYPES:
        parts = parts[:-1]
    return compact == "".join(parts) or len(parts) > 1 and compact == "".join(word[0] for word in parts)


async def find_lessons(db, query, start, end):
    subject, separator, teacher = query.partition(",")
    terms = words(subject)
    topic = ("".join(terms),) if terms and all(len(word) == 1 for word in terms) else tuple(
        word for word in terms if word not in STOP_WORDS)
    surname = words(teacher)
    if len(query) > 120 or len("".join(topic)) < 2:
        raise ValueError("Введите название предмета или сокращение из двух и более букв, например «инф» или «ТГП».")
    if separator and not surname:
        raise ValueError("После запятой укажите фамилию преподавателя.")

    candidates = await db.rows(
        "SELECT l.starts,l.ends,l.number,l.subject,l.teacher,l.room,l.status,g.name AS group_name "
        "FROM groups g CROSS JOIN lessons l WHERE l.group_id=g.id AND l.starts>=? AND l.starts<? "
        "AND l.status!='cancelled' ORDER BY l.starts,g.name,l.number", (start, end))
    subjects = {name: subject_matches(name, topic) for name in {row["subject"] for row in candidates}}
    return [row for row in candidates if subjects[row["subject"]]
            and (not surname or matches(words(row["teacher"]), surname))]
