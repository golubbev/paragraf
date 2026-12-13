import asyncio
from base64 import b64encode
from datetime import datetime, time, timedelta
from hashlib import sha256
import hmac
import logging
import re
from secrets import token_hex
from urllib.parse import urlsplit
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

import httpx
from pydantic import SecretStr

from app.core import beta
from app.core.db import encode, utc_now
from app.core.settings import ROOT
from app.render.holidays import theme_for
from app.render.ios_widget import WIDGET_LAYOUT_VERSION, render_sizes
from app.render.schedule_card import _moods
from app.schedule.present import date_label, day_status, short_name, timetable_row


ASSETS = ROOT / "integrations/ios_widget"
APP_STORE = "https://apps.apple.com/ru/app/scriptable/id1405459188"
PAIR_TTL = 20 * 60
DEVICE_STATES = ("ready", "setup", "expired", "missing", "snapshot")
logger = logging.getLogger(__name__)


def scriptable_package(bot_username=""):
    source = (ASSETS / "ParaGraph.js").read_text(encoding="utf-8")
    username = bot_username if re.fullmatch(r"[A-Za-z0-9_]{5,32}", bot_username) else ""
    bot_url = f"https://t.me/{username}?start=ios_schedule" if username else ""
    source = source.replace("__PARAGRAPH_BOT_URL__", bot_url)
    return encode({"name": "ParaGraph", "script": source, "icon": {"color": "gray", "glyph": "calendar"},
                   "always_run_in_app": False, "share_sheet_inputs": []}).encode()


def snapshot_input(group, day, now, lessons, published):
    states = _moods(lessons, int(now.timestamp()), True)
    rows = []
    for index, lesson in enumerate(lessons):
        mood, chip = states.get(index, ("", ""))
        row = timetable_row(lesson, now.tzinfo)
        row.update(mood=mood, chip={"cancelled": "Отмена", "replaced": "Замена"}.get(row["status"], chip))
        rows.append(row)
    midnight = int(datetime.combine(day + timedelta(days=1), time.min, now.tzinfo).timestamp())
    transitions = [lesson[key] for lesson in lessons if lesson.get("status") != "cancelled"
                   for key in ("starts", "ends") if lesson[key] > now.timestamp()]
    status = day_status(lessons, day, now).split(" · ", 1)[0]
    if not lessons:
        status = "Пар нет" if published else "Ждём расписание"
    theme = theme_for(day, any(row["status"] != "cancelled" for row in rows))
    return (short_name(group), date_label(day), status, rows, theme), min(transitions, default=midnight), midnight


class IOSWidget:
    def __init__(self, db, schedule, settings, client):
        self.db = db
        self.schedule = schedule
        self.settings = settings
        self.client = client
        self.groups = WeakValueDictionary()
        self.sent = {}
        self.connection_lock = asyncio.Lock()

    @property
    def enabled(self):
        return bool(self.settings.ios_widget_url and self.settings.ios_widget_secret.get_secret_value())

    async def request(self, operation, *, url=None, secret=None, **data):
        url = url or self.settings.ios_widget_url
        secret = secret or self.settings.ios_widget_secret.get_secret_value()
        try:
            response = await self.client.post(url, json={"op": operation, "secret": secret, **data},
                                              timeout=12, follow_redirects=False)
            if response.status_code in {302, 303}:
                location = response.headers.get("location", "")
                target = urlsplit(location)
                if (target.scheme != "https" or target.netloc != "script.googleusercontent.com"
                        or target.path != "/macros/echo"):
                    raise ValueError
                response = await self.client.get(location, timeout=12, follow_redirects=False)
            response.raise_for_status()
            result = response.json()
            if result.get("ok") is not True:
                raise ValueError
        except (httpx.HTTPError, AttributeError, ValueError):
            raise ValueError("Виджет не получил ответ от Google. Проверьте адрес /exec, WIDGET_SECRET и настройки доступа.") from None
        return result

    async def diagnostics(self):
        await self.request("ping")
        devices = await self.db.rows("SELECT device_id FROM widget_devices")
        totals = dict.fromkeys(DEVICE_STATES, 0)
        for offset in range(0, max(1, len(devices)), 100):
            device_ids = [row["device_id"] for row in devices[offset:offset + 100]]
            try:
                counts = await self.device_counts(device_ids)
            except ValueError:
                return len(devices), None
            for key in totals:
                totals[key] += counts[key]
        return len(devices), totals

    async def device_counts(self, devices):
        result = await self.request("status", devices=devices)
        counts = result.get("counts")
        if (
            not isinstance(counts, dict)
            or any(type(counts.get(state)) is not int or counts[state] < 0 for state in DEVICE_STATES)
            or sum(counts[state] for state in DEVICE_STATES) != len(devices)
        ):
            raise ValueError("Сервис виджетов не вернул статус устройства.")
        return counts

    async def device(self, user_id, platform="ios"):
        return await self.db.one(
            "SELECT device_id,group_id FROM widget_devices WHERE user_id=? AND platform=?",
            (user_id, platform),
        )

    async def device_status(self, uid, group_id, *, platform="ios"):
        record = await self.device(uid, platform)
        if not record or record["group_id"] != group_id:
            return "missing"
        counts = await self.device_counts([record["device_id"]])
        return next(key for key in DEVICE_STATES if counts[key])

    def group_ref(self, group_id):
        secret = self.settings.ios_widget_secret.get_secret_value().encode()
        return hmac.digest(secret, f"ios-group:{group_id}".encode(), "sha256").hex()[:32]

    async def connect(self, url, secret):
        accepted_url = self.settings.script_deployment(url)
        self.settings.widget_secret(SecretStr(secret))
        if not accepted_url or not secret:
            raise ValueError("Нужны адрес /exec и WIDGET_SECRET.")
        async with self.connection_lock:
            await self.request("ping", url=accepted_url, secret=secret)
            if self.enabled and (url, secret) != (self.settings.ios_widget_url,
                                                self.settings.ios_widget_secret.get_secret_value()):
                devices = await self.db.rows("SELECT device_id FROM widget_devices")
                for start in range(0, len(devices), 100):
                    device_ids = [row["device_id"] for row in devices[start:start + 100]]
                    await self.request("revoke", devices=device_ids)
                await self.db.write("DELETE FROM widget_devices")
            self.settings.save_ios_widget(url, secret)
            self.sent.clear()

    async def publish(self, group_id, *, now=None):
        async with self.groups.setdefault(group_id, asyncio.Lock()):
            group = await self.db.one("SELECT name FROM groups WHERE id=?", (group_id,))
            if not group:
                raise ValueError("Выберите учебную группу.")
            tz = ZoneInfo(self.settings.tz_default)
            now = now.astimezone(tz) if now else datetime.now(tz)
            day = now.date()
            lessons = await self.schedule.period(group_id, day, tz)
            published = bool(lessons) or await self.schedule.period_covered(group_id, day, tz)
            render, refresh, midnight = snapshot_input(group["name"], day, now, lessons, published)
            signature = sha256(encode([WIDGET_LAYOUT_VERSION, day.isoformat(), refresh, render]).encode()).hexdigest()
            stamp = int(now.timestamp())
            cached = self.sent.get(group_id)
            if cached and cached[0] == signature and cached[1] > stamp - 3 * 3600:
                return
            images = await asyncio.to_thread(render_sizes, *render)
            await self.request("publish", group=self.group_ref(group_id), snapshot={
                "day": day.isoformat(), "refresh": refresh, "until": midnight,
                "revision": signature, "images": {name: b64encode(value).decode() for name, value in images.items()},
            })
            self.sent[group_id] = signature, stamp

    async def pair(self, user_id, group_id, *, platform="ios"):
        if not self.enabled or group_id is None:
            raise ValueError("Подключите сервис виджетов и выберите учебную группу.")
        async with self.connection_lock:
            audience = (await beta.enabled(self.db), encode(sorted(self.settings.allowed_users)))
            if not await self.db.one(f"SELECT 1 FROM users u WHERE u.id=? AND u.group_id=? AND {beta.AUDIENCE}",
                                     (user_id, group_id, *audience)):
                raise ValueError("Доступ к расписанию этой группы закрыт.")
            await self.publish(group_id)
            previous = await self.device(user_id, platform)
            device = previous["device_id"] if previous else token_hex(16)
            setup = token_hex(32)
            stamp = utc_now()
            await self.request("bind", device=device, group=self.group_ref(group_id),
                               digest=sha256(setup.encode()).hexdigest(), expires=stamp + PAIR_TTL)
            await self.db.write(
                "INSERT INTO widget_devices (user_id,platform,group_id,device_id,created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(user_id,platform) DO UPDATE SET group_id=excluded.group_id,created_at=excluded.created_at",
                (user_id, platform, group_id, device, stamp),
            )
            return f"{self.settings.ios_widget_url}#{device}.{setup}"

    async def disconnect(self, user_id, *, platform="ios"):
        async with self.connection_lock:
            record = await self.device(user_id, platform)
            if record:
                await self.request("revoke", devices=[record["device_id"]])
                await self.db.write("DELETE FROM widget_devices WHERE device_id=?", (record["device_id"],))

    async def sync(self):
        if not self.enabled:
            return
        async with self.connection_lock:
            audience = (await beta.enabled(self.db), encode(sorted(self.settings.allowed_users)))
            invalid = await self.db.rows(
                "SELECT d.device_id FROM widget_devices d WHERE NOT EXISTS "
                f"(SELECT 1 FROM users u WHERE u.id=d.user_id AND u.group_id=d.group_id AND {beta.AUDIENCE}) LIMIT 100",
                audience)
            if invalid:
                try:
                    await self.request("revoke", devices=[row["device_id"] for row in invalid])
                except ValueError:
                    # Preserve the records and retry revocation before publishing any more snapshots.
                    logger.warning("Widget credential revocation deferred")
                    return
                async with self.db.transaction() as conn:
                    await conn.exec_driver_sql("DELETE FROM widget_devices WHERE device_id=?",
                                               [(row["device_id"],) for row in invalid])
            groups = await self.db.rows("SELECT DISTINCT group_id FROM widget_devices")
            for row in groups:
                try:
                    await self.publish(row["group_id"])
                except (OSError, ValueError):
                    logger.warning("Widget snapshot refresh failed")
