import argparse
import asyncio
from contextlib import suppress
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError
import httpx

from app.ai.router import AIRouter
from app.core.cloud_storage import snapshot_key, unseal
from app.core.db import DB, backup, migrate, reset_data, restore, utc_now
from app.core.group_storage import GroupStorage
from app.core.ios_widget import IOSWidget
from app.core.instance import instance_lock
from app.core.jobs import Jobs
from app.core.settings import Settings
from app.core.user_logs import UserFormatter
from app.miniapp import start_mini_app
from app.render.cards import Renderer
from app.schedule.service import OfficialProvider, Schedule
from app.telegram.bot import TelegramApp
from app.telegram.emoji import CustomEmoji
from app.telegram.guard import UpdateGuard
from app.telegram.network import MonitorConnection


def log_setup(data_dir):
    handler = RotatingFileHandler(data_dir / "bot.log", maxBytes=1_000_000, backupCount=4, encoding="utf-8")
    handler.setFormatter(UserFormatter("%(asctime)s %(levelname)s %(name)s [tg_user=%(actor)s] %(message)s"))
    root = logging.getLogger()
    for existing in root.handlers[:]:
        root.removeHandler(existing)
        existing.close()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in ("aiogram", "apscheduler", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


async def run(settings, check=False):
    db = DB(settings)
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            ai = AIRouter(db, settings, client)
            if check:
                await db.one("SELECT count(*) AS n FROM material_fts")
                print("OK: SQLite WAL, FTS5, конфигурация ИИ. Сетевых вызовов не было.")
                return
            value = settings.bot_token.get_secret_value()
            if not value:
                raise ValueError("Укажите BOT_TOKEN в локальном .env. Для проверки используйте --check.")
            session = AiohttpSession(api=TelegramAPIServer.from_base(
                settings.telegram_local_api_url, is_local=True)) if settings.telegram_local_api_url else None
            bot = Bot(value, session=session)
            try:
                schedule = Schedule(db)
                official = OfficialProvider(client, settings.tz_default)
                renderer = Renderer()
                emoji = CustomEmoji()
                if settings.custom_emoji:
                    await emoji.load(bot, settings.emoji_set)
                    if settings.news_emoji_set.casefold() != settings.emoji_set.casefold():
                        await emoji.load(bot, settings.news_emoji_set, prefer=True)
                me = await bot.get_me()
                settings.bot_username = me.username or ""
                jobs = Jobs(bot, db, schedule, official, settings, renderer=renderer, emoji=emoji)
                jobs.group_storage = GroupStorage(db, settings, client)
                jobs.scheduler.add_job(jobs.group_storage.sync, "interval", minutes=2)
                jobs.ios_widget = IOSWidget(db, schedule, settings, client)
                jobs.scheduler.add_job(jobs.ios_widget.sync, "interval", minutes=2)
                bot.session.middleware.register(MonitorConnection(jobs))
                app = TelegramApp(bot, db, schedule, official, ai, jobs, renderer, settings, emoji=emoji)
                dispatcher = Dispatcher()
                dispatcher.update.outer_middleware(UpdateGuard(ai.traffic, settings.telegram_updates_per_second))
                dispatcher.include_router(app.router)
                dispatcher.errors.register(app.on_error)
                await db.write("UPDATE outbox SET status='uncertain' WHERE status='sending'")
                await db.write("UPDATE chat_outbox SET status='uncertain' WHERE status='sending'")
                with suppress(TelegramAPIError):
                    await jobs.maintain_groups()
                jobs.scheduler.start()
                dashboard = asyncio.create_task(ai.traffic.watch(ai.queue))
                mini_app = None
                try:
                    if settings.mini_app_url:
                        try:
                            mini_app = await start_mini_app(db, settings, app)
                        except OSError:
                            logging.getLogger(__name__).exception("Не удалось запустить Mini App на локальном порту")
                            settings.mini_app_url = ""
                    await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types(),
                                                   tasks_concurrency_limit=48, close_bot_session=False)
                finally:
                    if mini_app:
                        await mini_app.cleanup()
                    dashboard.cancel()
                    with suppress(asyncio.CancelledError, OSError):
                        await dashboard
                    jobs.scheduler.shutdown(wait=False)
            finally:
                await bot.session.close()
    finally:
        await db.close()


def main():
    parser = argparse.ArgumentParser(description="Подготовка к парам")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true")
    group.add_argument("--backup", action="store_true")
    group.add_argument("--restore", type=Path)
    group.add_argument("--reset-data", action="store_true", help="Удалить рабочие данные и создать пустую базу")
    group.add_argument("--decrypt-snapshot", type=Path, help="Открыть файл .enc из Google Drive")
    group.add_argument("--reset-provider", choices=["groq", "cerebras", "gemini", "cloudflare", "openrouter"])
    parser.add_argument("--output", type=Path, help="Новый файл для расшифрованного снимка")
    args = parser.parse_args()
    settings = Settings()
    if args.decrypt_snapshot:
        if not args.output:
            parser.error("Укажите --output для расшифрованного снимка.")
        try:
            key = snapshot_key(settings.group_backup_key.get_secret_value())
            if args.decrypt_snapshot.stat().st_size > 60_000_000:
                raise ValueError("Размер снимка превышает 60 МБ.")
            data = unseal(key, args.decrypt_snapshot.read_bytes())
            with args.output.open("xb") as file:
                file.write(data)
        except Exception:
            parser.exit(2, "Снимок не открыт. Проверьте файл, ключ и путь для результата.\n")
        return
    if args.output:
        parser.error("--output работает вместе с --decrypt-snapshot.")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        with instance_lock(settings.db_path.with_suffix(".lock")):
            if args.reset_data:
                reset_data(settings)
                print("Создана пустая база. Рабочие данные, журналы и резервные копии удалены.")
                return
            log_setup(settings.data_dir)
            if args.restore:
                if args.restore.resolve() == settings.db_path:
                    raise ValueError("Укажите файл резервной копии, отличный от рабочей БД.")
                restore(settings, args.restore)
                print("База восстановлена.")
            elif args.backup:
                print(backup(settings))
            else:
                migrate(settings)
                if args.reset_provider:
                    async def clear():
                        db = DB(settings)
                        try:
                            if args.reset_provider in {"gemini", "cloudflare"}:
                                await db.write("DELETE FROM ai_provider_state WHERE provider=? OR provider GLOB ?",
                                               (args.reset_provider, args.reset_provider + ":*"))
                            else:
                                await db.write("DELETE FROM ai_provider_state WHERE provider=?", (args.reset_provider,))
                            await db.write("INSERT INTO audit_events(stamp,kind) VALUES(?,'provider reset')", (utc_now(),))
                        finally:
                            await db.close()
                    asyncio.run(clear())
                else:
                    asyncio.run(run(settings, args.check))
    except (RuntimeError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    except TelegramAPIError as error:
        parser.exit(2, f"Telegram Bot API: {type(error).__name__}. Проверьте сеть и BOT_TOKEN.\n")


if __name__ == "__main__":
    main()
