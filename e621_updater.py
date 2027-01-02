"""Бот e621: новинки по тегам и художникам, рулетка и топ вчерашнего дня."""
import fnmatch
import json
import random
import re
import threading
import time
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote

import requests
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

from common import (OWNER_ID, TIMEZONE, RateLimiter, env, env_int, env_list, escape, hide_tokens, log,
                    parse_names, setup_logging)
from legacy import archive, read_json, read_sent
from service import ArtBot, ChatGone, Post
from storage import BLOCK, PREFER

API_URL = "https://e621.net"
# e621 требует уникальный User-Agent с контактом автора
HEADERS = {"User-Agent": env("E621_USER_AGENT")}
# Необязательный вход в аккаунт e621 (Account → Manage API Access): открывает скрытые
# для гостей посты и позволяет подтягивать чёрный список из профиля владельца.
E621_USERNAME = env("E621_USERNAME", "")
E621_API_KEY = env("E621_API_KEY", "")
AUTH = (E621_USERNAME, E621_API_KEY) if E621_USERNAME and E621_API_KEY else None
BLACKLIST_SYNC_SECONDS = 6 * 3600

# e621 допускает не больше 40 тегов в запросе. Эти числа подобраны так, чтобы
# в него влезали художники или любимые теги, фильтры и часть чёрного списка.
# Остаток чёрного списка бот всегда отсеивает сам.
ARTISTS_PER_QUERY = 30
PREFS_PER_QUERY = 20
BLOCKED_PER_QUERY = 15
POSTS_PER_PAGE = 100
MAX_PAGES = 5  # сколько страниц листать назад после простоя
MAX_NAMES_PER_COMMAND = 100
MAX_TAGS = env_int("MAX_TAGS_PER_USER", 50)

TOP_COUNT = 10
TOP_HOUR = env_int("E621_TOP_HOUR", 7)
TOP_MINUTE = env_int("E621_TOP_MINUTE", 20)
TOP_RETRY_SECONDS = (5 * 60, 10 * 60)  # паузы, если топ не удалось отправить
ALBUM_PHOTO_BYTES = 3 * 1024 * 1024  # альбом держится в памяти целиком, поэтому лимит строже
LIST_PAGE = 20

# Служебные теги из категории «художник»
NON_ARTIST_TAGS = {"avoid_posting", "conditional_dnp", "epilepsy_warning", "sound_warning"}
RATINGS = {"s": "Safe 🟢", "q": "Questionable 🟡", "e": "Explicit 🔴"}
RATING_TAG_RE = re.compile(r"rating:[sqe]")
PAIR_META_RE = re.compile(r"^(?:-?rating:[sqe]|score:(?:<=|>=|<|>|=)?-?\d+|type:[a-z0-9]+)$")


def chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


# ── API ──────────────────────────────────────────────────────────────────

limiter = RateLimiter(1)  # e621 разрешает не больше двух запросов в секунду


SCORE_TERM_RE = re.compile(r"^score:(<=|>=|<|>|=)?(-?\d+)$")


def api_get(path, params=None, expect_list=True):
    limiter.wait()
    response = requests.get(f"{API_URL}/{path}", headers=HEADERS, params=params, auth=AUTH, timeout=15)
    if response.status_code != 200:
        raise RuntimeError(f"Ошибка API e621: {response.status_code}")
    data = response.json()
    if not expect_list:
        if not isinstance(data, dict):
            raise RuntimeError("Неожиданный формат ответа API e621")
        return data
    if isinstance(data, dict):  # {"posts": [...]} в старом формате или {"tags": []} без результатов
        data = next(iter(data.values()), [])
    if not isinstance(data, list):
        raise RuntimeError("Неожиданный формат ответа API e621")
    return data


def fetch_account_blacklist():
    """Загружает строки чёрного списка из профиля E621_USERNAME на e621."""
    if not AUTH:
        return []
    data = api_get(f"users/{quote(E621_USERNAME)}.json", expect_list=False)
    raw = data.get("blacklisted_tags") or ""
    rules = []
    for line in raw.splitlines():
        cleaned = line.strip()
        if cleaned and not cleaned.startswith("#"):
            rules.append(cleaned)
    return rules


def fetch_posts(tags, limit, page=None):
    params = {
        "tags": tags,
        "limit": limit,
        "mode": "extended",  # теги по категориям: без этого не узнать художника
        "time_zone": TIMEZONE.key,  # чтобы date:... считался по нашим суткам
    }
    if page:
        params["page"] = page
    return api_get("posts.json", params)


def newest_post_id():
    posts = fetch_posts("", 1)
    if not posts:
        raise RuntimeError("e621 не вернул ни одного поста")
    return posts[0]["id"]


def resolve_tags(names):
    """Ищет теги одним-двумя запросами на всю пачку: {имя: (основной тег, категория)}.

    Псевдонимы заменяются основным тегом, ненайденных имён в ответе нет."""
    aliases, categories = {}, {}
    for part in chunks(names, 50):
        for alias in api_get("tag_aliases.json", {
            "search[antecedent_name]": ",".join(part), "search[status]": "active", "limit": 320,
        }):
            aliases[alias["antecedent_name"]] = alias["consequent_name"]
        canonical = sorted({aliases.get(name, name) for name in part})
        for tag in api_get("tags.json", {"search[name]": ",".join(canonical), "limit": 320}):
            categories[tag["name"]] = tag["category"]
    resolved = {name: aliases.get(name, name) for name in names}
    return {name: (tag, categories[tag]) for name, tag in resolved.items() if tag in categories}


# ── ПОСТЫ ────────────────────────────────────────────────────────────────

def post_url(post):
    return f"{API_URL}/posts/{post['id']}"


def post_tags(post):
    tags = post.get("tags")
    if isinstance(tags, dict):
        return {tag for category in tags.values() for tag in category or []}
    return set(tags or [])


def post_meta(post):
    files = post.get("files") if isinstance(post.get("files"), dict) else {}
    return files.get("meta") or post.get("file") or {}


def _match_term(post, tags, term):
    """Проверяет один токен правила чёрного списка e621."""
    t = term.lower()
    if t.startswith("rating:"):
        return (post.get("rating") or "").lower().startswith(t[7:8])
    if t.startswith(("user:", "uploader:")):
        want = t.split(":", 1)[1]
        return (post.get("uploader_name") or "").lower() == want
    if t.startswith("id:"):
        return str(post.get("id")) == t[3:]
    if t.startswith("type:"):
        return (post_meta(post).get("ext") or "").lower() == t[5:]
    m = SCORE_TERM_RE.match(t)
    if m:
        op, val = m.group(1) or "=", int(m.group(2))
        sc = get_score(post)
        return (
            sc < val if op == "<" else
            sc <= val if op == "<=" else
            sc > val if op == ">" else
            sc >= val if op == ">=" else
            sc == val
        )
    if "*" in t:
        return any(fnmatch.fnmatchcase(tag, t) for tag in tags)
    return t in tags


def matches_blacklist_rule(post, tags, rule):
    """Строка чёрного списка e621: все токены через пробел работают как И, ~как ИЛИ, -отрицание."""
    tokens = rule.split()
    if not tokens:
        return False
    or_terms = []
    for tok in tokens:
        if tok.startswith("~") and len(tok) > 1:
            or_terms.append(tok[1:])
        elif tok.startswith("-") and len(tok) > 1:
            if _match_term(post, tags, tok[1:]):
                return False
        else:
            if not _match_term(post, tags, tok):
                return False
    if or_terms and not any(_match_term(post, tags, term) for term in or_terms):
        return False
    return True


def is_blocked(post, blocked, account_rules=()):
    """Попадает ли пост под чёрный список пользователя или правила из аккаунта e621."""
    tags = post_tags(post)
    if blocked and (f"rating:{post.get('rating')}" in blocked or not blocked.isdisjoint(tags)):
        return True
    if account_rules:
        return any(matches_blacklist_rule(post, tags, rule) for rule in account_rules)
    return False


def artist_label(post):
    tags = post.get("tags")
    if isinstance(tags, dict):
        artists = [tag for tag in tags.get("artist") or [] if tag not in NON_ARTIST_TAGS]
        if artists:
            return ", ".join(artists)
    uploader = (post.get("uploader_name") or "").strip()
    return f"автор не определён, загрузил {uploader}" if uploader else "неизвестный автор"


def get_score(post):
    """Новый формат: stats.score.total, старый: score.total."""
    for block in (post.get("stats"), post):
        score = block.get("score") if isinstance(block, dict) else None
        if isinstance(score, dict) and score.get("total") is not None:
            return score["total"]
    return 0


def media_badge(post):
    """Подпись формата для видео, GIF и анимаций."""
    meta = post_meta(post)
    ext = (meta.get("ext") or "").lower()
    duration = meta.get("duration")
    if ext in ("webm", "mp4"):
        if isinstance(duration, (int, float)) and duration > 0:
            total_sec = max(1, int(round(duration)))
            return f"🎬 Видео ({total_sec // 60}:{total_sec % 60:02d})"
        return "🎬 Видео"
    if ext == "gif":
        return "🎞 GIF"
    if ext == "swf" or (ext == "webp" and (duration or "animated" in post_tags(post))):
        return "🎞 Анимация"
    return ""


def preview_images(post):
    """Ссылки на картинку от максимального качества к превью (авто-фолбэк по лимиту веса).

    Для видео и гифок оригинал не картинка — берём статичный sample/preview."""
    files = post.get("files") if isinstance(post.get("files"), dict) else {}
    meta = post_meta(post)
    ext = (meta.get("ext") or "").lower()
    is_picture = ext in ("jpg", "jpeg", "png", "webp") and not meta.get("duration")
    urls = []
    if is_picture:
        orig_new = (files.get("original") or {}).get("url")
        orig_old = (post.get("file") or {}).get("url")
        urls.extend([orig_new, orig_old])
    for size in ("sample", "preview") if is_picture else ("preview",):
        new_block, old_block = files.get(size) or {}, post.get(size) or {}
        urls.extend([new_block.get("jpg"), new_block.get("webp"), old_block.get("url")])
    # Для гифок/видео: если в sample вдруг статичная картинка — поставим её перед мелким preview
    if not is_picture:
        sample_new = files.get("sample") or {}
        sample_img = sample_new.get("jpg") or sample_new.get("webp")
        if sample_img:
            urls.insert(0, sample_img)
    return tuple(dict.fromkeys(url for url in urls if url))


def to_post(post):
    badge = media_badge(post)
    fmt_line = f"<b>Формат:</b> {badge}\n" if badge else ""
    return Post(
        str(post["id"]),
        f"<b>Художник:</b> {escape(artist_label(post))}\n"
        f"{fmt_line}"
        f"<b>Рейтинг:</b> {RATINGS.get(post.get('rating'), 'неизвестен')}\n{post_url(post)}",
        preview_images(post),
    )


# ── БОТ ──────────────────────────────────────────────────────────────────

class E621Bot(ArtBot):
    name = "e621"
    title = "e621"
    add_example = "/add тег, художник"
    add_description = "Подписаться на теги и художников"
    remove_description = "Отписаться от тегов и художников"
    status_noun = "Тегов"
    image_headers = HEADERS

    def __init__(self):
        super().__init__()
        self.settings["top"] = (f"Топ за вчера каждый день в {TOP_HOUR:02d}:{TOP_MINUTE:02d}", False)
        self._top_cache = OrderedDict()  # {запрос: (когда, посты)}: общий топ одинаков для всех
        self._last_bl_sync = 0.0
        self._account_blacklist = self._load_cached_account_blacklist()

    def _load_cached_account_blacklist(self):
        raw = self.storage.get_meta("account_blacklist")
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except ValueError:
            return []

    def sync_account_blacklist(self, force=False):
        if not AUTH:
            return None
        now = time.time()
        if not force and now - self._last_bl_sync < BLACKLIST_SYNC_SECONDS:
            return len(self._account_blacklist)
        rules = fetch_account_blacklist()
        self._account_blacklist = rules
        self._last_bl_sync = now
        self.storage.set_meta("account_blacklist", json.dumps(rules, ensure_ascii=False))
        log.info("e621: синхронизирован чёрный список аккаунта (%s правил)", len(rules))
        return len(rules)

    def _account_rules_for(self, chat_id):
        return self._account_blacklist if (AUTH and chat_id == OWNER_ID) else ()

    # --- Перенос данных владельца ---

    def migrate_data(self):
        artists = read_json("e621_artists.json")
        if artists is None:
            artists = {name: {} for name in env_list("E621_ARTISTS")}
            artists.update({name: {"animation": True} for name in env_list("E621_ANIMATION_ONLY_ARTISTS")})
        sent = read_sent("e621_sent.txt")
        try:
            current_max = newest_post_id()
        except Exception:
            current_max = 10**9
        valid_ids = [int(post_id) for post_id in sent if post_id.isdigit() and int(post_id) <= current_max]
        last_id = max(valid_ids, default=None)

        for name, options in artists.items():
            tag = name.lower().lstrip("~")
            self.storage.subscribe(OWNER_ID, tag, tag, last_id, animation=bool(options.get("animation")))
        for tag in env_list("E621_PREFERENCE_TAGS"):
            self.storage.add_tag(OWNER_ID, PREFER, tag.lower().lstrip("~"))
        self.storage.mark_sent(OWNER_ID, sent)
        if last_id:
            self.storage.set_meta("last_id", last_id)

        self.storage.set_setting(OWNER_ID, "top", 1)
        top_sent = (read_json("e621_top_state.json") or {}).get("last_sent")
        self.storage.set_setting(OWNER_ID, "top_sent", top_sent or self._initial_top_mark())
        return f"художников {len(artists)}, постов в истории {len(sent)}"

    def archive_legacy(self):
        archive("e621_artists.json", "e621_sent.txt", "e621_top_state.json")

    # --- Новинки ---

    def poll(self, result):
        """Опрашивает художников пачками, каждого один раз для всех подписчиков.

        Новыми для человека считаются посты с ID больше baseline его подписки."""
        if AUTH:
            try:
                self.sync_account_blacklist()
            except Exception as e:
                log.warning("e621: не удалось обновить чёрный список аккаунта: %s", e)
        subscriptions = self.storage.subscriptions_to_poll()
        if any(sub.baseline is None for sub in subscriptions):
            baseline = newest_post_id()
            for sub in subscriptions:
                if sub.baseline is None:
                    self.storage.set_baseline(sub.id, baseline)
            subscriptions = self.storage.subscriptions_to_poll()

        by_tag = defaultdict(list)
        by_query = defaultdict(list)
        for sub in subscriptions:
            if " " in sub.author:
                by_query[sub.author].append(sub)
            else:
                by_tag[sub.author].append(sub)
        blocked = {sub.chat_id: set(self.storage.tags(sub.chat_id, BLOCK)) for sub in subscriptions}

        last_id = int(self.storage.get_meta("last_id") or 0)
        newest, complete = last_id, True
        for artists in chunks(sorted(by_tag), ARTISTS_PER_QUERY):
            try:
                posts = self._fetch_window(artists, last_id)
            except Exception as e:
                self.source_error(f"тегов: {len(artists)}", e, result)
                complete = False
                continue
            newest = max([newest, *(post["id"] for post in posts)])
            for post in reversed(posts):  # от старых к новым
                self._distribute(post, artists, by_tag, blocked, result)
        for query, subs in sorted(by_query.items()):
            try:
                posts = fetch_posts(query, POSTS_PER_PAGE)
            except Exception as e:
                self.source_error(f"пара: {query}", e, result)
                continue
            newest = max([newest, *(post["id"] for post in posts)])
            for post in reversed(posts):
                self._distribute_query(post, subs, blocked, result)
        if complete:  # иначе в следующий раз нужно заглянуть так же далеко
            self.storage.set_meta("last_id", newest)

    @staticmethod
    def _fetch_window(artists, last_id):
        """Последние посты художников. После простоя листает назад до уже виденных."""
        query = " ".join(f"~{artist}" for artist in artists)
        posts = page = fetch_posts(query, POSTS_PER_PAGE)
        for _ in range(MAX_PAGES - 1):
            if not last_id or len(page) < POSTS_PER_PAGE or page[-1]["id"] <= last_id:
                break
            page = fetch_posts(query, POSTS_PER_PAGE, page=f"b{page[-1]['id']}")
            posts = posts + page
        return posts

    def _distribute(self, post, artists, by_artist, blocked, result):
        """Отправляет пост подписчикам его художников с учётом их фильтров."""
        tags = post_tags(post)
        recipients = {
            sub.chat_id
            for artist in tags.intersection(artists) for sub in by_artist[artist]
            if post["id"] > sub.baseline
            and (not sub.animation or "animation" in tags)
            and not is_blocked(post, blocked[sub.chat_id], self._account_rules_for(sub.chat_id))
        }
        if recipients:
            recipients -= self.storage.recipients_of(post["id"])
        for chat_id in sorted(recipients):
            self.deliver_post(chat_id, to_post(post), result)

    def _distribute_query(self, post, subs, blocked, result):
        """Отправляет пост подписчикам составного запроса (/pair) с учётом их фильтров."""
        tags = post_tags(post)
        recipients = {
            sub.chat_id
            for sub in subs
            if post["id"] > sub.baseline
            and (not sub.animation or "animation" in tags)
            and not is_blocked(post, blocked[sub.chat_id], self._account_rules_for(sub.chat_id))
        }
        if recipients:
            recipients -= self.storage.recipients_of(post["id"])
        for chat_id in sorted(recipients):
            self.deliver_post(chat_id, to_post(post), result)

    # --- Подписки ---

    def register_extra_commands(self):
        self.add_command("pair", "Подписаться на пару тегов и фильтры: /pair тег1 тег2 score:>50",
                         self.cmd_pair, heavy=True)
        self.add_command("anim", "Только анимации по тегу, вкл/выкл", self.cmd_anim)
        self.add_command("prefs", "Любимые теги для рулетки и топа", self.cmd_prefs, heavy=True)
        self.add_command("blacklist", "Чёрный список тегов", self.cmd_blacklist, heavy=True)
        self.add_command("daily", "Рулетка: случайный тег из подписок и две работы", self.cmd_daily, heavy=True)
        self.add_command("top", f"Топ-{TOP_COUNT} за вчера", self.cmd_top, heavy=True)
        self.add_command("sync_blacklist", "Синхронизировать чёрный список из аккаунта e621",
                         self.cmd_sync_blacklist, owner_only=True, heavy=True)
        self.add_callback("anim", self.on_anim)
        self.add_callback("list", self.on_list)
        self.add_callback("reroll", self.on_reroll)

    def cmd_pair(self, request):
        """Подписка на комбинацию тегов (И) с опциональными фильтрами вроде score:>50."""
        raw_tokens = [tok.lower().lstrip("~") for tok in re.split(r"[\s,]+", request.args.strip()) if tok]
        raw_tokens = [tok for tok in raw_tokens if tok]
        if not raw_tokens:
            return (
                "Напиши теги, которые должны быть в посте <b>вместе</b>, и при желании фильтры:\n"
                "<code>/pair mei_(nitw) gregg_(nitw) score:&gt;50</code>"
            )
        if len(raw_tokens) > 20:
            return "В одной связке можно указать не больше 20 тегов и фильтров."

        meta_filters, pos_raw, neg_raw = [], [], []
        for tok in raw_tokens:
            if PAIR_META_RE.fullmatch(tok):
                meta_filters.append(tok)
            elif tok.startswith("-") and len(tok) > 1:
                neg_raw.append(tok[1:])
            else:
                pos_raw.append(tok)

        if not pos_raw:
            return "Нужен хотя бы один обычный тег, например: <code>/pair wolf dragon score:&gt;50</code>"

        to_resolve = list(dict.fromkeys(pos_raw + neg_raw))
        found = resolve_tags(to_resolve)
        missing = [name for name in to_resolve if name not in found]
        if missing:
            return self.report(("🤷 Не нашёл на e621", missing))

        pos_tags = sorted({found[name][0] for name in pos_raw})
        neg_tags = sorted({f"-{found[name][0]}" for name in neg_raw})
        metas = sorted(set(meta_filters))
        query = " ".join([*pos_tags, *neg_tags, *metas])

        current = {sub.author for sub in self.storage.subscriptions(request.chat_id)}
        if query in current:
            return f"👌 Уже в подписках: <code>{escape(query)}</code>"

        baseline = newest_post_id()
        if not self.storage.subscribe(request.chat_id, query, query, baseline,
                                      limit=self.limit_for(request.chat_id)):
            return f"📦 Не поместилось, лимит {self.limit_for(request.chat_id)}"
        return f"✅ Слежу за связкой: <code>{escape(query)}</code>"

    def cmd_add(self, request):
        names = [name.lower() for name in parse_names(request.args)]
        if not names:
            return "Напиши теги или художников, можно сразу несколько: <code>/add тег, художник</code>"
        if len(names) > MAX_NAMES_PER_COMMAND:
            return f"За один раз можно добавить не больше {MAX_NAMES_PER_COMMAND} имён."

        current = {sub.author for sub in self.storage.subscriptions(request.chat_id)}
        already = [name for name in names if name in current]
        names = [name for name in names if name not in current]
        found = resolve_tags(names) if names else {}
        baseline = newest_post_id() if found else None

        added, extra = [], []
        for name in names:
            if name not in found:
                continue
            tag, _category = found[name]
            if tag in current:
                already.append(name)
            elif self.storage.subscribe(request.chat_id, tag, tag, baseline,
                                        limit=self.limit_for(request.chat_id)):
                current.add(tag)
                added.append(tag if tag == name else f"{name} → {tag}")
            else:
                extra.append(name)
        return self.report(
            ("✅ Слежу", added),
            ("👌 Уже в подписках", already),
            ("🤷 Не нашёл", [name for name in names if name not in found]),
            (f"📦 Не поместились, лимит {self.limit_for(request.chat_id)}", extra),
        )

    def _list_page(self, chat_id, page):
        subscriptions = self.storage.subscriptions(chat_id)
        if not subscriptions:
            return self.empty_list_text(), None
        pages = (len(subscriptions) + LIST_PAGE - 1) // LIST_PAGE
        page = max(0, min(page, pages - 1))
        shown = subscriptions[page * LIST_PAGE:(page + 1) * LIST_PAGE]

        markup = InlineKeyboardMarkup()
        for pair in chunks(shown, 2):
            markup.row(*(
                InlineKeyboardButton(f"{'🎞' if sub.animation else '🖼'} {sub.title}",
                                     callback_data=f"anim:{sub.id}:{page}")
                for sub in pair
            ))
        if pages > 1:
            markup.row(
                InlineKeyboardButton("◀️", callback_data=f"list:{(page - 1) % pages}"),
                InlineKeyboardButton(f"{page + 1} из {pages}", callback_data=f"list:{page}"),
                InlineKeyboardButton("▶️", callback_data=f"list:{(page + 1) % pages}"),
            )
        lines = [f"👀 <b>Мои подписки ({len(subscriptions)})</b>",
                 "Кнопка переключает: 🖼 всё, 🎞 только анимации", ""]
        lines += [f"<code>{escape(sub.title)}</code>" for sub in shown]
        return "\n".join(lines), markup

    def cmd_list(self, request):
        return self._list_page(request.chat_id, 0)

    def on_list(self, request):
        return self._list_page(request.chat_id, int(request.args))

    def _toggle_animation(self, sub):
        self.storage.set_animation(sub.chat_id, sub.id, not sub.animation)
        if sub.animation:  # фильтр снят: не присылаем то, что он скрывал раньше
            self.storage.raise_baselines(sub.chat_id, self._last_seen_id(), sub.id)

    def _last_seen_id(self):
        return int(self.storage.get_meta("last_id") or 0)

    def cmd_anim(self, request):
        names = parse_names(request.args)
        if not names:
            return "Напиши, какой тег переключить: <code>/anim тег</code>. Ещё это умеют кнопки в /list"
        subscriptions = {sub.author: sub for sub in self.storage.subscriptions(request.chat_id)}
        enabled, disabled, unknown = [], [], []
        for name in names:
            sub = subscriptions.get(name.lower())
            if sub is None:
                unknown.append(name)
                continue
            self._toggle_animation(sub)
            (disabled if sub.animation else enabled).append(sub.title)
        return self.report(("🎞 Только анимации", enabled), ("🖼 Присылаю всё", disabled),
                           ("🤷 Нет в подписках", unknown))

    def on_anim(self, request):
        sub_id, page = map(int, request.args.split(":"))
        for sub in self.storage.subscriptions(request.chat_id):  # чужой ID здесь не найдётся
            if sub.id == sub_id:
                self._toggle_animation(sub)
        return self._list_page(request.chat_id, page)

    # --- Личные теги ---

    def cmd_prefs(self, request):
        return self._tags_command(request, PREFER, "prefs", "❤️ <b>Любимые теги</b>",
                                  "По ним рулетка и топ подбирают посты в первую очередь.")

    def cmd_sync_blacklist(self, _request):
        if not AUTH:
            return (
                "Вход в аккаунт e621 не настроен. Добавь <code>E621_USERNAME</code> и "
                "<code>E621_API_KEY</code> (e621 → Account → Manage API Access) в <code>.env</code> "
                "и перезапусти бота."
            )
        count = self.sync_account_blacklist(force=True)
        return f"✅ Чёрный список из аккаунта <b>{escape(E621_USERNAME)}</b> обновлён: правил <b>{count}</b>."

    def cmd_blacklist(self, request):
        desc = "Посты с этими тегами не приходят. Рейтинг тоже можно скрыть: rating:e"
        if request.is_owner and AUTH:
            desc += (
                f"\n🔐 Аккаунт e621: <b>{escape(E621_USERNAME)}</b> "
                f"(подтянуто правил: {len(self._account_blacklist)}, обновить: /sync_blacklist)"
            )
        return self._tags_command(request, BLOCK, "blacklist", "🚫 <b>Чёрный список</b>", desc)

    def _tags_command(self, request, kind, command, title, description):
        """/команда [list], /команда [add] теги, /команда remove теги."""
        action, _, rest = request.args.partition(" ")
        if action.lower() not in ("add", "remove", "list"):
            action, rest = ("add", request.args) if request.args else ("list", "")
        action = action.lower()
        names = [name.lower().lstrip("-") for name in parse_names(rest)]
        names = [name for name in names if name]

        if action == "list" or not names:
            tags = self.storage.tags(request.chat_id, kind)
            listed = "\n".join(f"<code>{escape(tag)}</code>" for tag in tags) or "Пока пусто."
            return (f"{title}\n{description}\n\n{listed}\n\n"
                    f"Добавить: <code>/{command} add тег, ещё_тег</code>\n"
                    f"Убрать: <code>/{command} remove тег</code>")
        if action == "remove":
            return self._remove_tags(request.chat_id, kind, names)
        return self._add_tags(request, kind, names)

    def _remove_tags(self, chat_id, kind, names):
        removed = [name for name in names if self.storage.remove_tag(chat_id, kind, name)]
        if removed and kind == BLOCK:  # не присылаем то, что список скрывал раньше
            self.storage.raise_baselines(chat_id, self._last_seen_id())
        return self.report(("🗑 Убрал", removed), ("🤷 Нет в списке", [n for n in names if n not in removed]))

    def _add_tags(self, request, kind, names):
        if len(names) > MAX_NAMES_PER_COMMAND:
            return f"За один раз можно добавить не больше {MAX_NAMES_PER_COMMAND} тегов."
        current = set(self.storage.tags(request.chat_id, kind))
        ratings = [name for name in names if kind == BLOCK and RATING_TAG_RE.fullmatch(name)]
        others = [name for name in names if name not in ratings]
        found = {name: tag for name, (tag, _) in resolve_tags(others).items()} if others else {}
        found.update({name: name for name in ratings})

        added, already, extra = [], [], []
        for name in names:
            tag = found.get(name)
            if tag is None:
                continue
            if tag in current:
                already.append(name)
            elif not request.is_owner and len(current) >= MAX_TAGS:
                extra.append(name)
            else:
                self.storage.add_tag(request.chat_id, kind, tag)
                current.add(tag)
                added.append(tag if tag == name else f"{name} → {tag}")
        return self.report(
            ("✅ Добавил", added), ("👌 Уже в списке", already),
            ("🤷 Нет такого тега", [name for name in names if name not in found]),
            (f"📦 Не поместились, лимит {MAX_TAGS}", extra),
        )

    @staticmethod
    def _exclusions(blocked):
        """Часть чёрного списка для запроса. Остальное отсеивает is_blocked."""
        return "".join(f" -{tag}" for tag in sorted(blocked)[:BLOCKED_PER_QUERY])

    # --- Рулетка ---

    def _roulette_text(self, chat_id):
        subscriptions = self.storage.subscriptions(chat_id)
        if not subscriptions:
            return self.empty_list_text()
        sub = random.choice(subscriptions)
        blocked = set(self.storage.tags(chat_id, BLOCK))
        all_prefs = self.storage.tags(chat_id, PREFER)
        # До 4 случайных любимых тегов, чтобы подборка была разнообразнее
        prefs = random.sample(all_prefs, min(4, len(all_prefs)))
        artist = f"{sub.author} animation" if sub.animation else sub.author
        filters = f"score:>30 -sketch order:random{self._exclusions(blocked)}"

        account_rules = self._account_rules_for(chat_id)

        def search(query):
            return [post for post in fetch_posts(query, 100) if not is_blocked(post, blocked, account_rules)]

        matched = []
        if prefs:
            try:
                wanted = " ".join(f"~{tag}" for tag in prefs)
                for post in search(f"{artist} {wanted} {filters}"):
                    hits = [tag for tag in prefs if tag in post_tags(post)]
                    if hits:
                        matched.append((hits, post))
            except Exception as e:
                log.warning("Рулетка: ошибка поиска по любимым тегам: %s", e)
        if matched:
            # Сначала посты с большим числом совпадений, при равенстве случайно
            random.shuffle(matched)
            matched.sort(key=lambda item: len(item[0]), reverse=True)
            chosen = matched[:2]
        else:
            chosen = [([], post) for post in search(f"{artist} {filters}")[:2]]
        if not chosen:
            return "Не удалось найти подходящие арты. Попробуй крутнуть ещё раз! 😔"

        lines = [f"🎲 <b>Тег рулетки:</b> {escape(sub.title)}"]
        if prefs:
            lines.append(f"🎯 <b>Любимые теги:</b> {escape(', '.join(prefs))}")
            lines.append(f"✅ <b>Найдено постов с ними:</b> {len(matched)}" if matched else
                         "⚠️ С этими любимыми тегами ничего не нашлось, показываю случайные")
        lines.append("")
        for i, (hits, post) in enumerate(chosen, 1):
            suffix = f" — 🏷 {escape(', '.join(hits))}" if hits else ""
            lines.append(f"🔗 Арт {i}: {post_url(post)}{suffix}")
        link = f"{API_URL}/posts?tags={quote(sub.author)}"
        lines.append(f"\n🔎 <i><a href='{link}'>Искать всё по {escape(sub.title)}</a></i>")
        return "\n".join(lines)

    @staticmethod
    def _roulette_markup():
        markup = InlineKeyboardMarkup()
        markup.add(InlineKeyboardButton("🎲 Крутить Реролл", callback_data="reroll"))
        return markup

    def cmd_daily(self, request):
        return self._roulette_text(request.chat_id), self._roulette_markup()

    def on_reroll(self, request):
        if self._too_often(request.chat_id):
            return None
        try:
            text = self._roulette_text(request.chat_id)
        except Exception as e:  # кнопку оставляем, чтобы можно было попробовать ещё раз
            text = self.error_reply(request.chat_id, "рулетка", e)
        return text, self._roulette_markup()

    # --- Топ вчерашнего дня ---
    # Берём вчерашние сутки целиком: у свежих постов оценки ещё не набрались.

    def _cached_posts(self, query, limit):
        cached = self._top_cache.get(query)
        if cached and time.time() - cached[0] < 30 * 60:
            return cached[1]
        posts = fetch_posts(query, limit)
        self._top_cache[query] = (time.time(), posts)
        while len(self._top_cache) > 3:
            self._top_cache.popitem(last=False)
        return posts

    def _get_top(self, chat_id, day):
        """До половины мест по любимым тегам, остальное из общего топа."""
        blocked = set(self.storage.tags(chat_id, BLOCK))
        account_rules = self._account_rules_for(chat_id)
        filters = f"date:{day.isoformat()} order:score"
        preferred = []
        prefs = self.storage.tags(chat_id, PREFER)[:PREFS_PER_QUERY]
        if prefs:
            wanted = " ".join(f"~{tag}" for tag in prefs)
            found = fetch_posts(f"{wanted} {filters}{self._exclusions(blocked)}", TOP_COUNT * 3)
            preferred = [post for post in found if not is_blocked(post, blocked, account_rules)][:TOP_COUNT // 2]

        seen = {post["id"] for post in preferred}

        def others(query, limit):
            return [post for post in self._cached_posts(query, limit)
                    if post["id"] not in seen and not is_blocked(post, blocked, account_rules)]

        common = others(filters, 100)  # один запрос на всех
        if len(common) < TOP_COUNT and blocked:  # чёрный список отсеял почти всё
            common = others(filters + self._exclusions(blocked), 100)
        marked = [("🔥", p) for p in preferred] + [("▫️", p) for p in common[:TOP_COUNT - len(preferred)]]
        items = [
            (f'{mark} {i}. <a href="{post_url(post)}">{escape(artist_label(post))}, '
             f'score {get_score(post)}</a>', post)
            for i, (mark, post) in enumerate(marked, 1)
        ]
        return items, bool(prefs)

    def send_top(self, chat_id, day):
        """Отправляет топ. Бросает исключение, если список собрать или отправить не удалось."""
        items, has_prefs = self._get_top(chat_id, day)
        if not items:
            text = f"За {day:%d.%m} ничего не нашлось 😔"
        else:
            text = f"🏆 <b>Топ-{TOP_COUNT} за {day:%d.%m} по score</b>\n"
            if has_prefs:
                text += "🔥 — по твоим тегам, ▫️ — общий топ\n"
            text += "\n" + "\n".join(caption for caption, _ in items)
        self.deliver(self.bot.send_message, chat_id, text, parse_mode="HTML", disable_web_page_preview=True)

        # Список уже отправлен, поэтому сбой альбома не повод слать всё заново
        try:
            if self.setting(chat_id, "previews"):
                self._send_album(chat_id, items)
        except ChatGone:
            raise
        except Exception as e:
            log.error("Не удалось отправить превью топа: %s", e)
            self.note_error(f"Превью топа: {e}")

    def _send_album(self, chat_id, items):
        """Альбом с превью, у каждой картинки в подписи ссылка на пост."""
        urls, media = [], []
        for caption, post in items:
            url, photo = self.get_photo(preview_images(post), ALBUM_PHOTO_BYTES)
            if photo:
                urls.append(url)
                media.append(InputMediaPhoto(photo, caption=caption, parse_mode="HTML"))
        if len(media) >= 2:
            messages = self.deliver(self.bot.send_media_group, chat_id, media)
        elif media:
            messages = [self.deliver(self.bot.send_photo, chat_id, media[0].media,
                                     caption=media[0].caption, parse_mode="HTML")]
        else:
            return
        for url, message in zip(urls, messages or []):
            self.remember_photo(url, message)

    def cmd_top(self, request):
        self.send_top(request.chat_id, datetime.now(TIMEZONE).date() - timedelta(days=1))

    @staticmethod
    def _initial_top_mark(now=None):
        """С какой отметки начинать, чтобы первый топ пришёл в назначенное время."""
        now = now or datetime.now(TIMEZONE)
        passed = (now.hour, now.minute) >= (TOP_HOUR, TOP_MINUTE)
        return (now.date() if passed else now.date() - timedelta(days=1)).isoformat()

    def setting_changed(self, chat_id, key, enabled):
        if key == "top" and enabled:
            self.storage.set_setting(chat_id, "top_sent", self._initial_top_mark())

    def start_background(self):
        super().start_background()
        threading.Thread(target=TopScheduler(self).run, daemon=True).start()


class TopScheduler:
    """Раз в день присылает топ всем, кто его включил, а при сбое повторяет попытки.

    Дата последней отправки хранится у каждого своя, поэтому топ не потеряется,
    если сеть, бот или сервер в нужную минуту не работали, и не придёт дважды."""

    def __init__(self, bot):
        self.bot = bot
        self.failures = 0

    def step(self, now):
        """Отправляет топ, если пора. Возвращает, сколько секунд спать дальше."""
        scheduled = now.replace(hour=TOP_HOUR, minute=TOP_MINUTE, second=0, microsecond=0)
        if now < scheduled:
            return (scheduled - now).total_seconds()

        storage, today, failed = self.bot.storage, now.date(), False
        for chat_id in storage.active_users():
            if not self.bot.setting(chat_id, "top"):
                continue
            if storage.get_setting(chat_id, "top_sent") == today.isoformat():
                continue
            try:
                self.bot.send_top(chat_id, today - timedelta(days=1))
            except ChatGone:
                continue
            except Exception as e:
                log.error("Топ не отправлен: %s", hide_tokens(e))
                self.bot.note_error(f"Топ дня: {e}")
                failed = True
                if isinstance(e, OSError):  # сеть лежит, остальным сейчас тоже не отправить
                    break
                continue
            storage.set_setting(chat_id, "top_sent", today.isoformat())
            time.sleep(1)

        if failed:
            pause = TOP_RETRY_SECONDS[min(self.failures, len(TOP_RETRY_SECONDS) - 1)]
            self.failures += 1
            log.info("Повторю отправку топа через %s мин", pause // 60)
            return pause
        self.failures = 0
        return (scheduled + timedelta(days=1) - now).total_seconds()

    def run(self):
        while True:
            try:
                pause = self.step(datetime.now(TIMEZONE))
            except Exception as e:
                log.exception("Сбой планировщика топа: %s", e)
                pause = TOP_RETRY_SECONDS[-1]
            time.sleep(max(pause, 1))


if __name__ == "__main__":
    setup_logging()
    E621Bot().run()
