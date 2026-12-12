import asyncio

from aiogram.exceptions import TelegramAPIError

from app.core import groups
from app.study.attendance import link_student, USERNAME
from app.telegram.ui import Screen


async def scan(app, group_id):
    rooms = [chat for chat in await groups.bound_chats(app.db, group_id) if chat["bot_admin"] == 1]
    profiled = {row["id"] for row in await app.db.rows("SELECT id FROM users WHERE group_id=?", (group_id,))}
    gates = asyncio.Semaphore(5)

    async def verify(chat_id, uid):
        async with gates:
            try:
                member = await app.bot.get_chat_member(chat_id, uid)
            except TelegramAPIError:
                return
        present = member.status not in {"left", "kicked"} and (
            member.status != "restricted" or member.is_member)
        await groups.remember_chat_user(app.db, chat_id, member.user, present=present)

    for chat in rooms:
        cid = chat["chat_id"]
        try:
            admins = await app.bot.get_chat_administrators(cid)
        except TelegramAPIError:
            continue
        for member in admins:
            await groups.remember_chat_user(app.db, cid, member.user)
        observed = {row["user_id"] for row in await app.db.rows(
            "SELECT user_id FROM chat_usernames WHERE chat_id=?", (cid,))}
        candidates = sorted(profiled | observed)
        for start in range(0, len(candidates), 25):
            await asyncio.gather(*(verify(cid, uid) for uid in candidates[start:start+25]))


async def show(app, user, action, arg):
    gid = user["group_id"]
    if not gid or app.user_role(user) not in {"admin", "elder"}:
        raise ValueError("Список доступен старосте своей группы.")
    if action == "elder_chat_scan":
        await scan(app, gid)
    contacts = await groups.roster_contacts(app.db, gid)
    if action == "elder_chat_import":
        added = 0
        conflicts = 0
        skipped = 0
        for contact in contacts:
            handle = "@" + contact["username"]
            if not contact["user_id"] or not USERNAME.fullmatch(handle):
                conflicts += 1
                continue
            try:
                included = await link_student(app.db, gid, handle, observed_id=contact["user_id"])
            except ValueError:
                conflicts += 1
            else:
                added += included
                skipped += not included
        extra = f"\nСтрок с конфликтом привязки: {conflicts}." if conflicts else ""
        if skipped:
            extra += f"\nПропущено удалённых участников: {skipped}."
        return Screen(f"Ведомость обновлена\nНиков в списке: {added}.{extra}",
                      [[("Открыть ведомость", "elder_stat")]], back="elder_chat_roster", plain_text=True)
    handles = ["@" + contact["username"] for contact in contacts]
    page = max(0, min(int(arg or 0), (len(handles)-1)//20))
    lines = ["👥 Участники чата", f"Найдено ников: {len(handles)}"]
    lines += handles[page*20:(page+1)*20]
    lines += ["", "Если кого-то нет в списке, попросите его написать /checkin в чате группы."]
    buttons = [[("Обновить список из чата", "elder_chat_scan")],
               [("Добавить вручную", "elder_roster")]]
    if handles:
        buttons[1].insert(0, ("Внести ники в ведомость", "elder_chat_import"))
    pages = []
    if page:
        pages.append(("‹ Предыдущие", f"elder_chat_roster.{page-1}"))
    if len(handles) > (page+1)*20:
        pages.append(("Дальше ›", f"elder_chat_roster.{page+1}"))
    if pages:
        buttons.insert(0, pages)
    return Screen("\n".join(lines), buttons, back="elder_menu", plain_text=True)
