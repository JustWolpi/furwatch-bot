"""База SQLite, общая для всех ботов. Данные каждого пользователя разделены по chat_id.

Боты работают отдельными процессами, поэтому включён режим WAL: он позволяет им
пользоваться одним файлом одновременно."""
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Optional

ALLOWED, BANNED, PENDING = "allowed", "banned", "pending"
PREFER, BLOCK = "prefer", "block"  # виды личных тегов
MANUAL, FAVORITE = "manual", "favorite"  # откуда взялась подписка

SCHEMA = """
-- Доступ общий для всех ботов
CREATE TABLE IF NOT EXISTS access (
    chat_id INTEGER PRIMARY KEY,
    state   TEXT NOT NULL,
    name    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS users (
    bot        TEXT NOT NULL,
    chat_id    INTEGER NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    active     INTEGER NOT NULL DEFAULT 1,  -- 0: пользователь заблокировал бота
    created_at INTEGER NOT NULL,
    PRIMARY KEY (bot, chat_id)
) WITHOUT ROWID;
-- baseline: до какого ID посты считаются старыми. NULL: текущие посты ещё не запомнены
CREATE TABLE IF NOT EXISTS subscriptions (
    id        INTEGER PRIMARY KEY,
    bot       TEXT NOT NULL,
    chat_id   INTEGER NOT NULL,
    author    TEXT NOT NULL,
    title     TEXT NOT NULL,
    animation INTEGER NOT NULL DEFAULT 0,
    hidden    INTEGER NOT NULL DEFAULT 0,
    source    TEXT NOT NULL DEFAULT 'manual',
    baseline  INTEGER,
    UNIQUE (bot, chat_id, author)
);
CREATE TABLE IF NOT EXISTS tags (
    bot     TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    tag     TEXT NOT NULL,
    PRIMARY KEY (bot, chat_id, kind, tag)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sent (
    bot     TEXT NOT NULL,
    post_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    PRIMARY KEY (bot, post_id, chat_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS settings (
    bot     TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (bot, chat_id, key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (
    bot   TEXT NOT NULL,
    key   TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (bot, key)
) WITHOUT ROWID;
"""


@dataclass(frozen=True)
class Subscription:
    id: int
    chat_id: int
    author: str  # ключ для запросов и сравнения
    title: str   # имя для показа
    animation: bool = False
    source: str = MANUAL
    baseline: Optional[int] = None


_SUB_COLUMNS = "s.id, s.chat_id, s.author, s.title, s.animation, s.source, s.baseline"


def _to_subscription(row):
    return Subscription(row[0], row[1], row[2], row[3], bool(row[4]), row[5], row[6])


class Storage:
    def __init__(self, path, bot, owner_id, open_access):
        self.bot = bot
        self.owner_id = owner_id
        self.open_access = open_access
        self._lock = threading.RLock()  # соединение одно на все потоки процесса
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        os.chmod(path, 0o600)
        self._enable_wal()
        self._db.execute("PRAGMA synchronous = NORMAL")
        self._db.execute("PRAGMA cache_size = -2000")  # не больше 2 МБ памяти
        self._db.executescript(SCHEMA)

    def _enable_wal(self):
        # При одновременном первом запуске ботов переключение режима может не сразу удаться
        for attempt in range(20):
            try:
                self._db.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError:
                if attempt == 19:
                    raise
                time.sleep(0.25)

    @contextmanager
    def transaction(self):
        with self._lock:
            if self._db.in_transaction:  # вложенный вызов
                yield
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _all(self, sql, *args):
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _run(self, sql, *args):
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # --- Служебные отметки ---

    def get_meta(self, key):
        rows = self._all("SELECT value FROM meta WHERE bot = ? AND key = ?", self.bot, key)
        return rows[0][0] if rows else None

    def set_meta(self, key, value):
        self._run("INSERT OR REPLACE INTO meta VALUES (?, ?, ?)", self.bot, key, str(value))

    # --- Доступ (общий для всех ботов) ---

    def access_state(self, chat_id):
        rows = self._all("SELECT state FROM access WHERE chat_id = ?", chat_id)
        return rows[0][0] if rows else None

    def is_allowed(self, chat_id):
        if chat_id == self.owner_id:
            return True
        state = self.access_state(chat_id)
        return state == ALLOWED or (self.open_access and state != BANNED)

    def set_access(self, chat_id, state, name=""):
        with self.transaction():
            if state == ALLOWED and not self.is_allowed(chat_id):
                # Пока доступа не было, посты копились. Не вываливаем их разом
                self._run("UPDATE subscriptions SET baseline = NULL WHERE chat_id = ?", chat_id)
            self._run(
                "INSERT INTO access VALUES (?, ?, ?) ON CONFLICT (chat_id) DO UPDATE SET "
                "state = excluded.state, name = CASE excluded.name WHEN '' THEN name ELSE excluded.name END",
                chat_id, state, name,
            )

    def access_list(self, state):
        return self._all("SELECT chat_id, name FROM access WHERE state = ? ORDER BY chat_id", state)

    # --- Пользователи ---

    def user_count(self):
        return self._all("SELECT COUNT(*) FROM users WHERE bot = ?", self.bot)[0][0]

    def has_user(self, chat_id):
        return bool(self._all("SELECT 1 FROM users WHERE bot = ? AND chat_id = ?", self.bot, chat_id))

    def touch_user(self, chat_id, name=""):
        """Записывает пользователя, а вернувшегося после блокировки бота снова включает."""
        with self.transaction():
            returned = self._run(
                "UPDATE users SET active = 1 WHERE bot = ? AND chat_id = ? AND active = 0", self.bot, chat_id
            )
            if returned:
                self._run(
                    "UPDATE subscriptions SET baseline = NULL WHERE bot = ? AND chat_id = ?", self.bot, chat_id
                )
            self._run(
                "INSERT INTO users VALUES (?, ?, ?, 1, ?) ON CONFLICT (bot, chat_id) DO UPDATE SET "
                "name = CASE excluded.name WHEN '' THEN name ELSE excluded.name END",
                self.bot, chat_id, name, int(time.time()),
            )

    def deactivate_user(self, chat_id):
        self._run("UPDATE users SET active = 0 WHERE bot = ? AND chat_id = ?", self.bot, chat_id)

    def list_users(self):
        """Для владельца: (chat_id, имя, работает ли, число подписок)."""
        return self._all(
            "SELECT u.chat_id, u.name, u.active, (SELECT COUNT(*) FROM subscriptions s "
            "WHERE s.bot = u.bot AND s.chat_id = u.chat_id AND s.hidden = 0) "
            "FROM users u WHERE u.bot = ? ORDER BY u.created_at", self.bot,
        )

    def active_users(self):
        rows = self._all("SELECT chat_id FROM users WHERE bot = ? AND active = 1", self.bot)
        return [chat_id for (chat_id,) in rows if self.is_allowed(chat_id)]

    def forget_user(self, chat_id):
        """Удаляет все данные пользователя в этом боте."""
        with self.transaction():
            for table in ("users", "subscriptions", "tags", "sent", "settings"):
                self._run(f"DELETE FROM {table} WHERE bot = ? AND chat_id = ?", self.bot, chat_id)

    # --- Подписки ---

    def subscriptions(self, chat_id):
        rows = self._all(
            f"SELECT {_SUB_COLUMNS} FROM subscriptions s WHERE bot = ? AND chat_id = ? AND hidden = 0 "
            "ORDER BY title COLLATE NOCASE", self.bot, chat_id,
        )
        return [_to_subscription(row) for row in rows]

    def subscriptions_to_poll(self):
        """Подписки всех, кому сейчас можно и есть куда писать."""
        rows = self._all(
            f"SELECT {_SUB_COLUMNS} FROM subscriptions s "
            "JOIN users u ON u.bot = s.bot AND u.chat_id = s.chat_id "
            "LEFT JOIN access a ON a.chat_id = s.chat_id "
            "WHERE s.bot = ? AND s.hidden = 0 AND u.active = 1 AND ("
            "s.chat_id = ? OR a.state = 'allowed' OR (? AND COALESCE(a.state, '') <> 'banned')) "
            "ORDER BY s.author, s.chat_id", self.bot, self.owner_id, self.open_access,
        )
        return [_to_subscription(row) for row in rows]

    def subscribe(self, chat_id, author, title, baseline, animation=False, source=MANUAL, hidden=False,
                  limit=None):
        """Добавляет подписку. False, если достигнут лимит."""
        with self.transaction():
            if limit is not None and len(self.subscriptions(chat_id)) >= limit:
                return False
            self._run(
                "INSERT INTO subscriptions (bot, chat_id, author, title, animation, hidden, source, baseline) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (bot, chat_id, author) DO UPDATE SET hidden = "
                "excluded.hidden, title = excluded.title, baseline = excluded.baseline",
                self.bot, chat_id, author, title, animation, hidden, source, baseline,
            )
            return True

    def unsubscribe(self, chat_id, author):
        """Удаляет подписку. Автора из избранного только прячет, иначе он вернулся бы сам."""
        with self.transaction():
            where = "WHERE bot = ? AND chat_id = ? AND author = ? AND source"
            args = (self.bot, chat_id, author)
            self._run(f"UPDATE subscriptions SET hidden = 1 {where} = 'favorite'", *args)
            self._run(f"DELETE FROM subscriptions {where} = 'manual'", *args)

    def set_animation(self, chat_id, sub_id, enabled):
        self._run(
            "UPDATE subscriptions SET animation = ? WHERE id = ? AND bot = ? AND chat_id = ?",
            enabled, sub_id, self.bot, chat_id,
        )

    def set_baseline(self, sub_id, baseline):
        self._run("UPDATE subscriptions SET baseline = ? WHERE id = ?", baseline, sub_id)

    def raise_baselines(self, chat_id, baseline, sub_id=None):
        """После смягчения фильтров считает старыми посты, которые раньше были скрыты."""
        self._run(
            "UPDATE subscriptions SET baseline = MAX(baseline, ?) WHERE bot = ? AND chat_id = ? "
            "AND (? IS NULL OR id = ?) AND baseline IS NOT NULL",
            baseline, self.bot, chat_id, sub_id, sub_id,
        )

    def sync_favorites(self, chat_id, favorites, baseline):
        """Приводит подписки из избранного к виду на сайте: favorites — {автор: имя}."""
        with self.transaction():
            known = {
                author: (title, source) for author, title, source in self._all(
                    "SELECT author, title, source FROM subscriptions WHERE bot = ? AND chat_id = ?",
                    self.bot, chat_id,
                )
            }
            for author, title in favorites.items():
                if author not in known:
                    self.subscribe(chat_id, author, title, baseline, source=FAVORITE)
                elif known[author][1] == MANUAL:
                    self._run(
                        "UPDATE subscriptions SET source = 'favorite' "
                        "WHERE bot = ? AND chat_id = ? AND author = ?", self.bot, chat_id, author,
                    )
            for author, (_, source) in known.items():
                if source == FAVORITE and author not in favorites:
                    self._run(
                        "DELETE FROM subscriptions WHERE bot = ? AND chat_id = ? AND author = ?",
                        self.bot, chat_id, author,
                    )

    # --- Личные теги ---

    def tags(self, chat_id, kind):
        rows = self._all(
            "SELECT tag FROM tags WHERE bot = ? AND chat_id = ? AND kind = ? ORDER BY tag",
            self.bot, chat_id, kind,
        )
        return [tag for (tag,) in rows]

    def add_tag(self, chat_id, kind, tag):
        self._run("INSERT OR IGNORE INTO tags VALUES (?, ?, ?, ?)", self.bot, chat_id, kind, tag)

    def remove_tag(self, chat_id, kind, tag):
        """True, если тег был в списке."""
        return self._run(
            "DELETE FROM tags WHERE bot = ? AND chat_id = ? AND kind = ? AND tag = ?",
            self.bot, chat_id, kind, tag,
        ) > 0

    # --- История отправленного ---

    def mark_sent(self, chat_id, post_ids):
        with self.transaction():
            self._db.executemany(
                "INSERT OR IGNORE INTO sent VALUES (?, ?, ?)", [(self.bot, str(p), chat_id) for p in post_ids]
            )

    def sent_among(self, chat_id, post_ids):
        """Какие из этих постов пользователь уже получил."""
        post_ids = [str(p) for p in post_ids]
        marks = ",".join("?" * len(post_ids))
        rows = self._all(
            f"SELECT post_id FROM sent WHERE bot = ? AND chat_id = ? AND post_id IN ({marks})",
            self.bot, chat_id, *post_ids,
        )
        return {post_id for (post_id,) in rows}

    def recipients_of(self, post_id):
        """Кто уже получил этот пост."""
        rows = self._all("SELECT chat_id FROM sent WHERE bot = ? AND post_id = ?", self.bot, str(post_id))
        return {chat_id for (chat_id,) in rows}

    # --- Личные настройки ---

    def get_setting(self, chat_id, key):
        rows = self._all(
            "SELECT value FROM settings WHERE bot = ? AND chat_id = ? AND key = ?", self.bot, chat_id, key
        )
        return rows[0][0] if rows else None

    def set_setting(self, chat_id, key, value):
        self._run("INSERT OR REPLACE INTO settings VALUES (?, ?, ?, ?)", self.bot, chat_id, key, str(value))
