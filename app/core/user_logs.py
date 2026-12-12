from contextvars import ContextVar
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


actor = ContextVar("telegram_log_actor", default=None)
RECORD = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} \w+ \S+ (?:\[tg_user=(\d+)\] )?")


class UserFormatter(logging.Formatter):
    def format(self, record):
        record.actor = actor.get() or "-"
        # A multiline exception belongs to its first line, even if it quotes a date.
        return super().format(record).replace("\n", "\n ")


def remove_records(text, uid):
    kept = []
    deleting = False
    count = 0
    for line in text.splitlines(keepends=True):
        if match := RECORD.match(line):
            deleting = match[1] == str(uid)
            count += int(deleting)
        if not deleting:
            kept.append(line)
    return "".join(kept), count


def clear(data_dir, uid):
    path = (Path(data_dir) / "bot.log").resolve()
    handler = next((item for item in logging.getLogger().handlers
                    if getattr(item, "baseFilename", None) == str(path)), None)
    if handler:
        handler.acquire()
    try:
        if handler and handler.stream:
            handler.stream.close()
            handler.stream = None
        count = 0
        files = [path, *(path.with_name(f"bot.log.{index}") for index in range(1, 5))]
        for file in files:
            if not file.is_file():
                continue
            clean, removed = remove_records(file.read_text(encoding="utf-8", errors="surrogateescape"), uid)
            if not removed:
                continue
            with NamedTemporaryFile(mode="w", encoding="utf-8", errors="surrogateescape", dir=file.parent,
                                    prefix=".log.", delete=False) as output:
                temporary = Path(output.name)
                output.write(clean)
            try:
                os.replace(temporary, file)
            finally:
                temporary.unlink(missing_ok=True)
            count += removed
        return count
    finally:
        if handler:
            handler.release()
