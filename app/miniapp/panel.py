import asyncio
from copy import copy, deepcopy
from secrets import token_hex
from types import SimpleNamespace
from urllib.parse import urlsplit

from app.render.cards import media_extension
from app.telegram.bot import NAV_VERSION
from app.telegram.ui import Panel, Screen


SECTIONS = [[("Администрирование", "admin"), ("Старостат", "elder_menu")],
            [("Расписание", "today"), ("Найти пару", "lesson_search")],
            [("Задания", "homework"), ("Мои оценки", "grades")],
            [("Материалы", "materials"), ("Подготовка", "study")],
            [("Виджет iPhone", "widget"), ("Настройки", "settings")],
            [("Ответы к ЦДЗ", "admin_cdz")]]
TELEGRAM_INPUT = {"admin_cf_add", "admin_groq_add", "admin_gemini_add", "admin_drive_add", "admin_widget_connect",
                  "admin_upload", "eios_import", "study_file", "media"}
TRANSPORT_FIELDS = {"message", "media", "extras", "actions", "nonce"}


class WebPanel(Panel):
    def __init__(self):
        self.states = {}
        self.screens = {}

    async def current(self, uid):
        return deepcopy(self.states.get(uid, {}))

    async def put(self, uid, state):
        self.states[uid] = deepcopy(state)

    async def remove(self, uid, message):
        pass

    async def show(self, uid, screen, state, *, nav=True, remember=True, target=""):
        if not nav:
            return
        self.remember_screen(screen, state, remember, target)
        actions = [action for row in screen.buttons for _, action in row]
        if screen.show_back:
            actions.append("nav_back")
        state.update(message=0, nonce=token_hex(8), actions=actions)
        self.screens[uid] = screen
        await self.put(uid, state)

    def view(self, uid):
        screen, state = self.screens[uid], self.states[uid]
        buttons = list(screen.buttons)
        if screen.show_back:
            buttons.append([("‹ Назад", "nav_back")])
        links = [[(label, url) for label, url in row if urlsplit(url).scheme in {"https", "tg"}] for row in screen.links]
        mode = state.get("mode")
        return {"text": screen.text, "buttons": buttons, "links": [row for row in links if row],
                "nonce": state["nonce"], "input": bool(mode and mode not in TELEGRAM_INPUT),
                "telegram_input": mode in TELEGRAM_INPUT, "can_continue": screen.show_back or bool(mode),
                "card": bool(screen.timetable or screen.image)}


class WebWorkflow:
    def __init__(self, telegram):
        self.telegram = telegram
        self.app = copy(telegram)
        self.app.panel = WebPanel()
        self.app.work = {}
        self.app.home = self.home
        self.locks = {}
        self.cards = {}

    async def home(self, user, state):
        state.pop("mode", None)
        return Screen("Функции ПараГрафа", SECTIONS, show_back=False)

    async def run(self, uid, payload):
        lock = self.locks.setdefault(uid, asyncio.Lock())
        async with lock:
            panel = self.app.panel
            state = await panel.current(uid)
            kind = payload.get("kind")
            if kind == "open" or kind == "home":
                if kind == "home" or not state:
                    async with self.app.user_lock(uid):
                        user = await self.app.ensure_user(uid, "")
                        if not user:
                            raise PermissionError
                        state["nav_scope"] = [self.app.user_role(user), user["group_id"], NAV_VERSION]
                        await panel.show(uid, await self.home(user, state), state)
                return panel.view(uid)
            if not state or payload.get("nonce") != state["nonce"]:
                raise ValueError("Экран обновился. Откройте раздел ещё раз.")
            actor = SimpleNamespace(id=uid)
            if kind == "button":
                target = payload.get("value")
                if target not in state["actions"]:
                    raise ValueError("Эта кнопка недоступна на текущем экране.")

                async def acknowledge():
                    pass

                query = SimpleNamespace(from_user=actor, message=SimpleNamespace(chat=actor, message_id=0),
                                        data=f"p:{state['nonce']}:{target}", answer=acknowledge)
                await self.app.callback(query)
            elif kind == "input":
                value = payload.get("value")
                if (not state.get("mode") or state["mode"] in TELEGRAM_INPUT or not isinstance(value, str)
                        or not value.strip() or len(value) > 4000):
                    raise ValueError("Введите текст или продолжите действие в Telegram.")
                await self.app.message(SimpleNamespace(from_user=actor, message_id=None, text=value, document=None,
                                                       caption=None, photo=None, voice=None))
            elif kind == "telegram":
                return await self.handoff(uid, panel.screens[uid], state)
            else:
                raise ValueError("Неизвестное действие.")
            return panel.view(uid)

    async def card(self, uid, nonce):
        lock = self.locks.setdefault(uid, asyncio.Lock())
        async with lock:
            panel = self.app.panel
            state = await panel.current(uid)
            if not nonce or nonce != state.get("nonce"):
                return None
            screen = panel.screens[uid]
            if not (screen.timetable or screen.image):
                return None
            cached = self.cards.get(uid)
            if cached and cached[0] == nonce:
                return cached[1:]
            renderer = self.telegram.panel.renderer
            data = await (renderer.timetable(*screen.timetable) if screen.timetable else renderer.card(*screen.image))
            kind = {"jpg": "image/jpeg", "gif": "image/gif", "mp4": "video/mp4"}[media_extension(data)]
            self.cards[uid] = (nonce, data, kind)
            return data, kind

    async def handoff(self, uid, screen, state):
        async with self.telegram.user_lock(uid):
            current = await self.telegram.panel.current(uid)
            current.pop("mode", None)
            current.update({key: value for key, value in state.items() if key not in TRANSPORT_FIELDS})
            await self.telegram.panel.show(uid, screen, current, remember=False)
        return {"telegram_url": f"https://t.me/{self.telegram.settings.bot_username}"}
