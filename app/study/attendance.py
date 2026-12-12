"""Модуль учёта посещаемости (Старостат).

Отметки «Н» за день:
- белая n — неуважительный пропуск → в «Неуваж» и «Всего».
- серая n — уважительный пропуск (приказ/справка) → в «Уваж» и «Всего».
- жёлтая Н — приказ/справка в ожидании → временно в «Уваж» и «Всего»,
  позже переводятся в серую или белую с пересчётом.

1 пропущенная пара = 2 часа. Максимум 4 пары в день = 8 часов.
"""

from __future__ import annotations

from datetime import date
import json
import re

from app.core.db import utc_now

STATUS_WHITE = "white"   # неуваж
STATUS_GRAY = "gray"     # уваж
STATUS_YELLOW = "yellow" # приказ в ожидании

STATUS_LABELS = {
    STATUS_WHITE: "Неуваж",
    STATUS_GRAY: "Уваж",
    STATUS_YELLOW: "Приказ в ожидании",
}

PAIRS_HOURS = {1: 2, 2: 4, 3: 6, 4: 8}


def alphabet_key(value):
    return value.casefold().replace("ё", "е\uffff")


NAME = re.compile(r"[А-Яа-яЁёA-Za-z]+(?:[-’'][А-Яа-яЁёA-Za-z]+)*")
USERNAME = re.compile(r"@[a-zA-Z0-9_]{5,32}")
TELEGRAM_ID = re.compile(r"[1-9][0-9]{0,15}")
KNOWN_ACCOUNTS = (
    "SELECT group_id,username,id AS uid FROM users WHERE group_id IS NOT NULL AND username IS NOT NULL "
    "UNION SELECT g.group_id,c.username,c.user_id FROM chat_usernames c JOIN chats g USING(chat_id) "
    "WHERE g.group_id IS NOT NULL AND g.active=1 AND g.bot_admin=1"
)


def valid_fio(name):
    words = name.split()
    return 2 <= len(words) <= 5 and len(name) <= 90 and all(NAME.fullmatch(word) for word in words)


async def list_students(db, group_id, *, export=False, detailed=False, removed=False):
    group = await db.one("SELECT roster_mode,elder_id,elder_name FROM groups WHERE id=?", (group_id,))
    if not group:
        return []
    by_username = group["roster_mode"] == "username"
    users = await db.rows("SELECT id,role,settings,username FROM users WHERE group_id=? AND role IN ('student','elder')",
                          (group_id,))
    user_settings = {user["id"]: json.loads(user["settings"]) for user in users}
    elder_id = group["elder_id"]
    elder_fio = group["elder_name"] or ""
    if elder_fio and elder_id is None:
        elders = [user["id"] for user in users
                  if user["role"] == "elder" or user_settings[user["id"]].get("leader_for") == group_id]
        if len(elders) == 1:
            elder_id = elders[0]
    if elder_id is None or not valid_fio(elder_fio):
        elder_fio = ""
    roster = await db.rows("SELECT -id AS id,name,username,telegram_id,username_manual "
                           "FROM attendance_roster WHERE group_id=?", (group_id,))
    excluded = {entry["student_id"] for entry in await db.rows(
        "SELECT student_id FROM attendance_roster_exclusions WHERE group_id=?", (group_id,))}
    excluded_aliases = {row["username"] for row in roster if row["id"] in excluded
                        and row["username"] and row["telegram_id"] is None}
    excluded_usernames = {user["username"] for user in users if user["id"] in excluded and user["username"]}
    result = []
    usernames = {user["id"]: user["username"] for user in users}
    linked = {row["telegram_id"] for row in roster}
    for row in roster:
        if row["id"] not in excluded and row["telegram_id"] is None and row["username"] in excluded_usernames:
            continue
        if (row["id"] in excluded or row["telegram_id"] in excluded) != removed:
            continue
        fio = row["name"] if valid_fio(row["name"]) else ""
        if not fio and row["telegram_id"] == elder_id:
            fio = elder_fio
        known_username = usernames.get(row["telegram_id"])
        username = row["username"] if row["username_manual"] else known_username or row["username"]
        profile_username = username
        if row["username_manual"] and row["telegram_id"] and username != known_username:
            profile_username = None
        alias = "@" + username if username else ""
        label = (alias or fio) if by_username else (fio or alias)
        result.append(dict(row, name=label or row["name"], fio=fio, alias=alias, profile_username=profile_username))
    for user in users:
        if user["id"] in linked:
            continue
        if (user["id"] in excluded) != removed or user["username"] in excluded_aliases:
            continue
        name = user_settings[user["id"]].get("name") or ""
        fio = name if valid_fio(name) else ""
        if not fio and user["id"] == elder_id:
            fio = elder_fio
        alias = "@" + user["username"] if user["username"] else ""
        label = (alias or fio or name) if by_username else (fio or name or alias)
        result.append(dict(id=user["id"], name=label or f"Участник {user['id']}", fio=fio,
                           username=user["username"], alias=alias, telegram_id=user["id"],
                           profile_username=user["username"]))
    if export:
        result = [dict(row, name=row["fio"]) for row in result if row["fio"]]
    ordered = sorted(result, key=lambda row: alphabet_key(row["name"].lstrip("@")))
    return ordered if detailed else [{"id": row["id"], "name": row["name"]} for row in ordered]


async def add_names(db, group_id, text):
    names = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    if not names or any(len(name) > 90 for name in names):
        raise ValueError("Введите имена по одному на строке, до 90 символов каждое.")
    known = {student["name"].casefold() for student in await list_students(db, group_id)}
    async with db.transaction() as conn:
        for name in names:
            if name.casefold() not in known:
                await conn.exec_driver_sql(
                    "INSERT INTO attendance_roster(group_id,name,name_key) VALUES(?,?,?) "
                    "ON CONFLICT(group_id,name_key) DO NOTHING", (group_id, name, name.casefold()))


async def _resolve_username(conn, group_id, username):
    rows = await conn.exec_driver_sql(
        f"SELECT uid FROM ({KNOWN_ACCOUNTS}) WHERE group_id=? AND username=?", (group_id, username))
    ids = rows.scalars().all()
    if len(ids) > 1:
        raise ValueError("Для этого @username найдены разные аккаунты. Попросите участника открыть бота или написать /checkin.")
    return next(iter(ids), None)


async def bind_pending_usernames(db):
    if not await db.one("SELECT 1 FROM attendance_roster WHERE username IS NOT NULL AND telegram_id IS NULL LIMIT 1"):
        return
    async with db.transaction() as conn:
        rows = await conn.exec_driver_sql(
            f"WITH accounts AS ({KNOWN_ACCOUNTS}), candidates AS ("
            "SELECT r.group_id,r.id,min(a.uid) AS uid FROM attendance_roster r JOIN accounts a "
            "ON a.group_id=r.group_id AND a.username=r.username WHERE r.telegram_id IS NULL "
            "GROUP BY r.id HAVING count(*)=1) "
            "SELECT c.* FROM candidates c WHERE "
            "(SELECT count(*) FROM candidates d WHERE d.group_id=c.group_id AND d.uid=c.uid)=1 "
            "AND NOT EXISTS (SELECT 1 FROM attendance_roster r WHERE r.group_id=c.group_id AND r.telegram_id=c.uid) "
            "AND NOT EXISTS (SELECT 1 FROM attendance_roster_exclusions e WHERE e.group_id=c.group_id "
            "AND e.student_id IN (-c.id,c.uid))")
        for row in rows.mappings():
            await conn.exec_driver_sql("UPDATE attendance_roster SET telegram_id=? WHERE group_id=? AND id=?",
                                       (row["uid"], row["group_id"], row["id"]))
            await _move_attendance(conn, row["group_id"], row["uid"], -row["id"])


async def link_student(db, group_id, contact, fio="", *, observed_id=None):
    username = contact[1:].lower() if USERNAME.fullmatch(contact) else None
    telegram_id = int(contact) if TELEGRAM_ID.fullmatch(contact) else None
    if not (username or telegram_id and fio) or fio and not valid_fio(fio):
        raise ValueError("Введите @username или Telegram ID и ФИО.")
    if username and fio and observed_id is None:
        selected = await db.one(
            "SELECT r.id FROM attendance_roster r WHERE r.group_id=? AND r.name_key=? AND NOT EXISTS ("
            "SELECT 1 FROM attendance_roster_exclusions e WHERE e.group_id=r.group_id "
            "AND e.student_id IN (-r.id,r.telegram_id))", (group_id, " ".join(fio.split()).casefold()))
        if selected:
            await set_student_username(db, group_id, -selected["id"], contact)
            return True
    async with db.transaction() as conn:
        if observed_id is not None:
            uid = observed_id
        elif username:
            uid = await _resolve_username(conn, group_id, username)
        else:
            uid = (await conn.exec_driver_sql(
                "SELECT id FROM users WHERE group_id=? AND id=?", (group_id, telegram_id))).scalar()
        if telegram_id and not uid:
            raise ValueError("Участник с этим Telegram ID должен сначала открыть бота и выбрать вашу группу.")
        old = (await conn.exec_driver_sql(
            "SELECT id,name,telegram_id FROM attendance_roster WHERE group_id=? AND (username=? OR telegram_id=? OR name_key=?) "
            "ORDER BY (username=?) DESC, (telegram_id=?) DESC LIMIT 1",
            (group_id, username, uid, fio.casefold() if fio else contact.casefold(), username, uid))).mappings().first()
        if observed_id and (await conn.exec_driver_sql(
            "SELECT 1 FROM attendance_roster_exclusions WHERE group_id=? AND student_id IN (?,?)",
            (group_id, uid, -old["id"] if old else None))).first():
            return False
        if old:
            if old["telegram_id"] and uid and old["telegram_id"] != uid:
                raise ValueError("Этот username уже был закреплён за другим участником.")
            if uid and (await conn.exec_driver_sql(
                "SELECT 1 FROM attendance_roster WHERE group_id=? AND telegram_id=? AND id!=?",
                (group_id, uid, old["id"]))).first():
                raise ValueError("Этот аккаунт уже привязан к другой строке списка.")
            if fio and (await conn.exec_driver_sql(
                "SELECT 1 FROM attendance_roster WHERE group_id=? AND name_key=? AND id!=?",
                (group_id, fio.casefold(), old["id"]))).first():
                raise ValueError("ФИО уже есть в другой строке списка.")
            name = fio or old["name"]
            roster_id = old["id"]
            await conn.exec_driver_sql(
                "UPDATE attendance_roster SET username=CASE WHEN username_manual AND ? THEN username "
                "ELSE coalesce(?,username) END,telegram_id=coalesce(telegram_id,?),"
                "name=?,name_key=? WHERE id=?",
                (observed_id is not None, username, uid, name, name.casefold(), roster_id))
        else:
            name = fio or contact
            added = await conn.exec_driver_sql(
                "INSERT INTO attendance_roster(group_id,name,name_key,username,telegram_id) VALUES(?,?,?,?,?)",
                (group_id, name, name.casefold(), username, uid))
            roster_id = added.lastrowid
        if uid:
            await _move_attendance(conn, group_id, uid, -roster_id)
        if observed_id is None:
            await conn.exec_driver_sql(
                "DELETE FROM attendance_roster_exclusions WHERE group_id=? AND student_id IN (?,?)",
                (group_id, -roster_id, uid))
    return True


async def set_student_username(db, group_id, student_id, contact, fio=""):
    handle = "@" + contact.strip().removeprefix("@")
    if not USERNAME.fullmatch(handle):
        raise ValueError("Введите @username. Например, @student123.")
    username = handle[1:].lower()
    async with db.transaction() as conn:
        if student_id > 0 and not (await conn.exec_driver_sql(
            "SELECT 1 FROM users WHERE group_id=? AND id=? AND role IN ('student','elder')",
            (group_id, student_id))).first():
            raise ValueError("Студент отсутствует в списке группы.")
        selected = (await conn.exec_driver_sql(
            "SELECT id,name,username,telegram_id FROM attendance_roster WHERE group_id=? "
            "AND (id=? OR telegram_id=?)", (group_id, -student_id, student_id))).mappings().first()
        if student_id < 0 and not selected:
            raise ValueError("Студент отсутствует в списке группы.")
        uid = await _resolve_username(conn, group_id, username)
        matches = (await conn.exec_driver_sql(
            "SELECT id,name,username,telegram_id FROM attendance_roster WHERE group_id=? "
            "AND (username=? OR telegram_id=?) AND id IS NOT ?",
            (group_id, username, uid, selected["id"] if selected else None))).mappings().all()
        if len(matches) > 1:
            raise ValueError("Этот @username или аккаунт уже используется в другой строке ведомости.")
        duplicate = next(iter(matches), None)
        if duplicate:
            duplicate_uid = duplicate["telegram_id"]
            if duplicate_uid and uid != duplicate_uid:
                raise ValueError("Этот @username связан с другим аккаунтом в группе.")
            if selected and not USERNAME.fullmatch(duplicate["name"]):
                raise ValueError("Этот @username или аккаунт уже используется в другой строке ведомости.")

        blocked_ids = (student_id, uid, -selected["id"] if selected else None, -duplicate["id"] if duplicate else None)
        if (await conn.exec_driver_sql(
            "SELECT 1 FROM attendance_roster_exclusions WHERE group_id=? AND student_id IN (?,?,?,?)",
            (group_id, *blocked_ids))).first():
            raise ValueError("Сначала верните участника из списка удалённых.")

        target = selected or duplicate
        name = target["name"] if target and not USERNAME.fullmatch(target["name"]) else fio or "@" + username
        key = name.casefold()
        if (await conn.exec_driver_sql(
            "SELECT 1 FROM attendance_roster WHERE group_id=? AND name_key=? AND id IS NOT ?",
            (group_id, key, target["id"] if target else None))).first():
            raise ValueError("Такая запись уже есть в другой строке ведомости.")

        if selected and duplicate:
            await _move_attendance(conn, group_id, -duplicate["id"], -selected["id"])
            await conn.exec_driver_sql("DELETE FROM attendance_roster WHERE group_id=? AND id=?",
                                       (group_id, duplicate["id"]))
        if target:
            roster_id = target["id"]
            await conn.exec_driver_sql(
                "UPDATE attendance_roster SET name=?,name_key=?,username=?,username_manual=1,telegram_id=? "
                "WHERE group_id=? AND id=?", (name, key, username, uid, group_id, roster_id))
        else:
            added = await conn.exec_driver_sql(
                "INSERT INTO attendance_roster(group_id,name,name_key,username,username_manual,telegram_id) "
                "VALUES(?,?,?,?,1,?)", (group_id, name, key, username, uid))
            roster_id = added.lastrowid
        if student_id > 0 and student_id != uid:
            await _move_attendance(conn, group_id, student_id, -roster_id)
        if uid:
            await _move_attendance(conn, group_id, uid, -roster_id)
        return -roster_id


async def set_roster_excluded(db, group_id, student_id, *, excluded):
    async with db.transaction() as conn:
        if not excluded:
            await conn.exec_driver_sql(
                "DELETE FROM attendance_roster_exclusions WHERE group_id=? AND (student_id=? OR student_id=("
                "SELECT telegram_id FROM attendance_roster WHERE group_id=? AND id=?))",
                (group_id, student_id, group_id, -student_id))
            return
        if student_id < 0:
            member = await conn.exec_driver_sql(
                "SELECT 1 FROM attendance_roster WHERE group_id=? AND id=?", (group_id, -student_id))
        else:
            member = await conn.exec_driver_sql(
                "SELECT 1 FROM users WHERE group_id=? AND id=? AND role IN ('student','elder')",
                (group_id, student_id))
        if not member.first():
            raise ValueError("Студент отсутствует в списке группы.")
        await conn.exec_driver_sql(
            "INSERT INTO attendance_roster_exclusions(group_id,student_id) VALUES(?,?) ON CONFLICT DO NOTHING",
            (group_id, student_id))


async def _move_attendance(conn, group_id, uid, roster_student_id):
    await conn.exec_driver_sql(
        "INSERT INTO attendance(group_id,student_id,day,month,year,pairs,status,hours,updated_at) "
        "SELECT group_id,?,day,month,year,pairs,status,hours,updated_at FROM attendance "
        "WHERE group_id=? AND student_id=? ON CONFLICT(group_id,student_id,year,month,day) DO UPDATE SET "
        "pairs=excluded.pairs,status=excluded.status,hours=excluded.hours,updated_at=excluded.updated_at "
        "WHERE excluded.updated_at>attendance.updated_at", (roster_student_id, group_id, uid))
    await conn.exec_driver_sql("DELETE FROM attendance WHERE group_id=? AND student_id=?", (group_id, uid))


async def rename_student(db, group_id, student_id, fio):
    fio = " ".join(fio.split())
    if not valid_fio(fio):
        raise ValueError("Введите фамилию и имя, при наличии — отчество.")
    key = fio.casefold()
    async with db.transaction() as conn:
        if student_id < 0:
            row = await conn.exec_driver_sql("SELECT id FROM attendance_roster WHERE id=? AND group_id=?",
                                            (-student_id, group_id))
            roster_id = row.scalar()
            if roster_id is None:
                raise ValueError("Студент отсутствует в списке группы.")
        else:
            row = await conn.exec_driver_sql(
                "SELECT username FROM users WHERE id=? AND group_id=? AND role IN ('student','elder')",
                (student_id, group_id))
            user = row.mappings().first()
            if user is None:
                raise ValueError("Студент отсутствует в списке группы.")
            row = await conn.exec_driver_sql(
                "SELECT id FROM attendance_roster WHERE group_id=? AND "
                "(telegram_id=? OR (telegram_id IS NULL AND username=?)) ORDER BY telegram_id DESC LIMIT 1",
                (group_id, student_id, user["username"]))
            roster_id = row.scalar()
        duplicate = await conn.exec_driver_sql(
            "SELECT 1 FROM attendance_roster WHERE group_id=? AND name_key=? AND id IS NOT ?",
            (group_id, key, roster_id))
        if duplicate.first():
            raise ValueError("Это ФИО уже есть в другой строке ведомости.")
        if roster_id is None:
            row = await conn.exec_driver_sql(
                "INSERT INTO attendance_roster(group_id,name,name_key,telegram_id) VALUES(?,?,?,?)",
                (group_id, fio, key, student_id))
            roster_id = row.lastrowid
        else:
            await conn.exec_driver_sql(
                "UPDATE attendance_roster SET name=?,name_key=?,telegram_id=coalesce(telegram_id,?) "
                "WHERE group_id=? AND id=?",
                (fio, key, student_id if student_id > 0 else None, group_id, roster_id))
        if student_id > 0:
            await _move_attendance(conn, group_id, student_id, -roster_id)
        return -roster_id


async def get_attendance(db, group_id, student_id, year, month, day):
    return await db.one(
        "SELECT * FROM attendance WHERE group_id=? AND student_id=? AND year=? AND month=? AND day=?",
        (group_id, student_id, year, month, day))


async def set_attendance(db, group_id, student_id, year, month, day, pairs, status):
    date(year, month, day)
    if pairs not in PAIRS_HOURS or status not in STATUS_LABELS:
        raise ValueError("Проверьте количество пар и причину пропуска.")
    if student_id not in {s["id"] for s in await list_students(db, group_id)}:
        raise ValueError("Студент отсутствует в списке группы.")
    await db.write(
        "INSERT INTO attendance(group_id,student_id,day,month,year,pairs,status,hours,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(group_id,student_id,year,month,day) DO UPDATE SET "
        "pairs=excluded.pairs,status=excluded.status,hours=excluded.hours,updated_at=excluded.updated_at",
        (group_id, student_id, day, month, year, pairs, status, PAIRS_HOURS[pairs], utc_now()))


async def remove_attendance(db, group_id, student_id, year, month, day):
    async with db.transaction() as conn:
        result = await conn.exec_driver_sql(
            "DELETE FROM attendance WHERE group_id=? AND student_id=? AND year=? AND month=? AND day=?",
            (group_id, student_id, year, month, day))
        return result.rowcount > 0


async def get_month_attendance(db, group_id, year, month, student_id=None):
    """Все отметки группы за месяц."""
    return await db.rows(
        "SELECT * FROM attendance WHERE group_id=? AND year=? AND month=? AND (? IS NULL OR student_id=?) ORDER BY student_id, day",
        (group_id, year, month, student_id, student_id))


async def compute_student_hours(db, group_id, student_id, year, month):
    """Итоговые часы студента за месяц: Всего = Уваж + Неуваж."""
    rows = await db.rows(
        "SELECT status, hours FROM attendance WHERE group_id=? AND student_id=? AND year=? AND month=?",
        (group_id, student_id, year, month))
    total = unexcused = excused = 0
    for row in rows:
        total += row["hours"]
        if row["status"] == STATUS_WHITE:
            unexcused += row["hours"]
        elif row["status"] in (STATUS_GRAY, STATUS_YELLOW):
            excused += row["hours"]
    return {"total": total, "excused": excused, "unexcused": unexcused}


async def compute_group_totals(db, group_id, year, month):
    """Итоги по всей группе за месяц."""
    rows = await db.rows(
        "SELECT student_id, status, hours FROM attendance WHERE group_id=? AND year=? AND month=?",
        (group_id, year, month))
    by_student = {}
    for row in rows:
        sid = row["student_id"]
        if sid not in by_student:
            by_student[sid] = {"total": 0, "excused": 0, "unexcused": 0}
        by_student[sid]["total"] += row["hours"]
        if row["status"] == STATUS_WHITE:
            by_student[sid]["unexcused"] += row["hours"]
        elif row["status"] in (STATUS_GRAY, STATUS_YELLOW):
            by_student[sid]["excused"] += row["hours"]
    return by_student
