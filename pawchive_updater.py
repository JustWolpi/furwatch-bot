"""Бот Pawchive: новые посты выбранных авторов.

Избранное из аккаунта, чья кука указана в PAWCHIVE_SESSION, попадает только в
подписки владельца. Остальные подписываются по ссылкам, и для них бот
обращается к сайту без этой куки."""
import re
from dataclasses import replace

import requests

from common import OWNER_ID, RateLimiter, env, env_bool, escape, log, setup_logging
from legacy import archive, read_json, read_sent
from service import ArtBot, Post, UserActionNeeded
from storage import FAVORITE

DOMAIN = env("PAWCHIVE_DOMAIN", "pawchive.pw")
SESSION_COOKIE = env("PAWCHIVE_SESSION", "")
# Адрес миниатюр устроен как у сайтов на движке Kemono. Если он не подойдёт,
# посты просто придут без картинок.
THUMBNAIL_URL = env("PAWCHIVE_THUMBNAIL_URL", f"https://img.{DOMAIN}/thumbnail/data{{path}}")
MAX_LINKS_PER_COMMAND = 20

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}
# Серверы n1..n4.pawchive.pw отдают оригиналы ботам с честным User-Agent (при лимите ≤ 1 req/s)
IMAGE_HEADERS = {
    "User-Agent": "FurwatchBot/1.2 (+https://github.com/JustWolpi/furwatch-bot)",
}
AUTHOR_LINK_RE = re.compile(r"(\w+)/user/([\w-]+)")

# Имя подставляется при отправке: каждый видит автора под именем из своего списка
TITLE_MARK = "{title}"

limiter = RateLimiter(2)


class AccessDenied(Exception):
    """Сайт не показал страницу без входа в аккаунт."""


def new_session(cookie=""):
    session = requests.Session()
    session.headers.update(HEADERS)
    if cookie:
        session.cookies.set("session", cookie)
    return session


public_session = new_session()
owner_session = new_session(SESSION_COOKIE)


def api_get(path, session):
    limiter.wait()
    response = session.get(f"https://{DOMAIN}/api/v1/{path}", timeout=15)
    if response.status_code in (401, 403):
        raise AccessDenied(f"Pawchive отказал в доступе ({response.status_code})")
    return response


def load_favorites():
    """Избранное владельца: {"сервис:id": имя}."""
    try:
        response = api_get("account/favorites?type=artist", owner_session)
    except AccessDenied as e:
        raise UserActionNeeded(
            f"Кука протухла. Зайди на {DOMAIN} в браузере, открой F12 → Application → Cookies, скопируй "
            "значение session в PAWCHIVE_SESSION в файле .env и перезапусти бота. Пока слежу за "
            "авторами, которых уже знаю."
        ) from e
    response.raise_for_status()
    return {f"{a['service']}:{a['id']}": a.get("name") or "Неизвестный автор" for a in response.json()}


def author_url(author):
    service, author_id = author.split(":", 1)
    return f"https://{DOMAIN}/{service}/user/{author_id}"


def parse_links(text):
    """Ссылки на авторов в любом виде -> ["сервис:id"] без повторов."""
    return list(dict.fromkeys(f"{service.lower()}:{author_id}"
                              for service, author_id in AUTHOR_LINK_RE.findall(text)))


PREVIEW_EXTS = (".jpg", ".jpeg", ".png", ".webp")
GIF_EXTS = (".gif",)
VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".mkv")


def collect_files(post):
    """Уникальные файлы поста (основной + вложения) без повторов по path."""
    seen = set()
    files = []
    for item in (post.get("file"), *(post.get("attachments") or [])):
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        if not path or path in seen:
            continue
        seen.add(path)
        files.append(item)
    return files


def preview_images(post):
    """Сначала оригинал в максимальном качестве, затем запасная миниатюра."""
    for item in collect_files(post):
        path = item["path"]
        if not path.lower().endswith(PREVIEW_EXTS):
            continue
        urls = []
        server = (item.get("server") or "").rstrip("/")
        if server:
            urls.append(f"{server}/data{path}")
        urls.append(THUMBNAIL_URL.format(path=path))
        return tuple(dict.fromkeys(urls))
    return ()


def attachment_summary(post, has_preview):
    """Подпись формата (видео/GIF) и количества оставшихся фото/вложений."""
    files = collect_files(post)
    if not files:
        return ""
    static_images = sum(1 for item in files if item["path"].lower().endswith(PREVIEW_EXTS))
    gifs = sum(1 for item in files if item["path"].lower().endswith(GIF_EXTS))
    videos = sum(1 for item in files if item["path"].lower().endswith(VIDEO_EXTS))
    other = len(files) - static_images - gifs - videos

    parts = []
    if videos:
        parts.append("🎬 Видео" if videos == 1 else f"🎬 Видео: {videos}")
    if gifs:
        parts.append("🎞 GIF" if gifs == 1 else f"🎞 GIF: {gifs}")
    extra_photos = max(0, static_images - (1 if has_preview else 0))
    if extra_photos:
        parts.append(f"🖼 Ещё фото: {extra_photos}" if has_preview else f"🖼 Фото: {extra_photos}")
    if other:
        parts.append(f"📎 Ещё вложений: {other}" if (has_preview or parts) else f"📎 Вложений: {other}")
    return ("\n" + " · ".join(parts)) if parts else ""


def load_posts(author, session):
    """Посты автора от новых к старым, либо None, если его нет на сайте."""
    service, author_id = author.split(":", 1)
    response = api_get(f"{service}/user/{author_id}", session)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    data = response.json()
    if isinstance(data, dict):
        raise RuntimeError(f"Ошибка API Pawchive: {data.get('error', 'неожиданный ответ')}")
    posts = []
    for post in data or []:
        previews = preview_images(post)
        summary = attachment_summary(post, bool(previews))
        posts.append(Post(
            str(post["id"]),
            f"Пост от <b>{TITLE_MARK}</b>!\n\n<b>{escape(post.get('title') or 'Без названия')}</b>\n"
            f"{author_url(author)}/post/{post['id']}{summary}",
            previews,
        ))
    return posts


def load_title(author, session):
    service, author_id = author.split(":", 1)
    try:
        response = api_get(f"{service}/user/{author_id}/profile", session)
        name = response.json().get("name") if response.status_code == 200 else None
    except (requests.RequestException, AccessDenied, AttributeError):
        name = None
    return name or author_id


class PawchiveBot(ArtBot):
    name = "pawchive"
    title = "Pawchive"
    add_example = f"/add https://{DOMAIN}/patreon/user/123"
    image_headers = IMAGE_HEADERS
    owner_only_bot = not env_bool("PAWCHIVE_FOR_USERS", True)

    def migrate_data(self):
        sent = read_sent("pawchive_sent.txt")
        baseline = 0 if sent else None
        authors = read_json("pawchive_artists.json") or {}
        for author, options in authors.items():
            hidden = bool(options.get("hidden"))
            source = {"source": FAVORITE} if hidden else {}
            self.storage.subscribe(OWNER_ID, author, options.get("name") or author, baseline,
                                   hidden=hidden, **source)
        self.storage.mark_sent(OWNER_ID, sent)
        if sent:  # всё избранное уже отслеживалось: при первой загрузке не считаем его новым
            self.storage.set_meta("favorites_known", 1)
        return f"постов в истории {len(sent)}, избранное загрузится само"

    def archive_legacy(self):
        archive("pawchive_artists.json", "pawchive_sent.txt")

    # --- Проверка ---

    def before_poll(self, result):
        """Обновляет избранное владельца. Сбой не мешает проверить уже известных авторов."""
        if not SESSION_COOKIE:
            return
        try:
            favorites = load_favorites()
        except UserActionNeeded as e:
            self.source_error("избранное", e, result)
            self.alert_owner("favorites", str(e))
            return
        except Exception as e:
            self.source_error("избранное", e, result)
            return
        self.clear_alert("favorites")
        with self.storage.transaction():
            known = self.storage.get_meta("favorites_known") == "1"
            self.storage.sync_favorites(OWNER_ID, favorites, baseline=0 if known else None)
            self.storage.set_meta("favorites_known", 0)  # дальше новое избранное сначала запоминаем

    def fetch_author(self, author, subscriptions):
        mine = [sub for sub in subscriptions if sub.chat_id == OWNER_ID]
        if len(mine) == len(subscriptions):
            posts = load_posts(author, owner_session)
        else:
            try:
                posts = load_posts(author, public_session)
            except AccessDenied:
                if not (mine and SESSION_COOKIE):
                    raise
                # Без входа не видно. Владельцу посты положены, остальным нет
                log.warning("Pawchive: автор %s виден только владельцу", author)
                posts, subscriptions = load_posts(author, owner_session), mine
        if posts is None:
            log.warning("Pawchive: автор %s не найден", author)
        return posts or [], subscriptions

    def deliver_new(self, sub, posts, result):
        title = escape(sub.title)
        named = [replace(post, text=post.text.replace(TITLE_MARK, title, 1)) for post in posts]
        super().deliver_new(sub, named, result)

    # --- Подписки ---

    def cmd_add(self, request):
        links = parse_links(request.args)
        if not links:
            return f"Пришли ссылки на авторов, можно сразу несколько: <code>{escape(self.add_example)}</code>"
        if len(links) > MAX_LINKS_PER_COMMAND:
            return f"За один раз можно добавить не больше {MAX_LINKS_PER_COMMAND} ссылок."

        session = owner_session if request.is_owner else public_session
        current = {sub.author: sub.title for sub in self.storage.subscriptions(request.chat_id)}
        limit = self.limit_for(request.chat_id)
        added, already, unknown, extra = [], [], [], []
        for author in links:
            if author in current:
                already.append(current[author])
                continue
            if limit is not None and len(current) >= limit:
                extra.append(author)
                continue
            posts = load_posts(author, session)
            if posts is None:
                unknown.append(author)
                continue
            title = load_title(author, session)
            # Сначала запоминаем старые посты, потом подписываем, иначе они придут как новые
            self.remember(request.chat_id, posts)
            if self.storage.subscribe(request.chat_id, author, title, baseline=0, limit=limit):
                current[author] = title
                added.append(title)
            else:
                extra.append(author)
        return self.report(
            ("✅ Слежу", added), ("👌 Уже в подписках", already), ("🤷 Нет такого автора", unknown),
            (f"📦 Не поместились, лимит {limit}", extra),
        )

    def cmd_remove(self, request):
        """Принимает ссылки или одно имя: на Pawchive в именах бывают пробелы и запятые."""
        if not request.args:
            return "Пришли ссылки или имя автора из /list"
        subscriptions = self.storage.subscriptions(request.chat_id)
        links = parse_links(request.args)
        if links:
            found = [sub for sub in subscriptions if sub.author in links]
        else:
            found = [sub for sub in subscriptions if sub.title.casefold() == request.args.casefold()]
            if len(found) > 1:
                return "Авторов с таким именем несколько, пришли ссылку из /list"
        if not found:
            return "Не нашёл таких авторов в твоих подписках. Посмотри /list"
        for sub in found:
            self.storage.unsubscribe(request.chat_id, sub.author)
        text = self.report(("🗑 Больше не слежу", [sub.title for sub in found]))
        if any(sub.source == FAVORITE for sub in found):
            text += "\nИзбранное на сайте не менялось."
        return text

    def describe(self, sub):
        return f'<a href="{author_url(sub.author)}">{escape(sub.title)}</a> ({sub.author.split(":")[0]})'


if __name__ == "__main__":
    setup_logging()
    PawchiveBot().run()
