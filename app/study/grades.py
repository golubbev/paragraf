import asyncio
from contextlib import suppress
from pathlib import Path
import json
import re
import subprocess
from tempfile import TemporaryDirectory

from PIL import UnidentifiedImageError

from app.core import beta
from app.core.db import encode, utc_now
from app.core.settings import ROOT
from app.study.attendance import alphabet_key
from app.study.files import clean_image


GRADE = re.compile(r"(?:[2-5](?:[+-])?|незач[её]т|зач[её]т|н/а)", re.I)
NAME_WORD = re.compile(r"[а-яёa-z]{2,}", re.I)
ROW_NUMBER = re.compile(r"^(?:[№#]\s*)?\d+(?:[.)](?=\s|[^\d])|(?=\s))\s*")
TABLE_LABEL = re.compile(r"^(?:ведомость|итого|всего|дата|дисциплина|предмет|преподаватель|подпись|"
                         r"группа|семестр|фамилия\s+имя|фио|оценк[аи])\b", re.I)
DATE = re.compile(r"\b\d{1,2}\s*[./]\s*\d{1,2}(?:\s*[./]\s*\d{2,4})?\b")
GRADE_TRANSLATION = str.maketrans("−–", "--")


def grade_text(value):
    value = value.strip().casefold().translate(GRADE_TRANSLATION)
    value = re.sub(r"\bне\s+зач[её]т\b", "незачёт", value)
    return re.sub(r"\bн\s*/\s*а\b", "н/а", value)


def grade_value(value):
    value = grade_text(value)
    if not GRADE.fullmatch(value):
        raise ValueError("Допустимы оценки 2–5, «зачёт», «незачёт» и «н/а».")
    return value.replace("зачет", "зачёт")


async def windows_ocr(data):
    try:
        png = await asyncio.to_thread(clean_image, data, max_side=2400, output_format="PNG")
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("Не удалось открыть фото. Пришлите JPEG или PNG.") from exc
    with TemporaryDirectory(prefix="paragraph-grade-") as directory:
        image = Path(directory) / "photo.png"
        image.write_bytes(png)
        try:
            process = await asyncio.create_subprocess_exec(
                "powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(ROOT / "scripts/ocr_grades.ps1"),
                str(image), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            raise ValueError("OCR Windows недоступен. Можно ввести оценки вручную.") from exc
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 18)
        except BaseException:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            raise
        if process.returncode != 0:
            raise ValueError("OCR Windows не смог прочитать фото. Можно ввести оценки вручную.")
        try:
            return json.loads(output.decode("utf-8-sig"))
        except ValueError as exc:
            raise ValueError("Не удалось прочитать результат распознавания. Пришлите фото ещё раз.") from exc


def row_words(words):
    lines = []
    for word in sorted(words, key=lambda item: item["y"]):
        first = lines[-1][0] if lines else word
        if not lines or word["y"] - first["y"] > max(4, min(first["h"], word["h"]) * 0.65):
            lines.append([])
        lines[-1].append(word)
    return [" ".join(word["text"] for word in sorted(line, key=lambda item: item["x"])) for line in lines]


def name_key(value):
    return " ".join(re.findall(r"[а-яa-z0-9_]+", value.casefold().replace("ё", "е")))


def photo_rows(lines, roster):
    """Keep ambiguous recognized rows in the draft for explicit human review."""
    result = []
    for line in lines:
        content = ROW_NUMBER.sub("", line.strip(), count=1)
        if TABLE_LABEL.match(content):
            continue
        tokens = [token.strip("()[]{}.,:;|«»") for token in grade_text(DATE.sub(" ", content)).split()]
        scores = [token for token in tokens if GRADE.fullmatch(token)]
        key = f" {name_key(content)} "
        aliases = set(re.findall(r"(?<!\w)@[a-z0-9_]+", content.casefold()))
        found = [row for row in roster if (
            (row["fio"] and f" {name_key(row['fio'])} " in key) or row["alias"].casefold() in aliases
        )]
        if not found and not (NAME_WORD.search(content) and (scores or content != line.strip())):
            continue
        match = found[0] if len(found) == 1 else None
        uid = match["telegram_id"] if match else None
        if not match:
            issue = "Не удалось определить студента."
        elif not uid:
            issue = "У участника нет связанного аккаунта."
        elif len(scores) > 1:
            issue = "В строке найдено несколько оценок."
        elif not scores:
            issue = "Оценка не прочиталась."
        else:
            issue = ""
        result.append(dict(raw=line[:150], uid=uid, label=match["name"] if match else "",
                           student_id=match["id"] if match else None, issue=issue,
                           grade=grade_value(scores[0]) if len(scores) == 1 else ""))
    return result


async def publish(db, user, draft, audience):
    entries = draft["rows"]
    if not entries or any(not item["uid"] or not item["grade"] for item in entries):
        raise ValueError("Разберите все строки перед публикацией.")
    stamp = utc_now()
    group_id = user["group_id"]
    batch = draft["id"]
    subject = draft["subject"]
    recipients = set(item["uid"] for item in entries)
    async with db.transaction() as conn:
        permitted = await conn.exec_driver_sql(
            "SELECT 1 FROM groups g JOIN users u ON u.group_id=g.id WHERE g.id=? AND g.elder_id=u.id "
            "AND u.id=? AND NOT EXISTS(SELECT 1 FROM user_bans WHERE user_id=u.id)", (group_id, user["id"]))
        if not permitted.first():
            raise ValueError("Публиковать оценки может староста этой группы.")
        inserted = await conn.exec_driver_sql(
            "INSERT OR IGNORE INTO grade_batches(id,group_id,published_at) VALUES(?,?,?)",
            (batch, group_id, stamp))
        if not inserted.rowcount:
            return len(recipients)
        bindings = {(entry.get("student_id"), entry["uid"]) for entry in entries if (entry.get("student_id") or 0) < 0}
        if bindings:
            current = await conn.exec_driver_sql(
                "SELECT -id,telegram_id FROM attendance_roster WHERE group_id=?", (group_id,))
            if not bindings.issubset({tuple(row) for row in current}):
                raise ValueError("Аккаунт участника изменился. Откройте его строку в черновике оценок и укажите получателя заново.")
        for uid in recipients:
            eligible = await conn.exec_driver_sql(
                f"SELECT 1 FROM users u WHERE u.id=? AND u.group_id=? AND {beta.AUDIENCE}",
                (uid, group_id, *audience))
            if not eligible.first():
                raise ValueError("Доступ одного из получателей изменился. Проверьте строки перед отправкой.")
        for item in entries:
            await conn.exec_driver_sql(
                "INSERT INTO grade_records(group_id,user_id,subject,subject_key,grade,published_at,batch) "
                "VALUES(?,?,?,?,?,?,?)", (group_id, item["uid"], subject, subject.casefold(), grade_value(item["grade"]),
                                          stamp, batch))
        for uid in recipients:
            await conn.exec_driver_sql(
                "INSERT INTO outbox(user_id,due,expires,key,payload) VALUES(?,?,?,?,?)",
                (uid, stamp, stamp + 7 * 86400, f"grade:{batch}:{uid}",
                 encode({"kind": "grade", "group": group_id,
                         "text": "Появились новые оценки. Выберите предмет в разделе «Мои оценки»."})))
    return len(recipients)


async def subjects(db, user):
    records = await db.rows(
        "SELECT min(id) AS id,subject,subject_key FROM grade_records WHERE group_id=? AND user_id=? GROUP BY subject_key",
        (user["group_id"], user["id"]))
    return sorted(records, key=lambda row: alphabet_key(row["subject"]))


async def by_subject(db, user, record_id):
    return await db.rows(
        "SELECT subject,grade,published_at FROM grade_records WHERE group_id=? AND user_id=? AND subject_key="
        "(SELECT subject_key FROM grade_records WHERE id=? AND user_id=? AND group_id=?) ORDER BY id DESC",
        (user["group_id"], user["id"], record_id, user["id"], user["group_id"]))
