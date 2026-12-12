from contextlib import closing
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePath
import re
from threading import RLock
from zipfile import ZipFile
from xml.etree import ElementTree

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from PIL import Image, ImageOps
from pypdf import PdfReader


class InvalidFile(ValueError):
    pass


@dataclass(frozen=True)
class Fragment:
    location: str
    body: str


MIMES = {
    ".pdf": {"application/pdf"}, ".ics": {"text/calendar", "application/ics"},
    ".docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
    ".xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    ".pptx": {"application/vnd.openxmlformats-officedocument.presentationml.presentation"},
    ".txt": {"text/plain"},
}
MAX_PAGES = 60
PDF_LOCK = RLock()


def check_file(name: str, data: bytes, mime: str | None = None, limit=10 * 1024 * 1024) -> str:
    if not name or len(name) > 160 or any(ord(char) < 32 or char in "/\\:" for char in name):
        raise InvalidFile("Небезопасное имя файла")
    ext = PurePath(name).suffix.lower()
    if not data or len(data) > limit or ext not in MIMES:
        raise InvalidFile("Проверьте размер и формат файла")
    if mime and mime not in MIMES[ext] | {"application/octet-stream", "application/zip"}:
        raise InvalidFile("Тип файла не соответствует расширению")
    if ext == ".pdf" and not data.startswith(b"%PDF-"):
        raise InvalidFile("Отсутствует сигнатура PDF")
    if ext == ".ics" and not data.lstrip(b"\xef\xbb\xbf\r\n ").startswith(b"BEGIN:VCALENDAR"):
        raise InvalidFile("Отсутствует сигнатура ICS")
    if ext in {".docx", ".xlsx", ".pptx"}:
        if not data.startswith(b"PK\x03\x04"):
            raise InvalidFile("Отсутствует сигнатура Office")
        with ZipFile(BytesIO(data)) as archive:
            items = archive.infolist()
            if len(items) > 1500 or sum(item.file_size for item in items) > 100 * 1024 * 1024:
                raise InvalidFile("Превышен лимит распаковки")
            for item in items:
                path = item.filename.lower()
                if path.endswith(".xml") and item.file_size > 8 * 1024 * 1024:
                    raise InvalidFile("Слишком большой раздел документа.")
                if ("vbaproject" in path or "/activex/" in path or "/embeddings/" in path
                        or path.startswith("/") or ".." in path.split("/") or item.flag_bits & 1):
                    raise InvalidFile("Неподдерживаемое содержимое Office")
            required = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}[ext]
            if required not in archive.namelist():
                raise InvalidFile("Повреждённая структура Office")
    return ext


def extract(ext: str, data: bytes) -> list[Fragment]:
    if ext == ".txt":
        try:
            return [Fragment("текст", data.decode("utf-8-sig"))]
        except UnicodeDecodeError as error:
            raise InvalidFile("Сохраните TXT в кодировке UTF-8.") from error
    if ext == ".pptx":
        return slides(data)
    if ext == ".pdf":
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted or len(reader.pages) > MAX_PAGES:
            raise InvalidFile("PDF зашифрован или содержит более 60 страниц")
        return [Fragment(f"стр. {i}", page.extract_text() or "") for i, page in enumerate(reader.pages, 1)]
    if ext == ".docx":
        doc = Document(BytesIO(data))
        sections = []
        location = "начало"
        for item in doc.iter_inner_content():
            if isinstance(item, Paragraph):
                if item.style and item.style.name.startswith("Heading"):
                    location = item.text[:100]
                sections.append(Fragment(location, item.text))
            elif isinstance(item, Table):
                sections.extend(Fragment(location, " | ".join(cell.text for cell in row.cells)) for row in item.rows)
        return sections
    if ext == ".xlsx":
        book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            sections = []
            for sheet in book.worksheets:
                if (sheet.max_row or 0) > 5000 or (sheet.max_column or 0) > 100:
                    raise InvalidFile("Слишком большой лист XLSX")
                for index, row in enumerate(sheet.iter_rows(max_row=min(sheet.max_row or 5000, 5000), max_col=min(sheet.max_column or 100, 100), values_only=True), 1):
                    body = " | ".join(str(cell) for cell in row if cell is not None)
                    if body:
                        sections.append(Fragment(f"{sheet.title}, строка {index}", body))
            return sections
        finally:
            book.close()
    raise InvalidFile("Формат не подходит для учебных материалов")


def slides(data):
    with ZipFile(BytesIO(data)) as archive:
        paths = sorted((int(match[1]), path) for path in archive.namelist()
                       if (match := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", path)))
        presentation = office_xml(archive, "ppt/presentation.xml")
        rel_key = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        slide_ids = [item.get(rel_key) for item in presentation.iter()
                     if item.tag.split("}")[-1] == "sldId"]
        allowed = {path for _, path in paths}
        ordered = [path for _, path in paths]
        if slide_ids:
            rels = office_xml(archive, "ppt/_rels/presentation.xml.rels")
            targets = {}
            for item in rels:
                target = item.get("Target", "")
                path = target[1:] if target.startswith("/") else f"ppt/{target}"
                if path in allowed and item.get("TargetMode") != "External":
                    targets[item.get("Id")] = path
            if any(not identifier or identifier not in targets for identifier in slide_ids):
                raise InvalidFile("Повреждены ссылки на слайды презентации.")
            ordered = [targets[identifier] for identifier in slide_ids]
        if not ordered or len(ordered) > MAX_PAGES:
            raise InvalidFile("Нужна презентация PPTX с числом слайдов от 1 до 60.")
        paragraphs = "{http://schemas.openxmlformats.org/drawingml/2006/main}p"
        text = "{http://schemas.openxmlformats.org/drawingml/2006/main}t"
        fragments = []
        for index, path in enumerate(ordered, 1):
            root = office_xml(archive, path)
            lines = ["".join(node.text or "" for node in para.iter(text)) for para in root.iter(paragraphs)]
            fragments.append(Fragment(f"слайд {index}", "\n".join(filter(None, lines))))
        return fragments


def office_xml(archive, path):
    try:
        if archive.getinfo(path).file_size > 1024 * 1024:
            raise InvalidFile("Служебный XML презентации слишком большой.")
        raw = archive.read(path)
        if b"<!DOCTYPE" in raw.replace(b"\x00", b"").upper():
            raise InvalidFile("Презентация использует нестандартный XML.")
        return ElementTree.fromstring(raw)
    except (ElementTree.ParseError, KeyError) as error:
        raise InvalidFile("Не удалось прочитать структуру презентации.") from error


def clean_image(data: bytes, *, max_side: int = 1800, output_format: str = "JPEG") -> bytes:
    with Image.open(BytesIO(data)) as source:
        if source.format not in {"JPEG", "PNG", "WEBP"} or source.width * source.height > 20_000_000:
            raise InvalidFile("Нужна фотография JPEG, PNG или WebP до 20 мегапикселей")
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((max_side, max_side))
        result = BytesIO()
        image.save(result, output_format, quality=83)
        return result.getvalue()


def scan_pages(data: bytes) -> list[bytes]:
    import pypdfium2 as pdfium

    with PDF_LOCK, pdfium.PdfDocument(data) as document:
        if len(document) > 3:
            raise InvalidFile("Разделите скан на PDF до трёх страниц")
        images = []
        for page in document:
            with closing(page):
                scale = min(2, 1800 / max(page.get_size()))
                with closing(page.render(scale=scale)) as bitmap:
                    output = BytesIO()
                    bitmap.to_pil().convert("RGB").save(output, "JPEG", quality=83)
                    images.append(output.getvalue())
        return images
