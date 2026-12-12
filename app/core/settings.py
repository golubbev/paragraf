import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL
from app.core.env_file import update_env


ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore", env_file_encoding="utf-8")

    bot_token: SecretStr = SecretStr("")
    bot_username: str = ""
    admin_ids: str = ""
    allowed_user_ids: str = ""
    pilot_ids: str = ""
    tz_default: str = "Europe/Moscow"
    data_dir: Path = ROOT / "data"
    providers_file: Path = ROOT / "config" / "providers.yaml"
    ai_free_only: bool = True
    daily_ai_limit_user: int = Field(60, ge=1)
    daily_ai_limit_total: int = Field(400, ge=1)
    ai_workers: int = Field(4, ge=1, le=8)
    ai_backlog: int = Field(12, ge=0, le=16)
    telegram_updates_per_second: int = Field(25, ge=1, le=100)
    max_file_bytes: int = Field(50_000_000, ge=1024, le=50_000_000)
    telegram_local_api_url: str = ""
    mini_app_url: str = ""
    mini_app_port: int = Field(8765, ge=1024, le=65535)
    schedule_minutes: int = Field(30, ge=5)
    deployment: str = "college"
    stage3_enabled: bool = False
    custom_emoji: bool = True
    emoji_set: str = "RestrictedEmoji"
    news_emoji_set: str = "NewsEmoji"
    group_lead_minutes: int = Field(15, ge=5, le=60)
    group_digest: str = "20:00"
    groq_api_key: SecretStr = SecretStr("")
    groq_free_account: bool = False
    cerebras_api_key: SecretStr = SecretStr("")
    gemini_api_key: SecretStr = SecretStr("")
    gemini_api_keys: SecretStr = SecretStr("[]")
    gemini_free_account: bool = False
    cloudflare_account_id: str = ""
    cloudflare_api_token: SecretStr = SecretStr("")
    cloudflare_accounts: SecretStr = SecretStr("{}")
    openrouter_api_key: SecretStr = SecretStr("")
    drive_folder_id: str = ""
    drive_client_id: str = ""
    drive_client_secret: SecretStr = SecretStr("")
    drive_refresh_token: SecretStr = SecretStr("")
    group_backup_key: SecretStr = SecretStr("")
    ios_widget_url: str = ""
    ios_widget_secret: SecretStr = SecretStr("")
    student_guide_url: str = ""
    elder_guide_url: str = ""

    @field_validator("student_guide_url", "elder_guide_url")
    @classmethod
    def guide_url(cls, value):
        value = value.strip()
        url = urlsplit(value)
        if value and (url.scheme != "https" or not url.hostname or url.username or url.password
                      or any(char.isspace() for char in value)):
            raise ValueError("Для инструкции нужна открываемая ссылка https://.")
        return value

    @field_validator("ios_widget_url")
    @classmethod
    def script_deployment(cls, value):
        if value and not re.fullmatch(r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]{20,220}/exec", value):
            raise ValueError("Нужна ссылка на развёртывание Google Apps Script, заканчивающаяся на /exec.")
        return value

    @field_validator("ios_widget_secret")
    @classmethod
    def widget_secret(cls, value):
        if value.get_secret_value() and not re.fullmatch(r"[A-Za-z0-9_-]{43,120}", value.get_secret_value()):
            raise ValueError("WIDGET_SECRET должен содержать от 43 символов A–Z, a–z, 0–9, _ или -.")
        return value

    @field_validator("telegram_local_api_url")
    @classmethod
    def local_bot_api(cls, value):
        if not value:
            return ""
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or url.hostname not in {"localhost", "127.0.0.1", "::1"}
                or url.username or url.password or url.path.rstrip("/") or url.query or url.fragment):
            raise ValueError("TELEGRAM_LOCAL_API_URL должен указывать на локальный Bot API.")
        return value.rstrip("/")

    @field_validator("mini_app_url")
    @classmethod
    def mini_app_https(cls, value):
        value = value.strip()
        if not value:
            return ""
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment
                or url.path.rstrip("/") != "/admin-app" or any(char.isspace() for char in value)):
            raise ValueError("MINI_APP_URL должен указывать на HTTPS-адрес /admin-app/.")
        return value.rstrip("/") + "/"

    @field_validator("ai_free_only")
    @classmethod
    def free_only(cls, value: bool) -> bool:
        if not value:
            raise ValueError("AI_FREE_ONLY обязано быть true")
        return value

    @field_validator("tz_default")
    @classmethod
    def timezone_exists(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("group_digest")
    @classmethod
    def digest_time(cls, value: str) -> str:
        hour, minute = value.split(":")
        if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
            raise ValueError("GROUP_DIGEST ожидает время ЧЧ:ММ")
        return f"{int(hour):02d}:{int(minute):02d}"

    @field_validator("admin_ids", "allowed_user_ids", "pilot_ids")
    @classmethod
    def validate_ids(cls, value: str) -> str:
        if any(not item.strip().isascii() or not item.strip().isdigit() or int(item) == 0
               for item in value.split(",") if item.strip()):
            raise ValueError("Ожидаются Telegram ID через запятую")
        return value

    @property
    def admins(self) -> set[int]:
        return {int(item) for item in self.admin_ids.split(",") if item.strip()}

    @property
    def allowed_users(self) -> set[int]:
        configured = ",".join((self.allowed_user_ids, self.pilot_ids))
        return self.admins | {int(item) for item in configured.split(",") if item.strip()}

    @property
    def db_path(self) -> Path:
        return self.data_dir.resolve() / "bot.sqlite3"

    def sqlite_url(self, *, async_driver: bool = False) -> str:
        driver = "sqlite+aiosqlite" if async_driver else "sqlite"
        return URL.create(driver, database=str(self.db_path)).render_as_string(hide_password=False)

    def workers_accounts(self):
        stored = json.loads(self.cloudflare_accounts.get_secret_value())
        legacy = self.cloudflare_api_token.get_secret_value()
        if legacy and self.cloudflare_account_id:
            stored.setdefault(self.cloudflare_account_id.lower(), legacy)
        return {key: token for key, token in stored.items()
                if re.fullmatch(r"[a-f0-9]{32}", key) and isinstance(token, str) and token}

    def add_workers_account(self, account, token):
        if not re.fullmatch(r"[a-fA-F0-9]{32}", account) or not re.fullmatch(r"[A-Za-z0-9_-]{20,250}", token):
            raise ValueError("Нужны Account ID из 32 шестнадцатеричных символов и API Token Workers AI.")
        values = json.loads(self.cloudflare_accounts.get_secret_value())
        values[account.lower()] = token
        encoded = json.dumps(values, separators=(",", ":"))
        update_env(ROOT / ".env", {"CLOUDFLARE_ACCOUNTS": encoded})
        self.cloudflare_accounts = SecretStr(encoded)

    def gemini_keys(self):
        stored = json.loads(self.gemini_api_keys.get_secret_value() or "[]")
        legacy = self.gemini_api_key.get_secret_value()
        keys = {"gemini": legacy} if legacy else {}
        for key in stored:
            if isinstance(key, str) and key and key != legacy:
                fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
                keys[f"gemini:{fingerprint}"] = key
        return keys

    def add_free_ai_key(self, provider, key):
        if provider == "gemini":
            if not re.fullmatch(r"(?:AIza[A-Za-z0-9_-]{20,100}|AQ\.[A-Za-z0-9_.-]{20,1000})", key):
                raise ValueError("Скопируйте ключ целиком из Google AI Studio. Поддерживаются ключи AQ. и AIza.")
            keys = self.gemini_keys()
            name = next((name for name, saved in keys.items() if saved == key), None)
            if not name:
                name = f"gemini:{hashlib.sha256(key.encode()).hexdigest()[:16]}"
                keys[name] = key
            encoded = json.dumps([saved for name, saved in keys.items() if name != "gemini"], separators=(",", ":"))
            update_env(ROOT / ".env", {"GEMINI_API_KEYS": encoded, "GEMINI_FREE_ACCOUNT": "true"})
            self.gemini_api_keys, self.gemini_free_account = SecretStr(encoded), True
            return name
        if provider != "groq" or not re.fullmatch(r"gsk_[A-Za-z0-9_-]{20,250}", key):
            raise ValueError("Проверьте формат ключа Groq.")
        update_env(ROOT / ".env", {"GROQ_API_KEY": key, "GROQ_FREE_ACCOUNT": "true"})
        self.groq_api_key, self.groq_free_account = SecretStr(key), True
        return provider

    def save_drive(self, folder, client_id, client_secret, refresh_token, key):
        update_env(ROOT / ".env", {"DRIVE_FOLDER_ID": folder, "DRIVE_CLIENT_ID": client_id,
                                  "DRIVE_CLIENT_SECRET": client_secret, "DRIVE_REFRESH_TOKEN": refresh_token,
                                  "GROUP_BACKUP_KEY": key})
        self.drive_folder_id = folder
        self.drive_client_id = client_id
        self.drive_client_secret = SecretStr(client_secret)
        self.drive_refresh_token = SecretStr(refresh_token)
        self.group_backup_key = SecretStr(key)

    def save_ios_widget(self, url, secret):
        update_env(ROOT / ".env", {"IOS_WIDGET_URL": url, "IOS_WIDGET_SECRET": secret})
        self.ios_widget_url = url
        self.ios_widget_secret = SecretStr(secret)
