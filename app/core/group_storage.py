import asyncio
from base64 import urlsafe_b64encode
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
from secrets import token_bytes
from time import time
from urllib.parse import urlsplit
from uuid import uuid4

from app.core.cloud_storage import DriveStore, seal, snapshot_key
from app.core.db import encode


logger = logging.getLogger(__name__)
TABLES = ("disciplines", "schedule_versions", "lessons", "schedule_overrides", "events", "materials",
          "group_homework", "quizzes", "attendance_roster", "attendance_roster_exclusions", "attendance",
          "elder_deputies", "grade_batches", "grade_records")


def directory(settings, group_id):
    path = settings.db_path.parent / "groups" / str(int(group_id))
    if path.resolve() != path:
        raise ValueError("Папка группы должна находиться внутри хранилища бота.")
    return path


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.resolve() != path:
        raise ValueError("Файл группы должен находиться внутри хранилища бота.")
    temp = path.with_name(f".{path.name}.{uuid4().hex}")
    try:
        temp.write_bytes(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def material_key(file_id):
    return sha256(file_id.encode()).hexdigest()


def cache_material(settings, group_id, file_id, data):
    path = directory(settings, group_id) / "files" / (material_key(file_id) + ".bin")
    atomic_write(path, data)


class GroupStorage:
    def __init__(self, db, settings, client):
        self.db = db
        self.settings = settings
        self.client = client
        self.connection_lock = asyncio.Lock()
        self.drive = None
        self.key = None
        credentials = (settings.drive_folder_id, settings.drive_client_id, settings.drive_client_secret.get_secret_value(),
                       settings.drive_refresh_token.get_secret_value())
        if any(credentials):
            try:
                if not all(credentials):
                    raise ValueError("Настройки Google Drive заполнены частично.")
                self.key = snapshot_key(settings.group_backup_key.get_secret_value())
                self.drive = DriveStore(*credentials, client)
            except ValueError as error:
                logger.warning("Google Drive не подключён. %s", error)

    async def connect(self, folder, client_id, secret, token):
        if folder.startswith("https://"):
            url = urlsplit(folder)
            pattern = re.fullmatch(r"/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]+)/?", url.path)
            if url.netloc != "drive.google.com" or not pattern:
                raise ValueError("Укажите ссылку на папку Google Drive или её ID.")
            folder = pattern[1]
        if not re.fullmatch(r"[A-Za-z0-9._-]{10,250}", client_id) or not re.fullmatch(r"[A-Za-z0-9._-]{10,300}", secret) or not re.fullmatch(r"[A-Za-z0-9_./~+\-]{10,2500}", token):
            raise ValueError("Проверьте Client ID, Client Secret и Refresh Token.")
        async with self.connection_lock:
            drive = DriveStore(folder, client_id, secret, token, self.client)
            await drive.verify_folder()
            encoded = self.settings.group_backup_key.get_secret_value() or urlsafe_b64encode(token_bytes(32)).decode()
            key = snapshot_key(encoded)
            self.settings.save_drive(folder, client_id, secret, token, encoded)
            self.drive, self.key = drive, key

    async def collect(self, group_id):
        async with self.db.engine.connect() as conn:
            await conn.exec_driver_sql("BEGIN")

            async def rows(sql):
                result = await conn.exec_driver_sql(sql, (group_id,))
                return [dict(row) for row in result.mappings()]

            snapshot = {name: await rows(f"SELECT * FROM {name} WHERE group_id=? ORDER BY rowid") for name in TABLES}
            groups = await rows("SELECT * FROM groups WHERE id=?")
            snapshot["group"] = groups[0] if groups else None
            snapshot["members"] = await rows("SELECT id,role FROM users WHERE group_id=? ORDER BY id")
            snapshot["chats"] = await rows("SELECT chat_id,title,active,format FROM chats WHERE group_id=? ORDER BY chat_id")
            snapshot["material_chunks"] = await rows("SELECT c.* FROM material_chunks c JOIN materials m "
                                                      "ON m.id=c.material_id WHERE m.group_id=? ORDER BY c.id")
            snapshot["homework_status"] = await rows("SELECT s.* FROM group_homework_status s JOIN group_homework h "
                                                      "ON h.id=s.homework_id WHERE h.group_id=? ORDER BY s.rowid")
            return snapshot

    async def sync(self):
        for item in await self.db.rows("SELECT id FROM groups ORDER BY id"):
            try:
                await self.sync_group(item["id"])
            except Exception as error:
                logger.warning("Синхронизация группы не выполнена. %s", type(error).__name__)

    async def sync_group(self, group_id):
        drive, key = self.drive, self.key
        data = await self.collect(group_id)
        if not data["group"]:
            return
        base = directory(self.settings, group_id)
        wanted = {material_key(item["file_id"]) for item in data["materials"] if item.get("file_id")}
        for item in data["materials"]:
            if item.get("file_id"):
                item["archive_file"] = material_key(item["file_id"]) + ".enc"
        payload = encode({"schema": 1, **data}).encode()
        current = base / "snapshot.json"
        digest = sha256(payload).hexdigest()
        if not current.is_file() or await asyncio.to_thread(current.read_bytes) != payload:
            await asyncio.to_thread(atomic_write, current, payload)

        marker = base / ".drive-sync.json"
        try:
            sync = json.loads(await asyncio.to_thread(marker.read_bytes)) if marker.exists() else {}
        except (ValueError, OSError):
            sync = {}
        if drive and sync.get("destination") != drive.folder:
            sync = {"destination": drive.folder}
        uploaded = set(sync.get("files", ()))
        if drive:
            for name in sorted(uploaded - wanted):
                await drive.discard(group_id, name + ".enc")
                uploaded.remove(name)
                sync["files"] = sorted(uploaded)
                await asyncio.to_thread(atomic_write, marker, encode(sync).encode())
            for name in sorted(wanted - uploaded):
                path = base / "files" / (name + ".bin")
                if path.is_file() and path.resolve() == path and path.stat().st_size <= 50_000_000:
                    original = await asyncio.to_thread(path.read_bytes)
                    encrypted = await asyncio.to_thread(seal, key, group_id, original)
                    await drive.put(group_id, encrypted, name + ".enc")
                    uploaded.add(name)
                    sync["files"] = sorted(uploaded)
                    await asyncio.to_thread(atomic_write, marker, encode(sync).encode())
            if sync.get("digest") != digest:
                encrypted = await asyncio.to_thread(seal, key, group_id, payload)
                await drive.put(group_id, encrypted)
                sync["digest"] = digest
                await asyncio.to_thread(atomic_write, marker, encode(sync).encode())
        for path in (base / "files").glob("*.bin"):
            if path.stem not in wanted and path.resolve() == path and time() - path.stat().st_mtime > 600:
                path.unlink()
