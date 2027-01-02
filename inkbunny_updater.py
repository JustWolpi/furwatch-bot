"""Бот Inkbunny: новые работы выбранных авторов."""
import threading

import requests

from common import (OWNER_ID, RateLimiter, env, env_list, escape, log, parse_names, setup_logging)
from legacy import archive, read_json, read_sent
from service import ArtBot, Post, UserActionNeeded

API_URL = "https://inkbunny.net"
SESSION_EXPIRED_CODES = (1, 2)
POSTS_PER_ARTIST = 50  # с запасом, чтобы не терять посты после простоя
MAX_NAMES_PER_COMMAND = 20  # каждое имя проверяется отдельным запросом
IMAGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": f"{API_URL}/",
}


class Inkbunny:
    """Минимальный клиент API, который сам обновляет истёкшую сессию."""

    def __init__(self, username, password):
        self._credentials = {"username": username, "password": password}
        self._sid = None
        self._lock = threading.Lock()  # сессия общая для проверки и команд
        self._limiter = RateLimiter(1)

    def _post(self, method, data):
        self._limiter.wait()
        response = requests.post(f"{API_URL}/api_{method}.php", data=data, timeout=15)
        response.raise_for_status()
        return response.json()

    def _login(self):
        data = self._post("login", self._credentials)
        if data.get("sid"):
            self._sid = data["sid"]
            log.info("Inkbunny: вход выполнен")
            return
        error = data.get("error_message", "неизвестная ошибка")
        if data.get("error_code") == 0:
            raise UserActionNeeded(
                f"Не удалось войти: {error}. Проверь логин и пароль в .env и включён ли "
                "Enable API Access в настройках аккаунта."
            )
        raise RuntimeError(f"Ошибка входа: {error}")

    def search(self, artist):
        """Последние работы автора, от новых к старым."""
        with self._lock:
            for _ in range(2):
                if not self._sid:
                    self._login()
                data = self._post("search", {
                    "sid": self._sid,
                    "submissions_per_page": POSTS_PER_ARTIST,
                    "page": 1,
                    "username": artist,
                    "orderby": "create_datetime",
                })
                if "error_code" not in data:
                    return data.get("submissions") or []
                if data["error_code"] not in SESSION_EXPIRED_CODES:
                    break
                log.info("Inkbunny: сессия истекла, вхожу заново")
                self._sid = None
        raise RuntimeError(f"Ошибка поиска: {data.get('error_message', 'неизвестная ошибка')}")


def media_badge(sub):
    mime = (sub.get("mimetype") or "").lower()
    if mime.startswith("video/"):
        return "🎬 Видео"
    if mime == "image/gif":
        return "🎞 GIF"
    if mime == "application/x-shockwave-flash":
        return "🎞 Flash"
    return ""


def preview_images(sub):
    """Ссылки на картинку от максимального качества к миниатюрам (авто-фолбэк по лимиту веса)."""
    keys = [
        "thumbnail_url_huge_noncustom",
        "thumbnail_url_huge",
        "thumbnail_url_large",
        "thumbnail_url_medium",
    ]
    if sub.get("mimetype") in ("image/jpeg", "image/png"):
        keys = ["file_url_full", "file_url_screen", *keys]
    urls = (sub[key] for key in keys if sub.get(key))
    return tuple(dict.fromkeys(urls))[:4]


def to_post(sub, artist):
    sub_id = str(sub["submission_id"])
    badge = media_badge(sub)
    badge_line = f"\n{badge}" if badge else ""
    return Post(
        sub_id,
        f"Пост от <b>{escape(sub.get('username') or artist)}</b>!\n\n"
        f"<b>{escape(sub.get('title') or 'Без названия')}</b>{badge_line}\n"
        f"{API_URL}/submissionview.php?id={sub_id}",
        preview_images(sub),
        # Работы «только для друзей» видны аккаунту владельца, другим их не показываем
        owner_only=str(sub.get("friends_only", "f")).lower() in ("t", "true", "yes", "1"),
    )


class InkbunnyBot(ArtBot):
    name = "inkbunny"
    title = "Inkbunny"
    add_example = "/add автор, ещё_автор"
    image_headers = IMAGE_HEADERS

    def __init__(self):
        self.api = Inkbunny(env("INKBUNNY_USERNAME"), env("INKBUNNY_PASSWORD"))
        super().__init__()

    def migrate_data(self):
        saved = read_json("inkbunny_artists.json")
        artists = parse_names(" ".join(env_list("INKBUNNY_ARTISTS") if saved is None else saved))
        sent = read_sent("sent_submissions.txt")
        for name in artists:
            self.storage.subscribe(OWNER_ID, name.lower(), name, baseline=0 if sent else None)
        self.storage.mark_sent(OWNER_ID, sent)
        return f"авторов {len(artists)}, постов в истории {len(sent)}"

    def archive_legacy(self):
        archive("inkbunny_artists.json", "sent_submissions.txt")

    def fetch_author(self, author, subscriptions):
        return [to_post(sub, author) for sub in self.api.search(author)], subscriptions

    def cmd_add(self, request):
        names = parse_names(request.args)
        if not names:
            return "Напиши имена авторов, можно сразу несколько: <code>/add один, другой</code>"
        if len(names) > MAX_NAMES_PER_COMMAND:
            return f"За один раз можно добавить не больше {MAX_NAMES_PER_COMMAND} имён."

        current = {sub.author for sub in self.storage.subscriptions(request.chat_id)}
        limit = self.limit_for(request.chat_id)
        added, already, unknown, extra = [], [], [], []
        for name in names:
            if name.lower() in current:
                already.append(name)
                continue
            if limit is not None and len(current) >= limit:
                extra.append(name)
                continue
            submissions = self.api.search(name)
            if not submissions:
                unknown.append(name)
                continue
            title = submissions[0].get("username") or name  # правильный регистр
            # Сначала запоминаем старые работы, потом подписываем, иначе они придут как новые
            self.remember(request.chat_id, [to_post(sub, title) for sub in submissions])
            if self.storage.subscribe(request.chat_id, title.lower(), title, baseline=0, limit=limit):
                current.add(title.lower())
                added.append(title)
            else:
                extra.append(name)
        return self.report(
            ("✅ Слежу", added), ("👌 Уже в подписках", already),
            ("🤷 Нет такого автора или работ у него", unknown),
            (f"📦 Не поместились, лимит {limit}", extra),
        )


if __name__ == "__main__":
    setup_logging()
    InkbunnyBot().run()
