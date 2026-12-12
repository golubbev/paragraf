from dataclasses import asdict
from datetime import datetime, timedelta
import json
from secrets import token_hex
from zoneinfo import ZoneInfo
import re

from app.ai.adapters import ProviderError
from app.ai.schemas import Card, Cards, OralGrade, Question, Quiz, SourceAnswer
from app.core.db import encode, utc_now
from app.homework.service import create_draft, extract_due, next_lesson, NEXT, VISIBLE
from app.schedule.importers import parse_day
from app.study.files import Fragment
from app.study.service import exam_plan, progress, rate_card, save_material, search
from app.telegram.media import study_input
from app.telegram.ui import Screen, rows


PROMPT_SCREENS = {
    "explain": ("Объясни", "Введите учебную тему или вопрос."),
    "summary": ("Конспект", "Пришлите текст, PDF, DOCX или XLSX."),
    "oral_exam": ("Подготовь к ответу", "Введите тему для устного ответа."),
    "gen_cards": ("Создать карточки", "Пришлите тему или учебный материал."),
    "gen_quiz": ("Создать тест", "Пришлите тему или учебный материал."),
    "source_qa": ("По материалам", "Введите вопрос по загруженным материалам."),
    "material_search": ("Поиск", "Введите тему, предмет или ключевые слова."),
    "material_add": ("Загрузить", "Отправьте PDF, DOCX или XLSX. Предмет можно указать в подписи."),
    "card_add": ("Добавить карточку", "Введите вопрос и ответ через |. Перед ними можно указать предмет."),
    "quiz_add": ("Добавить тест", "Каждая строка — вопрос | вариант А | вариант Б | номер верного варианта (с 1) | объяснение. Вариантов может быть до пяти."),
    "focus": ("Фокус-таймер", "Введите число минут от 5 до 90."),
    "feedback": ("Обратная связь", "Введите сообщение администратору."),
    "ticket_add": ("Добавить билет", "Введите предмет | номер или название | вопрос 1 | вопрос 2 …"),
    "exam_plan": ("План подготовки", "Введите дату экзамена в формате ДД.ММ.ГГГГ."),
    "group_material": ("Общий материал", "Отправьте текст, PDF, DOCX или XLSX. Предмет можно указать в подписи."),
}
DEFERRED_AI_MODES = {"explain", "summary", "oral_exam", "gen_cards", "gen_quiz", "source_qa", "oral_answer"}


class Learning:
    def __init__(self, bot, db, ai, settings):
        self.bot = bot
        self.db = db
        self.ai = ai
        self.settings = settings

    async def screen(self, user, state, action, arg):
        uid = user["id"]
        simplified = uid not in self.settings.admins
        if action == "study":
            if simplified:
                return Screen("Подготовка к парам", [
                    [("Разобрать тему", "explain"), ("Материалы", "materials")],
                    [("Тесты", "quizzes"), ("Карточки", "cards")],
                    [("Другие способы подготовки", "study_tools")],
                ], art="study_v2")
            return Screen("Учить", rows([
                ("Объясни", "explain"), ("Учить по файлу", "file_upload"), ("Подготовь к ответу", "oral_exam"),
                ("Тесты", "quizzes"), ("Карточки", "cards"), ("Опрос", "oral"), ("Материалы", "materials"),
                ("Прогресс", "progress"), ("Фото и голос", "media"), ("Фокус-таймер", "focus"),
            ] + ([("Экзамен", "exam")] if self.settings.stage3_enabled else [])))
        if action == "study_tools" and simplified:
            return Screen("Другие способы подготовки", rows([
                ("Подготовить устный ответ", "oral_exam"), ("Пройти опрос", "oral"),
                ("Конспект из текста", "summary"),
                ("Распознать фото или голос", "media"), ("Прогресс", "progress"),
                ("Фокус-таймер", "focus"),
            ] + ([("Экзамен", "exam")] if self.settings.stage3_enabled else [])), back="study", plain_text=True)
        if action == "progress":
            report = await progress(self.db, uid)
            return Screen(report, [[("За неделю", "weekly")]], ("Прогресс", report.splitlines()), "study")
        if action == "weekly":
            return Screen("Итоги недели\n" + await progress(self.db, uid, utc_now()-7*86400), back="progress")
        if action == "materials":
            return await self.materials(user, state, int(arg or 0))
        if action == "material_open":
            record, page = map(int, arg.split("."))
            return await self.open_material(user, record, page)
        if action == "material_file":
            item = await self.db.one("SELECT * FROM materials WHERE id=? AND (user_id=? OR group_id=?)", (arg, uid, user["group_id"]))
            if not item:
                raise ValueError("Материал недоступен.")
            if item["file_id"]:
                await self.bot.send_document(uid, item["file_id"])
                return await self.open_material(user, int(arg), 0)
            raise ValueError("Файл материала недоступен.")
        if action in {"material_delete", "material_delete_confirm"}:
            return await self.remove_material(user, int(arg), action.endswith("_confirm"))
        if action == "media":
            state["mode"] = "media"
            return Screen("Фото и голос\nОтправьте фото, голосовое или скан-PDF.", back="study")
        if action == "cards":
            state.pop("card_deck", None)
            return await self.cards(uid)
        if action == "card_answer":
            row = await self.db.one("SELECT * FROM cards WHERE id=? AND user_id=? AND due<=?", (arg, uid, utc_now()))
            if row:
                source = f"\n\n📄 {row['source']}" if row["source"] else ""
                return Screen(f"{row['question']}\n\n{row['answer']}{source}", rows([
                    ("Не помню", f"rate.{arg}.1"), ("С трудом", f"rate.{arg}.3"),
                    ("Хорошо", f"rate.{arg}.4"), ("Легко", f"rate.{arg}.5")]), back="cards")
            return await self.cards(uid)
        if action == "rate":
            record, rating = map(int, arg.split("."))
            await rate_card(self.db, uid, record, rating)
            return await self.cards(uid, state.get("card_deck"))
        if action == "quizzes":
            records = await self.db.rows("SELECT id,subject,group_id FROM quizzes WHERE (group_id IS NULL AND user_id=?) "
                                         "OR group_id=? ORDER BY id DESC LIMIT 20", (uid, user.get("group_id")))
            return Screen("Тесты", [[(f"Группа · {row['subject'][:35]}" if row["group_id"] else row["subject"][:42],
                                     f"quiz.{row['id']}")] for row in records] + rows([
                ("Создать с ИИ", "gen_quiz"), ("Добавить вручную", "quiz_add")]), back="study")
        if action == "quiz":
            result = await self.visible_quiz(user, arg)
            if result:
                state["quiz"] = {"id": result["id"], "index": 0, "points": 0, "key": token_hex(12)}
                return self.question(state, result, self.can_edit_quiz(user, result))
        if action in {"quiz_edit", "quiz_edit_title", "quiz_edit_question", "quiz_share"}:
            return await self.edit_quiz(user, state, action, arg)
        if action in {"quiz_answer", "quiz_next"}:
            return await self.quiz_action(user, state, action, arg)
        if action == "oral":
            card = await self.db.one("SELECT * FROM cards WHERE user_id=? ORDER BY due,id LIMIT 1", (uid,))
            if not card:
                return Screen("Добавьте карточку, чтобы запустить опрос.", [[("Карточки", "cards")]], back="study")
            state.update(mode="oral_answer", oral={"question": card["question"], "answer": card["answer"]})
            return Screen(f"Опрос\n{card['question']}\nВведите ответ своими словами.", back="study")
        if action == "exam":
            records = await self.db.rows("SELECT id,title FROM exam_tickets WHERE user_id=? ORDER BY id DESC LIMIT 20", (uid,))
            return Screen("Экзамен по билетам", rows([("Добавить билет", "ticket_add"), ("План подготовки", "exam_plan")])
                          + [[(row["title"][:40], f"ticket.{row['id']}")] for row in records], back="study")
        if action == "ticket":
            ticket = await self.db.one("SELECT * FROM exam_tickets WHERE id=? AND user_id=?", (arg, uid))
            if ticket:
                state.update(ticket={"questions": json.loads(ticket["questions"]), "at": 0})
                return self.ticket_question(state)
        if action == "ticket_next":
            if state.get("ticket"):
                state["ticket"]["at"] += 1
                return self.ticket_question(state)
        if action in PROMPT_SCREENS:
            if action in {"material_add", "group_material"} and not self.can_upload(user):
                raise ValueError("Материалы загружают староста, заместители и администратор.")
            label, prompt = PROMPT_SCREENS[action]
            state["mode"] = action
            back = "exam" if action in {"ticket_add", "exam_plan"} else "study"
            if action.startswith("material") or action == "source_qa":
                back = "materials"
            return Screen(f"{label}\n{prompt}", back=back)
        return None

    async def cards(self, uid, deck=None):
        table = "SELECT * FROM cards WHERE user_id=? AND due<=?"
        if deck:
            table += f" AND id IN ({','.join('?' for _ in deck)})"
        card = await self.db.one(table + " ORDER BY due,id LIMIT 1", (uid, utc_now(), *(deck or ())))
        commands = [("Создать с ИИ", "gen_cards"), ("Добавить вручную", "card_add")]
        if card:
            commands.insert(0, ("Показать ответ", f"card_answer.{card['id']}"))
        elif deck:
            return Screen("✅ Карточки из файла пройдены.", [[("Все карточки", "cards")]], back="file_menu")
        return Screen(f"Карточки\n{card['question']}" if card else "На сегодня карточек для повторения нет.",
                      rows(commands), back="study", reopen_target="cards" if not deck else "")

    async def materials(self, user, state, page):
        page = max(0, page)
        items = await self.db.rows(
            "SELECT id,subject,title FROM materials WHERE user_id=? OR group_id=? ORDER BY id DESC LIMIT 7 OFFSET ?",
            (user["id"], user["group_id"], page * 6))
        buttons = [[(f"{item['title']} · {item['subject']}"[:60], f"material_open.{item['id']}.0")]
                   for item in items[:6]]
        navigation = []
        if page:
            navigation.append(("‹ Предыдущие", f"materials.{page-1}"))
        if len(items) > 6:
            navigation.append(("Следующие ›", f"materials.{page+1}"))
        if navigation:
            buttons.append(navigation)
        if self.can_upload(user):
            buttons.append([("Загрузить PDF или презентацию", "file_upload")])
        text = "Материалы\nМатериалов пока нет."
        if items or page:
            state["mode"] = "material_search"
            buttons.append([("Задать вопрос по материалам", "source_qa")])
            text = "Материалы\nВыберите материал или напишите предмет в чат для поиска."
        return Screen(text, buttons, back="home", art="materials_v2", reopen_target=f"materials.{page}")

    async def open_material(self, user, record, page):
        item = await self.db.one("SELECT * FROM materials WHERE id=? AND (user_id=? OR group_id=?)",
                                 (record, user["id"], user["group_id"]))
        if not item:
            raise ValueError("Материал недоступен.")
        page = max(0, page)
        parts = await self.db.rows("SELECT location,body FROM material_chunks WHERE material_id=? ORDER BY id LIMIT 4 OFFSET ?",
                                   (record, page * 3))
        pages = []
        if page:
            pages.append(("‹ Предыдущая", f"material_open.{record}.{page-1}"))
        if len(parts) > 3:
            pages.append(("Следующая ›", f"material_open.{record}.{page+1}"))
        header = f"{item['title']} · {item['subject']}" if item['title'] != item['subject'] else item['title']
        text = "\n\n".join([header, *(f"{part['location']}\n{part['body']}" for part in parts[:3])])
        buttons = [pages] if pages else []
        buttons.append([("Учить по материалу", f"material_study.{record}")])
        if item["file_id"]:
            buttons.append([("Открыть файл", f"material_file.{record}")])
        if self.can_remove_material(user, item):
            buttons.append([("Удалить материал", f"material_delete.{record}")])
        return Screen(text, buttons, back="materials", plain_text=True,
                      reopen_target=f"material_open.{record}.{page}")

    def can_upload(self, user):
        from app.core.jobs import prefs
        return (user["id"] in self.settings.admins or user.get("is_deputy") or user.get("role") == "elder"
                or user["group_id"] is not None and prefs(user).get("leader_for") == user["group_id"])

    def can_remove_material(self, user, item):
        if item["user_id"] == user["id"]:
            return True
        if item["group_id"] is None or item["group_id"] != user["group_id"]:
            return False
        return self.can_upload(user)

    async def remove_material(self, user, record, confirmed):
        async with self.db.transaction() as conn:
            item = (await conn.exec_driver_sql("SELECT * FROM materials WHERE id=?", (record,))).mappings().first()
            if not item or not self.can_remove_material(user, item):
                raise ValueError("У вас нет доступа к удалению этого материала.")
            if not confirmed:
                return Screen(f"Удалить материал «{item['title']}»?", [
                    [("Удалить материал", f"material_delete_confirm.{record}")],
                ], back=f"material_open.{record}.0", plain_text=True)
            await conn.exec_driver_sql("DELETE FROM material_fts WHERE rowid IN "
                                       "(SELECT id FROM material_chunks WHERE material_id=?)", (record,))
            await conn.exec_driver_sql("DELETE FROM materials WHERE id=?", (record,))
        return Screen("Материал удалён.", back="materials")

    async def visible_quiz(self, user, record):
        return await self.db.one("SELECT * FROM quizzes WHERE id=? AND ((group_id IS NULL AND user_id=?) OR group_id=?)",
                                 (record, user["id"], user.get("group_id")))

    def can_edit_quiz(self, user, quiz):
        if quiz["group_id"] is None:
            return quiz["user_id"] == user["id"]
        return quiz["group_id"] == user.get("group_id") and self.can_upload(user)

    def question(self, state, quiz, edit=False):
        index = state["quiz"]["index"]
        items = json.loads(quiz["payload"])["questions"]
        question = items[index]
        options = [(f"{i+1}. {value[:48]}", f"quiz_answer.{i}") for i, value in enumerate(question["options"])]
        wording = "\n".join(f"{i+1}. {value}" for i, value in enumerate(question["options"]))
        buttons = [[item] for item in options]
        if index == 0 and edit:
            buttons.append([("Изменить тест", f"quiz_edit.{quiz['id']}")])
        return Screen(f"Вопрос {index+1} из {len(items)}\n{question['question']}\n\n{wording}", buttons, back="quizzes")

    async def edit_quiz(self, user, state, action, arg):
        record, _, index = arg.partition(".")
        quiz = await self.visible_quiz(user, record)
        if not quiz or not self.can_edit_quiz(user, quiz):
            raise ValueError("Тест недоступен.")
        can_share = quiz["group_id"] is None and bool(user.get("group_id")) and self.can_upload(user)
        if action == "quiz_share":
            if not can_share:
                raise ValueError("Публикация этого теста недоступна.")
            await self.db.write("UPDATE quizzes SET group_id=? WHERE id=? AND user_id=? AND group_id IS NULL",
                                (user["group_id"], quiz["id"], user["id"]))
            return Screen("Тест опубликован для группы.", [[("Открыть тест", f"quiz.{record}")]], back="quizzes")
        questions = json.loads(quiz["payload"])["questions"]
        if action == "quiz_edit":
            state.pop("quiz", None)
            buttons = [[("Название", f"quiz_edit_title.{record}")]]
            buttons += [[(f"{i + 1}. {item['question'][:45]}", f"quiz_edit_question.{record}.{i}")]
                        for i, item in enumerate(questions)]
            if can_share:
                buttons.append([("Опубликовать для группы", f"quiz_share.{record}")])
            return Screen(f"Изменить тест\n{quiz['subject']}", buttons, back=f"quiz.{record}")
        state["quiz_edit"] = {"id": int(record)}
        state["mode"] = action
        if action == "quiz_edit_title":
            return Screen("Введите новое название теста.", back=f"quiz_edit.{record}", plain_text=True)
        offset = int(index)
        if not 0 <= offset < len(questions):
            raise ValueError("Вопрос отсутствует.")
        state["quiz_edit"]["index"] = offset
        return Screen(f"{questions[offset]['question']}\n\nВведите новую строку.\n"
                      "Вопрос | вариант А | вариант Б | номер верного варианта (с 1) | объяснение",
                      back=f"quiz_edit.{record}", plain_text=True)

    @staticmethod
    def read_question(line):
        question, *fields = list(map(str.strip, line.split("|")))
        if len(fields) < 4:
            raise ValueError("Укажите варианты, номер верного варианта и объяснение.")
        return Question(question=question, options=fields[:-2], correct=int(fields[-2]) - 1, explanation=fields[-1])

    async def quiz_action(self, user, state, action, arg):
        uid = user["id"]
        current = state.get("quiz")
        if not current:
            return await self.screen(user, state, "quizzes", "")
        result = await self.visible_quiz(user, current["id"])
        if not result:
            raise ValueError("Тест отсутствует")
        items = json.loads(result["payload"])["questions"]
        index = current["index"]
        question = items[index]
        if action == "quiz_next" and current.pop("answered", False):
            if index + 1 == len(items):
                await self.db.write("INSERT OR IGNORE INTO quiz_attempts(user_id,quiz_id,stamp,correct,total,run_key) VALUES(?,?,?,?,?,?)",
                                    (uid, result["id"], utc_now(), current["points"], len(items), current.get("key")))
                state.pop("quiz", None)
                return Screen(f"Результат: {current['points']} из {len(items)}", back="quizzes")
            current["index"] += 1
            return self.question(state, result, self.can_edit_quiz(user, result))
        if action == "quiz_answer" and not current.get("answered"):
            correct = int(arg) == question["correct"]
            current["points"] += int(correct)
            current["answered"] = True
            source = f"\n\n📄 {question['source_text']}" if question.get("source_text") else ""
            return Screen(("Верно" if correct else "Неверно") + f"\n{question['explanation']}{source}",
                          [[("Дальше", "quiz_next")]], back="quizzes")
        raise ValueError("Экран теста устарел")

    def ticket_question(self, state):
        ticket = state["ticket"]
        at = ticket["at"]
        if at >= len(ticket["questions"]):
            state.pop("ticket", None)
            state.pop("mode", None)
            return Screen("Все вопросы билета пройдены.", back="exam")
        state["mode"] = "ticket_answer"
        return Screen(f"Вопрос {at+1} из {len(ticket['questions'])}\n{ticket['questions'][at]}\nПришлите свой устный ответ текстом.",
                      [[("Следующий вопрос", "ticket_next")]], back="exam")

    async def input(self, user, state, message, mode):
        uid = user["id"]
        text = (message.text or "").strip()
        scope = f"user:{uid}"
        consent = user["ai_allowed"]
        if mode == "focus":
            minutes = int(text)
            if not 5 <= minutes <= 90:
                raise ValueError("Таймер принимает от 5 до 90 минут.")
            due = utc_now() + minutes * 60
            await self.db.write("INSERT INTO jobs(user_id,kind,due,key,payload) VALUES(?,?,?,?,?)",
                                (uid, "focus", due, f"focus:{uid}:{token_hex(8)}",
                                 encode({"kind": "focus", "text": "Время фокус-сессии закончилось."})))
            return Screen(f"Фокус-сессия началась · {minutes} мин.", [[("Отменить таймеры", "focus_cancel")]], back="study")
        if mode == "feedback":
            if not text or len(text) > 1600:
                raise ValueError("Введите до 1600 символов.")
            await self.db.write("INSERT INTO feedback(user_id,stamp,body) VALUES(?,?,?)", (uid, utc_now(), text))
            return Screen("Сообщение сохранено для администратора.", back="settings")
        if mode == "card_add":
            fields = list(map(str.strip, text.split("|")))
            if len(fields) not in {2, 3}:
                raise ValueError("Введите вопрос | ответ или предмет | вопрос | ответ.")
            subject = fields[0] if len(fields) == 3 else "Общее"
            card = Card(question=fields[-2], answer=fields[-1])
            await self.save_cards(uid, subject, [card])
            return Screen("Карточка добавлена.", [[("Повторять", "cards")]], back="cards")
        if mode == "quiz_add":
            quiz = Quiz(questions=[self.read_question(line) for line in text.splitlines() if line.strip()])
            await self.save_quiz(uid, "Новый тест", quiz)
            return Screen("Тест добавлен.", [[("Открыть тесты", "quizzes")]], back="quizzes")
        if mode in {"quiz_edit_title", "quiz_edit_question"}:
            draft = state.get("quiz_edit", {})
            saved = await self.visible_quiz(user, draft.get("id"))
            if not saved or not self.can_edit_quiz(user, saved):
                raise ValueError("Тест недоступен.")
            if mode == "quiz_edit_title":
                if not 1 <= len(text) <= 100:
                    raise ValueError("Введите название до 100 символов.")
                await self.db.write("UPDATE quizzes SET subject=? WHERE id=? AND group_id IS ?",
                                    (text, saved["id"], saved["group_id"]))
            else:
                payload = json.loads(saved["payload"])
                payload["questions"][draft["index"]] = self.read_question(text).model_dump(mode="json")
                await self.db.write("UPDATE quizzes SET payload=? WHERE id=? AND group_id IS ?",
                                    (encode(payload), saved["id"], saved["group_id"]))
            state.pop("quiz_edit", None)
            return await self.edit_quiz(user, state, "quiz_edit", str(saved["id"]))
        if mode == "ticket_add":
            fields = list(map(str.strip, text.split("|")))
            if len(fields) < 3 or len(fields) > 22 or not all(fields):
                raise ValueError("Укажите предмет, название и от 1 до 20 вопросов.")
            await self.db.write("INSERT INTO exam_tickets(user_id,subject,title,questions) VALUES(?,?,?,?)",
                                (uid, fields[0][:80], fields[1][:80], encode(fields[2:])))
            return Screen("Билет сохранён.", back="exam")
        if mode == "ticket_answer":
            if not text:
                raise ValueError("Введите ответ текстом.")
            if consent and list(self.ai.routes("text")):
                question = state["ticket"]["questions"][state["ticket"]["at"]]
                result = await self.ai.generate("oral_exam", [
                    f"Вопрос: {question}\nОтвет учащегося: {text}\nУкажи, какие пункты ответа можно улучшить."
                ], scope=scope, consent=consent)
            else:
                result = "Ответ записан для самопроверки в этом сеансе. Сверьте его с конспектом."
            return Screen(result, [[("Следующий вопрос", "ticket_next")]], back="exam")
        if mode == "exam_plan":
            tickets = await self.db.rows("SELECT * FROM exam_tickets WHERE user_id=?", (uid,))
            if not tickets:
                raise ValueError("Сначала добавьте билеты.")
            now = datetime.now(ZoneInfo(user["timezone"]))
            day = parse_day(text)
            if day < now.date():
                raise ValueError("Дата экзамена уже прошла.")
            weak = await self.db.rows(
                "SELECT DISTINCT c.subject FROM cards c JOIN card_reviews r ON r.card_id=c.id WHERE c.user_id=? AND r.rating<3",
                (uid,))
            return Screen("План подготовки\n" + "\n".join(exam_plan(tickets, day, now, [row["subject"] for row in weak])),
                          back="exam")
        if mode in {"material_search", "source_qa"}:
            results = await search(self.db, uid, user["group_id"], text)
            simplified = uid not in self.settings.admins
            if not results:
                if simplified and mode == "material_search":
                    state["mode"] = mode
                    return Screen("Материалы не найдены. Напишите другой предмет или тему.",
                                  [[("Загрузить материал", "material_add"), ("Главная", "home")]],
                                  back="materials", plain_text=True, input_accepted=False)
                return Screen("Подходящих фрагментов нет.", back="materials", input_accepted=False)
            references = [f"[{i}] {row['title']} · {row['location']}" for i, row in enumerate(results, 1)]
            if mode == "material_search":
                buttons = []
                if simplified:
                    state["mode"] = mode
                    references = [f"{row['title']} · {row['location']}" for row in results]
                    titles = {row["material_id"]: row["title"] for row in results}
                    buttons = [[(f"Открыть · {title}"[:60], f"material_open.{record}.0")]
                               for record, title in titles.items()]
                    buttons.append([("Главная", "home")])
                text = "\n\n".join(f"{ref}\n{rec['body'][:260]}" for ref, rec in zip(references, results))
                return Screen(text, buttons, back="materials", plain_text=simplified)
            body = "\n".join(f"[{i}] {row['body']}" for i, row in enumerate(results, 1))
            answer = await self.ai.generate("source_qa", [body, text], SourceAnswer, scope=scope, consent=consent,
                                            verify=True, study_text=text)
            citations = [references[i-1] for i in dict.fromkeys(answer.sources) if 1 <= i <= len(references)]
            if len(citations) != len(set(answer.sources)) or not citations:
                return Screen("Ответ по загруженным источникам подтвердить не удалось.", back="materials",
                              input_accepted=False)
            return Screen(answer.text + "\n\n" + "\n".join(citations), back="materials")
        if mode == "oral_answer":
            if not text:
                raise ValueError("Введите ответ текстом.")
            expected = state.get("oral")
            if not expected:
                raise ValueError("Начните опрос заново.")
            if consent and list(self.ai.routes("json")):
                grade = await self.ai.generate("oral_exam", [
                    f"Вопрос: {expected['question']}\nЭталон: {expected['answer']}\nОтвет: {text}"
                ], OralGrade, scope=scope, consent=consent)
                result = ("Верно" if grade.correct else "Нужно повторить") + "\n" + grade.explanation
            else:
                normalized = lambda value: " ".join(value.casefold().strip(" .!?").split())
                result = "Верно" if normalized(text) == normalized(expected["answer"]) else "Сверьте с эталоном"
                result += "\n" + expected["answer"]
            return Screen(result, [[("К карточкам", "cards")]], back="study")
        name, fragments = await study_input(self.bot, self.ai, message, user, self.settings.max_file_bytes,
                                            media_confirmed=mode == "media")
        if mode in {"material_add", "group_material"}:
            subject = (message.caption or "Общее").strip() or "Общее"
            common = mode == "group_material"
            if common:
                from app.ai.privacy import sanitize
                if any(sanitize(fragment.body) != fragment.body for fragment in fragments):
                    raise ValueError("Удалите персональные сведения из общего материала.")
            count = await save_material(self.db, None if common else uid, user["group_id"] if common else None,
                                        subject, name, fragments)
            return Screen(f"Материал сохранён. Фрагментов для поиска: {count}.", back="materials")
        body = "\n".join(fragment.body for fragment in fragments).strip()
        if not body:
            raise ValueError("Материал пуст.")
        if mode == "media":
            state["recognized"] = body[:12000]
            return Screen(body, [[("Сохранить в материалы", "recognized_save"), ("Добавить в ДЗ", "recognized_hw")]], back="study")
        schema = Cards if mode == "gen_cards" else Quiz if mode == "gen_quiz" else None
        task = {"gen_cards": "flashcards", "gen_quiz": "quiz"}.get(mode, mode)
        study_text = text if text and not (message.document or message.photo or message.voice) else None
        result = await self.ai.generate(task, [body[:18000]], schema, deadline=90 if message.document else 65,
                                        scope=scope, consent=consent, verify=task == "explain", study_text=study_text)
        if mode == "gen_cards":
            await self.save_cards(uid, body.splitlines()[0][:65], result.cards)
            return Screen(f"Сохранено карточек: {len(result.cards)}", [[("Повторять", "cards")]], back="cards")
        if mode == "gen_quiz":
            await self.save_quiz(uid, body.splitlines()[0][:65], result)
            return Screen("Тест сохранён.", [[("Открыть тесты", "quizzes")]], back="quizzes")
        return Screen(result, back="study")

    async def save_cards(self, uid, subject, cards, sources=None):
        async with self.db.transaction() as conn:
            saved = []
            for index, card in enumerate(cards):
                result = await conn.exec_driver_sql(
                    "INSERT INTO cards(user_id,subject,question,answer,due,source) VALUES(?,?,?,?,?,?)",
                    (uid, subject, card.question, card.answer, utc_now(), sources[index] if sources else None))
                saved.append(result.lastrowid)
            return saved

    async def save_quiz(self, uid, subject, quiz, sources=None):
        payload = quiz.model_dump(mode="json")
        if sources:
            for question, source in zip(payload["questions"], sources, strict=True):
                question["source_text"] = source
        return await self.db.write("INSERT INTO quizzes(user_id,subject,payload) VALUES(?,?,?)",
                                   (uid, subject, encode(payload)))


class Homework:
    def __init__(self, db, ai):
        self.db = db
        self.ai = ai

    async def show(self, user, state, action, arg):
        uid = user["id"]
        tz = ZoneInfo(user["timezone"])
        if action == "homework":
            page = max(0, int(arg or 0))
            items = await self.db.rows(f"SELECT * FROM ({VISIBLE}) ORDER BY status='done',due IS NULL,due,id "
                                       "LIMIT 7 OFFSET :offset", {"uid": uid, "offset": page * 6})
            statuses = {"new": "Новое", "doing": "В работе", "done": "Готово"}
            lines = [f"{i+1}. {row['subject']} · {statuses[row['status']]} · {self.due(row['due'], tz)}\n{row['body'][:75]}"
                     for i, row in enumerate(items[:6])]
            buttons = [[("Добавить ДЗ", "hw_add")]] + rows([
                (f"{i+1}. {row['subject'][:26]}", f"hw_item.{row['id']}") for i, row in enumerate(items[:6])])
            pages = []
            if page:
                pages.append(("Предыдущая", f"homework.{page-1}"))
            if len(items) > 6:
                pages.append(("Следующая", f"homework.{page+1}"))
            return Screen("Домашка\n" + ("\n\n".join(lines) or "Заданий пока нет."), buttons + ([pages] if pages else []),
                          ("Домашка", [part.replace("\n", " ") for part in lines]) if lines else None,
                          reopen_target=f"homework.{page}")
        if action == "hw_edit":
            record = -int(arg)
            if record <= 0:
                raise ValueError("Задание группы недоступно.")
            item = await self.db.one("SELECT * FROM group_homework WHERE id=? AND group_id=?", (record, user["group_id"]))
            if not item:
                raise ValueError("Задание группы недоступно.")
            state["draft"] = {key: item[key] for key in ("subject", "body", "due", "kind", "file_id")}
            state["draft"].update(edit_id=record, edit_group=item["group_id"], note="")
            return self.preview(state, tz)
        if action in {"hw_add", "hw_subject", "hw_due", "hw_body"}:
            state["mode"] = action
            prompts = {"hw_add": "Отправьте задание для группы. Можно переслать сообщение, добавить ссылку Quizlet или приложить учебный файл.",
                       "hw_subject": "Введите название дисциплины.", "hw_due": "Введите срок, например 16.12.2026 18:00, «к следующей паре» или «без срока».",
                       "hw_body": "Пришлите новый текст задания."}
            buttons = []
            if action == "hw_subject":
                options = await self.db.rows("SELECT id,name FROM disciplines WHERE group_id=? ORDER BY name LIMIT 14", (user["group_id"],))
                buttons = rows([(item["name"][:30], f"hw_disc.{item['id']}") for item in options])
            return Screen(prompts[action], buttons, back="homework" if action == "hw_add" else "hw_preview")
        if action == "hw_disc":
            row = await self.db.one("SELECT name FROM disciplines WHERE group_id=? AND id=?", (user["group_id"], arg))
            if not row:
                raise ValueError("Дисциплина отсутствует в группе.")
            return await self.update_subject(user, state, row["name"])
        if action == "hw_preview":
            return self.preview(state, tz)
        if action == "hw_save":
            draft = state.get("draft")
            if not draft or not draft["subject"]:
                raise ValueError("Укажите предмет.")
            group_id = state.pop("hw_publish_group", None) or user["group_id"]
            if not group_id:
                raise ValueError("Выберите учебную группу.")
            if draft.get("edit_id"):
                if draft["edit_group"] != group_id:
                    raise ValueError("Сменился контекст группы. Откройте задание заново.")
                async with self.db.transaction() as conn:
                    updated = await conn.exec_driver_sql(
                        "UPDATE group_homework SET subject=?,body=?,due=?,kind=? WHERE id=? AND group_id=?",
                        (draft["subject"], draft["body"], draft["due"], draft["kind"], draft["edit_id"], group_id))
                    if not updated.rowcount:
                        raise ValueError("Задание больше недоступно.")
                state.pop("draft", None)
                return Screen("Изменения в задании сохранены.", back=(
                    f"hw_item.-{draft['edit_id']}" if group_id == user["group_id"] else f"hw_group_items.{group_id}"))
            await self.db.write(
                "INSERT OR IGNORE INTO group_homework(group_id,subject,body,due,kind,draft_key,file_id) VALUES(?,?,?,?,?,?,?)",
                (group_id, draft["subject"], draft["body"], draft["due"], draft["kind"], draft["key"], draft.get("file_id")))
            state.pop("draft", None)
            back = "homework" if group_id == user["group_id"] else f"admin_group.{group_id}"
            return Screen("Задание опубликовано для группы.", back=back)
        if action == "hw_status":
            record, status = arg.split(".", 1)
            if status not in {"new", "doing", "done"}:
                raise ValueError("Неизвестный статус")
            if int(record) < 0:
                await self.db.write(
                    "INSERT INTO group_homework_status(homework_id,user_id,status) "
                    "SELECT h.id,u.id,? FROM group_homework h JOIN users u ON u.group_id=h.group_id "
                    "WHERE h.id=? AND u.id=? ON CONFLICT(homework_id,user_id) DO UPDATE SET status=excluded.status",
                    (status, -int(record), uid))
            else:
                await self.db.write("UPDATE homework SET status=? WHERE user_id=? AND id=?", (status, uid, record))
            action, arg = "hw_item", record
        if action == "hw_item":
            row = await self.item(uid, arg)
            if not row:
                raise ValueError("Домашнее задание отсутствует.")
            urls = re.findall(r"https://[^\s<>]+", row["body"])
            quizlet = next((url.rstrip(").,") for url in urls if re.match(r"https://(?:www\.)?quizlet\.com/", url, re.I)), None)
            buttons = rows([
                ("Новое", f"hw_status.{arg}.new"), ("В работе", f"hw_status.{arg}.doing"),
                ("Выполнено", f"hw_status.{arg}.done")])
            if row["file_id"]:
                buttons.insert(0, [("Скачать файл", f"hw_file.{arg}"), ("Учить по заданию", f"hw_study.{arg}")])
            status = {"new": "Новое", "doing": "В работе", "done": "Выполнено"}[row["status"]]
            return Screen(f"{row['subject']} · {self.due(row['due'], tz)}\n{status}\n\n{row['body']}", buttons, back="homework",
                          links=[[("Учить карточки в Quizlet", quizlet)]] if quizlet else [], reopen_target=f"hw_item.{arg}")
        return None

    async def item(self, uid, arg):
        return await self.db.one(f"SELECT * FROM ({VISIBLE}) WHERE id=:record", {"uid": uid, "record": int(arg)})

    async def update_subject(self, user, state, subject):
        if not subject or len(subject) > 100 or not state.get("draft"):
            raise ValueError("Укажите предмет от 1 до 100 символов.")
        state["draft"]["subject"] = subject
        if NEXT.search(state["draft"]["body"]):
            state["draft"]["due"] = await next_lesson(self.db, user["group_id"], subject)
            state["draft"]["note"] = "" if state["draft"]["due"] else "Следующая пара отсутствует в расписании."
        return self.preview(state, ZoneInfo(user["timezone"]))

    async def input(self, ui, user, state, message, mode):
        tz = ZoneInfo(user["timezone"])
        text = (message.text or "").strip()
        if mode == "hw_subject":
            return await self.update_subject(user, state, text)
        if mode == "hw_due":
            draft = state.get("draft")
            if not draft:
                raise ValueError("Нет черновика.")
            deadline = await next_lesson(self.db, user["group_id"], draft["subject"]) if NEXT.search(text) else None
            due = extract_due(text, datetime.now(tz), deadline)
            if due is None and text.casefold() != "без срока":
                raise ValueError("Срок не распознан. Укажите точную дату.")
            draft.update(due=due, note="")
            return self.preview(state, tz)
        if mode == "hw_body":
            if not state.get("draft") or not 1 <= len(text) <= 10000:
                raise ValueError("Введите текст задания до 10 000 символов.")
            state["draft"]["body"] = text
            return self.preview(state, tz)
        _, fragments = await study_input(ui.bot, self.ai, message, user, ui.settings.max_file_bytes)
        body = "\n".join(fragment.body for fragment in fragments).strip()[:10000]
        if not body:
            raise ValueError("Домашнее задание пустое.")
        target = user | {"group_id": state.get("hw_publish_group") or user["group_id"]}
        draft = await create_draft(self.db, self.ai, target, body, state.pop("prompt_subject", ""))
        state["draft"] = asdict(draft) | {"key": token_hex(12), "file_id": message.document.file_id if message.document else None}
        return self.preview(state, tz)

    @staticmethod
    def due(value, tz):
        return datetime.fromtimestamp(value, tz).strftime("%d.%m.%Y %H:%M") if value else "без срока"

    def preview(self, state, tz):
        draft = state.get("draft")
        if not draft:
            raise ValueError("Нет черновика.")
        group_id = state.get("hw_publish_group")
        back = f"admin_group.{group_id}" if group_id else "homework"
        editing = bool(draft.get("edit_id"))
        title = "Изменить задание" if editing else "Черновик ДЗ"
        buttons = [[("Предмет", "hw_subject"), ("Срок", "hw_due")], [("Изменить текст", "hw_body")],
                   [("Сохранить изменения" if editing else "Опубликовать группе", "hw_save")]]
        return Screen(f"{title}\nПредмет: {draft['subject'] or 'укажите предмет'}\n"
                      f"Срок: {self.due(draft['due'], tz)}\n{draft['body']}\n{draft['note']}",
                      buttons, back=back, reopen_target="hw_preview")
