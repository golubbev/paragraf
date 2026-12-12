from dataclasses import dataclass
import re
from datetime import datetime, timedelta

from app.core.db import encode, utc_now
from app.study.files import Fragment


@dataclass(frozen=True)
class Review:
    repetitions: int
    interval: int
    ease: float


def sm2(repetitions, interval, ease, rating):
    if not 0 <= rating <= 5:
        raise ValueError("Оценка должна быть от 0 до 5")
    new_ease = max(1.3, ease + 0.1 - (5 - rating) * (0.08 + (5 - rating) * 0.02))
    if rating < 3:
        return Review(0, 1, new_ease)
    days = (1, 6)[repetitions] if repetitions < 2 else max(1, round(interval * ease))
    return Review(repetitions + 1, days, new_ease)


async def rate_card(db, user, card, rating):
    async with db.transaction() as conn:
        row = (await conn.exec_driver_sql(
            "SELECT * FROM cards WHERE id=? AND user_id=? AND due<=?", (card, user, utc_now()))).mappings().first()
        if not row:
            return False
        result = sm2(row["repetitions"], row["interval_days"], row["ease"], rating)
        await conn.exec_driver_sql("UPDATE cards SET repetitions=?,interval_days=?,ease=?,due=? WHERE id=?",
                                   (result.repetitions, result.interval, result.ease,
                                    utc_now() + result.interval * 86400, card))
        await conn.exec_driver_sql("INSERT INTO card_reviews(card_id,stamp,rating) VALUES(?,?,?)",
                                   (card, utc_now(), rating))
        return True


def chunks(fragments):
    count = 0
    for fragment in fragments:
        body = " ".join(fragment.body.split())
        start = 0
        while start < len(body):
            end = min(start + 1100, len(body))
            if end < len(body):
                possible = body.rfind(" ", start + 650, end)
                if possible > start:
                    end = possible
            result = body[start:end].strip()
            if result:
                yield Fragment(fragment.location[:120], result)
                count += 1
            if count > 900:
                raise ValueError("Слишком много текста. Загрузите материал несколькими файлами")
            if end == len(body):
                break
            start = end - 80


async def save_material(db, user_id, group_id, subject, title, raw, *, file_id=None):
    fragments = list(chunks(raw))
    if not fragments:
        raise ValueError("В материале нет читаемого текста")
    async with db.transaction() as conn:
        result = await conn.exec_driver_sql("INSERT INTO materials(user_id,group_id,subject,title,file_id) VALUES(?,?,?,?,?)",
                                           (user_id, group_id, subject[:100], title[:160], file_id))
        material_id = result.lastrowid
        for item in fragments:
            result = await conn.exec_driver_sql(
                "INSERT INTO material_chunks(material_id,location,body) VALUES(?,?,?)", (material_id, item.location, item.body))
            await conn.exec_driver_sql("INSERT INTO material_fts(rowid,body,subject) VALUES(?,?,?)",
                                       (result.lastrowid, item.body, subject[:100]))
    return len(fragments)


async def search(db, user_id, group_id, query, limit=8):
    words = list(dict.fromkeys(re.findall(r"[^\W_]{2,}", query.casefold())))[:18]
    if not words:
        return []
    expression = " OR ".join(f'"{word}"*' for word in words)
    return await db.rows(
        "SELECT m.id AS material_id,m.title,m.subject,c.location,c.body FROM material_fts "
        "JOIN material_chunks c ON c.id=material_fts.rowid JOIN materials m ON m.id=c.material_id "
        "WHERE material_fts MATCH ? AND (m.user_id=? OR m.group_id=?) ORDER BY bm25(material_fts,1.0,2.0) LIMIT ?",
        (expression, user_id, group_id, limit))


async def progress(db, user_id, since=0):
    quizzes = await db.one("SELECT count(*) AS quizzes,coalesce(sum(correct),0) AS correct,coalesce(sum(total),0) AS total "
                           "FROM quiz_attempts WHERE user_id=? AND stamp>=?", (user_id, since))
    reviews = await db.one("SELECT count(*) AS reviews FROM card_reviews r JOIN cards c ON c.id=r.card_id "
                           "WHERE c.user_id=? AND r.stamp>=?", (user_id, since))
    return f"Тестов: {quizzes['quizzes']}\nПравильных ответов: {quizzes['correct']} из {quizzes['total']}\nПовторений: {reviews['reviews']}"


async def priorities(db, user, now):
    from app.homework.service import VISIBLE
    stamp = int(now.timestamp())
    week_end = int((now + timedelta(days=7)).timestamp())
    homework = await db.rows(
        f"SELECT subject,body,kind FROM ({VISIBLE}) WHERE status!='done' AND due BETWEEN :start AND :end "
        "ORDER BY due LIMIT 3", {"uid": user["id"], "start": stamp, "end": week_end})
    events = await db.rows("SELECT title FROM events WHERE group_id=? AND starts BETWEEN ? AND ? ORDER BY starts LIMIT 2",
                           (user["group_id"], stamp, week_end))
    weak = await db.one(
        "SELECT c.subject FROM cards c INNER JOIN card_reviews r ON r.card_id=c.id WHERE c.user_id=? AND rating<3 "
        "AND r.stamp>=? GROUP BY c.subject ORDER BY count(*) DESC LIMIT 1", (user["id"], stamp - 7 * 86400))
    items = [f"{row['kind']} по теме «{row['subject']}»: {row['body'][:60]}" for row in homework]
    items.extend(f"Подготовить: {row['title']}" for row in events)
    if weak:
        items.append(f"Повторить сложную тему «{weak['subject']}»")
    return items[:3]


async def delete_user(db, uid):
    async with db.transaction() as conn:
        await conn.exec_driver_sql(
            "DELETE FROM material_fts WHERE rowid IN (SELECT c.id FROM material_chunks c JOIN materials m "
            "ON m.id=c.material_id WHERE m.user_id=?)", (uid,))
        await conn.exec_driver_sql("DELETE FROM ai_cache WHERE scope=?", (f"user:{uid}",))
        await conn.exec_driver_sql("DELETE FROM ai_usage WHERE scope=?", (f"user:{uid}",))
        await conn.exec_driver_sql("DELETE FROM users WHERE id=?", (uid,))
        await conn.exec_driver_sql("DELETE FROM render_cache WHERE key LIKE ?", (f"{uid}:%",))


async def export_user(db, uid):
    async with db.engine.connect() as conn:
        queries = {
            "profile": "SELECT * FROM users WHERE id=?",
            "homework": "SELECT * FROM homework WHERE user_id=?",
            "materials": "SELECT m.title,m.subject,c.location,c.body FROM materials m JOIN material_chunks c "
                         "ON c.material_id=m.id WHERE m.user_id=?",
            "cards": "SELECT * FROM cards WHERE user_id=?",
            "card_reviews": "SELECT r.* FROM card_reviews r JOIN cards c ON c.id=r.card_id WHERE c.user_id=?",
            "quizzes": "SELECT * FROM quizzes WHERE user_id=?",
            "quiz_attempts": "SELECT * FROM quiz_attempts WHERE user_id=?",
            "feedback": "SELECT * FROM feedback WHERE user_id=?",
            "exam_tickets": "SELECT * FROM exam_tickets WHERE user_id=?",
        }
        result = {}
        for label, query in queries.items():
            result[label] = [dict(row) for row in (await conn.exec_driver_sql(query, (uid,))).mappings()]
        return encode(result).encode()


def exam_plan(tickets, date_, now: datetime, weak=()):
    remaining = max(0, (date_ - now.date()).days)
    slots = min(max(1, remaining), max(1, len(tickets)))
    ordered = sorted(tickets, key=lambda ticket: (ticket["subject"] not in weak, ticket["title"]))
    result = []
    for index in range(slots):
        batch = ordered[index * len(ordered) // slots:(index + 1) * len(ordered) // slots]
        day = now.date() + timedelta(days=index)
        result.append(f"{day:%d.%m} — " + ", ".join(ticket["title"] for ticket in batch))
    return result
