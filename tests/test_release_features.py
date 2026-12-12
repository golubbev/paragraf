import asyncio
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.ai.adapters import ProviderError
from app.ai.admission import AIAdmission
from app.core.cloud_storage import DriveStore, seal, unseal
from app.core.db import migrate, reset_data
from app.core.group_storage import GroupStorage
from app.core.groups import change_deputy
from app.core.settings import Settings
from app.core.traffic import Traffic
from app.telegram.guard import UpdateGuard


async def test_ingress_drops_a_burst_before_running_a_handler(monkeypatch):
    monkeypatch.setattr("app.telegram.guard.monotonic", lambda: 10)
    traffic = Traffic()
    guard = UpdateGuard(traffic, 25)
    handler = AsyncMock()
    for uid in range(1, 10001):
        private = SimpleNamespace(id=uid, type="private")
        message = SimpleNamespace(from_user=SimpleNamespace(id=uid, is_bot=False), chat=private, text="/start")
        await guard(handler, SimpleNamespace(message=message, callback_query=None, my_chat_member=None), {})
    assert handler.await_count == 50
    counts, users, visitors = traffic.buckets[-1]
    assert counts["throttled"] == 9950 and len(users) == len(visitors) == 50
    assert "Уникальные в боте" in traffic.frame()


async def test_ai_queue_keeps_only_configured_work_and_releases_cancelled_jobs():
    gate = asyncio.Event()
    traffic = Traffic()
    queue = AIAdmission(2, 3, traffic)

    async def work(index):
        try:
            async with queue.enter(f"user:{index}", 2):
                await gate.wait()
                return "done"
        except ProviderError as error:
            return error.kind

    jobs = [asyncio.create_task(work(index)) for index in range(1000)]
    await asyncio.sleep(0)
    assert (queue.active, queue.pending) == (2, 3)
    jobs[0].cancel()
    gate.set()
    results = await asyncio.gather(*jobs, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert results.count("done") == 4 and results.count("busy") == 995
    assert (queue.active, queue.pending) == (0, 0)


async def test_deputies_cannot_appoint_and_are_limited_to_two(database):
    db, _ = database
    await db.write("INSERT INTO groups(id,name) VALUES(1,'Анонимная группа'),(2,'Другая группа')")
    for user in range(1, 6):
        await db.write("INSERT INTO users(id,group_id,timezone,consent) VALUES(?,?, 'Europe/Moscow',1)",
                       (user, 1 if user < 5 else 2))
    await db.write("UPDATE groups SET elder_id=1 WHERE id=1")
    await asyncio.gather(change_deputy(db, 1, 1, 2), change_deputy(db, 1, 1, 3))
    with pytest.raises(ValueError):
        await change_deputy(db, 1, 1, 4)
    with pytest.raises(ValueError):
        await change_deputy(db, 1, 2, 4)
    with pytest.raises(ValueError):
        await change_deputy(db, 1, 1, 5)
    await change_deputy(db, 1, 1, 2, remove=True)
    await change_deputy(db, 1, 1, 4)
    assert await db.rows("SELECT user_id FROM elder_deputies ORDER BY user_id") == [{"user_id": 3}, {"user_id": 4}]


async def test_group_storage_scopes_and_encrypts_data(database):
    db, settings = database
    await db.write("INSERT INTO groups(id,name) VALUES(1,'Первая'),(2,'Вторая')")
    await db.write("INSERT INTO materials(group_id,subject,title) VALUES(1,'Общее','Только первая'),(2,'Общее','Только вторая')")
    archive = GroupStorage(db, settings, None)
    archive.drive = SimpleNamespace(folder="target", put=AsyncMock())
    archive.key = bytes(range(32))
    await archive.sync()
    await archive.sync()
    assert archive.drive.put.await_count == 2
    for request in archive.drive.put.await_args_list:
        group_id, encrypted = request.args
        decoded = json.loads(unseal(archive.key, encrypted))
        assert encrypted.startswith(b"PGS1") and b"materials" not in encrypted
        assert [row["group_id"] for row in decoded["materials"]] == [group_id]
        assert (settings.data_dir / f"groups/{group_id}/snapshot.json").is_file()


async def test_drive_uses_private_folder_and_updates_existing_object():
    encrypted = seal(bytes(32), 7, b"example")
    calls = []

    def respond(request):
        calls.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "fixture", "expires_in": 3600})
        if request.method == "GET":
            query = request.url.params["q"]
            return httpx.Response(200, json={"files": [{"id": "test-group" if "group-7" in query else "test-file"}]})
        assert request.content == encrypted and request.url.path.endswith("/test-file")
        return httpx.Response(200, json={"id": "test-file"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        store = DriveStore("private-root", "client", "secret", "refresh", client)
        await store.put(7, encrypted)
    assert "'private-root' in parents" in calls[1].url.params["q"]
    assert "'test-group' in parents" in calls[2].url.params["q"]
    assert calls[-1].method == "PATCH"


def test_reset_replaces_database_and_removes_local_runtime_artifacts(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    migrate(settings)
    with closing(sqlite3.connect(settings.db_path)) as db:
        db.execute("INSERT INTO groups(name) VALUES('Анонимная группа')")
        db.commit()
    (settings.data_dir / "backups").mkdir()
    (settings.data_dir / "backups/sample.sqlite3").write_bytes(b"fixture")
    (settings.data_dir / "bot.log").write_text("fixture")
    env = tmp_path / ".env"
    env.write_text("fixture")
    reset_data(settings)
    with closing(sqlite3.connect(settings.db_path)) as db:
        assert db.execute("SELECT count(*) FROM groups").fetchone() == (0,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert env.read_text() == "fixture"
    assert {item.name for item in settings.data_dir.iterdir()} == {"bot.sqlite3"}
