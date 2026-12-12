from dataclasses import asdict
from datetime import date, datetime, time, timedelta
import hashlib
import json
import re
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import httpx

from app.core.db import DB, encode, utc_now
from app.schedule.importers import read_import, validate
from app.schedule.models import Event, Lesson


OFFICIAL = "https://kzn.rpa-mu.ru/raspisanie-zanyatij"
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{20,100}")
PERIOD = re.compile(r"(\d\d\.\d\d)\s*[-–]\s*(\d\d\.\d\d)")
MAX_SOURCE_BYTES = 10 * 1024 * 1024


def window(day: date, tz, days=1):
    return int(datetime.combine(day, time.min, tz).timestamp()), int(datetime.combine(day + timedelta(days=days), time.min, tz).timestamp())


class OfficialProvider:
    def __init__(self, client: httpx.AsyncClient, tz: str):
        self.client = client
        self.tz = ZoneInfo(tz)

    async def fetch(self, url):
        for attempt in range(2):
            try:
                return await self._fetch(url)
            except (httpx.NetworkError, httpx.TimeoutException):
                if attempt:
                    raise

    async def _fetch(self, url):
        timeout = httpx.Timeout(15, connect=8)
        for _ in range(5):
            parsed = urlparse(str(url))
            if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in {None, 443} or parsed.hostname not in {
                "kzn.rpa-mu.ru", "drive.google.com", "drive.usercontent.google.com",
            }:
                raise ValueError("Неподдерживаемый адрес расписания")
            async with self.client.stream("GET", url, follow_redirects=False, timeout=timeout) as response:
                if response.is_redirect:
                    url = response.url.join(response.headers["location"])
                    continue
                response.raise_for_status()
                result = bytearray()
                async for block in response.aiter_bytes():
                    result.extend(block)
                    if len(result) > MAX_SOURCE_BYTES:
                        raise ValueError("Файл источника превышает 10 МБ")
                return bytes(result)
        raise ValueError("Слишком много перенаправлений")

    @staticmethod
    def drive_id(url):
        parsed = urlparse(url)
        identifier = parsed.path.rstrip("/").rsplit("/", 1)[-1]
        if parsed.scheme != "https" or parsed.hostname != "drive.google.com" or not DRIVE_ID.fullmatch(identifier):
            raise ValueError("Неверная ссылка на открытую папку Google Диска")
        return identifier

    async def roots(self):
        page = BeautifulSoup(await self.fetch(OFFICIAL), "html.parser")
        roots = {}
        for panel in page.select(".panel"):
            heading = panel.select_one("h3")
            if not heading:
                continue
            tit = heading.get_text(" ", strip=True)
            for item in panel.select("a[href]"):
                text = item.get_text(" ", strip=True)
                if tit == "Колледж (СПО)" and text in {"На базе 9 классов", "На базе 11 классов"}:
                    roots[text.split()[2]] = self.drive_id(item["href"])
                elif tit == "Расписание экзаменов" and text == "Колледж (СПО)":
                    roots["Экзамены"] = self.drive_id(item["href"])
        if len(roots) < 2:
            raise ValueError("Структура официальной страницы изменилась")
        return roots

    async def university_links(self):
        page = BeautifulSoup(await self.fetch(OFFICIAL), "html.parser")
        links = {}
        sections = {
            "Факультет высшего образования (бакалавриат, специалитет)": "Бакалавриат и специалитет",
            "Факультет высшего образования (магистратура)": "Магистратура",
        }
        for panel in page.select(".panel"):
            heading = panel.select_one("h3")
            title = sections.get(heading.get_text(" ", strip=True)) if heading else None
            if not title:
                continue
            for item in panel.select("a[href]"):
                label = item.get_text(" ", strip=True)
                if label in {"Очная форма", "Очно-заочная форма", "Заочная форма"}:
                    folder = self.drive_id(item["href"])
                    links[f"{title} · {label.lower()}"] = f"https://drive.google.com/drive/folders/{folder}"
        if not links:
            raise ValueError("Раздел высшего образования в архиве не найден.")
        return links

    async def listing(self, folder):
        if not DRIVE_ID.fullmatch(folder):
            raise ValueError("Некорректная папка Drive")
        page = BeautifulSoup(await self.fetch(f"https://drive.google.com/drive/folders/{folder}"), "html.parser")
        listing = {}
        for item in page.select("[data-id][data-tooltip]"):
            label = item["data-tooltip"]
            if DRIVE_ID.fullmatch(item["data-id"]):
                listing[item["data-id"]] = label
        if not listing:
            raise ValueError("Папка источника пуста или недоступна")
        return listing

    async def course_folders(self, base, major):
        roots = await self.roots()
        if base not in roots or base == "Экзамены" or not re.fullmatch(r"\d{2}\.\d{2}\.\d{2}", major):
            raise ValueError("Неизвестная ветка или специальность")
        majors = await self.listing(roots[base])
        matches = [key for key, name in majors.items() if name.startswith(major + " ")]
        if len(matches) != 1:
            raise ValueError("Специальность не найдена в указанной ветке")
        return await self.listing(matches[0])

    async def lessons(self, binding):
        courses = await self.course_folders(binding["base"], binding["major"])
        candidates = [key for key, name in courses.items() if re.match(rf"^{binding['course']}\s+курс\b", name, re.I)]
        if len(candidates) != 1:
            raise ValueError("Курс не найден в официальной папке")
        files = await self.listing(candidates[0])
        return await self._lesson_files(files, binding["pattern"], binding["group"])

    async def _lesson_files(self, files, pattern, group):
        if not pattern or len(pattern) > 70:
            raise ValueError("Укажите короткую подстроку имени PDF потока")
        today = datetime.now(self.tz).date()
        term_start = today.year if today.month >= 8 else today.year - 1

        def parse_short(value):
            day, month = map(int, value.split("."))
            return date(term_start + int(month < 8), month, day)

        selected = []
        for file_id, name in files.items():
            found = PERIOD.search(name)
            if name.lower().endswith(".pdf pdf") and pattern.casefold() in name.casefold() and found:
                first, last = map(parse_short, found.groups())
                if first <= today + timedelta(days=35) and last >= today - timedelta(days=7):
                    selected.append((first, last, name, file_id))
        if not selected or len(selected) > 8:
            raise ValueError("Нет однозначной подборки PDF для указанного потока и периода")
        from app.schedule.importers import merge_published_schedules

        parsed_sources = []
        for first, last, name, file_id in sorted(selected):
            lessons = await self.download_schedule(file_id, name[:-4], group)
            parsed_sources.append((first, last, lessons))
        return merge_published_schedules(parsed_sources, self.tz)

    async def download_schedule(self, file_id, name, group):
        if not DRIVE_ID.fullmatch(file_id):
            raise ValueError("Неверный ID PDF")
        import asyncio
        data = await self.fetch(f"https://drive.google.com/uc?export=download&id={file_id}")
        return await asyncio.to_thread(read_import, name, data, self.tz, group)

    async def exams(self, match, group):
        if not match or len(match) > 100:
            raise ValueError("Укажите точную подстроку имени экзаменационного PDF")
        import asyncio
        from app.schedule.importers import exam_pdf
        roots = await self.roots()
        listing = await self.listing(roots["Экзамены"])
        found = [(key, name) for key, name in listing.items() if match.casefold() in name.casefold() and name.lower().endswith(".pdf pdf")]
        if len(found) != 1:
            raise ValueError("Подстрока должна соответствовать одному экзаменационному PDF")
        file_id, _ = found[0]
        data = await self.fetch(f"https://drive.google.com/uc?export=download&id={file_id}")
        return await asyncio.to_thread(exam_pdf, data, group, file_id, self.tz)


class Schedule:
    def __init__(self, db: DB):
        self.db = db

    async def publish(self, group_id, lessons, label, *, binding=None):
        lessons = validate(lessons)
        async with self.db.transaction() as conn:
            current = (await conn.exec_driver_sql(
                "SELECT slot, starts, ends, number, subject, teacher, room, status FROM lessons WHERE group_id=?",
                (group_id,))).mappings()
            before = {row["slot"]: dict(row) for row in current}
            overrides = (await conn.exec_driver_sql(
                "SELECT payload FROM schedule_overrides WHERE group_id=?", (group_id,))).scalars().all()
            change = {lesson.slot: asdict(lesson) for lesson in lessons}
            if label == "официальный источник":
                first, last = min(change)[:10], max(change)[:10]
                change.update({slot: lesson for slot, lesson in before.items() if not first <= slot[:10] <= last})
            for override in overrides:
                row = json.loads(override)
                change[row["slot"]] = row
            digest = hashlib.sha256(encode(change).encode()).hexdigest()
            stamp = utc_now()
            latest = (await conn.exec_driver_sql(
                "SELECT id,digest,label FROM schedule_versions WHERE group_id=? ORDER BY id DESC LIMIT 1", (group_id,))).mappings().first()
            if binding is not None:
                await conn.exec_driver_sql("UPDATE groups SET source=? WHERE id=?", (encode(binding), group_id))
            if latest and latest["digest"] == digest and latest["label"] == label:
                await conn.exec_driver_sql("UPDATE schedule_versions SET stamp=? WHERE id=?", (stamp, latest["id"]))
                return 0
            result = await conn.exec_driver_sql(
                "INSERT INTO schedule_versions(group_id,stamp,label,digest) VALUES(?,?,?,?)", (group_id, stamp, label, digest))
            version = result.lastrowid
            await conn.exec_driver_sql("DELETE FROM lessons WHERE group_id=?", (group_id,))
            await conn.exec_driver_sql("INSERT INTO lessons(group_id,version_id,slot,starts,ends,number,subject,teacher,room,status) "
                                       "VALUES(?,?,?,?,?,?,?,?,?,?)",
                                       [(group_id, version, *(row[field] for field in Lesson.__dataclass_fields__)) for row in change.values()])
            await conn.exec_driver_sql("INSERT OR IGNORE INTO disciplines(group_id,name) VALUES(?,?)",
                                       [(group_id, subject) for subject in sorted({row["subject"] for row in change.values()})])
            count = 0
            if before:
                count = sum(before.get(key) != change.get(key) and ((change.get(key) or before.get(key))["starts"] >= stamp)
                            for key in before.keys() | change.keys())
            if count:
                await conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO outbox(user_id,due,expires,key,payload) "
                    "SELECT id,?,?,? || id,? FROM users WHERE group_id=?",
                    (stamp, stamp + 7200, f"schedule:{version}:", encode({"kind": "schedule", "text": f"Расписание обновилось. Изменений: {count}."}), group_id))
                await conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO chat_outbox(chat_id,due,expires,key,payload) "
                    "SELECT chat_id,?,?,? || chat_id,? FROM chats WHERE group_id=? AND active=1",
                    (stamp, stamp + 7200, f"schedule:{version}:",
                     encode({"kind": "schedule", "text": f"Расписание обновилось. Изменений: {count}."}), group_id))
            return count

    async def override(self, group_id, lesson):
        async with self.db.transaction() as conn:
            existing = (await conn.exec_driver_sql(
                "SELECT slot,starts,ends,number,subject,teacher,room,status FROM lessons WHERE group_id=? AND slot=?",
                (group_id, lesson.slot))).mappings().first()
            await conn.exec_driver_sql(
                "INSERT OR REPLACE INTO schedule_overrides VALUES(?,?,?)",
                (group_id, lesson.slot, encode(asdict(lesson))))
            version_query = await conn.exec_driver_sql(
                "SELECT id FROM schedule_versions WHERE group_id=? ORDER BY id DESC LIMIT 1", (group_id,))
            version = version_query.scalar()
            if version is None:
                result = await conn.exec_driver_sql(
                    "INSERT INTO schedule_versions(group_id,stamp,label,digest) VALUES(?,?,?,?)",
                    (group_id, utc_now(), "ручная правка", ""))
                version = result.lastrowid
            await conn.exec_driver_sql(
                "INSERT INTO lessons(group_id,version_id,slot,starts,ends,number,subject,teacher,room,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(group_id,slot) DO UPDATE SET "
                "starts=excluded.starts,ends=excluded.ends,number=excluded.number,subject=excluded.subject,"
                "teacher=excluded.teacher,room=excluded.room,status=excluded.status",
                (group_id, version, *asdict(lesson).values()))
            await conn.exec_driver_sql("INSERT OR IGNORE INTO disciplines(group_id,name) VALUES(?,?)", (group_id, lesson.subject))

            if existing and dict(existing) != asdict(lesson) and lesson.starts >= utc_now():
                stamp = utc_now()
                digest = hashlib.sha256(encode(asdict(lesson)).encode()).hexdigest()[:12]
                await conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO outbox(user_id,due,expires,key,payload) "
                    "SELECT id,?,?,? || id,? FROM users WHERE group_id=?",
                    (stamp, stamp + 7200, f"override:{group_id}:{digest}:",
                     encode({"kind": "schedule", "text": f"Расписание обновилось: {lesson.subject}."}), group_id))
                await conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO chat_outbox(chat_id,due,expires,key,payload) "
                    "SELECT chat_id,?,?,? || chat_id,? FROM chats WHERE group_id=? AND active=1",
                    (stamp, stamp + 7200, f"override:{group_id}:{digest}:",
                     encode({"kind": "schedule", "text": f"Расписание обновилось: {lesson.subject}."}), group_id))

    async def events(self, group_id, events):
        async with self.db.transaction() as conn:
            for event in events:
                await conn.exec_driver_sql(
                    "INSERT INTO events(group_id,external_id,title,starts) VALUES(?,?,?,?) ON CONFLICT(group_id,external_id) "
                    "DO UPDATE SET title=excluded.title,starts=excluded.starts",
                    (group_id, event.external_id, event.title, event.starts))

    async def period(self, group, day, tz, days=1):
        left, right = window(day, tz, days)
        return await self.db.rows("SELECT * FROM lessons WHERE group_id=? AND starts>=? AND starts<? ORDER BY starts,number",
                                  (group, left, right))

    async def period_covered(self, group, day, tz, days=1):
        left, right = window(day, tz, days)
        bounds = await self.db.one("SELECT min(starts) AS first,max(starts) AS last FROM lessons WHERE group_id=?",
                                   (group,))
        return bounds["first"] is not None and bounds["first"] < right and bounds["last"] >= left
