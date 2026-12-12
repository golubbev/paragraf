from app.study.files import Fragment


PART_LIMIT = 5000
TOTAL_LIMIT = 100000


def prepare_upload(name, fragments, file_id):
    parts = []
    sources = []
    used = part_size = 0
    truncated = False
    for fragment in fragments:
        body = fragment.body.strip()
        if not body:
            continue
        if used >= TOTAL_LIMIT:
            truncated = True
            break
        if used + len(body) > TOTAL_LIMIT:
            body = body[:TOTAL_LIMIT - used]
            truncated = True
        used += len(body)
        location = fragment.location[:100] or "Текст"
        while body:
            cut = min(len(body), PART_LIMIT)
            if cut < len(body):
                cut = max(body.rfind(" ", PART_LIMIT - 400, cut), PART_LIMIT - 400)
            item, body = body[:cut].strip(), body[cut:].lstrip()
            if sources and part_size + len(item) + 32 > PART_LIMIT:
                parts.append(sources)
                sources, part_size = [], 0
            if item:
                sources.append([location, item])
                part_size += len(item) + 32
    if sources:
        parts.append(sources)
    if not parts:
        raise ValueError("В документе нет читаемого текста.")
    return {"name": name, "parts": parts, "file_id": file_id, "truncated": truncated}


def upload_parts(upload):
    if "parts" in upload:
        return upload["parts"]
    return prepare_upload(upload["name"], [Fragment("Текст", upload["text"])], upload.get("file_id"))["parts"]


def reference(sources, index):
    if not 1 <= index <= len(sources):
        raise ValueError("Не удалось связать ответ с документом. Попробуйте ещё раз.")
    location, text = sources[index - 1]
    excerpt = " ".join(text.split())
    return f"{location}\n{excerpt[:240]}" + ("…" if len(excerpt) > 240 else "")
