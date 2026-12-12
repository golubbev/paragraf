import os
import re

import httpx
import pytest
from aiogram import Bot

from app.ai.router import AIRouter
from app.core.settings import Settings
from app.schedule.archive import Archive
from app.schedule.service import OfficialProvider


pytestmark = pytest.mark.live


async def test_official():
    if os.getenv("RUN_OFFICIAL_SMOKE") != "1":
        pytest.skip("Set RUN_OFFICIAL_SMOKE=1")
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        provider = OfficialProvider(client, "Europe/Moscow")
        code, automatic = await Archive(provider).group("ПД26-4")
        assert code.casefold() == "06-кпдо26-4" and len(automatic) >= 20
        assert {"9", "11"} <= (await provider.roots()).keys()
        file_id = os.getenv("OFFICIAL_TEST_PDF", "1d_cxiifyJCrxLiK-tKePozuBRSGMx2-i")
        group = os.getenv("OFFICIAL_TEST_GROUP", "06-кЮРо26-1")
        lessons = await provider.download_schedule(file_id, "official.pdf", group)
        assert len(lessons) >= 20
        assert lessons[0].subject == "Русский язык"
        assert lessons[0].room == "109"
        exams = await provider.exams("Юристы 1 курс 11 классов", "06-кЮРо26-12")
        assert len(exams) == 8
        from datetime import datetime
        expected = [("15.12 09:40", "Экзамен · Административное право"),
                    ("24.12 13:30", "Экзамен · Теория государства и права")]
        actual = [(datetime.fromtimestamp(event.starts, provider.tz).strftime("%d.%m %H:%M"), event.title)
                  for event in exams]
        assert all(item in actual for item in expected)


async def test_telegram():
    if os.getenv("RUN_TELEGRAM_SMOKE") != "1":
        pytest.skip("Set RUN_TELEGRAM_SMOKE=1")
    token = Settings().bot_token.get_secret_value()
    if not token:
        pytest.skip("Configure BOT_TOKEN locally")
    async with Bot(token).context() as bot:
        assert (await bot.get_me()).is_bot


async def test_ai(database, monkeypatch):
    if os.getenv("RUN_FREE_AI_SMOKE") != "1":
        pytest.skip("Set RUN_FREE_AI_SMOKE=1 after reviewing free tier and models")
    db, _ = database
    settings = Settings()
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        router = AIRouter(db, settings, client)
        routes = router.routes
        available = list(routes("text", "explain"))
        if not available:
            pytest.skip("No approved free text models")
        for route in available:
            with monkeypatch.context() as patch:
                patch.setattr(router, "routes", lambda *args: (item for item in routes(*args) if item.name == route.name))
                value = await router.generate("explain", ["Что означает термин «право» в учебном курсе?"],
                                              scope="test:free-smoke", consent=True)
                assert re.search(r"[а-яё]", value, flags=re.IGNORECASE)
        complex_input = "Сравни норму права и моральную норму на примере учебной ситуации. " * 12
        value = await router.generate("explain", [complex_input], scope="test:free-smoke", consent=True)
        assert re.search(r"[а-яё]", value, flags=re.IGNORECASE)
