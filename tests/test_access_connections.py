import hashlib
import json
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core import beta
from app.core.db import utc_now
from app.core.group_storage import GroupStorage
from app.core.jobs import Jobs
from app.render.cards import Renderer
from app.schedule.archive import group_key, published_window
from app.schedule.models import Lesson
from app.schedule.service import Schedule
from app.telegram.bot import TelegramApp
from test_telegram import FakeBot, incoming, tap


async def test_beta_opens_without_an_age_screen_and_keeps_invite_restrictions(database):
    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7", "allowed_user_ids": "8"})
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    await app.start(incoming(20, "/start"))
    assert bot.sent[-1] == (20, beta.CLOSED)
    assert not await app.user(20)

    await app.start(incoming(7, "/start"))
    await tap(app, 7, "admin")
    await tap(app, 7, "admin_beta")
    await tap(app, 7, "admin_beta_on")
    await app.start(incoming(20, "/start"))
    started = await app.panel.current(20)
    assert "university_schedule" in started["actions"]
    assert started["mode"] == "group_find"
    assert not (await app.user(20))["adult_confirmed_at"]
    assert not (await app.user(20))["ai_allowed"]

    await tap(app, 7, "admin_beta_off")
    await app.message(incoming(20, "Академическая группа"))
    assert not (await app.panel.current(20))["actions"]
    assert await jobs.broadcast_audience_count() == 1
    await app.start(incoming(8, "/start"))
    assert await jobs.broadcast_audience_count() == 2
    code = "anonymized-link"
    await db.write("INSERT INTO invites(digest,expires) VALUES(?,?)",
                   (hashlib.sha256(code.encode()).hexdigest(), utc_now() + 120))
    await app.start(incoming(20, f"/start {code}"))
    await app.start(incoming(21, f"/start {code}"))
    assert (await app.user(20))["invited"] and not await app.user(21)
    assert await jobs.broadcast_audience_count() == 3


async def test_old_age_button_opens_group_selection(database):
    db, settings = database
    settings = settings.model_copy(update={"allowed_user_ids": "8"})
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    await app.ensure_user(8, "")
    old_panel = {"message": 7, "nonce": "old-screen", "actions": ["age_confirm", "age_decline"]}
    await app.panel.put(8, old_panel)
    await tap(app, 8, "age_confirm", old_panel)
    assert (await app.panel.current(8))["mode"] == "group_find"
    assert not (await app.user(8))["adult_confirmed_at"]


async def test_invite_is_consumed_once_and_revocation_survives_beta(database):
    import asyncio

    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7"})
    bot, schedule = FakeBot(), Schedule(db)
    jobs = Jobs(bot, db, schedule, None, settings)
    app = TelegramApp(bot, db, schedule, None, None, jobs, Renderer(), settings)
    await app.start(incoming(7, "/start"))
    token = "single-use-fixture"
    invite = await db.write("INSERT INTO invites(digest,expires) VALUES(?,?)",
                            (hashlib.sha256(token.encode()).hexdigest(), utc_now() + 3600))
    competing = await asyncio.gather(app.ensure_user(20, token), app.ensure_user(21, token))
    winners = [person["id"] for person in competing if person]
    assert len(winners) == 1
    winner = winners[0]
    await app.start(incoming(winner, "/start"))
    await tap(app, 7, "admin")
    await tap(app, 7, "admin_invites")
    await tap(app, 7, f"admin_invite_manage.{invite}")
    await tap(app, 7, f"admin_revoke.{invite}")
    await beta.set_enabled(db, True)
    await app.start(incoming(winner, f"/start {token}"))
    assert bot.sent[-1] == (winner, beta.REVOKED)
    assert not beta.admitted(await app.user(winner), settings, True)
    assert await jobs.broadcast_audience_count() == 1
    used = await db.one("SELECT used_by,revoked_at FROM invites WHERE rowid=?", (invite,))
    assert used["used_by"] == winner and used["revoked_at"]
    await beta.set_enabled(db, False)
    assert await app.ensure_user(31, token) is None

    new_token = "new-invite-fixture"
    await db.write("INSERT INTO invites(digest,expires) VALUES(?,?)",
                   (hashlib.sha256(new_token.encode()).hexdigest(), utc_now() + 3600))
    restored = await app.ensure_user(winner, new_token)
    assert restored["invited"]


async def test_admin_can_save_groq_and_drive_with_no_secrets_in_panel(database, tmp_path, monkeypatch):
    from app.core import settings as config
    from app.ai.router import AIRouter

    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7"})
    monkeypatch.setattr(config, "ROOT", tmp_path)
    env = tmp_path / ".env"
    env.write_text("AI_FREE_ONLY=true\n", encoding="utf-8")
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.host == "generativelanguage.googleapis.com":
            assert request.headers.get("x-goog-api-key") == authorization_key
            assert request.url.path.endswith("/gemini-3.5-flash-lite:generateContent")
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]})
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "fixture", "expires_in": 3600})
        return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder",
                                        "capabilities": {"canAddChildren": True}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bot, schedule = FakeBot(), Schedule(db)
        ai = AIRouter(db, settings, client)
        jobs = Jobs(bot, db, schedule, None, settings)
        jobs.group_storage = GroupStorage(db, settings, client)
        app = TelegramApp(bot, db, schedule, None, ai, jobs, Renderer(), settings)
        await app.start(incoming(7, "/start"))
        await tap(app, 7, "admin")
        await tap(app, 7, "admin_providers")
        assert "admin_gemini_add" in (await app.panel.current(7))["actions"]
        await tap(app, 7, "admin_gemini_add")
        gemini = "AIza" + "g" * 24
        await app.message(incoming(7, gemini))
        first, = ai.routes("text")
        await tap(app, 7, "admin_gemini_add")
        authorization_key = "AQ." + "a" * 24 + "." + "b" * 24
        await app.message(incoming(7, authorization_key))
        assert gemini not in json.dumps(await app.panel.current(7))
        assert authorization_key not in json.dumps(await app.panel.current(7))
        assert all(key not in str(bot.sent) for key in (gemini, authorization_key))
        first_again, second = list(ai.routes("text"))
        assert first_again.name == first.name and second.name != first.name
        await tap(app, 7, f"admin_gemini_check.{second.name}")
        assert "Ключ работает" in bot.sent[-1][1]
        await tap(app, 7, "admin_providers")
        await tap(app, 7, "admin_groq_add")
        token = "gsk_" + "x" * 24
        await app.message(incoming(7, token))
        assert token not in json.dumps(await app.panel.current(7))
        assert token not in str(bot.sent)
        assert bot.deleted and list(ai.routes("text"))[0].name == "groq"
        await tap(app, 7, "admin_providers")
        await tap(app, 7, "admin_drive")
        await tap(app, 7, "admin_drive_add")
        secret = "sample-private-client-secret"
        await app.message(incoming(7, f"private-folder\nclient_identifier\n{secret}\nfixture-refresh-token"))
        assert jobs.group_storage.drive.folder == "private-folder"
        assert requests[-1].url.path.endswith("/private-folder")
        assert secret not in str(bot.sent)
        assert "admin_drive" in (await app.panel.current(7))["actions"]
    reloaded = config.Settings(_env_file=env)
    assert reloaded.drive_client_secret.get_secret_value() == secret
    assert reloaded.groq_api_key.get_secret_value() == token
    assert list(reloaded.gemini_keys().values()) == [gemini, authorization_key] and reloaded.gemini_free_account
    assert reloaded.group_backup_key.get_secret_value()


async def test_weekly_refresh_and_admin_previews(database):
    db, settings = database
    settings = settings.model_copy(update={"admin_ids": "7"})
    one = await db.write("INSERT INTO groups(name) VALUES('06-мЮРо25-1')")
    bot, schedule = FakeBot(), Schedule(db)
    official = SimpleNamespace(university_links=AsyncMock(return_value={"Магистратура · очная": "https://drive.google.com/"}))
    tz = ZoneInfo("Europe/Moscow")
    tomorrow = datetime.now(tz).date() + timedelta(days=1)
    await schedule.publish(one, [Lesson.from_local(tomorrow, time(9), time(10), 1, "ТЕСТ История", tz)], "проверка")
    await db.write("INSERT INTO group_homework(group_id,subject,body,kind,draft_key) VALUES(?,?,?,?,?)",
                   (one, "История", "Сделайте учебное упражнение.", "ДЗ", "preview-check"))
    jobs = Jobs(bot, db, schedule, official, settings)
    jobs.refresh_group = AsyncMock(return_value=(4, 4))
    await jobs.refresh_due()
    await jobs.refresh_due()
    assert jobs.refresh_group.await_count == 1
    assert official.university_links.await_count == 1
    saved = await db.one("SELECT value FROM bot_settings WHERE key='university_links'")
    assert "Магистратура" in saved["value"]
    app = TelegramApp(bot, db, schedule, official, None, jobs, Renderer(), settings)
    await app.start(incoming(7, "/start"))
    preview = await app.dispatch(await app.user(7), {}, "admin_test_styles")
    assert all(value in preview.text for value in ("Текущая пара", "ТЕСТ", "ЭИОС", "Пары закончились"))
    await app.dispatch(await app.user(7), {}, f"admin_test_tomorrow.{one}")
    await app.dispatch(await app.user(7), {}, f"admin_test_homework.{one}")
    assert [uid for uid, _ in bot.sent[-2:]] == [7, 7]
    assert "ТЕСТ" in bot.sent[-2][1]
    assert "Сделайте учебное упражнение." in bot.sent[-1][1]
    with pytest.raises(ValueError):
        await app.dispatch({"id": 8, "group_id": None}, {}, "admin_test")


def test_university_and_college_group_names_keep_distinct_identities():
    from datetime import date
    assert group_key("06-бЮРо26-1") == group_key("бЮРо26-1")
    assert group_key("06-сПДо26-1") != group_key("06-кПДо26-1")
    assert group_key("бЮРоз26-1") == group_key("бЮРв26-1")
    assert published_window("Бак 1к. 07.11 (уст.).pdf PDF", 2026) == (date(2026, 11, 7),) * 2
