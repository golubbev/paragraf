from contextlib import closing
from datetime import datetime
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from alembic import command
from alembic.config import Config
import httpx
import pytest
from PIL import Image

from app.core import beta, groups
from app.core.db import migrate
from app.core.ios_widget import IOSWidget, scriptable_package, snapshot_input
from app.core.settings import ROOT, Settings
from app.render.ios_widget import LAYOUT_MARKER, SIZES, render_sizes
from app.telegram.android_widget import user_screen as android_screen


URL = "https://script.google.com/macros/s/AKfycbx_fixture_testing_only/exec"
ZONE = ZoneInfo("Europe/Moscow")


def lesson(start, end, number, subject):
    day = datetime(2026, 12, 10, tzinfo=ZONE)
    return {"starts": int(day.replace(hour=start).timestamp()), "ends": int(day.replace(hour=end).timestamp()),
            "number": number, "subject": subject, "status": "normal", "teacher": "Примерова А. В.", "room": "101"}


def test_snapshot_tracks_lesson_and_widget_images():
    now = datetime(2026, 12, 10, 10, 15, tzinfo=ZONE)
    rows = [lesson(8, 9, 1, "География"), lesson(10, 11, 2, "ТЕСТ История"), lesson(12, 13, 3, "Математика")]
    data, refresh, midnight = snapshot_input("Учебная группа", now.date(), now, rows, True)
    assert data[2] == "Текущая пара"
    assert [row["mood"] for row in data[3]] == ["done", "current", "next"]
    assert data[3][1]["test"] and data[4] == "winter"
    assert refresh == rows[1]["ends"] < midnight
    for family, raw in render_sizes(*data).items():
        with Image.open(BytesIO(raw)) as image:
            assert image.format == "JPEG" and image.size == SIZES[family]
            assert image.info["comment"].startswith(LAYOUT_MARKER)
            layout = json.loads(image.info["comment"][len(LAYOUT_MARKER):])
            assert layout["group"] == "Учебная группа" and layout["day"]
            assert layout["status"] == "Сейчас идёт пара"
            current = next(row for row in layout["rows"] if row["mood"] == "current")
            assert current["subject"] == "История" and "ТЕСТ" in current["detail"]
            image.verify()


def test_script_package_is_named_and_links_back_to_bot():
    package = json.loads(scriptable_package("ExampleScheduleBot"))
    assert package["name"] == "ParaGraph"
    assert "https://t.me/ExampleScheduleBot?start=ios_schedule" in package["script"]
    assert "__PARAGRAPH_BOT_URL__" not in package["script"]
    for invalid in [URL.replace("/exec", "/dev"), URL.replace("script.google.com", "script.google.com.example.org"),
                    URL + "?key=123"]:
        with pytest.raises(ValueError):
            Settings(_env_file=None, ios_widget_url=invalid)


async def test_widget_pair_and_revoke_with_google_redirect(database):
    db, settings = database
    settings = settings.model_copy(update={"ios_widget_url": URL,
                                           "ios_widget_secret": settings.widget_secret(type(settings.ios_widget_secret)("a"*43))})
    group_id = await groups.ensure_group(db, "Учебная группа")
    await db.write("INSERT INTO users(id,group_id,adult_confirmed_at,timezone) VALUES(41,?,1,'Europe/Moscow')", (group_id,))
    await beta.set_enabled(db, True)
    seen = []

    class Schedule:
        async def period(self, *_):
            return []

        async def period_covered(self, *_):
            return True

    def respond(request):
        if request.method == "GET":
            assert request.url.host == "script.googleusercontent.com" and not request.content
            if seen[-1]["op"] == "status":
                return httpx.Response(200, json={"ok": True, "counts": {
                    "ready": 0, "setup": 0, "expired": 1, "missing": 0, "snapshot": 0,
                }})
            return httpx.Response(200, json={"ok": True})
        assert str(request.url) == URL
        seen.append(json.loads(request.content))
        return httpx.Response(302, headers={"location": "https://script.googleusercontent.com/macros/echo?fixture"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        widget = IOSWidget(db, Schedule(), settings, http)
        link = await widget.pair(41, group_id)
        device, setup = link.split("#")[1].split(".")
        assert [item["op"] for item in seen] == ["publish", "bind"]
        assert seen[1]["device"] == device and len(setup) == 64
        assert setup not in json.dumps(seen) and "41" not in seen[1]
        assert set(seen[0]["snapshot"]["images"]) == set(SIZES)
        assert await widget.device_status(41, group_id) == "expired"
        assert seen[-1]["devices"] == [device]
        assert await widget.device_status(42, group_id) == "missing"
        app = SimpleNamespace(
            db=db, jobs=SimpleNamespace(ios_widget=widget), bot=AsyncMock(),
            settings=SimpleNamespace(bot_username="ExampleScheduleBot"),
        )
        user = {"id": 41, "group_id": group_id}
        await android_screen(app, user, "widget_android_file")
        uploaded = app.bot.send_document.await_args.args[1]
        assert uploaded.filename == "ParaGraph Android.js"
        android_device = (await widget.device(41, "android"))["device_id"]
        assert android_device != device and seen[-1]["device"] == android_device
        assert f"{URL}#{android_device}." in uploaded.data.decode()
        assert await widget.device_status(41, group_id, platform="android") == "expired"
        assert seen[-1]["devices"] == [android_device]
        await widget.disconnect(41, platform="android")
        assert seen[-1]["devices"] == [android_device]
        assert (await widget.device(41))["device_id"] == device

        second = await widget.pair(41, group_id, platform="android")
        second_device = second.split("#")[1].split(".")[0]
        await db.write("INSERT INTO user_bans VALUES(41,1)")
        await widget.sync()
        assert seen[-1]["op"] == "revoke" and set(seen[-1]["devices"]) == {device, second_device}
        assert not await db.one("SELECT 1 FROM widget_devices")


def test_widget_migration_preserves_existing_iphone_binding(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["database_url"] = settings.sqlite_url()
    command.upgrade(config, "0020")
    device = "a" * 32
    with closing(sqlite3.connect(settings.db_path)) as connection, connection:
        connection.execute("INSERT INTO ios_widget_devices VALUES (41, 5, ?, 123)", (device,))
    migrate(settings)
    with closing(sqlite3.connect(settings.db_path)) as connection, connection:
        result = connection.execute(
            "SELECT user_id, platform, group_id, device_id, created_at FROM widget_devices"
        ).fetchall()
    assert result == [(41, "ios", 5, device, 123)]
