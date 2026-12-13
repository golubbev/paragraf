from contextlib import asynccontextmanager, closing
import asyncio
from datetime import datetime, UTC
import json
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory

from alembic import command
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.settings import ROOT, Settings


def utc_now() -> int:
    return int(datetime.now(UTC).timestamp())


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def migrate(settings: Settings) -> None:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["database_url"] = settings.sqlite_url()
    command.upgrade(config, "head")


class DB:
    def __init__(self, settings: Settings):
        self.engine = create_async_engine(settings.sqlite_url(async_driver=True), connect_args={"timeout": 10})

        @event.listens_for(self.engine.sync_engine, "connect")
        def pragmas(connection, _):
            cursor = connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.close()

    async def close(self):
        await self.engine.dispose()

    @asynccontextmanager
    async def transaction(self):
        async with self.engine.connect() as conn:
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                await conn.rollback()
                raise
            else:
                await conn.commit()

    async def rows(self, sql, args=()):
        async with self.engine.connect() as conn:
            return [dict(row) for row in (await conn.exec_driver_sql(sql, args)).mappings()]

    async def one(self, sql, args=()):
        rows = await self.rows(sql, args)
        return rows[0] if rows else None

    async def write(self, sql, args=()):
        async with self.transaction() as conn:
            result = await conn.exec_driver_sql(sql, args)
            return result.lastrowid


def checked_copy(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise FileNotFoundError(source)
    with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as src, \
            closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Копия SQLite повреждена")


def restore(settings: Settings, source: Path) -> None:
    with closing(sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Копия SQLite повреждена.")
        version_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='alembic_version'").fetchone()
        if not version_table:
            raise ValueError("Файл не является резервной копией бота.")
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        if version not in {(f"{i:04}",) for i in range(1, 22)}:
            raise ValueError("Для этой версии копии требуется совместимая версия проекта.")
    if settings.db_path.exists():
        backup(settings)
    checked_copy(source, settings.db_path)
    migrate(settings)


def backup(settings: Settings) -> Path:
    folder = settings.db_path.parent / "backups"
    folder.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = folder / f"bot-{stamp}.sqlite3"
    temp = path.with_suffix(".tmp")
    try:
        checked_copy(settings.db_path, temp)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    for old in sorted(folder.glob("bot-*.sqlite3"), reverse=True)[14:]:
        old.unlink()
    return path


def reset_data(settings: Settings) -> None:
    directory = settings.db_path.parent
    for child in ("backups", "groups"):
        path = directory / child
        if path.exists() and path.resolve() != path:
            raise ValueError(f"Папка {child} указывает за пределы хранилища.")
    with TemporaryDirectory(prefix="paragraf-reset-", dir=directory) as fresh_dir:
        fresh = settings.model_copy(update={"data_dir": Path(fresh_dir)})
        migrate(fresh)
        for suffix in ("-wal", "-shm", "-journal"):
            (directory / (settings.db_path.name + suffix)).unlink(missing_ok=True)
        fresh.db_path.replace(settings.db_path)
    for path in directory.iterdir():
        if path.is_file() and (path.name == "preview.py" or re.fullmatch(r"bot\.log(?:\.\d+)?", path.name)):
            path.unlink()
    for name in ("backups", "groups"):
        path = directory / name
        if path.is_dir():
            shutil.rmtree(path)


async def backup_async(settings: Settings) -> Path:
    return await asyncio.to_thread(backup, settings)
