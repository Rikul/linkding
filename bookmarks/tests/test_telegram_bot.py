from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from bookmarks.models import Bookmark
from bookmarks.services import telegram_bot
from bookmarks.services.telegram_bot import TelegramBot, parse_message
from bookmarks.services.website_loader import WebsiteMetadata
from bookmarks.tests.helpers import BookmarkFactoryMixin


def make_message(text, entities=None, user_id=111, username="alice"):
    message = {
        "message_id": 1,
        "chat": {"id": 999},
        "from": {"id": user_id, "username": username},
        "text": text,
    }
    if entities is not None:
        message["entities"] = entities
    return message


class TelegramParseTestCase(TestCase):
    def test_parse_url_entities(self):
        text = "check this https://example.com/a and example.org"
        message = make_message(
            text,
            [
                {"type": "url", "offset": 11, "length": 21},
                {"type": "url", "offset": 37, "length": 11},
            ],
        )
        parsed = parse_message(message)
        self.assertEqual(parsed.urls, ["https://example.com/a", "https://example.org"])
        self.assertEqual(parsed.notes, "check this and")

    def test_parse_utf16_offsets(self):
        text = "🎉 https://example.com #Cool"
        # Emoji takes two UTF-16 code units
        message = make_message(
            text,
            [
                {"type": "url", "offset": 3, "length": 19},
                {"type": "hashtag", "offset": 23, "length": 5},
            ],
        )
        parsed = parse_message(message)
        self.assertEqual(parsed.urls, ["https://example.com"])
        self.assertEqual(parsed.tags, ["cool"])
        self.assertEqual(parsed.notes, "🎉")

    def test_parse_text_link(self):
        message = make_message(
            "read this",
            [
                {
                    "type": "text_link",
                    "offset": 0,
                    "length": 9,
                    "url": "https://example.com/",
                }
            ],
        )
        parsed = parse_message(message)
        self.assertEqual(parsed.urls, ["https://example.com/"])
        self.assertEqual(parsed.notes, "read this")

    def test_parse_without_entities(self):
        parsed = parse_message(make_message("see https://example.com/x, nice #a #b-c"))
        self.assertEqual(parsed.urls, ["https://example.com/x"])
        self.assertEqual(parsed.tags, ["a", "b-c"])
        self.assertEqual(parsed.notes, "see , nice")

    def test_parse_caption(self):
        message = {
            "message_id": 1,
            "chat": {"id": 1},
            "caption": "https://example.com",
            "caption_entities": [{"type": "url", "offset": 0, "length": 19}],
        }
        self.assertEqual(parse_message(message).urls, ["https://example.com"])

    def test_parse_removes_duplicates(self):
        parsed = parse_message(make_message("https://a.com https://a.com"))
        self.assertEqual(parsed.urls, ["https://a.com"])


class TelegramAllowFromTestCase(TestCase):
    def test_parse_allow_from(self):
        entries = telegram_bot.parse_allow_from(" 123 , @Bob=bob,carol, ,")
        self.assertEqual(len(entries), 3)
        self.assertTrue(entries[0].matches({"id": 123}))
        self.assertFalse(entries[0].matches({"id": 124}))
        self.assertTrue(entries[1].matches({"id": 5, "username": "bob"}))
        self.assertEqual(entries[1].linkding_username, "bob")
        self.assertTrue(entries[2].matches({"id": 6, "username": "Carol"}))
        self.assertIsNone(entries[2].linkding_username)


class TelegramBotHandleTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self):
        self.superuser = User.objects.create_superuser("admin", "a@b.c", "pw")
        self.other_user = User.objects.create_user("bob", "b@b.c", "pw")
        self.bot = TelegramBot("TOKEN", "111,@bob=bob")
        self.sent = []
        self.bot.send_message = lambda chat_id, text, reply_to=None: self.sent.append(
            (chat_id, text)
        )
        patcher = mock.patch(
            "bookmarks.services.website_loader.load_website_metadata",
            return_value=WebsiteMetadata(
                url="", title="Example Title", description="Desc", preview_image=None
            ),
        )
        self.load_metadata = patcher.start()
        self.addCleanup(patcher.stop)

    def handle(self, message):
        self.bot.handle_update({"update_id": 1, "message": message})

    def test_rejects_unauthorized_user(self):
        self.handle(make_message("https://example.com", user_id=222, username="eve"))
        self.assertEqual(Bookmark.objects.count(), 0)
        self.assertIn("222", self.sent[0][1])

    def test_adds_bookmark_with_metadata_tags_and_notes(self):
        self.handle(make_message("https://github.com/a/b my notes #Tool"))
        bookmark = Bookmark.objects.get()
        self.assertEqual(bookmark.owner, self.superuser)
        self.assertEqual(bookmark.url, "https://github.com/a/b")
        self.assertEqual(bookmark.title, "Example Title")
        self.assertEqual(bookmark.description, "Desc")
        self.assertEqual(bookmark.notes, "my notes")
        self.assertCountEqual(bookmark.tag_names, ["tool"])
        self.assertIn("Saved: Example Title", self.sent[0][1])

    def test_applies_auto_tagging_rules(self):
        self.superuser.profile.auto_tagging_rules = "example.com auto"
        self.superuser.profile.save()
        self.handle(make_message("https://example.com"))
        self.assertEqual(Bookmark.objects.get().tag_names, ["auto"])

    def test_maps_to_linkding_user(self):
        self.handle(make_message("https://example.com", user_id=5, username="bob"))
        self.assertEqual(Bookmark.objects.get().owner, self.other_user)

    def test_existing_bookmark(self):
        bookmark = self.setup_bookmark(
            user=self.superuser, url="https://example.com", notes="keep"
        )
        self.handle(make_message("https://example.com #new"))
        bookmark.refresh_from_db()
        self.assertEqual(Bookmark.objects.count(), 1)
        self.assertEqual(bookmark.notes, "keep")
        self.assertIn("new", bookmark.tag_names)
        self.assertIn("Already saved", self.sent[0][1])

    def test_existing_bookmark_only_adds_hashtags(self):
        bookmark = self.setup_bookmark(
            user=self.superuser, url="https://example.com", title="Old"
        )
        # Rules added after the bookmark was saved must not be applied
        self.superuser.profile.auto_tagging_rules = "example.com auto"
        self.superuser.profile.save()
        # Simulate a concurrent edit after the bot has read the bookmark
        stale = Bookmark.objects.get(id=bookmark.id)
        Bookmark.objects.filter(id=bookmark.id).update(title="New")
        with mock.patch.object(Bookmark, "query_existing") as query_existing:
            query_existing.return_value.first.return_value = stale
            self.handle(make_message("https://example.com #new"))
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.title, "New")
        self.assertEqual(bookmark.tag_names, ["new"])

    def test_rejects_non_web_links(self):
        for url in ["javascript:alert(1)", "javascript://%0Aalert(1)", "ftp://a.com"]:
            self.sent.clear()
            message = make_message(
                "click",
                [{"type": "text_link", "offset": 0, "length": 5, "url": url}],
            )
            self.handle(message)
            self.assertEqual(Bookmark.objects.count(), 0, url)
            self.assertIn("skipped", self.sent[0][1], url)

    @override_settings(LD_DISABLE_URL_VALIDATION=True)
    def test_rejects_non_web_links_without_url_validation(self):
        message = make_message(
            "click",
            [
                {
                    "type": "text_link",
                    "offset": 0,
                    "length": 5,
                    "url": "javascript://%0Aalert(1)",
                }
            ],
        )
        self.handle(message)
        self.assertEqual(Bookmark.objects.count(), 0)
        self.assertIn("Not a web link", self.sent[0][1])

    def test_rejects_invalid_links(self):
        self.handle(make_message("https://exa mple"))
        self.assertEqual(Bookmark.objects.count(), 0)

    def test_skips_oversized_hashtags(self):
        self.handle(make_message("https://example.com #" + "a" * 65 + " #ok"))
        self.assertEqual(Bookmark.objects.get().tag_names, ["ok"])

    def test_metadata_failure_still_saves(self):
        self.load_metadata.side_effect = Exception("boom")
        self.handle(make_message("https://example.com"))
        self.assertEqual(Bookmark.objects.get().title, "")

    def test_no_link(self):
        self.handle(make_message("hello"))
        self.assertEqual(Bookmark.objects.count(), 0)
        self.assertIn("No link found", self.sent[0][1])

    def test_help(self):
        self.handle(make_message("/start"))
        self.assertIn("Send me a link", self.sent[0][1])

    def test_api_redacts_token(self):
        bot = TelegramBot("SECRET123", "")
        with (
            mock.patch(
                "bookmarks.services.http_client.request",
                side_effect=Exception("failed https://api.telegram.org/botSECRET123/x"),
            ),
            self.assertRaises(telegram_bot.TelegramError) as ctx,
        ):
            bot.api("getMe")
        self.assertNotIn("SECRET123", str(ctx.exception))


class TelegramStartTestCase(TestCase):
    def tearDown(self):
        telegram_bot._thread = None

    @override_settings(LD_TELEGRAM_ENABLED=False)
    def test_does_not_start_when_disabled(self):
        with mock.patch("threading.Thread") as thread:
            telegram_bot.start()
            thread.assert_not_called()

    @override_settings(LD_TELEGRAM_ENABLED=True, LD_TELEGRAM_BOT_TOKEN="")
    def test_does_not_start_without_token(self):
        with mock.patch("threading.Thread") as thread:
            telegram_bot.start()
            thread.assert_not_called()

    @override_settings(
        LD_TELEGRAM_ENABLED=True,
        LD_TELEGRAM_BOT_TOKEN="t",
        LD_DISABLE_BACKGROUND_TASKS=True,
    )
    def test_does_not_start_when_background_tasks_disabled(self):
        with mock.patch("threading.Thread") as thread:
            telegram_bot.start()
            thread.assert_not_called()

    @override_settings(
        LD_TELEGRAM_ENABLED=True,
        LD_TELEGRAM_BOT_TOKEN="t",
        LD_TELEGRAM_ALLOW_FROM="1",
        LD_DISABLE_BACKGROUND_TASKS=False,
    )
    def test_starts_single_thread(self):
        with mock.patch("threading.Thread") as thread:
            thread.return_value.is_alive.return_value = True
            telegram_bot.start()
            telegram_bot.start()
            thread.assert_called_once()
            thread.return_value.start.assert_called_once()


class TelegramPollingTestCase(TestCase):
    def setUp(self):
        self.bot = TelegramBot("TOKEN", "111")
        self.sent = []
        self.bot.send_message = lambda chat_id, text, reply_to=None: self.sent.append(
            (chat_id, text)
        )

    def test_retries_initialization(self):
        stop_event = mock.Mock()
        stop_event.is_set.side_effect = [False, False, True]
        calls = []

        def api(method, **kwargs):
            calls.append(method)
            if method == "deleteWebhook" and calls.count("deleteWebhook") == 1:
                raise telegram_bot.TelegramError("network error")
            if method == "getMe":
                return {"username": "bot"}
            return []

        self.bot.api = api
        self.bot.run(stop_event)
        self.assertEqual(
            calls, ["getMe", "deleteWebhook", "getMe", "deleteWebhook", "getUpdates"]
        )
        stop_event.wait.assert_called_once_with(telegram_bot.MIN_RETRY_DELAY)

    def test_deletes_webhook_on_conflict(self):
        calls = []

        def api(method, **kwargs):
            calls.append(method)
            if method == "getUpdates":
                raise telegram_bot.TelegramError("conflict", error_code=409)

        self.bot.api = api
        with self.assertRaises(telegram_bot.TelegramError):
            self.bot.poll()
        self.assertEqual(calls, ["getUpdates", "deleteWebhook"])

    def test_replies_when_handling_fails(self):
        update = {"update_id": 5, "message": make_message("https://example.com")}
        self.bot.api = lambda method, **kwargs: [update]
        with mock.patch.object(self.bot, "handle_update", side_effect=Exception("db")):
            self.bot.poll()
        self.assertEqual(self.bot.offset, 6)
        self.assertEqual(self.sent, [(999, "Failed to save, please try again.")])
