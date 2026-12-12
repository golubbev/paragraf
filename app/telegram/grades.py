from datetime import datetime
from secrets import token_hex
from zoneinfo import ZoneInfo

from app.core import groups
from app.study import grades
from app.study.attendance import list_students
from app.telegram.media import download
from app.telegram.ui import Screen


def pending(row):
    return not row["uid"] or not row["grade"]


def collect(state, status="", *, accepted=True):
    state["mode"] = "grade_collect"
    draft = state["grade_draft"]
    entries = draft["rows"]
    lines = [f"Загрузка оценок · {draft['subject']}",
             f"Фото: {len(draft['photos'])} · строк: {len(entries)} · проверить: {sum(map(pending, entries))}"]
    if status:
        lines += ["", status]
    lines += ["", "Пришлите фото ведомости по одному или введите строку в формате «@username | 5»."]
    buttons = [[("Проверить перед публикацией", "grade_review")]] if entries else []
    return Screen("\n".join(lines), buttons, back="grade_home", plain_text=True, input_accepted=accepted,
                  reopen_target="grade_collect")


async def review(app, user, state, page=0):
    draft = state["grade_draft"]
    entries = draft["rows"]
    open_rows = sum(map(pending, entries))
    last_page = max(0, (len(entries) - 1) // 8)
    page = max(0, min(page, last_page))
    lines = [f"Проверка оценок · {draft['subject']}",
             f"Готово: {len(entries) - open_rows} · проверить: {open_rows}"]
    if open_rows:
        lines += ["", "Нажмите на строку с пометкой «Проверить». После исправлений появится кнопка публикации."]
    elif not entries:
        lines += ["", "Загрузите фото или добавьте оценки вручную."]
    lines.append("")
    buttons = []
    for index, row in enumerate(entries[8 * page:8 * (page + 1)], 8 * page + 1):
        name = row["label"] or row["raw"]
        if pending(row):
            issue = row.get("issue") or "Проверьте участника и оценку."
            lines.append(f"{index}. {name[:95]}\n{issue}")
            label = f"Проверить · {name}"
        else:
            label = f"{name} · {row['grade']}"
            lines.append(f"{index}. {label}")
        buttons.append([(f"{index}. {label[:60]}", f"grade_edit.{index-1}")])
    nav = []
    if page:
        nav.append(("‹ Назад по списку", f"grade_review.{page-1}"))
    if page < last_page:
        nav.append(("Дальше ›", f"grade_review.{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([("Добавить фото или строки", "grade_collect")])
    if entries and not open_rows:
        buttons.append([("Опубликовать и уведомить", "grade_publish")])
    return Screen("\n".join(lines), buttons, back="grade_home", plain_text=True,
                  reopen_target=f"grade_review.{page}")


async def screen(app, user, state, action, arg):
    uid, group_id = user["id"], user["group_id"]
    if action == "grades":
        entries = await grades.subjects(app.db, user)
        page = max(0, min(int(arg or 0), (len(entries) - 1) // 12))
        buttons = [[(row["subject"], f"grade_subject.{row['id']}")] for row in entries[page*12:(page+1)*12]]
        if page:
            buttons.append([("‹ Предыдущие", f"grades.{page-1}")])
        if len(entries) > (page+1)*12:
            buttons.append([("Следующие ›", f"grades.{page+1}")])
        if not user.get("username"):
            buttons.append([("Мой Telegram ID", "grade_id")])
        return Screen("Мои оценки\n" + ("Выберите предмет." if entries else "Опубликованных оценок пока нет."),
                      buttons, back="home", plain_text=True)
    if action == "grade_id":
        return Screen(f"Ваш Telegram ID\n{uid}\n\nПередайте ID старосте, чтобы он связал ваше ФИО с аккаунтом.",
                      back="grades", plain_text=True)
    if action == "grade_subject":
        record, _, offset = arg.partition(".")
        entries = await grades.by_subject(app.db, user, int(record))
        if not entries:
            return Screen("Предмет не найден.", back="grades")
        page = max(0, min(int(offset or 0), (len(entries)-1)//20))
        tz = ZoneInfo(user["timezone"])
        lines = [f"{datetime.fromtimestamp(row['published_at'], tz):%d.%m.%Y} · {row['grade']}"
                 for row in entries[20*page:20*(page+1)]]
        buttons = []
        if page:
            buttons.append([("‹ Новые", f"grade_subject.{record}.{page-1}")])
        if len(entries) > 20*(page+1):
            buttons.append([("Более ранние ›", f"grade_subject.{record}.{page+1}")])
        return Screen(entries[0]["subject"] + "\n\n" + "\n".join(lines), buttons, back="grades", plain_text=True)
    if not group_id or not await groups.is_elder_of(app.db, uid, group_id):
        raise ValueError("Раздел загрузки оценок доступен старосте группы.")
    draft = state.get("grade_draft")
    if draft and draft["group"] != group_id:
        state.pop("grade_draft", None)
        draft = None
    if draft and action in {"grade_home", "grade_collect", "grade_review"}:
        # Older versions put an unreadable-photo placeholder in the editable roster.
        draft["rows"][:] = [row for row in draft["rows"] if row["raw"] != "Строки на фото не распознаны"]
    if action == "grade_home":
        buttons = [[("Мои оценки", "grades")]]
        if draft:
            buttons[:0] = [[("Продолжить загрузку", "grade_collect"), ("Проверить строки", "grade_review")],
                           [("Удалить черновик", "grade_discard")]]
        else:
            buttons.insert(0, [("Загрузить оценки", "grade_start")])
        return Screen("Оценки группы", buttons, back="elder_menu", plain_text=True, reopen_target="grade_home")
    if action == "grade_start" and not draft:
        state["mode"] = "grade_start"
        return Screen("Выставление оценок\n\nНапишите название предмета.", back="grade_home", plain_text=True)
    if not draft:
        return await screen(app, user, state, "grade_home", "")
    if action == "grade_collect":
        return collect(state)
    if action == "grade_review":
        return await review(app, user, state, int(arg or 0))
    if action == "grade_edit":
        index = int(arg)
        row = draft["rows"][index]
        state.update(mode=action, grade_row=index)
        source = f"\nИсходная строка: {row['raw']}" if row["raw"] else ""
        name = f"\nУчастник: {row['label']}" if row["label"] else ""
        issue = f"\n{row['issue']}" if row.get("issue") else ""
        instruction = ("Введите только оценку, например «5». Чтобы сменить получателя, введите " if row["uid"] else
                       "Укажите участника со связанным аккаунтом. Введите ")
        return Screen(f"Строка {index+1}{name}{source}{issue}\n\n"
                      f"{instruction}«@username | 5» или «ФИО | 5».",
                      [[("Пропустить эту строку", f"grade_skip.{index}")]],
                      back=f"grade_review.{index//8}", plain_text=True)
    if action == "grade_skip":
        draft["rows"].pop(int(arg))
        return await review(app, user, state, int(arg)//8)
    if action == "grade_discard":
        return Screen("Удалить черновик оценок?", [[("Удалить черновик", "grade_discard_yes")]], back="grade_home")
    if action == "grade_discard_yes":
        state.pop("grade_draft", None)
        return await screen(app, user, state, "grade_home", "")
    if action == "grade_publish":
        count = await grades.publish(app.db, user, draft, await app.jobs.access_parameters())
        state.pop("grade_draft", None)
        return Screen(f"Оценки опубликованы. Личные уведомления поставлены в очередь для {count} участников.",
                      back="grade_home", plain_text=True)
    raise ValueError("Откройте раздел «Оценки группы» заново.")


async def input_grade(app, user, state, message, mode):
    group_id = user["group_id"]
    if not group_id or not await groups.is_elder_of(app.db, user["id"], group_id):
        raise ValueError("Загружать оценки может староста группы.")
    draft = state.get("grade_draft")
    text = (message.text or "").strip()
    if mode == "grade_start":
        if not text or "\n" in text or len(text) > 72:
            raise ValueError("Напишите название предмета одной строкой до 72 символов.")
        state["grade_draft"] = dict(id=token_hex(8), group=group_id, subject=text, photos=[], rows=[])
        return collect(state)
    if not draft or draft["group"] != group_id:
        state.pop("grade_draft", None)
        result = await screen(app, user, state, "grade_home", "")
        result.input_accepted = False
        return result
    roster = await list_students(app.db, group_id, detailed=True)
    if mode == "grade_collect" and (message.photo or message.document):
        photo = message.photo[-1] if message.photo else message.document
        key = photo.file_unique_id
        if key in draft["photos"]:
            return collect(state, "Это фото уже добавлено.")
        if len(draft["photos"]) >= 20:
            raise ValueError("До 20 фото в одной публикации. Для остальных начните новую загрузку.")
        data = await download(app.bot, photo, min(12_000_000, app.settings.max_file_bytes))
        try:
            found = grades.photo_rows(grades.row_words(await grades.windows_ocr(data)), roster)
        except TimeoutError as exc:
            raise ValueError("Распознавание заняло слишком много времени. Пришлите фото ближе или введите строки.") from exc
        if not found:
            return collect(state, "Строки не распознаны. Переснимите таблицу крупнее при хорошем освещении. "
                           "Можно отправить исходное фото как файл.", accepted=False)
        if len(found) + len(draft["rows"]) > 300:
            raise ValueError("В публикации больше 300 строк. Разделите фото на несколько публикаций.")
        draft["photos"].append(key)
        draft["rows"].extend(found)
        return collect(state, f"Фото обработано. Добавлено строк: {len(found)} · проверить: {sum(map(pending, found))}.")
    if mode == "grade_edit" and len(text.splitlines()) != 1:
        raise ValueError("Введите одну оценку или строку в формате «@username | оценка».")
    found = []
    for line in text.splitlines():
        name, separator, value = line.partition("|")
        if mode == "grade_edit" and not separator:
            row = draft["rows"][state["grade_row"]]
            matches = [item for item in roster if row["uid"] and item["telegram_id"] == row["uid"]
                       and row.get("student_id") in (None, item["id"])]
            value = line
        else:
            key = grades.name_key(name)
            alias = name.strip().casefold()
            matches = [row for row in roster if separator and key and row["telegram_id"] and
                       (alias == row["alias"].casefold() or (row["fio"] and key == grades.name_key(row["fio"])))]
        if len(matches) != 1:
            raise ValueError("Укажите ФИО или @username одного участника со связанным аккаунтом, затем | и оценку.")
        item = matches[0]
        raw = draft["rows"][state["grade_row"]]["raw"] if mode == "grade_edit" else line
        found.append(dict(raw=raw[:150], uid=item["telegram_id"], label=item["name"],
                          student_id=item["id"], grade=grades.grade_value(value)))
    if not found or len(draft["rows"]) + len(found) > 300 and mode == "grade_collect":
        raise ValueError("Пришлите фото или строки с оценками. В публикации может быть до 300 строк.")
    if mode == "grade_edit":
        index = state.pop("grade_row")
        draft["rows"][index] = found[0]
        return await review(app, user, state, index//8)
    draft["rows"].extend(found)
    return collect(state, f"Добавлено строк: {len(found)}.")
