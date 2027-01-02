"""Основа всех ботов: доступ, общие команды, рассылка и фоновая проверка.

Каждый автор запрашивается у сайта один раз за проверку, сколько бы людей на
него ни подписалось. Ответы и ошибки пользователей друг другу не показываются."""
import threading
import time
from collections import Counter, OrderedDict, defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime

import telebot
from telebot.apihelper import ApiTelegramException
from telebot.types import (BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup)

from common import (DATA_DIR, MAX_PHOTO_BYTES, OWNER_ID, TIMEZONE, call_telegram, download_image, env,
                    env_bool, env_int, escape, hide_tokens, is_temporary, log, parse_names)
from storage import ALLOWED, BANNED, PENDING, Storage

# Сколько последних постов автора проверяем всегда. Если среди них нет ни
# одного знакомого, смотрим глубже (см. pick_unsent).
RECENT_POSTS = 10
# Ограничения Telegram
MAX_CAPTION = 1024
MAX_MESSAGE = 4096
# Как часто один человек может вызывать команды, которые обращаются к сайту
HEAVY_COMMAND_SECONDS = 5
# Как часто пользователи (кроме владельца) могут запускать внеочередную проверку
UPDATE_COOLDOWN_SECONDS = 5 * 60
# Сколько необработанных просьб о доступе хранить
MAX_PENDING = 50

ACCESS_MODE = env("ACCESS_MODE", "allowlist").lower()
if ACCESS_MODE not in ("allowlist", "open"):
    raise SystemExit(f"ACCESS_MODE может быть allowlist или open, а сейчас: {ACCESS_MODE}")
MAX_USERS = env_int("MAX_USERS", 100)
MAX_ARTISTS = env_int("MAX_ARTISTS_PER_USER", 50)


class UserActionNeeded(Exception):
    """Без владельца не починить: протухла кука, неверный пароль и т.п."""


class ChatGone(Exception):
    """Пользователь заблокировал бота или удалил аккаунт."""


@dataclass(frozen=True)
class Post:
    id: str
    text: str  # готовое HTML-сообщение
    images: tuple = ()  # ссылки на превью, от лучшей к запасной
    owner_only: bool = False  # виден только благодаря аккаунту владельца


@dataclass(frozen=True)
class Request:
    """Команда пользователя."""
    chat_id: int
    args: str = ""

    @property
    def is_owner(self):
        return self.chat_id == OWNER_ID


@dataclass
class CheckResult:
    sent: Counter = field(default_factory=Counter)  # {chat_id: сколько новых постов}
    errors: list = field(default_factory=list)
    gone: set = field(default_factory=set)  # чаты, куда больше нельзя писать


def pick_unsent(posts, sent):
    """Выбирает неотправленные посты из списка «от новых к старым».

    Обычно хватает последних RECENT_POSTS. Если новинок накопилось больше
    (бот долго не работал), берём всё до первого знакомого поста. Более старые
    незнакомые посты не трогаем, чтобы не вывалить в чат архив автора."""
    known = next((i for i, post in enumerate(posts) if post.id in sent), None)
    depth = RECENT_POSTS if known is None else max(RECENT_POSTS, known)
    return [post for post in posts[:depth] if post.id not in sent]


def _clock(timestamp):
    return datetime.fromtimestamp(timestamp, TIMEZONE).strftime("%d.%m %H:%M")


def _ago(seconds):
    minutes = int(seconds // 60)
    if minutes < 1:
        return "только что"
    if minutes < 60:
        return f"{minutes} мин назад"
    return f"{minutes // 60} ч {minutes % 60} мин назад"


def join_names(names):
    return ", ".join(f"<b>{escape(name)}</b>" for name in names)


class ArtBot:
    """Наследник задаёт name, title и реализует fetch_author() и migrate_data()."""

    name = ""   # ключ в базе и в настройках
    title = ""  # название для людей
    add_example = "/add имя"
    add_description = "Подписаться на авторов"
    remove_description = "Отписаться от авторов"
    status_noun = "Авторов"
    image_headers = None
    caption_above_media = True
    owner_only_bot = False

    def __init__(self):
        self.bot = telebot.TeleBot(env(f"{self.name.upper()}_BOT_TOKEN"), num_threads=3)
        self.interval = env_int(f"{self.name.upper()}_CHECK_INTERVAL", 1000)
        self.storage = Storage(DATA_DIR / "bots.db", self.name, OWNER_ID, ACCESS_MODE == "open")
        # {ключ: (название, значение по умолчанию)} для /settings
        self.settings = {"previews": ("Картинки к постам", env_bool("SEND_PREVIEWS", True))}

        self._check_lock = threading.Lock()
        self._photo_ids = OrderedDict()  # {ссылка: file_id}, чтобы не загружать картинку каждому заново
        self._last_heavy = {}  # {chat_id: когда вызывал тяжёлую команду}
        self._alerts = set()  # о чём владелец уже предупреждён
        self._started = time.time()
        self._last_check = None  # (время, итог)
        self._errors = deque(maxlen=1000)  # (время, текст)

        self._commands = OrderedDict()  # {имя: (описание, только для владельца)}
        self._callbacks = {}
        self._migration_report = self._migrate()
        self._register_commands()
        self.bot.register_callback_query_handler(self._on_callback, func=lambda call: True)

    # --- Что реализует конкретный бот ---

    def fetch_author(self, author, subscriptions):
        """Возвращает (посты от новых к старым, подписки, которым их можно отдать)."""
        raise NotImplementedError

    def migrate_data(self):
        """Переносит в чат владельца .env и старые файлы. Возвращает описание для него."""
        raise NotImplementedError

    def before_poll(self, result):
        """Подготовка к проверке, например обновление избранного."""

    # --- Перенос данных ---

    def _migrate(self):
        """Один раз переносит данные однопользовательской версии, и только владельцу."""
        with self.storage.transaction():
            if self.storage.get_meta("migrated"):
                return None
            self.storage.touch_user(OWNER_ID)
            report = self.migrate_data()
            self.storage.set_meta("migrated", int(time.time()))
        self.archive_legacy()
        log.info("%s: данные владельца перенесены: %s", self.title, report)
        return report

    def archive_legacy(self):
        """Убирает перенесённые файлы."""

    # --- Доступ ---

    def _authorize(self, message, command):
        """Можно ли этому чату пользоваться ботом. Заодно запоминает нового пользователя."""
        chat_id = message.chat.id
        if chat_id == OWNER_ID:
            self.storage.touch_user(chat_id)
            return True
        state = self.storage.access_state(chat_id)
        if state == BANNED:
            return False
        greeting = command in ("start", "help")
        if self.owner_only_bot:
            if greeting:
                self.send(chat_id, "Это личный бот, он отвечает только владельцу.")
            return False

        user = message.from_user
        name = " ".join(filter(None, [user.full_name, f"@{user.username}" if user.username else ""]))[:100]
        if not self.storage.is_allowed(chat_id):
            if state is None and len(self.storage.access_list(PENDING)) < MAX_PENDING:
                self.storage.set_access(chat_id, PENDING, name)
                self.send(OWNER_ID, f"🔑 {escape(name)} просит доступ. Разрешить: <code>/allow {chat_id}</code>")
            if greeting or state is None:
                self.send(chat_id, f"Доступ к боту по приглашениям. Твой ID: <code>{chat_id}</code>, "
                                   "передай его владельцу.")
            return False
        if not self.storage.has_user(chat_id) and 0 < MAX_USERS <= self.storage.user_count():
            self.send(chat_id, "Сейчас свободных мест нет, попробуй позже.")
            return False
        self.storage.touch_user(chat_id, name)
        return True

    def _too_often(self, chat_id):
        now = time.monotonic()
        if chat_id != OWNER_ID and now - self._last_heavy.get(chat_id, -1e9) < HEAVY_COMMAND_SECONDS:
            return True
        self._last_heavy[chat_id] = now
        return False

    # --- Команды и кнопки ---

    def add_command(self, name, description, func, owner_only=False, heavy=False):
        """func(Request) возвращает HTML-ответ, пару (ответ, кнопки) или None.

        heavy отмечает команды, которые обращаются к сайту: их частота ограничена."""
        def handler(message):
            if message.chat.type != "private" or not self._authorize(message, name):
                return
            chat_id = message.chat.id
            if owner_only and chat_id != OWNER_ID:
                self.send(chat_id, "Эта команда только для владельца бота.")
                return
            if heavy and self._too_often(chat_id):
                self.send(chat_id, "⏳ Слишком часто, подожди несколько секунд.")
                return
            parts = (message.text or "").split(maxsplit=1)
            request = Request(chat_id, parts[1].strip() if len(parts) > 1 else "")
            try:
                reply = func(request)
            except Exception as e:
                reply = self.error_reply(chat_id, f"/{name}", e)
            text, markup = reply if isinstance(reply, tuple) else (reply, None)
            if text:
                self.send_long(chat_id, text, markup)

        if description:
            self._commands[name] = (description, owner_only)
        self.bot.register_message_handler(handler, commands=[name])

    def add_callback(self, prefix, func):
        """func(Request) обрабатывает кнопку prefix:аргументы и возвращает (текст, кнопки)."""
        self._callbacks[prefix] = func

    def _on_callback(self, call):
        message = call.message  # пусто, если сообщение с кнопкой слишком старое
        if message is None or message.chat.type != "private":
            return
        chat_id = message.chat.id
        prefix, _, args = (call.data or "").partition(":")
        func = self._callbacks.get(prefix)
        available = self.storage.is_allowed(chat_id) and self.storage.has_user(chat_id)
        if func is None or not available or (self.owner_only_bot and chat_id != OWNER_ID):
            return
        try:
            self.bot.answer_callback_query(call.id)
        except Exception as e:  # ответ на кнопку не важен
            log.warning("Не удалось ответить на нажатие кнопки: %s", e)
        try:
            reply = func(Request(chat_id, args))
        except Exception as e:
            reply = (self.error_reply(chat_id, f"кнопка {prefix}", e), None)
        if reply is None:
            return
        try:
            call_telegram(self.bot.edit_message_text, reply[0], chat_id, message.message_id,
                          parse_mode="HTML", reply_markup=reply[1], disable_web_page_preview=True)
        except Exception as e:
            if "message is not modified" not in str(e):
                log.error("Не удалось изменить сообщение: %s", e)

    def error_reply(self, chat_id, where, error):
        """Подробности ошибки видит только владелец."""
        log.error("%s: ошибка в %s: %s", self.title, where, error)
        self.note_error(f"{where}: {error}")
        if chat_id == OWNER_ID:
            return f"❌ {escape(hide_tokens(error))}"
        return "❌ Не получилось, попробуй позже."

    def _register_commands(self):
        for name in ("start", "help"):
            self.add_command(name, "", self.cmd_help)
        self.add_command("add", self.add_description, self.cmd_add, heavy=True)
        self.add_command("remove", self.remove_description, self.cmd_remove)
        self.add_command("list", "Мои подписки", self.cmd_list)
        self.add_command("update", "Проверить новые посты сейчас", self.cmd_update, heavy=True)
        self.register_extra_commands()
        self.add_command("settings", "Мои настройки", self.cmd_settings)
        self.add_command("forget", "Удалить все мои данные", self.cmd_forget)
        self.add_command("status", "Состояние бота", self.cmd_status, owner_only=True)
        self.add_command("users", "Пользователи и просьбы о доступе", self.cmd_users, owner_only=True)
        self.add_command("allow", "Дать доступ: /allow ID", self.cmd_allow, owner_only=True)
        self.add_command("ban", "Закрыть доступ: /ban ID", self.cmd_ban, owner_only=True)
        self.add_callback("set", self.on_setting)
        self.add_callback("forget", self.on_forget)

    def register_extra_commands(self):
        """Команды конкретного бота."""

    def cmd_add(self, request):
        raise NotImplementedError

    def cmd_help(self, request):
        lines = [f"Привет! Я слежу за новыми постами на {self.title} и присылаю их сюда.",
                 f"Начни с подписки: <code>{escape(self.add_example)}</code>", ""]
        for name, (description, owner_only) in self._commands.items():
            if request.is_owner or not owner_only:
                lines.append(f"/{name} — {escape(description)}")
        return "\n".join(lines)

    def limit_for(self, chat_id):
        return None if chat_id == OWNER_ID else MAX_ARTISTS

    def cmd_remove(self, request):
        subscriptions = {}
        for sub in self.storage.subscriptions(request.chat_id):
            subscriptions[sub.author.casefold()] = subscriptions[sub.title.casefold()] = sub
        # Сначала проверяем целиком: нужно для составных подписок с пробелами (/pair)
        whole = " ".join(request.args.split()).casefold()
        if whole and whole in subscriptions:
            sub = subscriptions[whole]
            self.storage.unsubscribe(request.chat_id, sub.author)
            return self.report(("🗑 Больше не слежу", [sub.title]))
        names = parse_names(request.args)
        if not names:
            return "Напиши, от кого отписаться, можно сразу от нескольких: <code>/remove имя, ещё_имя</code>"
        removed, unknown = [], []
        for name in names:
            sub = subscriptions.get(name.casefold())
            if sub:
                self.storage.unsubscribe(request.chat_id, sub.author)
                removed.append(sub.title)
            else:
                unknown.append(name)
        return self.report(("🗑 Больше не слежу", removed), ("🤷 Нет в подписках", unknown))

    @staticmethod
    def report(*groups):
        """Сводка по пачке имён: [(подпись, имена)], пустые группы пропускаются."""
        return "\n".join(f"{label}: {join_names(names)}" for label, names in groups if names)

    def empty_list_text(self):
        return f"Подписок пока нет. Добавь первую: <code>{escape(self.add_example)}</code>"

    def cmd_list(self, request):
        subscriptions = self.storage.subscriptions(request.chat_id)
        if not subscriptions:
            return self.empty_list_text()
        lines = [f"👀 <b>Мои подписки ({len(subscriptions)})</b>"]
        return "\n".join(lines + [self.describe(sub) for sub in subscriptions])

    def describe(self, sub):
        return f"<code>{escape(sub.title)}</code>"

    def cmd_update(self, request):
        now = time.time()
        if not request.is_owner and self._last_check and now - self._last_check[0] < UPDATE_COOLDOWN_SECONDS:
            return f"Я проверял новинки недавно ({_ago(now - self._last_check[0])}). Новое пришлю сам."
        if not self._check_lock.acquire(blocking=False):
            return "⏳ Проверка уже идёт, новые посты придут сами."
        try:
            self.send(request.chat_id, "🔄 Проверяю новинки...")
            result = self.check()
        finally:
            self._check_lock.release()
        text = f"✅ Готово. Новых постов для тебя: {result.sent[request.chat_id]}"
        if result.errors and request.is_owner:
            text += f"\n⚠️ Ошибок: {len(result.errors)}. Последняя: {escape(result.errors[-1])}"
        elif result.errors:
            text += "\n⚠️ Часть авторов проверить не удалось, попробую ещё раз позже."
        return text

    # --- Личные настройки ---

    def setting(self, chat_id, key):
        value = self.storage.get_setting(chat_id, key)
        return self.settings[key][1] if value is None else value == "1"

    def setting_changed(self, chat_id, key, enabled):
        """Вызывается после переключения настройки."""

    def cmd_settings(self, request):
        markup = InlineKeyboardMarkup()
        for key, (label, _) in self.settings.items():
            mark = "✅" if self.setting(request.chat_id, key) else "⬜️"
            markup.row(InlineKeyboardButton(f"{mark} {label}", callback_data=f"set:{key}"))
        return "⚙️ <b>Мои настройки</b>\nНажми, чтобы включить или выключить.", markup

    def on_setting(self, request):
        if request.args in self.settings:
            enabled = not self.setting(request.chat_id, request.args)
            self.storage.set_setting(request.chat_id, request.args, int(enabled))
            self.setting_changed(request.chat_id, request.args, enabled)
        return self.cmd_settings(request)

    def cmd_forget(self, request):
        if request.is_owner:
            return "Данные владельца так не удаляются, чтобы не стереть их случайно."
        markup = InlineKeyboardMarkup()
        markup.row(InlineKeyboardButton("🗑 Да, удалить", callback_data="forget:yes"),
                   InlineKeyboardButton("Отмена", callback_data="forget:no"))
        return "Удалить твои подписки, теги, настройки и историю в этом боте? Вернуть их будет нельзя.", markup

    def on_forget(self, request):
        if request.args != "yes" or request.is_owner:
            return "Ничего не удалил.", None
        self.storage.forget_user(request.chat_id)
        return "Твои данные удалены. Чтобы начать заново, отправь /start", None

    # --- Команды владельца ---

    def cmd_status(self, _request):
        now = time.time()
        lines = [f"📊 <b>{self.title}</b>"]
        if self._last_check:
            checked, summary = self._last_check
            lines.append(f"Последняя проверка: {_clock(checked)} ({_ago(now - checked)}), {summary}")
        else:
            lines.append("Последняя проверка: ещё не было")
        lines.append(f"Интервал: {self.interval // 60} мин")
        polled = self.storage.subscriptions_to_poll()
        lines.append(f"{self.status_noun}: {len({sub.author for sub in polled})}, подписок на них: {len(polled)}")
        mode = "открытый" if ACCESS_MODE == "open" else "по списку"
        lines.append(f"Пользователей: {len(self.storage.active_users())}, доступ: {mode}")

        errors = [error for error in list(self._errors) if now - error[0] < 24 * 3600]
        lines.append(f"Ошибок за сутки: {len(errors)}")
        if errors:
            when, text = errors[-1]
            lines.append(f"Последняя: {_clock(when)}, {escape(text[:300])}")
        lines.append(f"Работает с: {_clock(self._started)}")
        return "\n".join(lines)

    def cmd_users(self, _request):
        lines = [f"👥 <b>Пользователи {self.title}</b>"]
        names = {}
        for chat_id, name, active, count in self.storage.list_users():
            names[chat_id] = name
            marks = [f"подписок: {count}"]
            if chat_id == OWNER_ID:
                name = "Ты"
            elif self.storage.access_state(chat_id) == BANNED:
                continue  # попадёт в список заблокированных
            elif not self.storage.is_allowed(chat_id):
                marks.append("доступ закрыт")
            if not active:
                marks.append("бот заблокирован")
            lines.append(f"<code>{chat_id}</code> {escape(name)} ({', '.join(marks)})")
        for label, state in (("🔑 Просят доступ", PENDING), ("🚫 Заблокированы", BANNED)):
            people = self.storage.access_list(state)
            if people:
                lines += ["", f"<b>{label}</b>"]
                lines += [f"<code>{chat_id}</code> {escape(name or names.get(chat_id, ''))}"
                          for chat_id, name in people]
        return "\n".join(lines)

    @staticmethod
    def _parse_ids(text):
        return [int(part) for part in parse_names(text) if part.isascii() and part.isdigit() and len(part) < 19]

    def cmd_allow(self, request):
        ids = [i for i in self._parse_ids(request.args) if i != OWNER_ID]
        if not ids:
            return "Напиши ID пользователя: <code>/allow 123456789</code>. Кто просит доступ: /users"
        for chat_id in ids:
            had_access = self.storage.is_allowed(chat_id)
            self.storage.set_access(chat_id, ALLOWED)
            if not had_access and not self.owner_only_bot:
                # Если человек писал другому боту, этому написать ему нельзя, и это нормально
                try:
                    self.bot.send_message(chat_id, "✅ Доступ открыт. Отправь /start")
                except Exception as e:
                    log.info("Не удалось сообщить %s об открытии доступа: %s", chat_id, e)
        return f"✅ Доступ открыт: {join_names(ids)}. Он действует во всех ботах."

    def cmd_ban(self, request):
        ids = [i for i in self._parse_ids(request.args) if i != OWNER_ID]
        if not ids:
            return "Напиши ID пользователя: <code>/ban 123456789</code>"
        for chat_id in ids:
            self.storage.set_access(chat_id, BANNED)
        return f"🚫 Доступ закрыт: {join_names(ids)}. Это действует во всех ботах, вернуть: /allow"

    # --- Отправка ---

    def note_error(self, text):
        self._errors.append((time.time(), hide_tokens(text)))

    def alert_owner(self, key, text):
        """Предупреждает владельца один раз, пока проблема не исчезнет."""
        if key not in self._alerts and self.send(OWNER_ID, f"⚠️ <b>{self.title}</b>\n\n{escape(text)}"):
            self._alerts.add(key)

    def clear_alert(self, key):
        self._alerts.discard(key)

    def send(self, chat_id, text, **kwargs):
        """Отправляет ответ. True, если Telegram его принял."""
        try:
            call_telegram(self.bot.send_message, chat_id, text, parse_mode="HTML", **kwargs)
            return True
        except Exception as e:
            log.error("Не удалось отправить сообщение в Telegram: %s", e)
            return False

    def send_long(self, chat_id, text, markup=None):
        """Делит длинный ответ по строкам, чтобы уложиться в лимит Telegram."""
        parts = [""]
        for line in text.split("\n"):
            if parts[-1] and len(parts[-1]) + len(line) + 1 > MAX_MESSAGE:
                parts.append("")
            parts[-1] += ("\n" if parts[-1] else "") + line
        for i, part in enumerate(parts, 1):
            self.send(chat_id, part, disable_web_page_preview=True,
                      reply_markup=markup if i == len(parts) else None)

    def deliver(self, method, chat_id, *args, **kwargs):
        """Отправка по инициативе бота. Бросает ChatGone, если писать больше некуда."""
        try:
            return call_telegram(method, chat_id, *args, **kwargs)
        except ApiTelegramException as e:
            reason = str(e).lower()
            if e.error_code == 403 or "chat not found" in reason or "user is deactivated" in reason:
                log.info("%s: чат %s недоступен, приостанавливаю: %s", self.title, chat_id, e)
                self.storage.deactivate_user(chat_id)
                raise ChatGone(str(e)) from e
            raise

    def get_photo(self, urls, max_bytes=MAX_PHOTO_BYTES):
        """(ссылка, file_id или содержимое) первой доступной картинки, либо (None, None)."""
        for url in urls:
            photo = self._photo_ids.get(url) or download_image(url, self.image_headers, max_bytes)
            if photo:
                return url, photo
        return None, None

    def remember_photo(self, url, message):
        """Запоминает file_id: следующему получателю картинку уже не нужно загружать."""
        photo = getattr(message, "photo", None)
        if photo:
            self._photo_ids[url] = photo[-1].file_id
            while len(self._photo_ids) > 300:
                self._photo_ids.popitem(last=False)

    def send_post(self, chat_id, post):
        """Отправляет пост с превью, а если картинка не подошла, то текстом."""
        if len(post.text) <= MAX_CAPTION and self.setting(chat_id, "previews"):
            urls = list(post.images)
            while urls:
                url, photo = self.get_photo(urls)
                if not photo:
                    break
                try:
                    photo_kwargs = {"caption": post.text, "parse_mode": "HTML"}
                    if self.caption_above_media:
                        photo_kwargs["show_caption_above_media"] = True
                    message = self.deliver(self.bot.send_photo, chat_id, photo, **photo_kwargs)
                    self.remember_photo(url, message)
                    return
                except ApiTelegramException as e:
                    if is_temporary(e):
                        raise
                    log.warning("Telegram не принял картинку: %s", e)
                    self._photo_ids.pop(url, None)
                    urls = urls[urls.index(url) + 1:]
        self.deliver(self.bot.send_message, chat_id, post.text, parse_mode="HTML")

    def deliver_post(self, chat_id, post, result):
        """Отправляет пост пользователю и записывает это в его историю.

        Временный сбой бросает дальше: проверка прервётся и повторится позже."""
        if chat_id in result.gone:
            return
        try:
            self.send_post(chat_id, post)
        except ChatGone:
            result.gone.add(chat_id)
            return
        except ApiTelegramException as e:
            if is_temporary(e):
                raise
            # Именно этот пост отправить нельзя. Пропускаем, чтобы не застрять на нём
            log.error("%s: пост %s не отправить: %s", self.title, post.id, e)
            self.note_error(f"Пост {post.id}: {e}")
        else:
            result.sent[chat_id] += 1
        self.storage.mark_sent(chat_id, [post.id])
        time.sleep(1)

    # --- Проверка ---

    def check(self):
        result = CheckResult()
        try:
            self.poll(result)
        except Exception as e:
            self.note_error(e)
            self._last_check = (time.time(), "не удалась")
            raise
        total = sum(result.sent.values())
        self._last_check = (time.time(), f"отправлено: {total}, ошибок: {len(result.errors)}")
        log.info("%s: отправлено постов %s, ошибок %s", self.title, total, len(result.errors))
        return result

    def source_error(self, what, error, result):
        log.error("%s: ошибка проверки (%s): %s", self.title, what, error)
        self.note_error(error)
        result.errors.append(hide_tokens(error))

    def poll(self, result):
        """Обходит авторов по одному. Каждого запрашивает один раз для всех подписчиков."""
        self.before_poll(result)
        by_author = defaultdict(list)
        for sub in self.storage.subscriptions_to_poll():
            by_author[sub.author].append(sub)
        for author, subscriptions in by_author.items():
            try:
                posts, subscriptions = self.fetch_author(author, subscriptions)
            except UserActionNeeded:
                raise
            except Exception as e:
                self.source_error(author, e, result)
                continue
            for sub in subscriptions:
                self.deliver_new(sub, posts, result)

    def deliver_new(self, sub, posts, result):
        if sub.chat_id != OWNER_ID:
            posts = [post for post in posts if not post.owner_only]
        if sub.baseline is None:  # текущие посты только запоминаем
            self.remember(sub.chat_id, posts)
            self.storage.set_baseline(sub.id, 0)
            return
        sent = self.storage.sent_among(sub.chat_id, [post.id for post in posts])
        for post in reversed(pick_unsent(posts, sent)):
            self.deliver_post(sub.chat_id, post, result)

    def remember(self, chat_id, posts):
        """Считает посты полученными, не присылая их."""
        self.storage.mark_sent(chat_id, [post.id for post in posts])

    def _background_step(self):
        """Одна фоновая проверка. Никогда не бросает исключений, иначе поток умрёт."""
        try:
            with self._check_lock:
                self.check()
            self.clear_alert("check")
        except UserActionNeeded as e:
            log.error("%s: %s", self.title, e)
            self.alert_owner("check", str(e))
        except Exception as e:
            log.exception("%s: сбой фоновой проверки: %s", self.title, e)

    def _loop(self):
        while True:
            self._background_step()
            time.sleep(self.interval)

    # --- Запуск ---

    def _set_menu(self):
        everyone = [BotCommand(name, text) for name, (text, owner_only) in self._commands.items()
                    if not owner_only]
        everything = [BotCommand(name, text) for name, (text, _) in self._commands.items()]
        try:
            if self.owner_only_bot:
                self.bot.delete_my_commands()
            else:
                self.bot.set_my_commands(everyone)
            self.bot.set_my_commands(everything, scope=BotCommandScopeChat(OWNER_ID))
        except Exception as e:
            log.warning("Не удалось обновить меню команд: %s", e)

    def start_background(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def run(self):
        """Запускает мониторинг в фоне и опрос команд в текущем потоке."""
        log.info("%s: бот запущен", self.title)
        self._set_menu()
        if self._migration_report:
            self.send(OWNER_ID, f"👋 Бот теперь многопользовательский. Твои данные на месте: "
                                f"{escape(self._migration_report)}. Другие пользователи их не видят.")
        self.start_background()
        while True:
            try:
                self.bot.infinity_polling(timeout=60, long_polling_timeout=60)
            except Exception as e:
                log.error("Сбой опроса Telegram: %s", e)
            time.sleep(5)
