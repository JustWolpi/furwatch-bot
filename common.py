"""Общие инструменты: настройки из .env, логи, разбор ввода, Telegram и картинки."""
import html
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
import telebot
from dotenv import load_dotenv
from telebot.apihelper import ApiHTTPException, ApiInvalidJSONException, ApiTelegramException

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "bot_data"

# Паузы перед повтором, если до Telegram не удалось достучаться
RETRY_PAUSES = (5, 10)

log = logging.getLogger("updater")


# ── НАСТРОЙКИ ────────────────────────────────────────────────────────────

# interpolate=False: иначе символы вида ${...} в пароле были бы подменены
load_dotenv(BASE_DIR / ".env", interpolate=False)


def env(name, default=None):
    """Значение из .env. Без default настройка обязательна."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if default is None:
        sys.exit(f"Не задана настройка {name}. Скопируй .env.example в .env и заполни его.")
    return default


def env_int(name, default=None):
    value = env(name, None if default is None else str(default))
    try:
        return int(value)
    except ValueError:
        sys.exit(f"Настройка {name} должна быть целым числом, а сейчас: {value!r}")


def env_list(name):
    """Список значений через пробел или перенос строки. Может быть пустым."""
    return env(name, "").split()


def env_bool(name, default):
    return env(name, "1" if default else "0").lower() in ("1", "true", "yes", "on", "да")


# Лимит веса фото в памяти (на диск ничего не пишется; лимит Telegram sendPhoto — 10 МБ)
MAX_PHOTO_BYTES = max(1, min(env_int("MAX_PHOTO_MB", 10), 10)) * 1024 * 1024


def _owner_id():
    """Личный Telegram ID владельца. TELEGRAM_CHAT_ID — прежнее имя настройки."""
    owner = env_int("OWNER_ID", env_int("TELEGRAM_CHAT_ID", 0))
    if owner <= 0:
        sys.exit("Укажи в .env настройку OWNER_ID: свой личный Telegram ID (положительное число).")
    return owner


OWNER_ID = _owner_id()


def _timezone():
    name = env("TIMEZONE", "Europe/Moscow")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        sys.exit(f"Неизвестный часовой пояс TIMEZONE={name}. На Windows поможет: pip install tzdata")


TIMEZONE = _timezone()


# ── ЛОГИ ─────────────────────────────────────────────────────────────────

_TOKEN_RE = re.compile(r"\d{6,}:[\w-]{30,}")


def hide_tokens(text):
    """Убирает токен бота: requests пишет в текст ошибки полный URL."""
    return _TOKEN_RE.sub("<token>", str(text))


class _HideTokens(logging.Formatter):
    def format(self, record):
        return hide_tokens(super().format(record))


def setup_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_HideTokens("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    telebot.logger.handlers.clear()  # пусть пишет через общий обработчик


# ── РАЗБОР ВВОДА ─────────────────────────────────────────────────────────

def parse_names(text):
    """«~один, два  ~один» -> ["один", "два"]: режет по пробелам и запятым,
    срезает ~ в начале и убирает повторы без учёта регистра."""
    names = {}
    for part in re.split(r"[\s,;]+", text):
        name = part.lstrip("~")
        if name:
            names.setdefault(name.casefold(), name)
    return list(names.values())


# ── ОГРАНИЧЕНИЕ ЧАСТОТЫ ЗАПРОСОВ ─────────────────────────────────────────

class RateLimiter:
    """Не даёт обращаться к сайту чаще, чем раз в interval секунд, из любых потоков."""

    def __init__(self, interval):
        self.interval = interval
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self):
        with self._lock:
            pause = self._next - time.monotonic()
            if pause > 0:
                time.sleep(pause)
            self._next = time.monotonic() + self.interval


# ── TELEGRAM ─────────────────────────────────────────────────────────────

def escape(text):
    """Готовит чужой текст к отправке с parse_mode=HTML.

    unescape нужен на случай, если сайт уже отдал текст с &amp; и т.п."""
    return html.escape(html.unescape(str(text)))


def is_temporary(error):
    """Сетевые и SSL-ошибки, 429 и сбои на стороне Telegram: есть смысл повторить."""
    if isinstance(error, ApiTelegramException):
        return error.error_code == 429 or error.error_code >= 500
    # Ошибки requests и ssl наследуются от OSError
    return isinstance(error, (OSError, ApiHTTPException, ApiInvalidJSONException))


def call_telegram(method, *args, **kwargs):
    """Вызывает метод бота, повторяя его при временных ошибках."""
    for pause in (*RETRY_PAUSES, None):
        try:
            return method(*args, **kwargs)
        except Exception as e:
            if pause is None or not is_temporary(e):
                raise
            if isinstance(e, ApiTelegramException) and e.error_code == 429:
                pause = e.result_json.get("parameters", {}).get("retry_after", pause) + 1
            log.warning("Telegram: %s. Повторю через %s сек", e, pause)
            time.sleep(pause)


def download_image(url, headers=None, max_bytes=MAX_PHOTO_BYTES):
    """Содержимое картинки в памяти (без записи на диск), либо None, если недоступна/тяжелее лимита."""
    try:
        with requests.get(url, headers=headers, timeout=20, stream=True) as response:
            response.raise_for_status()
            if not response.headers.get("Content-Type", "image/").startswith("image/"):
                return None
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                return None
            data = bytearray()
            for chunk in response.iter_content(64 * 1024):
                data.extend(chunk)
                if len(data) > max_bytes:
                    return None
            return bytes(data) or None
    except requests.RequestException as e:
        log.warning("Не удалось загрузить картинку: %s", e)
        return None
