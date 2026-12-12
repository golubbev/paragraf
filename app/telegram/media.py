import asyncio
from io import BytesIO

from app.ai.adapters import Media
from app.study.files import Fragment, InvalidFile, check_file, clean_image, extract, scan_pages


class LimitedStream(BytesIO):
    def __init__(self, limit):
        super().__init__()
        self.limit = limit

    def write(self, data):
        if self.tell() + len(data) > self.limit:
            raise InvalidFile("Файл превышает лимит")
        return super().write(data)


async def download(bot, file, limit):
    if not file:
        raise InvalidFile("Прикрепите файл.")
    api = getattr(getattr(bot, "session", None), "api", None)
    allowed = limit if getattr(api, "is_local", False) else min(limit, 20_000_000)
    size = getattr(file, "file_size", None)
    if size is not None and size > allowed:
        raise InvalidFile(f"Для этого подключения доступна загрузка до {allowed / 1_000_000:g} МБ на файл.")
    stream = LimitedStream(allowed)
    await bot.download(file, destination=stream, timeout=30)
    return stream.getvalue()


async def document(bot, message, limit):
    doc = message.document
    if not doc:
        raise InvalidFile("Прикрепите файл")
    data = await download(bot, doc, limit)
    ext = check_file(doc.file_name, data, doc.mime_type, limit)
    return ext, data, doc.file_name


async def study_input(bot, ai, message, user, limit, media_confirmed=False):
    if message.document:
        ext, data, name = await document(bot, message, limit)
        contents = await asyncio.to_thread(extract, ext, data)
        if any(fragment.body.strip() for fragment in contents):
            return name, contents
        if ext == ".pdf" and media_confirmed and user["ai_allowed"] and list(ai.routes("vision")):
            images = await asyncio.to_thread(scan_pages, data)
            output = []
            async with asyncio.timeout(90):
                for i, image in enumerate(images, 1):
                    text = await ai.vision(Media(image, "image/jpeg", "page.jpg"), f"user:{user['id']}", consent=True)
                    output.append(Fragment(f"стр. {i}", text))
            return name, output
        raise InvalidFile("В PDF нет читаемого текста. Для скана используйте «Фото и голос» или введите текст.")
    if message.photo or message.voice:
        if not media_confirmed:
            raise InvalidFile("Для отправки файла в облачный API сначала откройте «Фото и голос».")
        mode = "vision" if message.photo else "audio"
        if not user["ai_allowed"] or not list(ai.routes(mode)):
            raise InvalidFile("Облачное распознавание сейчас недоступно. Введите текст.")
        item = message.photo[-1] if message.photo else message.voice
        if message.voice and (item.duration > 180 or item.mime_type not in {None, "audio/ogg", "audio/opus", "application/ogg"}):
            raise InvalidFile("Принимаются голосовые OGG до трёх минут.")
        raw = await download(bot, item, limit)
        scope = f"user:{user['id']}"
        if message.photo:
            raw = await asyncio.to_thread(clean_image, raw)
            body = await ai.vision(Media(raw, "image/jpeg", "photo.jpg"), scope, consent=True)
            return "Фото", [Fragment("фото", body)]
        if not raw.startswith(b"OggS"):
            raise InvalidFile("Не распознана сигнатура OGG")
        body = await ai.transcribe(Media(raw, "audio/ogg", "voice.ogg"), scope, consent=True)
        return "Голосовое", [Fragment("аудио", body)]
    if not message.text:
        raise InvalidFile("Введите текст или загрузите учебный файл")
    return "Материал", [Fragment("текст", message.text)]
