from contextlib import closing
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from io import BytesIO
import re
from zoneinfo import ZoneInfo

from icalendar import Calendar
from openpyxl import load_workbook
from pypdf import PdfReader
from dateutil.rrule import rrulestr

from app.schedule.models import Event, Lesson
from app.study.files import PDF_LOCK, check_file


COLUMNS = ["date", "number", "start", "end", "subject", "teacher", "room", "status"]


def parse_day(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    value = str(value).strip()
    if "." in value:
        return datetime.strptime(value, "%d.%m.%Y").date()
    return date.fromisoformat(value)


def parse_clock(value) -> time:
    if isinstance(value, datetime):
        return value.time()
    if isinstance(value, time):
        return value
    return datetime.strptime(str(value).strip().replace(".", ":"), "%H:%M").time()


def row_lesson(fields, timezone):
    if len(fields) < 5:
        raise ValueError("Ожидаются дата, номер, начало, конец и дисциплина")
    date_, number, start, end, subject, teacher, room, status = (list(fields) + [None] * 8)[:8]
    return Lesson.from_local(parse_day(date_), parse_clock(start), parse_clock(end), int(number),
                             str(subject or ""), timezone, str(teacher or ""), str(room or ""), str(status or "normal"))


def read_import(name, data, timezone: ZoneInfo, group="", mime=None, week_anchor: date | None = None):
    ext = check_file(name, data, mime)
    if ext == ".xlsx":
        book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = book.active
            if (sheet.max_row or 0) > 5000 or (sheet.max_column or 0) > 30:
                raise ValueError("Превышен лимит строк или столбцов")
            iterator = sheet.iter_rows(max_row=min(sheet.max_row or 5000, 5000), max_col=11, values_only=True)
            header = [str(x or "").lower().strip() for x in next(iterator)]
            dated = header[:5] == COLUMNS[:5]
            recurring = header[:11] == ["from", "to", "weekday", "parity", *COLUMNS[1:]]
            if not (dated or recurring):
                raise ValueError("Используйте шаблон расписания из README")
            output = []
            for row in iterator:
                if not any(value is not None for value in row):
                    continue
                if dated:
                    output.append(row_lesson(row, timezone))
                else:
                    first, last = map(parse_day, row[:2])
                    weekday, parity = int(row[2]), str(row[3] or "all").lower()
                    if not 1 <= weekday <= 7 or not 0 <= (last - first).days <= 370 or parity not in {"all", "odd", "even"}:
                        raise ValueError("Некорректный диапазон, день или чётность")
                    anchor = week_anchor or date(first.year if first.month >= 9 else first.year - 1, 9, 1)
                    anchor -= timedelta(days=anchor.weekday())
                    for offset in range((last - first).days + 1):
                        day = first + timedelta(days=offset)
                        odd = ((day - anchor).days // 7) % 2 == 0
                        if day.isoweekday() == weekday and (parity == "all" or odd == (parity == "odd")):
                            output.append(row_lesson((day, *row[4:]), timezone))
        finally:
            book.close()
    elif ext == ".ics":
        output = ical_lessons(data, timezone)
    elif ext == ".pdf":
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted or len(reader.pages) > 60:
            raise ValueError("Неподдерживаемый PDF")
        lines = [line.strip() for page in reader.pages for line in (page.extract_text() or "").splitlines()]
        records = [line.split("|") for line in lines if re.match(r"^(?:\d{4}-\d\d-\d\d|\d\d\.\d\d\.\d{4})\s*\|", line)]
        output = [row_lesson(row, timezone) for row in records] if records else college_pdf(data, group, timezone)
    else:
        raise ValueError("Ожидается XLSX, текстовый PDF или ICS")
    return validate(output)


def validate(output):
    if not output or len(output) > 5000 or len({lesson.slot for lesson in output}) != len(output):
        raise ValueError("Пустое расписание, слишком много занятий или повторяющиеся пары")
    return sorted(output, key=lambda lesson: (lesson.starts, lesson.number))


def merge_published_schedules(sources, timezone):
    """Prefer a file whose named period covers the lesson date."""
    days = {}
    grace = timedelta(days=7)
    for first, last, lessons in sources:
        dated = [(datetime.fromtimestamp(lesson.starts, timezone).date(), lesson) for lesson in lessons]
        if not any(first <= day <= last for day, _ in dated):
            raise ValueError("Даты в PDF расходятся с названием файла. Сохранено прежнее расписание.")
        for day, lesson in dated:
            if not first - grace <= day <= last + grace:
                raise ValueError("Даты в PDF расходятся с названием файла. Сохранено прежнее расписание.")
            rank = int(not first <= day <= last)
            days.setdefault(day, {}).setdefault(rank, []).append(lesson)
    merged = {}
    for candidates in days.values():
        for lesson in candidates[min(candidates)]:
            if lesson.slot in merged and merged[lesson.slot] != lesson:
                raise ValueError("В архиве две версии одной пары. Сохранено прежнее расписание.")
            merged[lesson.slot] = lesson
    return validate(list(merged.values()))


def ical_lessons(data, timezone):
    calendar = Calendar.from_ical(data)
    local_events = []
    for event in calendar.walk("VEVENT"):
        start, end = event.decoded("DTSTART"), event.decoded("DTEND")
        if not isinstance(start, datetime) or not isinstance(end, datetime):
            raise ValueError("Для каждой пары ICS нужны начало и конец с временем")
        start = start.astimezone(timezone) if start.tzinfo else start.replace(tzinfo=timezone)
        end = end.astimezone(timezone) if end.tzinfo else end.replace(tzinfo=timezone)
        if event.get("RECURRENCE-ID") or event.get("RDATE"):
            raise ValueError("Для отдельных замен разверните ICS или загрузите XLSX")
        dates = [start]
        if rule := event.get("RRULE"):
            expanded = rrulestr(rule.to_ical().decode(), dtstart=start)
            dates = expanded.between(start, start + timedelta(days=370), inc=True)
        exceptions = event.get("EXDATE", [])
        if not isinstance(exceptions, list):
            exceptions = [exceptions]
        excluded = {item.dt for part in exceptions for item in part.dts}
        for occurrence in dates:
            if occurrence not in excluded:
                local_events.append((occurrence, occurrence + (end - start), event))
    counts = {}
    output = []
    for start, end, event in sorted(local_events, key=lambda item: item[0]):
        day = start.date()
        counts[day] = counts.get(day, 0) + 1
        number = int(event.get("X-LESSON-NUMBER", counts[day]))
        status = "cancelled" if event.get("STATUS") == "CANCELLED" else "normal"
        output.append(Lesson.from_local(day, start.time(), end.time(), number, str(event.get("SUMMARY", "")),
                                        timezone, room=str(event.get("LOCATION", "")), status=status))
    return output


DATE_MARK = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\s*(ПОНЕДЕЛЬНИК|ВТОРНИК|СРЕДА|ЧЕТВЕРГ|ПЯТНИЦА|СУББОТА|ВОСКРЕСЕНЬЕ)", re.I)
TIME_MARK = re.compile(r"(?<!\d)(\d{1,2}[.:]\d{2})\s*[-–]\s*(\d{1,2}[.:]\d{2})(?!\d)")


def college_pdf(data, group, timezone):
    import pypdfium2 as pdfium

    if not group:
        raise ValueError("Укажите код группы из заголовка официального PDF")
    output = []
    bounds = None
    number_x = None
    with PDF_LOCK, pdfium.PdfDocument(data) as document:
        if len(document) > 60:
            raise ValueError("Слишком много страниц PDF")
        for page in document:
            with closing(page), closing(page.get_textpage()) as text:
                body = text.get_text_range()
                labels = re.findall(r"(?m)\b\d{2}-[\w]+-\d{1,3}\b", body)
                if labels:
                    positions = [(text.get_charbox(body.index(label))[0], label) for label in dict.fromkeys(labels)]
                    positions.sort()
                    match = [i for i, (_, label) in enumerate(positions) if label.casefold() == group.casefold()]
                    if len(match) != 1:
                        raise ValueError("Группа из привязки отсутствует в официальном PDF")
                    index = match[0]
                    number_x = text.get_charbox(body.index("№"))[0]
                    rooms = sorted(text.get_charbox(m.start())[0] for m in re.finditer(r"Ауд\.", body, re.I))
                    if len(rooms) != len(positions):
                        raise ValueError("Не распознаны колонки аудиторий в PDF.")
                    # Room headers are centered in the narrow columns between groups.
                    left = rooms[index-1] + 18 if index else number_x + 59
                    room_left = rooms[index] - 8
                    bounds = (left, room_left, rooms[index] + 18)
                days = []
                for item in DATE_MARK.finditer(body):
                    day = parse_day(item[1])
                    box = text.get_charbox(item.start())
                    if number_x is not None and box[0] < number_x:
                        days.append((box[1], day))
                days.sort(reverse=True)
                if not days or bounds is None:
                    raise ValueError("В PDF не распознаны заголовки группы или даты")
                slots = numbered_rows(text, body, number_x)
                buckets = split_days(days, slots)
                for (_, day), day_slots in zip(days, buckets):
                    for y, number in day_slots:
                        time_text = text.get_text_bounded(number_x + 9, y - 6, number_x + 58, y + 5)
                        timing = TIME_MARK.search(time_text)
                        if not timing:
                            continue
                        x1, room_left, right = bounds
                        lines = text.get_text_bounded(x1, y - 3, room_left, y + 4).splitlines()
                        lines = [" ".join(line.split()) for line in lines if line.strip()]
                        room = " ".join(text.get_text_bounded(room_left, y - 5, right, y + 5).split())
                        subject_line = next((line for line in lines if re.search(r"\((?:Урок|Занятие|Сем\.?|Лек\.?|Лекция|Пр\.?|Практ\.?|Практика|ПЗ)\)|отмен|замена", line, re.I)), None)
                        if not subject_line:
                            if lines and any(ch.isalpha() for ch in lines[0]):
                                subject_line = lines[0]
                            else:
                                continue
                        teacher_lines = text.get_text_bounded(x1, y - 8, room_left, y + 1).splitlines()
                        teacher = next((" ".join(line.split()) for line in teacher_lines if re.fullmatch(
                            r"\s*[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+\s*", line)), "")
                        subject = re.sub(r"\s*\((?:Урок|Занятие)\)\s*$", "", subject_line, flags=re.I)
                        status = "cancelled" if "отмен" in subject.lower() else "replaced" if "замена" in subject.lower() else "normal"
                        output.append(row_lesson((day, number, timing[1], timing[2], subject, teacher, room, status), timezone))
    return validate(output)


def numbered_rows(text, body, number_x):
    # PDFium can concatenate numbers from different rows ("51").
    # Read each glyph at its position in the number column.
    slots = []
    for item in re.finditer(r"[1-9]", body):
        left, bottom, _, top = text.get_charbox(item.start())
        if number_x - 2 <= left < number_x + 8:
            slots.append(((bottom + top) / 2, int(item[0])))
    return sorted(slots, reverse=True)


def split_days(days, slots):
    """Match date bands to ascending pair numbers on pages without repeated headers."""
    @lru_cache(maxsize=None)
    def partition(day, start):
        if day == len(days):
            return (0, []) if start == len(slots) else (float("inf"), [])
        best = (float("inf"), [])
        boundary = days[day][0]
        for end in range(start, min(start + 9, len(slots)) + 1):
            segment = slots[start:end]
            numbers = [number for _, number in segment]
            if any(first >= second for first, second in zip(numbers, numbers[1:])):
                break
            if end < len(slots) and slots[end][0] > boundary + 10:
                continue
            if segment and segment[-1][0] < boundary - 25:
                continue
            score, next_bands = partition(day + 1, end)
            distance = abs(segment[-1][0] - boundary) if segment else 8
            if score + distance < best[0]:
                best = (score + distance, [segment, *next_bands])
        return best

    _, groups = partition(0, 0)
    if not groups:
        raise ValueError("Не удалось однозначно связать номера пар и даты PDF.")
    return groups


def exam_pdf(data, group, source_id, timezone):
    check_file("exams.pdf", data)
    pdf = PdfReader(BytesIO(data))
    if pdf.is_encrypted or len(pdf.pages) > 30:
        raise ValueError("Неподдерживаемый экзаменационный PDF.")
    events = []
    for page_number, page in enumerate(pdf.pages):
        lines = (page.extract_text(extraction_mode="layout") or "").splitlines()
        header = next(((i, line) for i, line in enumerate(lines) if "гр." in line and "ауд" in line), None)
        if not header:
            raise ValueError("Не распознаны заголовки таблицы экзаменов.")
        header_row, label = header
        groups = list(re.finditer(r"гр\.\s*(\d{2}-[\w]+-\d{1,3})", label, re.I))
        active = [i for i, match in enumerate(groups) if match[1].casefold() == group.casefold()]
        if len(active) != 1:
            raise ValueError("Выбранной группы нет в таблице экзаменов.")
        index = active[0]
        before = groups[0].start() - 3
        after = label.lower().index("ауд") - 4
        centers = [(item.start() + item.end()) // 2 for item in groups]
        edges = [before] + [(a + b) // 2 for a, b in zip(centers, centers[1:])] + [after]
        dates = []
        starts = []
        for i, line in enumerate(lines[header_row+1:], header_row+1):
            if found := re.match(r"^\s*(\d{2}\.\d{2}\.\d{4})\b", line):
                dates.append((i, parse_day(found[1])))
            if clock := re.search(r"(?<![\d.])(?:[01]?\d|2[0-3])[.:][0-5]\d(?![\d.])", line[13:27]):
                starts.append((i, parse_clock(clock[0]), "КОНСУЛЬТАЦИЯ" in line[:before].upper()))
        if not dates or not starts:
            raise ValueError("В таблице не распознаны даты или время экзаменов.")
        consultation_dates = {}
        for index_, _, consult in starts:
            if consult:
                nearest = min(dates, key=lambda item: abs(item[0] - index_))
                if abs(nearest[0] - index_) > 3:
                    raise ValueError("Дата консультации неоднозначна.")
                consultation_dates[index_] = nearest
        for offset, (index_, clock, consult) in enumerate(starts):
            left = (starts[offset-1][0] + index_) // 2 + 1 if offset else max(header_row+1, index_-3)
            right = (index_ + starts[offset+1][0]) // 2 + 1 if offset+1 < len(starts) else min(len(lines), index_+4)
            if consult:
                date_row, day = consultation_dates[index_]
                left = min(date_row, index_)
                if offset+1 < len(starts):
                    right = min(right, starts[offset+1][0])
                area = [line[before:after].strip() for line in lines[left:right]]
                kind = "Консультация"
            else:
                preceding = max((i for i in consultation_dates if i < index_), default=header_row)
                following = min((i for i in consultation_dates if i > index_), default=len(lines))
                candidates = [item for item in dates if preceding < item[0] < following and item not in consultation_dates.values()]
                if len({item[1] for item in candidates}) != 1:
                    raise ValueError("Не удалось однозначно определить дату экзамена.")
                _, day = candidates[0]
                if following in consultation_dates:
                    right = min(right, consultation_dates[following][0], following)
                area = [line[edges[index]:edges[index+1]].strip() for line in lines[left:right]]
                # A timetable row belongs to the group whose discipline cell contains the text.
                if not any(item and len(item) > 3 for item in area):
                    continue
                if not any("ЭКЗАМЕН" in line[:before].upper() for line in lines[max(preceding+1,left-2):min(following,right+2)]):
                    raise ValueError("Не распознана строка экзамена.")
                kind = "Экзамен"
            subject = re.sub(r"-\s+", "-", " ".join(part for part in area if part)).replace("￾", "-")
            if not subject or len(subject) < 4:
                continue
            stamp = int(datetime.combine(day, clock, timezone).timestamp())
            events.append(Event(f"{source_id}:{page_number}:{index_}", f"{kind} · {subject[:140]}", stamp))
    if not events:
        raise ValueError("Для группы нет однозначно распознанных экзаменов.")
    return events
