"""Group chats bound to a schedule group."""

import json

from app.core.db import encode, utc_now


DELETE_DEFAULTS = {
    "confirm": 15,
    "error": 60,
    "menu": 300,
    "reply": 300,
}


async def ensure_group(db, name):
    async with db.transaction() as conn:
        current = (await conn.exec_driver_sql("SELECT id,name FROM groups")).mappings()
        row = next((item for item in current if item["name"].casefold() == name.casefold()), None)
        if row:
            return row["id"]
        result = await conn.exec_driver_sql("INSERT INTO groups(name) VALUES(?)", (name,))
        return result.lastrowid


async def find_group(db, name):
    if not name or len(name) > 60:
        return None
    rows = await db.rows("SELECT id,name FROM groups")
    return next((row for row in rows if row["name"].casefold() == name.casefold()), None)


async def upsert_chat(db, chat_id, title):
    await db.write(
        "INSERT INTO chats(chat_id,title,added_at,active) VALUES(?,?,?,1) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,active=1", (chat_id, title or "", utc_now()))


async def get_chat(db, chat_id):
    return await db.one("SELECT * FROM chats WHERE chat_id=?", (chat_id,))


async def bind_chat(db, chat_id, group_id):
    await db.write("UPDATE chats SET group_id=?,active=1 WHERE chat_id=?", (group_id, chat_id))


async def deactivate_chat(db, chat_id):
    await db.write("UPDATE chats SET active=0,bot_admin=NULL,admin_wait_since=NULL,admin_reminded=0,"
                   "repin_due=NULL WHERE chat_id=?", (chat_id,))
    await db.write("DELETE FROM chat_usernames WHERE chat_id=?", (chat_id,))


async def set_chat_admin(db, chat_id, has_admin, stamp=None):
    stamp = utc_now() if stamp is None else stamp
    await db.write(
        "UPDATE chats SET bot_admin=?, admin_wait_since=CASE WHEN ? THEN NULL ELSE coalesce(admin_wait_since,?) END, "
        "admin_reminded=CASE WHEN ? THEN 0 ELSE admin_reminded END WHERE chat_id=?",
        (int(has_admin), has_admin, stamp, has_admin, chat_id))


async def remember_chat_user(db, chat_id, actor, *, present=True):
    if not actor or getattr(actor, "is_bot", False):
        return
    username = getattr(actor, "username", None)
    if not username or not present:
        await db.write("DELETE FROM chat_usernames WHERE chat_id=? AND user_id=?", (chat_id, actor.id))
        return
    await db.write("INSERT INTO chat_usernames(chat_id,user_id,username) SELECT chat_id,?,? FROM chats "
                   "WHERE chat_id=? AND active=1 AND bot_admin=1 ON CONFLICT(chat_id,user_id) DO UPDATE "
                   "SET username=excluded.username WHERE username!=excluded.username",
                   (actor.id, username.lower(), chat_id))


async def roster_contacts(db, group_id):
    return await db.rows("SELECT m.username,CASE WHEN count(DISTINCT m.user_id)=1 THEN min(m.user_id) END AS user_id "
                         "FROM chat_usernames m JOIN chats c USING(chat_id) "
                         "WHERE c.group_id=? AND c.active=1 AND c.bot_admin=1 GROUP BY m.username ORDER BY m.username",
                         (group_id,))


async def bound_chats(db, group_id):
    return await db.rows("SELECT * FROM chats WHERE group_id=? AND active=1", (group_id,))


async def enqueue_chat(db, chat_id, kind, text, key, due=None, expires=None, **extra):
    stamp = utc_now()
    due = stamp if due is None else due
    payload = encode({"kind": kind, "text": text, **extra})
    await db.write("INSERT OR IGNORE INTO chat_outbox(chat_id,due,expires,key,payload) VALUES(?,?,?,?,?)",
                   (chat_id, due, expires or due + 7200, key, payload))


async def notify_group(db, group_id, text, key, kind="schedule", ttl=7200, *, due=None, **extra):
    """Queue a message for every chat bound to the group."""
    stamp = utc_now() if due is None else due
    payload = encode({"kind": kind, "text": text, "group_id": group_id, **extra})
    prefix = key + ":"
    async with db.transaction() as conn:
        count = await conn.exec_driver_sql("SELECT count(*) FROM chat_outbox WHERE key GLOB ?", (prefix + "*",))
        existing = count.scalar_one()
        if existing:
            return existing
        result = await conn.exec_driver_sql(
            "INSERT INTO chat_outbox(chat_id,due,expires,key,payload) "
            "SELECT chat_id,?,?,? || chat_id,? FROM chats WHERE group_id=? AND active=1 AND chat_id<0 "
            "AND coalesce(bot_admin,1)=1",
            (stamp, stamp + ttl, prefix, payload, group_id))
        return result.rowcount


# ---- per-chat settings ----

_CHAT_SETTING_COLUMNS = {
    "format", "delete_confirm_sec", "delete_error_sec", "delete_menu_sec", "delete_reply_sec",
    "disabled_categories", "pinned_message_id", "last_render_hash",
    "previous_schedule_message_id", "schedule_needs_pin",
    "auto_repin", "repin_due", "last_repin",
}


async def get_chat_settings(db, chat_id):
    row = await db.one(
        "SELECT format, delete_confirm_sec, delete_error_sec, delete_menu_sec, delete_reply_sec, "
        "disabled_categories, pinned_message_id, last_render_hash, auto_repin FROM chats WHERE chat_id=?",
        (chat_id,))
    if not row:
        return None
    settings = dict(row)
    try:
        settings["disabled_categories"] = json.loads(settings["disabled_categories"] or "{}")
    except (ValueError, TypeError):
        settings["disabled_categories"] = {}
    for key, default in DELETE_DEFAULTS.items():
        col = f"delete_{key}_sec"
        if settings.get(col) in (None, ""):
            settings[col] = default
    if settings.get("format") not in {"image", "text"}:
        settings["format"] = "image"
    return settings


async def update_chat_setting(db, chat_id, **kwargs):
    if not kwargs:
        return
    pairs = []
    args = []
    for key, value in kwargs.items():
        if key not in _CHAT_SETTING_COLUMNS:
            continue
        if key == "disabled_categories":
            value = json.dumps(value, ensure_ascii=False)
        pairs.append(f"{key}=?")
        args.append(value)
    if not pairs:
        return
    args.append(chat_id)
    await db.write(
        f"UPDATE chats SET {', '.join(pairs)} WHERE chat_id=?", tuple(args))


async def set_pinned_message(db, chat_id, message_id):
    await db.write("UPDATE chats SET pinned_message_id=? WHERE chat_id=?", (message_id, chat_id))


# ---- persisted temporary-message deletion queue ----

async def enqueue_delete(db, chat_id, message_id, due, kind="temp"):
    await db.write(
        "INSERT INTO chat_delete_queue(chat_id,message_id,due,kind) VALUES(?,?,?,?)",
        (chat_id, message_id, due, kind))


async def due_deletions(db, stamp):
    return await db.rows(
        "SELECT id,chat_id,message_id FROM chat_delete_queue WHERE due<=? ORDER BY due,id",
        (stamp,))


async def ack_delete(db, row_id):
    await db.write("DELETE FROM chat_delete_queue WHERE id=?", (row_id,))


# ---- роли и староста ----

async def set_user_role(db, user_id, role):
    await db.write("UPDATE users SET role=? WHERE id=?", (role, user_id))


async def get_user_role(db, user_id):
    row = await db.one("SELECT role FROM users WHERE id=?", (user_id,))
    return row["role"] if row else "student"


async def set_elder(db, group_id, elder_id, elder_name, curator_name):
    await db.write(
        "UPDATE groups SET elder_id=?, elder_name=?, curator_name=? WHERE id=?",
        (elder_id, elder_name, curator_name, group_id))


async def get_elder(db, group_id):
    return await db.one(
        "SELECT elder_id, elder_name, curator_name FROM groups WHERE id=?", (group_id,))


async def is_elder_of(db, user_id, group_id):
    row = await db.one(
        "SELECT elder_id FROM groups WHERE id=? AND elder_id=?", (group_id, user_id))
    return bool(row)


async def change_deputy(db, group_id, elder_id, target_id, remove=False):
    async with db.transaction() as conn:
        owner = await conn.exec_driver_sql("SELECT 1 FROM groups WHERE id=? AND elder_id=?", (group_id, elder_id))
        if not owner.scalar():
            raise ValueError("Заместителей назначает староста этой группы.")
        if remove:
            await conn.exec_driver_sql("DELETE FROM elder_deputies WHERE group_id=? AND user_id=?", (group_id, target_id))
            return
        if target_id == elder_id:
            raise ValueError("Выберите другого участника группы.")
        member = await conn.exec_driver_sql("SELECT 1 FROM users u WHERE id=? AND group_id=? "
                                            "AND NOT EXISTS (SELECT 1 FROM user_bans WHERE user_id=u.id)",
                                            (target_id, group_id))
        if not member.scalar():
            raise ValueError("Этот участник ещё не вошёл в бота с вашей группой.")
        current = await conn.exec_driver_sql("SELECT user_id FROM elder_deputies WHERE group_id=?", (group_id,))
        deputies = current.scalars().all()
        if target_id in deputies:
            return
        if len(deputies) >= 2:
            raise ValueError("Можно назначить двух заместителей. Сначала снимите одну из ролей.")
        await conn.exec_driver_sql("INSERT INTO elder_deputies VALUES(?,?,?)", (group_id, target_id, elder_id))


async def admins_with_stats(db):
    """Возвращает статистику для админа: пользователи, роли, группы."""
    total_users = await db.one("SELECT count(*) AS n FROM users")
    by_role = await db.rows("SELECT role, count(*) AS n FROM users GROUP BY role")
    by_group = await db.rows(
        "SELECT g.name AS group_name, u.role, count(*) AS n "
        "FROM users u LEFT JOIN groups g ON u.group_id = g.id "
        "GROUP BY g.name, u.role")
    total_chats = await db.one("SELECT count(*) AS n FROM chats WHERE active=1")
    return {
        "total_users": total_users["n"],
        "by_role": {row["role"]: row["n"] for row in by_role},
        "by_group": by_group,
        "total_chats": total_chats["n"],
    }

