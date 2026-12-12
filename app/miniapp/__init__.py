from collections import Counter
import hmac
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl

from aiohttp import web

from app.core import beta
from app.core.db import utc_now
from app.core.groups import admins_with_stats
from app.miniapp.panel import SECTIONS, WebWorkflow
from app.study.cdz import CDZSettings, PROVIDERS


BASE_PATH = "/admin-app/"
STATIC = Path(__file__).with_name("static")
MAX_AUTH_AGE = 15 * 60
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; script-src 'self' https://telegram.org; "
                               "img-src 'self' blob:; media-src 'self' blob:; "
                               "object-src 'none'; base-uri 'none'; form-action 'none'; "
                               "frame-ancestors https://telegram.org https://*.telegram.org",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
DEMO = {
    "users": 48, "chats": 3, "unassigned": 6, "beta_open": True,
    "groups": [{"name": "ПД26-4", "members": 18}, {"name": "ПД26-3", "members": 15},
               {"name": "ПД26-2", "members": 9}],
    "group_count": 3,
    "cdz": [{"title": "CDZ-Answers", "connected": True}, {"title": "FreeCDZ", "connected": False}],
    "cdz_url": "",
}


def telegram_user(init_data, token, *, now):
    if not token or not init_data or len(init_data) > 8192:
        raise ValueError("Missing Telegram credentials")
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=20)
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate Telegram field")
    received = fields.pop("hash", "")
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.digest(b"WebAppData", token.encode(), "sha256")
    expected = hmac.digest(key, check_string.encode(), "sha256").hex()
    if not re.fullmatch(r"[0-9a-f]{64}", received) or not hmac.compare_digest(received, expected):
        raise ValueError("Invalid Telegram signature")
    try:
        age = now - int(fields["auth_date"])
        uid = json.loads(fields["user"])["id"]
    except (KeyError, TypeError) as error:
        raise ValueError("Missing Telegram user") from error
    if not -30 <= age <= MAX_AUTH_AGE or type(uid) is not int or not 0 < uid < 2**52:
        raise ValueError("Expired or invalid Telegram user")
    return uid


async def overview(db, settings):
    stats = await admins_with_stats(db)
    groups = Counter()
    unassigned = 0
    for row in stats["by_group"]:
        if row["group_name"] is None:
            unassigned += row["n"]
        else:
            groups[row["group_name"]] += row["n"]
    largest = sorted(groups, key=lambda name: (-groups[name], name.casefold()))[:8]
    cdz = CDZSettings()
    return {
        "users": stats["total_users"], "chats": stats["total_chats"], "unassigned": unassigned,
        "beta_open": await beta.enabled(db),
        "groups": [{"name": name, "members": groups[name]} for name in largest], "group_count": len(groups),
        "cdz": [{"title": title, "connected": cdz.connected(provider)} for provider, (title, _) in PROVIDERS.items()],
        "cdz_url": f"https://t.me/{settings.bot_username}?start=admin_cdz" if settings.bot_username else "",
    }


def create_app(db=None, settings=None, *, preview=False, telegram=None):
    if not preview and (db is None or settings is None):
        raise ValueError("Mini App requires the bot database and settings")
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    workflow = WebWorkflow(telegram) if telegram else None
    if preview:
        index = index.replace('data-mode="telegram"', 'data-mode="preview"')
        index = index.replace('    <script defer src="https://telegram.org/js/telegram-web-app.js"></script>\n', "")

    async def page(_):
        return web.Response(text=index, content_type="text/html", headers=HEADERS)

    async def static(request):
        return web.FileResponse(STATIC / request.match_info["file"], headers=HEADERS)

    async def authenticate(request):
        prefix, _, init_data = request.headers.get("Authorization", "").partition(" ")
        try:
            uid = telegram_user(init_data if prefix == "tma" else "", settings.bot_token.get_secret_value(), now=utc_now())
        except ValueError:
            raise web.HTTPUnauthorized(text='{"error":"Откройте Mini App заново из ПараГрафа."}',
                                       content_type="application/json", headers=HEADERS) from None
        if uid not in settings.admins or await beta.banned(db, uid):
            raise web.HTTPForbidden(text='{"error":"Mini App доступно администраторам ПараГрафа."}',
                                    content_type="application/json", headers=HEADERS)
        return uid

    async def data(request):
        if not preview:
            await authenticate(request)
        result = DEMO if preview else await overview(db, settings)
        return web.json_response(result | {"updated_at": utc_now()}, headers=HEADERS)

    async def panel(request):
        uid = None if preview else await authenticate(request)
        try:
            payload = await request.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("kind"), str):
                raise ValueError("Откройте экран заново.")
            if preview:
                if payload.get("kind") in {"open", "home"} or payload.get("value") == "nav_back":
                    result = {"text": "Функции ПараГрафа", "buttons": SECTIONS}
                else:
                    title = next((name for row in SECTIONS for name, action in row if action == payload.get("value")),
                                 "Функции ПараГрафа")
                    result = {"text": title + "\nОткройте Mini App в Telegram, чтобы работать с этим разделом.",
                              "buttons": [[("‹ Назад", "nav_back")]]}
                result.update(nonce="preview", links=[])
            elif workflow:
                result = await workflow.run(uid, payload)
            else:
                raise ValueError("Меню бота сейчас недоступно.")
        except PermissionError:
            return web.json_response({"error": "Доступ к ПараГрафу закрыт."}, status=403, headers=HEADERS)
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400, headers=HEADERS)
        return web.json_response(result, headers=HEADERS)

    async def card(request):
        if preview or not workflow:
            raise web.HTTPNotFound(headers=HEADERS)
        uid = await authenticate(request)
        result = await workflow.card(uid, request.query.get("view"))
        if result is None:
            raise web.HTTPNotFound(headers=HEADERS)
        content, kind = result
        return web.Response(body=content, content_type=kind, headers=HEADERS)

    app = web.Application(client_max_size=32768)
    app.router.add_get(BASE_PATH, page)
    app.router.add_get(BASE_PATH + r"{file:app\.css|app\.js}", static)
    app.router.add_get(BASE_PATH + "api/overview", data, allow_head=False)
    app.router.add_post(BASE_PATH + "api/panel", panel)
    app.router.add_get(BASE_PATH + "api/card", card, allow_head=False)
    return app


async def start_mini_app(db, settings, telegram):
    runner = web.AppRunner(create_app(db, settings, telegram=telegram), access_log=None, shutdown_timeout=2)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", settings.mini_app_port).start()
    except OSError:
        await runner.cleanup()
        raise
    return runner
