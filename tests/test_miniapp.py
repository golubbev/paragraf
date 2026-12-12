import hashlib
import hmac
import json
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer
from pydantic import SecretStr

from app.core.db import utc_now
from app.core.groups import ensure_group
from app.miniapp import BASE_PATH, MAX_AUTH_AGE, create_app


TOKEN = "12345:test_token"


def signed(uid, stamp):
    fields = {"query_id": "test", "auth_date": str(stamp), "signature": "test_signature",
              "user": json.dumps({"id": uid, "first_name": "Тест"}, ensure_ascii=False)}
    data = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


async def test_miniapp_checks_signature_age_and_admin_id_before_showing_data(database):
    db, settings = database
    settings = settings.model_copy(update={"bot_token": SecretStr(TOKEN), "admin_ids": "42", "bot_username": "example_bot"})
    group = await ensure_group(db, "ПД26-4")
    await db.write("INSERT INTO users(id,group_id,timezone) VALUES(42,NULL,'Europe/Moscow'),(9,?,'Europe/Moscow')", (group,))
    path = BASE_PATH + "api/overview"
    now = utc_now()
    async with TestClient(TestServer(create_app(db, settings))) as client:
        page = await client.get(BASE_PATH)
        assert page.status == 200 and 'data-mode="telegram"' in await page.text()
        assert (await client.get(BASE_PATH + "app.js")).status == 200
        assert (await client.get(path)).status == 401
        panel = BASE_PATH + "api/panel"
        assert (await client.post(panel, json={"kind": "open"})).status == 401
        assert (await client.post(panel, json={"kind": "open"},
                                  headers={"Authorization": f"tma {signed(9, now)}"})).status == 403
        requests = [
            (signed(9, now), 403),
            (signed(9, now).replace("%3A+9", "%3A+42"), 401),
            (signed(42, now - MAX_AUTH_AGE - 2), 401),
            (signed(42, now + 60), 401),
            (signed(42, now) + "&user=forged", 401),
        ]
        for data, status in requests:
            rejected = await client.get(path, headers={"Authorization": f"tma {data}"})
            assert rejected.status == status and "users" not in await rejected.json()
        headers = {"Authorization": f"tma {signed(42, now)}"}
        allowed = await client.get(path, headers=headers)
        result = await allowed.json()
        assert allowed.status == 200 and allowed.headers["Cache-Control"] == "no-store"
        assert result["users"] == 2 and result["unassigned"] == 1
        assert result["groups"] == [{"name": "ПД26-4", "members": 1}]
        assert result["cdz_url"] == "https://t.me/example_bot?start=admin_cdz"
        await db.write("INSERT INTO user_bans VALUES(42,?)", (now,))
        assert (await client.get(path, headers=headers)).status == 403
