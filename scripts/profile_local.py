"""Measure the Windows process with a local fixture and no external API calls."""

import argparse
import asyncio
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, time
from pathlib import Path
import tempfile
from time import perf_counter, process_time
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
import httpx

from app.ai.router import AIRouter
from app.core.db import DB, migrate
from app.core.jobs import Jobs
from app.core.settings import Settings
from app.render.cards import Renderer
from app.schedule.models import Lesson
from app.schedule.service import OfficialProvider, Schedule
from app.study.files import Fragment
from app.study.service import save_material, search
from app.telegram.bot import TelegramApp


class ProcessMemory(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
        *[(name, ctypes.c_size_t) for name in (
            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
            "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")],
    ]


def working_set():
    sample = ProcessMemory()
    sample.cb = ctypes.sizeof(sample)
    get_process = ctypes.windll.kernel32.GetCurrentProcess
    get_process.restype = wintypes.HANDLE
    get_info = ctypes.windll.psapi.GetProcessMemoryInfo
    get_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessMemory), wintypes.DWORD)
    get_info.restype = wintypes.BOOL
    if not get_info(get_process(), ctypes.byref(sample), sample.cb):
        raise ctypes.WinError()
    return sample.WorkingSetSize / (1024*1024), sample.PeakWorkingSetSize / (1024*1024)


async def measure(settings, seconds):
    migrate(settings)
    db = DB(settings)
    try:
        # Valid token shape suffices to construct aiogram. Its session stays offline.
        async with Bot("111111111:local_profile_token_placeholder").context() as bot:
            async with httpx.AsyncClient(follow_redirects=False) as client:
                schedule = Schedule(db)
                official = OfficialProvider(client, settings.tz_default)
                ai = AIRouter(db, settings, client)
                renderer = Renderer()
                jobs = Jobs(bot, db, schedule, official, settings)
                app = TelegramApp(bot, db, schedule, official, ai, jobs, renderer, settings)
                dispatcher = Dispatcher()
                dispatcher.include_router(app.router)
                jobs.scheduler.start()
                try:
                    await asyncio.sleep(0.5)
                    floor = perf_counter()
                    cpu = process_time()
                    idle = []
                    while perf_counter() - floor < seconds:
                        idle.append(working_set()[0])
                        await asyncio.sleep(min(5, max(0, seconds - (perf_counter()-floor))))
                    elapsed = perf_counter() - floor
                    cpu_percent = (process_time()-cpu) / elapsed * 100
                    load = await workload(db, schedule, renderer)
                    print(f"Idle {elapsed:.1f} s: max RSS {max(idle):.1f} MiB, CPU {cpu_percent:.3f}% of one core")
                    print(f"Workload: process peak RSS {working_set()[1]:.1f} MiB; warm card {load:.3f} s")
                finally:
                    jobs.scheduler.shutdown(wait=False)
                    await asyncio.sleep(0)
    finally:
        await db.close()


async def workload(db, schedule, renderer):
    tz = ZoneInfo("Europe/Moscow")
    group = await db.write("INSERT INTO groups(name) VALUES('Проверочная группа')")
    await db.write("INSERT INTO users(id,timezone) VALUES(1,'Europe/Moscow')")
    day = datetime.now(tz).date()
    lessons = [Lesson.from_local(day + timedelta(days=index), time(9), time(10,30), 1, "Теория права", tz)
               for index in range(90)]
    await schedule.publish(group, lessons, "локальный профиль")
    await save_material(db, 1, None, "Право", "Проверка", [Fragment("раздел", "Теория права. " * 4000)])
    for _ in range(10):
        await search(db, 1, None, "Теория")
    lines = ["Теория права · 09:00 — 10:30", "Аудитория 115"]
    await renderer.card("Сегодня", lines)
    start = perf_counter()
    await renderer.card("Сегодня", lines)
    return perf_counter()-start


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--idle-seconds", type=int, default=300)
    args = parser.parse_args()
    if args.idle_seconds < 1:
        parser.error("Use a positive idle interval")
    with tempfile.TemporaryDirectory(prefix="study-bot-profile-") as directory:
        settings = Settings(_env_file=None, data_dir=Path(directory))
        asyncio.run(measure(settings, args.idle_seconds))


if __name__ == "__main__":
    main()
