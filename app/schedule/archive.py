import asyncio
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
import re
from time import monotonic

import httpx
import pypdfium2 as pdfium

from app.schedule.importers import merge_published_schedules, read_import
from app.schedule.service import PERIOD
from app.study.files import PDF_LOCK


CODE = re.compile(r"(?:\d{2}\s*[-–]\s*)?к?(?P<major>юро?|пдо?)[\s-]*(?P<cohort>\d{2})\s*[-–]\s*0*(?P<number>\d{1,2})", re.I)
UNIVERSITY_PROGRAMS = {"бюр": "40.03.01", "снб": "40.05.01", "спд": "40.05.02",
                       "ссэ": "40.05.03", "сспд": "40.05.04", "мюр": ""}
ACADEMIC_STEM = r"(?:бЮР|сНБ|сПД|сСЭ|сСПД|мЮР)"
ACADEMIC_CODE = re.compile(
    rf"(?:\d{{2}}\s*[-–]\s*)?(?P<track>{ACADEMIC_STEM})(?P<form>оз|о|з|в)(?P<cohort>\d{{2}})"
    r"\s*[-–]\s*0*(?P<number>\d{1,2})", re.I)
PDF_CODE = re.compile(rf"\b\d{{2}}-(?:к(?:ЮР|ПД)о?|{ACADEMIC_STEM}(?:оз|о|з|в))\d{{2}}-\d{{1,2}}\b", re.I)
MAJORS = {"ю": "40.02.04", "п": "40.02.02"}


def group_key(value):
    match = CODE.fullmatch(value.strip())
    if match and int(match["number"]):
        return match["major"][0].lower(), int(match["cohort"]), int(match["number"])
    match = ACADEMIC_CODE.fullmatch(value.strip())
    if match and int(match["number"]):
        form = "в" if match["form"].lower() == "оз" else match["form"].lower()
        return f"{match['track'].lower()}/{form}", int(match["cohort"]), int(match["number"])
    raise ValueError("Введите код группы, например ПД26-4, бЮРо26-1 или мЮРо25-1.")


def short_group(value):
    major, year, number = group_key(value)
    if major not in MAJORS:
        return re.sub(r"^\d{2}\s*[-–]\s*", "", value.strip())
    return f"{'ЮР' if major == 'ю' else 'ПД'}{year:02d}-{number}"


def find_group_code(value):
    """Find a group code inside a chat title or message."""
    for pattern in (ACADEMIC_CODE, CODE):
        for match in re.finditer(rf"(?<!\w){pattern.pattern}(?!\w)", value or "", re.I):
            try:
                group_key(match[0])
            except ValueError:
                continue
            return match[0]
    return None


def pdf_groups(data):
    if not data.startswith(b"%PDF-"):
        raise ValueError("Архив вернул файл в неожиданном формате.")
    with PDF_LOCK, pdfium.PdfDocument(data) as document:
        if not len(document) or len(document) > 60:
            raise ValueError("Необычный размер PDF расписания.")
        with closing(document[0]) as page, closing(page.get_textpage()) as text:
            return set(PDF_CODE.findall(text.get_text_range()))


def published_window(name, academic_year):
    found = PERIOD.search(name)
    if not name.lower().endswith(".pdf pdf"):
        return None

    def day(value):
        number, month = map(int, value.split("."))
        return date(academic_year + int(month < 8), month, number)

    try:
        if found:
            start, end = map(day, found.groups())
        else:
            dates = re.findall(r"(?<![\d.])\d{2}\.\d{2}(?![\d.])", name)
            if len(dates) != 1:
                return None
            start = end = day(dates[0])
    except ValueError:
        return None
    return (start, end) if start <= end else None


class Archive:
    """Resolve the group from PDF headers; file names only narrow the search."""

    def __init__(self, official):
        self.official = official
        self.memo = {}
        self.lock = asyncio.Lock()

    async def cached(self, key, get, ttl=300):
        saved = self.memo.get(key)
        if saved and saved[0] > monotonic():
            return saved[1]
        value = await get()
        self.memo = {item: cached for item, cached in self.memo.items() if cached[0] > monotonic()}
        if len(self.memo) >= 55:
            del self.memo[next(iter(self.memo))]
        if isinstance(key, tuple) and key[0] == "document":
            documents = [item for item in self.memo if isinstance(item, tuple) and item[0] == "document"]
            size = sum(len(self.memo[item][1][0]) for item in documents) + len(value[0])
            while size > 16 * 1024 * 1024 and documents:
                size -= len(self.memo.pop(documents.pop(0))[1][0])
        self.memo[key] = monotonic() + ttl, value
        return value

    async def group(self, query, *, today=None):
        major, cohort, _ = identity = group_key(query)
        tz = self.official.tz
        today = today or datetime.now(tz).date()
        term = today.year if today.month >= 8 else today.year - 1
        course = (term % 100 - cohort) % 100 + 1
        if not 1 <= course <= (4 if major in MAJORS else 6):
            raise ValueError("По году набора группа не относится к текущим курсам учебного заведения.")
        async with self.lock:
            candidates = (await self.files(MAJORS[major], course, today, term) if major in MAJORS
                          else await self.university_files(major, course, today, term))
            if not candidates:
                raise ValueError("В архиве пока нет файлов на ближайшие даты для этого курса.")
            sources = defaultdict(list)
            limit = asyncio.Semaphore(4)

            async def load(candidate):
                key, name, first, last = candidate

                async def fetch():
                    async with limit:
                        data = await self.official.fetch(f"https://drive.google.com/uc?export=download&id={key}")
                    return data, await asyncio.to_thread(pdf_groups, data)

                try:
                    data, codes = await self.cached(("document", key), fetch, ttl=600)
                except (ValueError, OSError, RuntimeError, httpx.HTTPError):
                    return None
                return data, codes, name, first, last

            hits = await asyncio.gather(*(load(candidate) for candidate in candidates))
            failed = sum(hit is None for hit in hits)
            if failed:
                raise ValueError("Не все файлы архива открылись. Сохранено прежнее расписание.")
            for hit in hits:
                if hit is None:
                    continue
                data, codes, name, first, last = hit
                for code in codes:
                    if group_key(code) == identity:
                        sources[code].append((data, name, first, last))
            # The abbreviated code must not silently select between distinct sets.
            exact = [code for code in sources if code.casefold() == query.strip().casefold()]
            chosen = exact or sorted(sources)
            if len(chosen) > 1:
                raise ValueError("Есть несколько совпадений. Введите полный код из шапки расписания: " + ", ".join(chosen))
            if not chosen:
                raise ValueError("Такой группы нет в PDF на ближайшие даты. Проверьте код группы.")
            code = chosen[0]
            parsed_sources = []
            for data, name, first, last in sources[code]:
                parsed = await asyncio.to_thread(read_import, name, data, tz, code)
                parsed_sources.append((first, last, parsed))
            return code, merge_published_schedules(parsed_sources, tz)

    async def files(self, major, course, today, term):
        roots = await self.cached("roots", self.official.roots)
        return await self.course_files([roots[base] for base in ("9", "11") if base in roots],
                                       major, course, today, term)

    async def university_files(self, major, course, today, term):
        track, form = major.split("/")
        links = await self.cached("university_links", self.official.university_links)
        degree = "Магистратура" if track.startswith("м") else "Бакалавриат и специалитет"
        form_name = {"о": "очная форма", "в": "очно-заочная форма", "з": "заочная форма"}[form]
        url = links.get(f"{degree} · {form_name}")
        if not url:
            return []
        folder = self.official.drive_id(url)
        return await self.course_files([folder], UNIVERSITY_PROGRAMS[track], course, today, term)

    async def course_files(self, folders, major, course, today, term):
        async def listing(folder):
            return await self.cached(("listing", folder), lambda: self.official.listing(folder))

        found = []
        for folder in folders:
            majors = await listing(folder)
            for mid, label in majors.items():
                if major and not label.startswith(major + " "):
                    continue
                if not label.endswith("Shared folder"):
                    continue
                for cid, title in (await listing(mid)).items():
                    if re.match(rf"^{course}\s+курс\b", title, re.I):
                        upcoming, earlier = [], []
                        for key, name in (await listing(cid)).items():
                            period = published_window(name, term)
                            if not period or period[0] > today + timedelta(days=35):
                                continue
                            entry = (key, name[:-4], *period)
                            if period[1] >= today - timedelta(days=7):
                                upcoming.append(entry)
                            elif period[1] >= today - timedelta(days=60):
                                earlier.append(entry)
                        if upcoming:
                            found.extend(upcoming)
                        elif earlier:
                            most_recent = max(row[3] for row in earlier)
                            found.extend(row for row in earlier if row[3] == most_recent)
        return sorted(found, key=lambda row: (not row[2] <= today <= row[3], abs((row[2]-today).days), row[1]))[:32]
