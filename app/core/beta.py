NOTICE = "🧪 Бета-тест ПараГрафа. Если расписание неверное или кнопка не работает, сообщите администратору."
CLOSED = "Доступ по приглашениям. Откройте ссылку от администратора или обратитесь к нему за доступом."
REVOKED = "Доступ по приглашению закрыт. Обратитесь к администратору."
BANNED = "Доступ к боту закрыт администратором."

AUDIENCE = ("NOT EXISTS (SELECT 1 FROM user_bans WHERE user_id=u.id) AND "
            "((? AND NOT EXISTS (SELECT 1 FROM invites WHERE used_by=u.id AND revoked_at IS NOT NULL)) "
            "OR u.id IN (SELECT value FROM json_each(?)) "
            "OR EXISTS (SELECT 1 FROM invites WHERE used_by=u.id AND revoked_at IS NULL))")


async def enabled(db):
    row = await db.one("SELECT value FROM bot_settings WHERE key='beta'")
    return bool(row and row["value"] == "1")


def admitted(user, settings, is_open):
    return bool(user and not user.get("banned") and (user["id"] in settings.allowed_users or user.get("invited") or
                         (is_open and not user.get("invite_revoked"))))


def closed_message(user):
    if user and user.get("banned"):
        return BANNED
    return REVOKED if user and user.get("invite_revoked") else CLOSED


async def banned(db, uid):
    return bool(await db.one("SELECT 1 FROM user_bans WHERE user_id=?", (uid,)))


async def set_enabled(db, value):
    await db.write("INSERT INTO bot_settings(key,value) VALUES('beta',?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if value else "0",))
