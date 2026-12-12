from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile

from app.core.ios_widget import APP_STORE, ASSETS, scriptable_package
from app.telegram.ui import Screen


async def user_screen(app, user, action):
    service = app.jobs.ios_widget
    group_id, uid = user["group_id"], user["id"]
    if action == "widget_placement":
        return Screen("Добавить на экран iPhone\n\n"
                      "1. Удерживайте пустое место на экране «Домой».\n"
                      "2. Нажмите «+» или «Изменить» → «Добавить виджет» и найдите Scriptable.\n"
                      "3. Выберите размер. Удерживайте виджет → «Изменить виджет».\n"
                      "4. В поле Script выберите ParaGraph. Поле Parameter оставьте пустым.\n\n"
                      "Большой показывает день, средний — ближайшие пары, маленький — одну пару. "
                      "Чтобы вывести исходную графическую карточку, введите «карточка» в поле Parameter.",
                      back="widget", plain_text=True)
    if not service or not service.enabled:
        return Screen("Виджет iPhone\nОжидает подключения сервиса администратором.",
                      back="settings", plain_text=True)
    if action == "widget":
        connected = await app.db.one("SELECT 1 FROM ios_widget_devices WHERE user_id=?", (uid,))
        buttons = [[("2. Скачать обновление ParaGraph" if connected else "2. Получить файл ParaGraph", "widget_file")],
                   [("3. " + ("Переподключить виджет" if connected else "Подключить виджет"), "widget_pair")],
                   [("4. Добавить на экран", "widget_placement")]]
        if connected:
            buttons.append([("Проверить виджет", "widget_status"), ("Отключить устройство", "widget_disconnect")])
        if group_id is None:
            return Screen("Виджет iPhone\nСначала выберите учебную группу.", [[("Выбрать группу", "groups")]],
                          back="settings", plain_text=True)
        setup = ("Нажмите «Проверить виджет», чтобы узнать состояние подключения. "
                 "Если Scriptable попросит ссылку, получите новую в этом меню." if connected else
                 "1. Установите Scriptable (iOS 17 или новее).\n2. Импортируйте готовый файл.\n"
                 "3. Откройте персональную ссылку. Бот сам подставит вашу группу.")
        return Screen("Виджет iPhone\n\n" + setup,
                      buttons, links=[[("1. Установить Scriptable", APP_STORE)]], links_first=True,
                      back="settings", plain_text=True)
    if action == "widget_file":
        await app.bot.send_document(uid, BufferedInputFile(scriptable_package(app.settings.bot_username),
                                                            filename="ParaGraph.scriptable"))
        connected = await app.db.one("SELECT 1 FROM ios_widget_devices WHERE user_id=?", (uid,))
        note = ("Замените предыдущий скрипт при импорте и запустите обновлённый ParaGraph в Scriptable. "
                "Если приложение сохранило его копией, выберите обновлённый скрипт в настройках виджета. "
                "Запрашивайте новую ссылку, если скрипт попросит подключение." if connected else
                "Подтвердите импорт, затем вернитесь к боту и нажмите «Подключить виджет».")
        buttons = [[("Настроить на экране", "widget_placement")], [("Переподключить виджет", "widget_pair")]] if connected else [
            [("Подключить виджет", "widget_pair")]]
        return Screen("На iPhone откройте ParaGraph.scriptable, нажмите «Поделиться» и выберите Scriptable. " + note,
                      buttons, back="widget", plain_text=True)
    if action == "widget_pair":
        url = await service.pair(uid, group_id)
        return Screen("Откройте персональную ссылку на iPhone и нажмите «Открыть Scriptable». Она действует 20 минут "
                      "и используется один раз. После подключения добавьте виджет на экран.\n\n"
                      "Если приложение не открылось, откройте ссылку в Safari или скопируйте её "
                      "и вставьте при запуске ParaGraph в Scriptable.",
                      [[("Добавить на экран", "widget_placement")]], links=[[("Открыть настройку на iPhone", url)]],
                      back="widget", plain_text=True, links_first=True)
    if action == "widget_status":
        status = await service.device_status(uid, group_id)
        text = {
            "ready": "Устройство подключено. На сервере есть свежая карточка расписания.",
            "setup": "Ссылка ещё действует. Откройте её на iPhone и нажмите «Открыть Scriptable».",
            "expired": "Ссылка истекла до завершения настройки. Получите новую и откройте её на iPhone в течение 20 минут.",
            "missing": "Для этой группы пока нет подключения. Получите ссылку для iPhone.",
            "snapshot": "Устройство подключено. Сервер обновляет расписание группы.",
        }[status]
        buttons = [[("Получить новую ссылку", "widget_pair")]] if status in {"expired", "missing"} else []
        return Screen(f"Состояние виджета\n{text}", buttons, back="widget", plain_text=True)
    if action == "widget_disconnect":
        return Screen("Отключить виджет на iPhone?", [[("Отключить", "widget_disconnect_yes")]],
                      back="widget", plain_text=True)
    if action == "widget_disconnect_yes":
        await service.disconnect(uid)
        return Screen("Виджет отключён. Для повторного подключения получите новую ссылку.", back="widget",
                      plain_text=True)
    raise ValueError("Откройте раздел «Виджет iPhone» заново.")


async def admin_screen(admin, user, state, action):
    service = admin.jobs.ios_widget
    if action == "admin_widget_files":
        for name in ("Code.gs", "appsscript.json"):
            await admin.bot.send_document(user["id"], BufferedInputFile((ASSETS / name).read_bytes(), filename=name))
        return Screen("Создайте проект Google Apps Script и вставьте Code.gs. В настройках включите отображение "
                      "манифеста и вставьте appsscript.json, чтобы дать проекту доступ к своим файлам. Добавьте "
                      "WIDGET_SECRET со случайной строкой от 43 символов. Разверните как веб-приложение. "
                      "Выполнять от своего имени, доступ — «Все». Скопируйте ссылку с /exec.",
                      [[("Ввести ссылку и секрет", "admin_widget_connect")]],
                      links=[[("Открыть Google Apps Script", "https://script.google.com/home")]],
                      back="admin_widget", plain_text=True)
    if action == "admin_widget_connect":
        state["mode"] = action
        return Screen("Отправьте адрес /exec и WIDGET_SECRET двумя строками в личке с ботом.",
                      back="admin_widget", plain_text=True)
    if action == "admin_widget_check" and service and service.enabled:
        count, totals = await service.diagnostics()
        lines = ["Диагностика виджетов iPhone", f"Сервис Google отвечает · записей подключения: {count}"]
        if totals is None:
            lines.append("Версия Google Apps Script пока не выдаёт состояния устройств.")
        else:
            lines += [f"Есть свежее расписание: {totals['ready']}", f"Ожидают открытия ссылки: {totals['setup']}",
                      f"Ссылка истекла: {totals['expired']}", f"Нет записи в Google: {totals['missing']}",
                      f"Ждут расписания от сервера: {totals['snapshot']}"]
        return Screen("\n".join(lines), back="admin_widget", plain_text=True)
    enabled = bool(service and service.enabled)
    buttons = [[("Получить код для Google", "admin_widget_files")],
               [("Настроить подключение", "admin_widget_connect")]]
    if enabled:
        buttons.append([("Проверить подключение", "admin_widget_check")])
    return Screen("Виджеты iPhone\n" + ("Сервис подключён." if enabled else "Ожидает подключения Google Apps Script."),
                  buttons, back="admin", plain_text=True)


async def admin_connect(admin, user, state, message):
    try:
        await admin.bot.delete_message(user["id"], message.message_id)
    except TelegramAPIError:
        state["mode"] = "admin_widget_connect"
        return Screen("Telegram не удалил сообщение. Удалите его перед повторной попыткой.", back="admin_widget",
                      plain_text=True, input_accepted=False)
    parts = (message.text or "").split()
    if len(parts) != 2 or not admin.jobs.ios_widget:
        state["mode"] = "admin_widget_connect"
        return Screen("Отправьте адрес /exec и WIDGET_SECRET двумя строками.", back="admin_widget",
                      plain_text=True, input_accepted=False)
    try:
        await admin.jobs.ios_widget.connect(*parts)
    except ValueError as error:
        state["mode"] = "admin_widget_connect"
        return Screen(str(error).splitlines()[0], back="admin_widget", plain_text=True, input_accepted=False)
    return Screen("Google Apps Script подключён. «Виджет iPhone» появился в настройках бота.", back="admin_widget",
                  plain_text=True)
