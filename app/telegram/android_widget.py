from html import escape
import json
import re

from aiogram.types import BufferedInputFile, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from app.core.settings import ROOT
from app.telegram.ui import Screen


APP_RELEASE = "https://github.com/EdenleeGitHub/scriptable-android/releases/tag/v0.2.1"
SCRIPT = ROOT / "integrations/android_widget/ParaGraph Android.js"
MENU = "widget_android"
PLATFORM = "android"


def android_script(bot_username, setup_link=""):
    text = SCRIPT.read_text(encoding="utf-8")
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", bot_username or ""):
        text = text.replace('const BOT = "https://t.me/paragraffbot";', f'const BOT = "https://t.me/{bot_username}";')
    return text.replace('const INITIAL_LINK = "";', f'const INITIAL_LINK = {json.dumps(setup_link)};', 1).encode("utf-8")


async def user_screen(app, user, action):
    service = app.jobs.ios_widget
    uid, group_id = user["id"], user["group_id"]
    if not service or not service.enabled:
        return Screen("Виджет Android\nСервис виджетов пока не подключён.", back="settings", plain_text=True)
    if group_id is None:
        return Screen("Виджет Android\nСначала выберите учебную группу.", [[("Выбрать группу", "groups")]],
                      back="settings", plain_text=True)

    if action == MENU:
        record = await service.device(uid, PLATFORM)
        buttons = [
            [("Скачать скрипт" if record else "Получить файл подключения", "widget_android_file")],
            [("Получить ссылку для привязки", "widget_android_link")],
            [("Как добавить на экран", "widget_android_placement")],
        ]
        if record:
            buttons.append([("Проверить виджет", "widget_android_status"),
                            ("Отключить", "widget_android_disconnect")])
        return Screen(
            "Виджет Android\n\n"
            "Установите Scriptable Android. Скачайте файл из бота, импортируйте его в приложении и нажмите ▶.",
            buttons, links=[[("Скачать Scriptable Android", APP_RELEASE)]], links_first=True,
            back="settings", plain_text=True, reopen_target=MENU,
        )
    if action == "widget_android_file":
        record = await service.device(uid, PLATFORM)
        link = "" if record else await service.pair(uid, group_id, platform=PLATFORM)
        script = android_script(app.settings.bot_username, link)
        await app.bot.send_document(uid, BufferedInputFile(script, filename=SCRIPT.name),
                                    caption="Сохраните файл, импортируйте его в Scriptable Android и нажмите ▶.")
        note = ("Ваше подключение сохранится. Для нового телефона получите ссылку и вставьте её в скрипте."
                if record else "В файле уже есть привязка. Запустите скрипт в течение 20 минут.")
        return Screen(note, [[("Как добавить на экран", "widget_android_placement")],
                             [("Получить ссылку для привязки", "widget_android_link")]],
                      back=MENU, plain_text=True)
    if action == "widget_android_link":
        link = await service.pair(uid, group_id, platform=PLATFORM)
        keyboard = None
        if len(link) <= 256:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Скопировать ссылку", copy_text=CopyTextButton(text=link)),
            ]])
        # The one-use link belongs in a private message, outside the persisted navigation state.
        await app.bot.send_message(uid, "Ссылка для Android действует 20 минут.\n\n" + f"<code>{escape(link)}</code>",
                                   parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True),
                                   reply_markup=keyboard)
        return Screen("Ссылка отправлена в этот чат. Запустите ParaGraph Android. Если он уже подключён, "
                      "выберите «Подключить заново». Вставьте скопированную ссылку.",
                      back=MENU, plain_text=True)
    if action == "widget_android_placement":
        return Screen(
            "Добавить на рабочий экран\n\n"
            "1. Откройте импортированный ParaGraph Android в Scriptable Android и нажмите ▶.\n"
            "2. Выберите размер. Под предпросмотром нажмите «Добавить на главный экран» (添加到主屏幕) "
            "и подтвердите добавление.\n"
            "3. Если кнопка не сработала, удерживайте пустое место на рабочем экране, "
            "выберите «Виджеты» → Scriptable Android и укажите ParaGraph Android.",
            back=MENU, plain_text=True,
        )
    if action == "widget_android_status":
        status = await service.device_status(uid, group_id, platform=PLATFORM)
        text = {
            "ready": "Android подключён. На сервере есть свежая карточка.",
            "setup": "Привязка ещё действует. Запустите скрипт на телефоне.",
            "expired": "Привязка истекла. Получите новую ссылку и вставьте её в скрипте.",
            "missing": "У этой группы пока нет подключения Android.",
            "snapshot": "Android подключён. Сервер обновляет расписание группы.",
        }[status]
        buttons = [[("Получить ссылку для привязки", "widget_android_link")]] if status in {"expired", "missing"} else []
        return Screen("Состояние виджета Android\n" + text, buttons, back=MENU, plain_text=True)
    if action == "widget_android_disconnect":
        return Screen("Отключить расписание на Android?",
                      [[("Да, отключить", "widget_android_disconnect_yes")]], back=MENU, plain_text=True)
    if action == "widget_android_disconnect_yes":
        await service.disconnect(uid, platform=PLATFORM)
        return Screen("Виджет Android отключён.", back=MENU, plain_text=True)
    raise ValueError("Откройте раздел «Виджет Android» заново.")
