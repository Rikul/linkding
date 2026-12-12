"""
Telegram bot integration.

Runs a long-polling Telegram bot as a daemon thread inside the background task
processor (Huey consumer), so no separate service is needed. Users listed in
LD_TELEGRAM_ALLOW_FROM can send links to the bot, which are then added as
bookmarks. The bot loads the website title and description, adds category tags
based on the domain, applies the user's auto-tagging rules, and turns hashtags
in the message into tags. Any remaining text in the message is stored as notes.

Configuration (environment variables):

- LD_TELEGRAM_ENABLED: set to True to enable the bot
- LD_TELEGRAM_BOT_TOKEN: the bot token from @BotFather
- LD_TELEGRAM_ALLOW_FROM: comma-separated list of Telegram user IDs or
  usernames that may use the bot. By default bookmarks are added to the
  initial superuser. An entry can be mapped to a specific linkding user with
  <telegram>=<linkding username>, for example: 123456789=alice,@bob=bob
"""

import logging
import os
import re
import threading
from dataclasses import dataclass, field
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth.models import User
from django.db import close_old_connections

from bookmarks.models import Bookmark, build_tag_string
from bookmarks.services import bookmarks as bookmark_service
from bookmarks.services import http_client, website_loader

logger = logging.getLogger(__name__)

API_BASE_URL = "https://api.telegram.org"
POLL_TIMEOUT = 50  # seconds, Telegram long polling timeout
MIN_RETRY_DELAY = 5
MAX_RETRY_DELAY = 300

HASHTAG_PATTERN = re.compile(r"(?<!\w)#([\w\-]+)", re.UNICODE)
URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# Domain based categories. A domain matches if it is equal to, or a subdomain
# of, one of the listed domains.
CATEGORY_DOMAINS = {
    "video": [
        "youtube.com",
        "youtu.be",
        "vimeo.com",
        "twitch.tv",
        "dailymotion.com",
        "tiktok.com",
        "nebula.tv",
    ],
    "code": [
        "github.com",
        "gitlab.com",
        "bitbucket.org",
        "codeberg.org",
        "sr.ht",
        "pypi.org",
        "npmjs.com",
        "crates.io",
        "pkg.go.dev",
        "huggingface.co",
    ],
    "qa": [
        "stackoverflow.com",
        "stackexchange.com",
        "superuser.com",
        "serverfault.com",
        "askubuntu.com",
        "quora.com",
    ],
    "social": [
        "twitter.com",
        "x.com",
        "bsky.app",
        "mastodon.social",
        "threads.net",
        "facebook.com",
        "instagram.com",
        "linkedin.com",
        "reddit.com",
    ],
    "news": [
        "news.ycombinator.com",
        "lobste.rs",
        "bbc.com",
        "bbc.co.uk",
        "nytimes.com",
        "theguardian.com",
        "reuters.com",
        "apnews.com",
        "theverge.com",
        "arstechnica.com",
        "techcrunch.com",
        "wired.com",
        "cnn.com",
    ],
    "article": [
        "medium.com",
        "substack.com",
        "dev.to",
        "hashnode.dev",
        "wordpress.com",
        "blogspot.com",
    ],
    "reference": [
        "wikipedia.org",
        "wikimedia.org",
        "readthedocs.io",
        "readthedocs.org",
        "developer.mozilla.org",
        "docs.python.org",
        "learn.microsoft.com",
    ],
    "paper": [
        "arxiv.org",
        "doi.org",
        "semanticscholar.org",
        "researchgate.net",
        "acm.org",
        "ieee.org",
        "nature.com",
    ],
    "music": [
        "spotify.com",
        "soundcloud.com",
        "bandcamp.com",
        "music.apple.com",
        "music.youtube.com",
    ],
    "podcast": [
        "podcasts.apple.com",
        "pocketcasts.com",
        "overcast.fm",
    ],
    "shopping": [
        "amazon.com",
        "amazon.de",
        "amazon.co.uk",
        "ebay.com",
        "etsy.com",
        "aliexpress.com",
    ],
    "recipe": [
        "allrecipes.com",
        "seriouseats.com",
        "bbcgoodfood.com",
        "cooking.nytimes.com",
    ],
    "maps": [
        "maps.google.com",
        "goo.gl",
        "openstreetmap.org",
    ],
}

# Path based hints, for domains that host different kinds of content
CATEGORY_PATH_HINTS = [
    ("google.com", "/maps", "maps"),
    ("docs.", "", "reference"),
]


def _domain_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def categorize(url: str) -> list[str]:
    """Return category tag names for a URL, based on its domain."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return []
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return []

    # Find the most specific matching domain, so that for example
    # music.youtube.com is categorized as music, not video
    best_category = None
    best_length = 0
    for category, domains in CATEGORY_DOMAINS.items():
        for domain in domains:
            if _domain_matches(host, domain) and len(domain) > best_length:
                best_category = category
                best_length = len(domain)

    if best_category:
        return [best_category]

    path = parsed.path or ""
    for host_part, path_prefix, category in CATEGORY_PATH_HINTS:
        host_match = (
            host.startswith(host_part)
            if host_part.endswith(".")
            else _domain_matches(host, host_part)
        )
        if host_match and path.startswith(path_prefix):
            return [category]

    return []


@dataclass
class ParsedMessage:
    urls: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    notes: str = ""


def _utf16_slice(text: str, offset: int, length: int) -> str:
    # Telegram entity offsets and lengths are measured in UTF-16 code units
    encoded = text.encode("utf-16-le")
    return encoded[offset * 2 : (offset + length) * 2].decode("utf-16-le")


def _normalize_url(url: str) -> str:
    url = url.strip()
    if not re.match(r"^[a-z][a-z0-9+.\-]*://", url, re.IGNORECASE):
        url = "https://" + url
    return url


def parse_message(message: dict) -> ParsedMessage:
    """Extract URLs, hashtags and notes from a Telegram message."""
    text = message.get("text") or message.get("caption") or ""
    entities = message.get("entities") or message.get("caption_entities") or []

    urls = []
    url_texts = []
    tags = []
    for entity in entities:
        entity_type = entity.get("type")
        entity_text = _utf16_slice(
            text, entity.get("offset", 0), entity.get("length", 0)
        )
        if entity_type == "url":
            urls.append(_normalize_url(entity_text))
            url_texts.append(entity_text)
        elif entity_type == "text_link" and entity.get("url"):
            urls.append(_normalize_url(entity["url"]))
        elif entity_type == "hashtag":
            tags.append(entity_text.lstrip("#"))

    # Fallback for messages without entities, e.g. from some clients
    if not entities:
        for match in URL_PATTERN.finditer(text):
            url_text = match.group(0).rstrip(".,;:!?)]}")
            urls.append(url_text)
            url_texts.append(url_text)
        tags = HASHTAG_PATTERN.findall(text)

    # Remaining text becomes notes
    notes = text
    for url_text in url_texts:
        notes = notes.replace(url_text, " ")
    notes = HASHTAG_PATTERN.sub(" ", notes)
    notes = re.sub(r"[ \t]+", " ", notes)
    notes = "\n".join(line.strip() for line in notes.splitlines())
    notes = re.sub(r"\n{3,}", "\n\n", notes).strip()

    # Remove duplicates, keep order
    urls = list(dict.fromkeys(urls))
    tags = list(dict.fromkeys(tag.lower() for tag in tags if tag))

    return ParsedMessage(urls=urls, tags=tags, notes=notes)


@dataclass
class AllowEntry:
    user_id: int | None
    username: str | None
    linkding_username: str | None

    def matches(self, user: dict) -> bool:
        if self.user_id is not None:
            return user.get("id") == self.user_id
        if self.username is not None:
            return (user.get("username") or "").lower() == self.username
        return False


def parse_allow_from(value: str) -> list[AllowEntry]:
    entries = []
    for raw_entry in (value or "").split(","):
        raw_entry = raw_entry.strip()
        if not raw_entry:
            continue
        telegram_part, _, linkding_part = raw_entry.partition("=")
        telegram_part = telegram_part.strip()
        linkding_username = linkding_part.strip() or None
        if re.fullmatch(r"-?\d+", telegram_part):
            entries.append(AllowEntry(int(telegram_part), None, linkding_username))
        elif telegram_part:
            entries.append(
                AllowEntry(None, telegram_part.lstrip("@").lower(), linkding_username)
            )
    return entries


def get_default_owner() -> User | None:
    superuser_name = os.getenv("LD_SUPERUSER_NAME")
    if superuser_name:
        user = User.objects.filter(username=superuser_name, is_active=True).first()
        if user:
            return user
    return User.objects.filter(is_superuser=True, is_active=True).order_by("id").first()


class TelegramBot:
    def __init__(self, token: str, allow_from: str):
        self.token = token
        self.allow_entries = parse_allow_from(allow_from)
        self.offset = None

    # Telegram API

    def _redact(self, text: str) -> str:
        return str(text).replace(self.token, "***") if self.token else str(text)

    def api(self, method: str, http_timeout: float = 30, **params):
        url = f"{API_BASE_URL}/bot{self.token}/{method}"
        try:
            response = http_client.request(
                "POST", url, json=params, timeout=http_timeout
            )
            data = response.json()
        except Exception as error:
            # Exceptions can contain the URL, which includes the token
            raise TelegramError(self._redact(error)) from None
        if not data.get("ok"):
            raise TelegramError(
                f"{method} failed: {data.get('error_code')} {data.get('description')}"
            )
        return data.get("result")

    def send_message(self, chat_id: int, text: str, reply_to: int | None = None):
        params = {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if reply_to:
            params["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        try:
            self.api("sendMessage", **params)
        except TelegramError as error:
            logger.warning(f"Telegram: failed to send message: {error}")

    # Polling

    def run(self, stop_event: threading.Event | None = None):
        stop_event = stop_event or threading.Event()
        retry_delay = MIN_RETRY_DELAY

        try:
            me = self.api("getMe")
            logger.info(f"Telegram bot started as @{me.get('username')}")
            # Long polling does not work while a webhook is set
            self.api("deleteWebhook")
        except TelegramError as error:
            logger.error(f"Telegram: failed to initialize bot: {error}")

        while not stop_event.is_set():
            try:
                updates = self.api(
                    "getUpdates",
                    http_timeout=POLL_TIMEOUT + 10,
                    offset=self.offset,
                    timeout=POLL_TIMEOUT,
                    allowed_updates=["message"],
                )
                retry_delay = MIN_RETRY_DELAY
            except TelegramError as error:
                logger.warning(
                    f"Telegram: polling failed, retrying in {retry_delay}s: {error}"
                )
                stop_event.wait(retry_delay)
                retry_delay = min(retry_delay * 2, MAX_RETRY_DELAY)
                continue

            for update in updates or []:
                self.offset = update["update_id"] + 1
                try:
                    close_old_connections()
                    self.handle_update(update)
                except Exception:
                    logger.exception("Telegram: failed to handle update")
                finally:
                    close_old_connections()

    # Handling

    def find_allow_entry(self, user: dict) -> AllowEntry | None:
        for entry in self.allow_entries:
            if entry.matches(user):
                return entry
        return None

    def resolve_owner(self, entry: AllowEntry) -> User | None:
        if entry.linkding_username:
            return User.objects.filter(
                username=entry.linkding_username, is_active=True
            ).first()
        return get_default_owner()

    def handle_update(self, update: dict):
        message = update.get("message")
        if not message:
            return
        sender = message.get("from") or {}
        chat_id = message["chat"]["id"]
        message_id = message.get("message_id")

        entry = self.find_allow_entry(sender)
        if entry is None:
            logger.warning(
                f"Telegram: ignoring message from unauthorized user "
                f"id={sender.get('id')} username={sender.get('username')}"
            )
            self.send_message(
                chat_id,
                f"You are not allowed to use this bot. "
                f"Your Telegram user ID is {sender.get('id')}.",
                message_id,
            )
            return

        text = (message.get("text") or "").strip()
        if text.startswith("/start") or text.startswith("/help"):
            self.send_message(
                chat_id,
                "Send me a link and I will add it to linkding.\n\n"
                "Hashtags in the message (#tag) are added as tags, "
                "any other text is saved as notes.",
            )
            return

        parsed = parse_message(message)
        if not parsed.urls:
            self.send_message(
                chat_id, "No link found. Send me a link to bookmark it.", message_id
            )
            return

        owner = self.resolve_owner(entry)
        if owner is None:
            logger.error(
                f"Telegram: no linkding user found for allow entry {entry}. "
                f"Check LD_TELEGRAM_ALLOW_FROM."
            )
            self.send_message(
                chat_id,
                "No linkding user is configured for you. Check the server logs.",
                message_id,
            )
            return

        replies = [self.add_bookmark(owner, url, parsed) for url in parsed.urls]
        self.send_message(chat_id, "\n\n".join(replies), message_id)

    def add_bookmark(self, owner: User, url: str, parsed: ParsedMessage) -> str:
        if len(url) > 2048:
            return f"Link is too long: {url[:100]}..."

        existing = Bookmark.query_existing(owner, url).first()
        if existing:
            if parsed.tags:
                tag_names = existing.tag_names + [
                    tag for tag in parsed.tags if tag not in existing.tag_names
                ]
                bookmark_service.update_bookmark(
                    existing, build_tag_string(tag_names), owner
                )
            return f"Already saved: {existing.resolved_title}\n{url}"

        bookmark = Bookmark(url=url, notes=parsed.notes)
        try:
            metadata = website_loader.load_website_metadata(url)
            bookmark.title = (metadata.title or "")[:512]
            bookmark.description = metadata.description or ""
        except Exception as error:
            logger.warning(f"Telegram: failed to load metadata for {url}: {error}")

        tag_names = list(parsed.tags)
        for category in categorize(url):
            if category not in tag_names:
                tag_names.append(category)

        bookmark = bookmark_service.create_bookmark(
            bookmark, build_tag_string(tag_names), owner
        )
        bookmark.refresh_from_db()
        reply = f"Saved: {bookmark.resolved_title}\n{url}"
        if bookmark.tag_names:
            reply += "\nTags: " + " ".join(f"#{tag}" for tag in bookmark.tag_names)
        return reply


class TelegramError(Exception):
    pass


_start_lock = threading.Lock()
_thread: threading.Thread | None = None


def start():
    """Start the bot in a daemon thread, if enabled. Safe to call repeatedly."""
    global _thread

    if not settings.LD_TELEGRAM_ENABLED:
        return
    if not settings.LD_TELEGRAM_BOT_TOKEN:
        logger.error("Telegram: LD_TELEGRAM_BOT_TOKEN is not set, bot not started")
        return
    if not settings.LD_TELEGRAM_ALLOW_FROM.strip():
        logger.warning(
            "Telegram: LD_TELEGRAM_ALLOW_FROM is empty, the bot will reject all users"
        )

    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return
        bot = TelegramBot(
            settings.LD_TELEGRAM_BOT_TOKEN, settings.LD_TELEGRAM_ALLOW_FROM
        )
        _thread = threading.Thread(target=bot.run, name="telegram-bot", daemon=True)
        _thread.start()
