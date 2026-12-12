import argparse
import asyncio
from contextlib import suppress
from getpass import getpass
import re
from urllib.parse import urlsplit

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.env_file import update_env
from app.core.settings import ROOT


PROVIDERS = {
    "answers": ("CDZ-Answers", "CDZ_AnswersBot"),
    "freecdz": ("FreeCDZ", "FreeCDZMesh_bot"),
}
ANSWER_BUTTON = re.compile(r"(?:(?:получить|показать|посмотреть|открыть|смотреть) )?ответы(?: на (?:задание|тест))?")
WAITING = re.compile(r"подожд|ожидайте|ищ(?:ем|у) ответ|поиск ответов|обрабатыва|в обработке|решаем|запрос принят", re.I)
RESPONSE_SECONDS = 60
POLL_SECONDS = 3


class CDZSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_prefix="CDZ_", extra="ignore", env_file_encoding="utf-8")

    api_id: int = 0
    api_hash: SecretStr = SecretStr("")
    answers_session: SecretStr = SecretStr("")
    freecdz_session: SecretStr = SecretStr("")
    answers_account: int = 0
    freecdz_account: int = 0

    def session(self, provider):
        return getattr(self, f"{provider}_session").get_secret_value()

    def connected(self, provider):
        return bool(self.api_id and self.api_hash.get_secret_value() and self.session(provider))

    def account(self, provider):
        return getattr(self, f"{provider}_account")


def public_link(value):
    if not value or len(value) > 2048 or any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        return False
    try:
        url = urlsplit(value)
        domain = (url.hostname or "").encode("idna").decode("ascii").rstrip(".")
        return (url.scheme == "https" and url.port in (None, 443) and not url.username and not url.password
                and bool(re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z][a-z0-9-]*", domain))
                and not domain.endswith((".local", ".internal", ".localhost")))
    except (ValueError, UnicodeError):
        return False


def answer_button(label):
    return bool(ANSWER_BUTTON.fullmatch(" ".join(re.findall(r"[а-яё]+", label.casefold()))))


def telegram_client(config, session=""):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    return TelegramClient(StringSession(session), config.api_id, config.api_hash.get_secret_value(),
                          timeout=10, request_retries=0, connection_retries=0, flood_sleep_threshold=0,
                          auto_reconnect=False, receive_updates=False, device_model="ПараГраф · ЦДЗ", lang_code="ru")


class CDZRelay:
    def __init__(self):
        self.locks = {provider: asyncio.Lock() for provider in PROVIDERS}
        self.next_request = dict.fromkeys(PROVIDERS, 0)

    async def lookup(self, provider, url):
        if provider not in PROVIDERS or not public_link(url):
            raise ValueError("Пришлите одну ссылку на задание, начинающуюся с https://.")
        from telethon import errors

        config = CDZSettings()
        if not config.connected(provider):
            raise ValueError("Подключите Telegram-аккаунт для этого сервиса на компьютере с ПараГрафом.")
        other = next(key for key in PROVIDERS if key != provider)
        if config.session(provider) == config.session(other):
            raise ValueError("Подключите отдельный Telegram-аккаунт для каждого сервиса.")
        lock = self.locks[provider]
        if lock.locked():
            raise ValueError("Сервис уже ищет ответы. Дождитесь окончания запроса.")
        clock = asyncio.get_running_loop().time
        async with lock:
            delay = self.next_request[provider] - clock()
            if delay > 0:
                raise ValueError(f"Повторите запрос через {int(delay) + 1} сек.")
            try:
                client = telegram_client(config, config.session(provider))
            except ValueError:
                raise ValueError("Сессия Telegram повреждена. Подключите аккаунт заново.") from None
            try:
                async with asyncio.timeout(RESPONSE_SECONDS + 15):
                    await client.connect()
                    account = await client.get_me()
                    if not account or account.bot:
                        raise ValueError("Вход в Telegram истёк. Подключите аккаунт заново.")
                    if account.id == config.account(other):
                        raise ValueError("Подключите отдельный Telegram-аккаунт для каждого сервиса.")
                    bot = await client.get_entity(PROVIDERS[provider][1])
                    if not getattr(bot, "bot", False):
                        raise ValueError("В Telegram не удалось подтвердить адрес сервиса.")
                    self.next_request[provider] = clock() + RESPONSE_SECONDS + 15
                    sent = await client.send_message(bot, url, link_preview=False, parse_mode=None)
                    result = await self.read_reply(client, bot, sent.id)
                    self.next_request[provider] = clock() + 10
                    return result
            except errors.FloodWaitError as error:
                self.next_request[provider] = max(self.next_request[provider], clock() + error.seconds)
                raise ValueError(f"Telegram просит подождать {error.seconds} сек. перед следующим запросом.") from None
            except errors.UnauthorizedError:
                raise ValueError("Вход в Telegram истёк. Подключите аккаунт заново.") from None
            except (TimeoutError, OSError, errors.RPCError):
                raise ValueError("Сервис не ответил вовремя. Проверьте его чат на подключённом аккаунте.") from None
            finally:
                with suppress(OSError):
                    await client.disconnect()

    async def read_reply(self, client, bot, sent_id):
        from telethon.tl.types import InlineButtonTypeCallback, InlineButtonTypeUrl, MessageEntityTextUrl

        clicked = False
        previous = None
        while True:
            messages = await client.get_messages(bot, limit=10, min_id=sent_id)
            for message in messages:
                if message.id <= sent_id or message.out or message.sender_id != bot.id or (
                    message.reply_to_msg_id not in (None, sent_id)
                ):
                    continue
                text = (message.raw_text or "").strip()
                buttons = [button for row in message.buttons or [] for button in row if answer_button(button.text)]
                for button in buttons:
                    if isinstance(button.button.type, InlineButtonTypeUrl) and public_link(button.url):
                        return text, button.url
                for entity, label in message.get_entities_text(MessageEntityTextUrl):
                    if answer_button(label) and public_link(entity.url):
                        return text, entity.url
                callback = next((button for button in buttons if isinstance(button.button.type, InlineButtonTypeCallback)
                                 and not button.button.type.requires_password), None)
                if callback and not clicked:
                    clicked = True
                    previous = None
                    response = await callback.click()
                    if public_link(getattr(response, "url", None)):
                        return text, response.url
                    if response and response.message and not WAITING.search(response.message):
                        return response.message, ""
                    break
                if not text or WAITING.search(text) or callback:
                    continue
                candidate = (message.id, text)
                if candidate == previous:
                    return text, ""
                previous = candidate
                break
            await asyncio.sleep(POLL_SECONDS)


async def sign_in(providers):
    config = CDZSettings()
    if not config.api_id or not config.api_hash.get_secret_value():
        print("Введите данные приложения из https://my.telegram.org/apps")
        config.api_id = int(input("api_id: ").strip())
        api_hash = getpass("api_hash: ").strip()
        if not config.api_id > 0 or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
            raise ValueError("Проверьте api_id и api_hash.")
        config.api_hash = SecretStr(api_hash)
    for provider in providers:
        print(f"\nВход для @{PROVIDERS[provider][1]}. Введите номер отдельного аккаунта.")
        client = telegram_client(config)
        try:
            await client.start(phone=lambda: getpass("Номер с кодом страны: "),
                               code_callback=lambda: getpass("Код Telegram: "),
                               password=lambda: getpass("Пароль двухэтапной проверки: "))
            account = await client.get_me()
            other = next(key for key in PROVIDERS if key != provider)
            if account.id == config.account(other):
                await client.log_out()
                raise ValueError("Этот аккаунт уже подключён к другому сервису.")
            update_env(ROOT / ".env", {"CDZ_API_ID": str(config.api_id),
                                       "CDZ_API_HASH": config.api_hash.get_secret_value(),
                                       f"CDZ_{provider.upper()}_SESSION": client.session.save(),
                                       f"CDZ_{provider.upper()}_ACCOUNT": str(account.id)})
            setattr(config, f"{provider}_account", account.id)
            print(f"Аккаунт для @{PROVIDERS[provider][1]} подключён.")
        finally:
            await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Подключение аккаунтов Telegram для ЦДЗ")
    parser.add_argument("--login", choices=("both", *PROVIDERS), default="both")
    args = parser.parse_args()
    try:
        asyncio.run(sign_in(PROVIDERS if args.login == "both" else (args.login,)))
    except KeyboardInterrupt:
        parser.exit(1, "Подключение остановлено.\n")
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"Подключение не завершилось ({type(error).__name__}). Проверьте данные приложения и вход в Telegram.\n")
