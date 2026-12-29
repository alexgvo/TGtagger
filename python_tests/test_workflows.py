import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from telethon.tl.types import MessageEntityBold, MessageEntityHashtag

from tgtagger.archive import (
    ArchiveController,
    ArchiveEditRejectedError,
    ArchivePost,
    WebPreview,
    build_edit,
    parse_range,
)
from tgtagger.bot import Bot
from tgtagger.channel_posts import append_tags
from tgtagger.config import Settings
from tgtagger.content import LinkContent, UnsafeURL, extract_html, extract_urls, validate_public_url, youtube_video_id
from tgtagger.i18n import LANGUAGE
from tgtagger.statistics import counts, render_graph
from tgtagger.storage import Store
from tgtagger.telegram import PostTooLongError, Telegram

OWNER = 42
OTHER = 99
CHANNEL = -1001234567890


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.sent_options = []
        self.edits = []
        self.answers = []
        self.can_edit_value = True
        self.membership = "member"

    async def send(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        self.sent_options.append(kwargs)
        return {"message_id": 100}

    async def edit(self, chat_id, message_id, text, **kwargs):
        self.edits.append((chat_id, message_id, text, kwargs))

    async def delete(self, *_):
        pass

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))

    async def identity(self):
        return {"id": 123, "username": "TGtaggerBot"}

    async def can_edit(self, *_):
        return self.can_edit_value

    async def member(self, *_):
        return {"status": self.membership}


class FakeProvider:
    def __init__(self):
        self.calls = []
        self.candidates = ["AI", "unsupported"]
        self.on_generate = None

    async def generate_tags(self, text, links, allowed, *, max_selected=15):
        self.calls.append(text)
        if self.on_generate:
            self.on_generate()
        return self.candidates

    async def summarize(self, *_):
        return "Summary #unapproved"


class FakeContent:
    def __init__(self):
        self.links = []

    async def fetch(self, *_):
        return self.links


class FakeArchive:
    def __init__(self):
        self.calls = []

    async def handle(self, message):
        self.calls.append(message)


def private(text, user=OWNER, **kwargs):
    return {
        "message": {
            "chat": {"type": "private", "id": user},
            "from": {"id": user},
            "text": text,
            "message_id": 1,
            **kwargs,
        }
    }


def channel(text=None, **kwargs):
    return {
        "channel_post": {
            "chat": {"type": "channel", "id": CHANNEL, "title": "Channel"},
            "message_id": 1,
            **({"text": text} if text is not None else {}),
            **kwargs,
        }
    }


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(admin_id=OWNER)
        self.store = Store(":memory:", self.settings)
        self.addCleanup(self.store.close)
        self.telegram = FakeTelegram()
        self.provider = FakeProvider()
        self.content = FakeContent()
        self.bot = Bot(self.settings, self.store, self.telegram, self.provider, self.content, FakeArchive())
        self.store.register_user(OWNER)
        self.store.register_user(OTHER)
        self.store.register_channel(CHANNEL)
        self.store.connect_channel(OWNER, CHANNEL)
        self.store.replace_allowed_tags(["AI"])

    async def menu_click(self, data, user=OWNER, chat_type="private"):
        await self.bot.dispatch(
            {
                "callback_query": {
                    "id": "menu",
                    "from": {"id": user},
                    "message": {"chat": {"type": chat_type, "id": user}, "message_id": 100},
                    "data": data,
                }
            }
        )

    @staticmethod
    def actions(markup):
        return {button["callback_data"] for row in markup["inline_keyboard"] for button in row}

    async def test_russian_telegram_locale_selects_russian_welcome(self):
        update = private("/start", OTHER)
        update["message"]["from"]["language_code"] = "ru-RU"
        await self.bot.dispatch(update)
        self.assertIn("Выберите действие", self.telegram.sent[-1][1])

    async def test_language_selection_persists_and_overrides_telegram_locale(self):
        await self.menu_click("menu:language:ru", OTHER)
        update = private("/start", OTHER)
        update["message"]["from"]["language_code"] = "en"
        await self.bot.dispatch(update)
        self.assertIn("Выберите действие", self.telegram.sent[-1][1])

    async def test_russian_sponsor_gate_contains_russian_buttons(self):
        self.require_subscription()
        update = private("/start", OTHER)
        update["message"]["from"]["language_code"] = "ru"
        await self.bot.dispatch(update)
        rows = self.telegram.sent_options[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[1][0]["text"], "✅ Проверить подписку")

    async def test_language_can_be_changed_before_subscribing_without_unlocking(self):
        self.require_subscription()
        await self.menu_click("menu:language:ru", OTHER)
        self.assertIn("Подпишитесь", self.telegram.sent[-1][1])
        self.assertEqual(self.telegram.edits, [])

    async def test_unsupported_language_cannot_override_preference(self):
        await self.menu_click("menu:language:ru", OTHER)
        await self.menu_click("menu:language:fr", OTHER)
        self.assertEqual(self.store.user_language(OTHER), "ru")

    async def test_other_user_keeps_english_after_russian_selection(self):
        await self.menu_click("menu:language:ru", OTHER)
        await self.bot.dispatch(private("/start", OWNER))
        self.assertIn("Choose what you would like to do", self.telegram.sent[-1][1])

    async def test_channel_notification_uses_channel_owners_selected_language(self):
        self.store.set_language(OWNER, "ru")
        await self.bot.dispatch(channel("original post"))
        self.assertIn("Пост обновлён", self.telegram.sent[-1][1])

    async def test_language_scope_is_reset_after_dispatch(self):
        await self.menu_click("menu:language:ru", OTHER)
        self.assertEqual(LANGUAGE.get(), "en")

    async def test_owner_start_menu_has_owner_and_public_actions(self):
        await self.bot.dispatch(private("/start"))
        self.assertEqual(
            self.actions(self.telegram.sent_options[-1]["reply_markup"]),
            {"menu:channels", "menu:usage", "menu:summary", "menu:help", "menu:tags", "menu:archive", "menu:language"},
        )

    async def test_other_user_start_hides_owner_actions(self):
        await self.bot.dispatch(private("/start", OTHER))
        self.assertNotIn("menu:tags", self.actions(self.telegram.sent_options[-1]["reply_markup"]))

    async def test_channel_menu_is_guided(self):
        await self.menu_click("menu:channels")
        markup = self.telegram.edits[-1][3]["reply_markup"]
        self.assertIn("menu:connect", self.actions(markup))

    async def test_summary_menu_has_main_menu_navigation(self):
        await self.menu_click("menu:summary")
        self.assertIn("menu:home", self.actions(self.telegram.edits[-1][3]["reply_markup"]))

    async def test_owner_can_replace_tags_from_prompt(self):
        await self.menu_click("menu:tags_edit")
        await self.bot.dispatch(private("#Python #DevOps"))
        self.assertEqual(self.store.get_allowed_tags(), ["#Python", "#DevOps"])

    async def test_other_user_cannot_open_tag_edit(self):
        await self.menu_click("menu:tags_edit", OTHER)
        self.assertIsNone(self.bot.owner_prompt)

    async def test_group_callback_cannot_open_owner_prompt(self):
        await self.menu_click("menu:tags_edit", OWNER, "group")
        self.assertIsNone(self.bot.owner_prompt)

    async def test_forwarded_text_does_not_replace_tags(self):
        await self.menu_click("menu:tags_edit")
        await self.bot.dispatch(private("#Python", forward_origin={"type": "user"}))
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_main_menu_cancels_pending_tag_edit(self):
        await self.menu_click("menu:tags_edit")
        await self.menu_click("menu:home")
        await self.bot.dispatch(private("ordinary text"))
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_clear_requires_confirmation(self):
        await self.menu_click("menu:tags_clear")
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_confirmed_clear_removes_tags(self):
        await self.menu_click("menu:tags_clear")
        await self.menu_click("menu:confirm_clear")
        self.assertEqual(self.store.get_allowed_tags(), [])

    async def test_forged_confirm_clear_has_no_effect(self):
        await self.menu_click("menu:confirm_clear")
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_owner_archive_callback_requires_valid_private_owner(self):
        await self.menu_click("archive:apply:" + "a" * 16, OTHER)
        self.assertEqual(self.bot.archive.calls, [])

    async def test_owner_archive_apply_button_routes_exact_token(self):
        await self.menu_click("archive:apply:" + "a" * 16)
        self.assertEqual(self.bot.archive.calls[-1]["text"], "/archive apply " + "a" * 16)

    async def test_archive_menu_guides_range_without_raw_commands(self):
        self.bot.settings = replace(self.settings, archive_api_id=1, archive_api_hash="dummy")
        await self.menu_click("menu:archive")
        self.assertIn(f"menu:archive_channel:{CHANNEL}", self.actions(self.telegram.edits[-1][3]["reply_markup"]))
        await self.menu_click(f"menu:archive_channel:{CHANNEL}")
        await self.bot.dispatch(private("48 57"))
        self.assertEqual(self.bot.archive.calls[-1]["text"], f"/archive preview {CHANNEL} 48 57")

    async def test_bare_range_after_leaving_the_menu_goes_to_archive_not_ai(self):
        self.bot.settings = replace(self.settings, archive_api_id=1, archive_api_hash="dummy")
        await self.bot.dispatch(private("30 39"))
        self.assertEqual(
            (self.provider.calls, self.bot.archive.calls[-1]["text"]), ([], f"/archive preview {CHANNEL} 30 39")
        )

    async def test_archive_menu_accepts_longer_range(self):
        self.bot.settings = replace(self.settings, archive_api_id=1, archive_api_hash="dummy")
        await self.menu_click(f"menu:archive_channel:{CHANNEL}")
        await self.bot.dispatch(private("48 58"))
        self.assertEqual(self.bot.archive.calls[-1]["text"], f"/archive preview {CHANNEL} 48 58")

    async def test_owner_set_tags(self):
        await self.bot.dispatch(private("/tags set #Python #DevOps"))
        self.assertEqual(self.store.get_allowed_tags(), ["#Python", "#DevOps"])

    async def test_addressed_owner_tag_command(self):
        await self.bot.dispatch(private("/tags@TGtaggerBot set #Python"))
        self.assertEqual(self.store.get_allowed_tags(), ["#Python"])

    async def test_other_bot_address_does_not_mutate(self):
        await self.bot.dispatch(private("/tags@DifferentBot clear"))
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_obsolete_callback_no_mutation(self):
        await self.bot.dispatch(
            {
                "callback_query": {
                    "id": "1",
                    "from": {"id": OWNER},
                    "message": {"chat": {"type": "private", "id": OWNER}, "message_id": 1},
                    "data": f"/signature {CHANNEL}",
                }
            }
        )
        self.assertEqual(self.telegram.edits, [])

    async def test_duplicate_delivery_cannot_call_provider_twice(self):
        await self.bot.dispatch(channel("original"))
        await self.bot.dispatch(channel("original"))
        self.assertEqual(len(self.provider.calls), 1)

    async def test_quota_prevents_provider_call(self):
        self.store.disconnect_channel(OWNER, CHANNEL)
        self.store.connect_channel(OTHER, CHANNEL)
        for index in range(100, 100 + self.settings.daily_rate_limit):
            self.store.reserve_channel(CHANNEL, index)
        await self.bot.dispatch(channel("text"))
        self.assertEqual(self.provider.calls, [])

    async def test_admin_can_exceed_daily_quota(self):
        self.store.settings = replace(self.settings, daily_rate_limit=1)
        self.store.reserve_user(OWNER, 10)
        self.store.reserve_channel(CHANNEL, 10)

        next_private = self.store.reserve_user(OWNER, 11)
        next_channel = self.store.reserve_channel(CHANNEL, 11)
        next_archive = self.store.reserve_archive(CHANNEL, OWNER, 12)
        accepted = (next_private is not None, next_channel is not None, next_archive)

        self.assertEqual(accepted, (True, True, True))

    async def test_admin_can_use_more_than_configured_tag_count(self):
        relevant_tags = [
            "#Python",
            "#Software",
            "#Testing",
            "#Automation",
            "#Quality",
            "#Engineering",
            "#Development",
            "#Architecture",
            "#Backend",
            "#Frontend",
            "#DevOps",
            "#Security",
            "#Data",
            "#Cloud",
            "#Performance",
            "#AI",
        ]
        self.store.replace_allowed_tags(relevant_tags)
        self.provider.candidates = relevant_tags
        original_post = "Software engineering and the tools we use"
        expected_post = original_post + "\n\n" + " ".join(relevant_tags)

        await self.bot.dispatch(channel(original_post))
        edited_post = self.telegram.edits[0][2]

        self.assertEqual(edited_post, expected_post)

    async def test_admin_can_connect_more_than_configured_channels(self):
        second_channel = CHANNEL - 1
        self.store.register_channel(second_channel, "Engineering news")

        connected = self.store.connect_channel(OWNER, second_channel)

        self.assertTrue(connected)

    async def test_no_summary_is_requested_when_channel_post_already_has_the_tag(self):
        self.store.toggle_summary(OWNER, CHANNEL)
        self.content.links = [LinkContent("a" * 100, True, "article")]
        self.provider.summarize = AsyncMock()
        await self.bot.dispatch(channel("original #AI"))
        self.provider.summarize.assert_not_awaited()

    async def test_nonowner_cannot_set_tags(self):
        await self.bot.dispatch(private("/tags clear", OTHER))
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_forwarded_command_cannot_set_tags(self):
        await self.bot.dispatch(private("/tags clear", forward_origin={"type": "user"}))
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_channel_tag_command_cannot_set_tags(self):
        await self.bot.dispatch(channel("/tags clear"))
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_empty_allowlist_avoids_provider(self):
        self.store.replace_allowed_tags([])
        await self.bot.dispatch(private("text"))
        self.assertEqual(self.provider.calls, [])

    async def test_private_flow_filters_provider(self):
        await self.bot.dispatch(private("text"))
        self.assertTrue(self.telegram.sent[-1][1].startswith("#AI\n"))

    async def test_private_summary_never_creates_tag(self):
        self.content.links = [LinkContent("a" * 100, True, "article")]
        await self.bot.dispatch(private("text"))
        self.assertNotIn("#unapproved", self.telegram.sent[-1][1])

    async def test_channel_flow_updates_existing_post_only(self):
        original_post = "AI engineering and software quality. " * 108 + "#manual"
        await self.bot.dispatch(channel(original_post))
        expected_post = original_post + "\n\n#AI"
        self.assertEqual(self.telegram.edits[0][:3], (CHANNEL, 1, expected_post))

    async def test_channel_caption(self):
        await self.bot.dispatch(channel(caption="original"))
        self.assertTrue(self.telegram.edits[0][3]["caption"])

    async def test_channel_entity_and_keyboard_preserved(self):
        entities = [{"type": "bold", "offset": 0, "length": 8}]
        markup = {"inline_keyboard": [[{"text": "link", "url": "https://example.com"}]]}
        await self.bot.dispatch(channel("original", entities=entities, reply_markup=markup))
        kwargs = self.telegram.edits[0][3]
        self.assertEqual((kwargs["entities"][0], kwargs["reply_markup"]), (entities[0], markup))

    async def test_channel_length_rejection_returns_error_code_without_retrying(self):
        original_caption = "AI engineering and software quality. " * 30
        edit_requests = []
        notifications = []

        def transport(request):
            payload = json.loads(request.content)
            method = request.url.path.rsplit("/", 1)[-1]
            if method == "editMessageCaption":
                edit_requests.append(payload["caption"])
                return httpx.Response(
                    400,
                    json={"ok": False, "error_code": 400, "description": "Bad Request: message caption is too long"},
                )
            if method == "sendMessage":
                notifications.append(payload["text"])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 100}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            self.bot.telegram = Telegram(self.settings, client)
            await self.bot.dispatch(channel(caption=original_caption))

        self.assertEqual(edit_requests, [original_caption + "\n\n#AI"])
        self.assertIn("POST_TOO_LONG", notifications[-1])

    async def test_channel_length_rejection_uses_the_editor_account(self):
        self.telegram.edit = AsyncMock(side_effect=PostTooLongError())
        self.bot.editor = AsyncMock()
        await self.bot.dispatch(channel(caption="original"))
        self.bot.editor.append.assert_awaited_once_with(CHANNEL, 1, "original", ["#AI"])
        self.assertIn("Post edited", self.telegram.sent[-1][1])

    async def test_channel_manual_case_duplicate(self):
        await self.bot.dispatch(channel("original #ai"))
        self.assertEqual(self.telegram.edits, [])

    async def test_channel_rechecks_allowlist_before_edit(self):
        self.provider.on_generate = lambda: self.store.replace_allowed_tags(["Python"])
        await self.bot.dispatch(channel("original"))
        self.assertEqual(self.telegram.edits, [])

    async def test_no_channel_edit_after_disconnect(self):
        self.provider.on_generate = lambda: self.store.disconnect_channel(OWNER, CHANNEL)
        await self.bot.dispatch(channel("original"))
        self.assertEqual(self.telegram.edits, [])

    async def test_link_only_unavailable_refunds(self):
        await self.bot.dispatch(private("https://example.com"))
        self.assertEqual(self.store.usage(OWNER), 0)

    async def test_provider_failure_consumes_usage(self):
        self.provider.candidates = None
        await self.bot.dispatch(private("text"))
        self.assertEqual(self.store.usage(OWNER), 1)

    def require_subscription(self):
        self.bot.settings = replace(
            self.settings,
            sponsor_enabled=True,
            sponsor_channel_id="@sponsor",
            sponsor_channel_link="https://t.me/sponsor",
        )
        self.telegram.membership = "left"

    async def test_subscription_gate_has_subscribe_and_check_buttons(self):
        self.require_subscription()
        await self.bot.dispatch(private("/start"))
        rows = self.telegram.sent_options[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(
            (rows[0][0]["url"], rows[1][0]["callback_data"]), ("https://t.me/sponsor", "menu:sponsor_check")
        )

    async def test_subscription_check_unlocks_main_menu_after_joining(self):
        self.require_subscription()
        self.telegram.membership = "member"
        await self.menu_click("menu:sponsor_check")
        self.assertIn("menu:channels", self.actions(self.telegram.edits[-1][3]["reply_markup"]))

    async def test_unsubscribed_user_cannot_use_menu_callback(self):
        self.require_subscription()
        await self.menu_click("menu:channels")
        self.assertEqual(self.telegram.edits, [])

    async def test_unsubscribed_owner_cannot_apply_archive(self):
        self.require_subscription()
        await self.menu_click("archive:apply:" + "a" * 16)
        self.assertEqual(self.bot.archive.calls, [])

    async def test_unsubscribed_owner_cannot_use_raw_archive_command(self):
        self.require_subscription()
        await self.bot.dispatch(private(f"/archive preview {CHANNEL} 48 57"))
        self.assertEqual(self.bot.archive.calls, [])

    async def test_unsubscribed_owner_cannot_clear_tags_using_raw_command(self):
        self.require_subscription()
        await self.bot.dispatch(private("/tags clear"))
        self.assertEqual(self.store.get_allowed_tags(), ["#AI"])

    async def test_unsubscribed_user_cannot_toggle_summary_using_old_callback(self):
        self.require_subscription()
        old = self.store.user(OWNER)["summary_feature"]
        await self.menu_click(f"/summary {OWNER}")
        self.assertEqual(self.store.user(OWNER)["summary_feature"], old)

    async def test_unsubscribed_channel_owner_cannot_call_ai(self):
        self.require_subscription()
        await self.bot.dispatch(channel("original post"))
        self.assertEqual(self.provider.calls, [])

    async def test_sponsor_blocks_provider(self):
        self.bot.settings = replace(
            self.settings,
            sponsor_enabled=True,
            sponsor_channel_id="@sponsor",
            sponsor_channel_link="https://t.me/sponsor",
        )
        self.telegram.membership = "left"
        await self.bot.dispatch(private("text"))
        self.assertEqual(self.provider.calls, [])

    async def test_unauthorized_summary_callback(self):
        await self.bot.dispatch(
            {
                "callback_query": {
                    "id": "1",
                    "from": {"id": OTHER},
                    "message": {"chat": {"type": "private", "id": OTHER}, "message_id": 1},
                    "data": f"/summary {CHANNEL}",
                }
            }
        )
        self.assertFalse(self.store.channel(CHANNEL)["summary_feature"])

    async def test_summary_callback_updates_own_channel(self):
        await self.bot.dispatch(
            {
                "callback_query": {
                    "id": "1",
                    "from": {"id": OWNER},
                    "message": {"chat": {"type": "private", "id": OWNER}, "message_id": 1},
                    "data": f"/summary {CHANNEL}",
                }
            }
        )
        self.assertTrue(self.store.channel(CHANNEL)["summary_feature"])

    async def test_forged_connect_is_ignored(self):
        self.store.disconnect_channel(OWNER, CHANNEL)
        self.telegram.can_edit_value = False
        await self.bot.dispatch(channel("/connect", **{"from": {"id": OTHER}}))
        self.assertIsNone(self.store.channel_owner(CHANNEL))

    async def test_valid_connect(self):
        self.store.disconnect_channel(OWNER, CHANNEL)
        await self.bot.dispatch(channel("/connect", **{"from": {"id": OWNER}}))
        self.assertEqual(self.store.channel_owner(CHANNEL), OWNER)

    async def test_nonowner_broadcast_denied(self):
        await self.bot.dispatch(private("/broadcast Hello", OTHER))
        self.assertFalse(any(chat == OWNER for chat, text in self.telegram.sent))


class ContentTests(unittest.TestCase):
    def test_extract_html_fallback(self):
        result = extract_html("<html><script>hidden</script><main>Useful content</main></html>", 1000)
        self.assertEqual(result.content, "Useful content")

    def test_extract_html_readable(self):
        article = (
            "<article><h1>Title</h1>"
            + "<p>This is a complete sentence for readability extraction. " * 30
            + "</article>"
        )
        self.assertTrue(extract_html(article, 3000).summarizable)

    def test_content_length_bound(self):
        self.assertEqual(len(extract_html("<main>" + "x" * 300 + "</main>", 10).content), 10)

    def test_utf16_link_entity(self):
        self.assertEqual(
            extract_urls("😀 https://example.com", [{"type": "url", "offset": 3, "length": 19}], 2),
            ["https://example.com"],
        )

    def test_public_url_rejects_local(self):
        with self.assertRaises(UnsafeURL):
            validate_public_url("http://127.0.0.1/")

    def test_public_url_rejects_credentials(self):
        with self.assertRaises(UnsafeURL):
            validate_public_url("https://someone:password@example.com/")

    def test_youtube_id(self):
        self.assertEqual(youtube_video_id("https://youtu.be/dQw4w9WgXcQ"), "dQw4w9WgXcQ")

    def test_fake_youtube_host(self):
        self.assertIsNone(youtube_video_id("https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ"))

    def test_append_tags_utf16_offsets(self):
        result = append_tags(
            {"text": "😀 hi", "entities": [{"type": "bold", "offset": 3, "length": 2}]}, ["AI"], ["#AI"], 5
        )
        self.assertEqual(result["entities"][-1], {"type": "hashtag", "offset": 7, "length": 3})


def archive_posts(message_ids):
    return [ArchivePost(CHANNEL, message_id, "AI engineering news", "text", ()) for message_id in message_ids]


class FakeReader:
    def __init__(self):
        self.post = ArchivePost(CHANNEL, 1, "😀 original", "text", (MessageEntityBold(3, 8),))
        self.edits = []
        self.read_count = 0

    async def authorize(self, *_):
        return self.can_edit()

    async def read_posts(self, *_):
        self.read_count += 1
        return [self.post]

    async def edit_post(self, channel_id, message_id, edit):
        self.edits.append(edit)


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(admin_id=OWNER, archive_api_id=1, archive_api_hash="dummy")
        self.store = Store(":memory:", self.settings)
        self.addCleanup(self.store.close)
        self.store.register_user(OWNER)
        self.store.register_channel(CHANNEL)
        self.store.connect_channel(OWNER, CHANNEL)
        self.store.replace_allowed_tags(["AI"])
        self.telegram = FakeTelegram()
        self.provider = FakeProvider()
        self.reader = FakeReader()
        self.reader.can_edit = lambda: self.telegram.can_edit_value
        self.now = 0

        async def pause(_):
            pass

        self.controller = ArchiveController(
            self.settings, self.store, self.telegram, self.provider, self.reader, clock=lambda: self.now, pause=pause
        )

    async def preview(self):
        await self.controller.handle(private(f"/archive preview {CHANNEL} 1 1")["message"])

    async def apply(self):
        token = self.controller.plan.token
        await self.controller.handle(private(f"/archive apply {token}")["message"])

    async def test_admin_can_preview_twice_without_cooldown(self):
        original_post = self.reader.post.text
        await self.preview()
        await self.preview()

        self.assertEqual(self.provider.calls, [original_post, original_post])

    async def test_admin_can_preview_more_than_ten_posts(self):
        message_ids = list(range(1, 13))
        self.reader.read_posts = AsyncMock(return_value=archive_posts(message_ids))

        await self.controller.handle(private(f"/archive preview {CHANNEL} 1 12")["message"])
        planned_ids = [entry.message_id for entry in self.controller.plan.entries]

        self.assertEqual(planned_ids, message_ids)

    async def test_preview_not_editing(self):
        await self.preview()
        self.assertEqual(self.reader.edits, [])

    async def test_archive_preview_contains_exact_confirmation_buttons(self):
        await self.preview()
        token = self.controller.plan.token
        keyboard = self.telegram.sent_options[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(
            [button["callback_data"] for button in keyboard[0]], [f"archive:apply:{token}", f"archive:cancel:{token}"]
        )

    async def test_russian_archive_preview_keeps_exact_token_and_translates_buttons(self):
        locale = LANGUAGE.set("ru")
        try:
            await self.preview()
        finally:
            LANGUAGE.reset(locale)
        buttons = self.telegram.sent_options[-1]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(
            buttons[0], {"text": "✅ Применить теги", "callback_data": f"archive:apply:{self.controller.plan.token}"}
        )

    async def test_archive_continues_after_telegram_length_rejection(self):
        first_post = self.reader.post
        next_post = ArchivePost(CHANNEL, 2, "AI engineering news", "text", ())
        self.reader.read_posts = AsyncMock(side_effect=[[first_post, next_post], [first_post], [next_post]])
        outcomes = []

        async def edit_post(channel_id, message_id, edit):
            if message_id == first_post.message_id:
                outcomes.append((message_id, False))
                raise PostTooLongError()
            outcomes.append((message_id, True))

        self.reader.edit_post = edit_post
        await self.controller.handle(private(f"/archive preview {CHANNEL} 1 2")["message"])
        await self.apply()

        self.assertEqual(outcomes, [(1, False), (2, True)])

    async def test_rejected_edit_is_retried_once_and_does_not_block_later_posts(self):
        first_post = self.reader.post
        next_post = ArchivePost(CHANNEL, 2, "AI engineering news", "text", ())
        self.reader.read_posts = AsyncMock(side_effect=[[first_post, next_post], [first_post], [next_post]])
        rejected = ArchiveEditRejectedError("BadRequestError: WEBPAGE_NOT_FOUND")
        self.reader.edit_post = AsyncMock(side_effect=[rejected, rejected, None])
        await self.controller.handle(private(f"/archive preview {CHANNEL} 1 2")["message"])
        await self.apply()

        self.assertEqual([call.args[1] for call in self.reader.edit_post.await_args_list], [1, 1, 2])
        self.assertIn("WEBPAGE_NOT_FOUND", self.telegram.sent[-1][1])

    async def test_archive_length_rejection_uses_the_editor_account(self):
        self.reader.edit_post = AsyncMock(side_effect=PostTooLongError())
        self.controller.editor = AsyncMock()
        await self.preview()
        await self.apply()
        self.controller.editor.append.assert_awaited_once_with(CHANNEL, 1, self.reader.post.text, ["#AI"])
        self.assertIn("Updated: 1.", self.telegram.sent[-1][1])

    async def test_apply_preserves_native_entity(self):
        await self.preview()
        await self.apply()
        self.assertEqual(self.reader.edits[0].entities[0], MessageEntityBold(3, 8))

    async def test_apply_adds_native_utf16_tag(self):
        await self.preview()
        await self.apply()
        self.assertEqual(self.reader.edits[0].entities[1], MessageEntityHashtag(13, 3))

    async def test_no_edit_if_post_changed(self):
        await self.preview()
        self.reader.post = replace(self.reader.post, text="changed")
        await self.apply()
        self.assertEqual(self.reader.edits, [])

    async def test_no_edit_if_allowlist_changed(self):
        await self.preview()
        self.store.replace_allowed_tags(["Python"])
        await self.apply()
        self.assertEqual(self.reader.edits, [])

    async def test_no_edit_if_permissions_change(self):
        await self.preview()
        self.telegram.can_edit_value = False
        await self.apply()
        self.assertEqual(self.reader.edits, [])

    async def test_expired_preview(self):
        await self.preview()
        self.now = 601
        await self.apply()
        self.assertEqual(self.reader.edits, [])

    async def test_cancelled_preview(self):
        await self.preview()
        token = self.controller.plan.token
        await self.controller.handle(private(f"/archive cancel {token}")["message"])
        await self.controller.handle(private(f"/archive apply {token}")["message"])
        self.assertEqual(self.reader.edits, [])

    async def test_nonowner_no_read(self):
        await self.controller.handle(private(f"/archive preview {CHANNEL} 1 1", OTHER)["message"])
        self.assertEqual(self.reader.read_count, 0)

    async def test_preview_changed_webpage_settings_invalidates_apply(self):
        webpage = WebPreview("https://example.test/article", 10, 20, True, False, True, True)
        self.reader.post = replace(self.reader.post, kind="webpage", preview=webpage)
        await self.preview()
        self.reader.post = replace(self.reader.post, preview=replace(webpage, force_large=False))
        await self.apply()
        self.assertEqual(self.reader.edits, [])

    async def test_long_archive_caption_is_sent_to_telegram_without_truncation(self):
        caption = "AI engineering and software quality. " * 30
        self.reader.post = ArchivePost(CHANNEL, 1, caption, "caption", ())
        await self.preview()
        await self.apply()
        self.assertEqual(self.reader.edits[0].text, caption + "\n\n#AI")

    async def test_all_tags_already_present_does_not_call_ai(self):
        self.reader.post = ArchivePost(CHANNEL, 1, "already #AI", "text", ())
        await self.preview()
        self.assertEqual(self.provider.calls, [])

    async def test_preview_shows_per_id_skip_reasons(self):
        self.reader.read_posts = AsyncMock(
            return_value=[
                ArchivePost(CHANNEL, 2, "AI engineering and software quality. " * 30, "caption", ()),
                ArchivePost(CHANNEL, 3, "", "text", ()),
                ArchivePost(CHANNEL, 4, "unsupported", "unsupported", ()),
                ArchivePost(CHANNEL, 5, "already #AI", "text", ()),
                ArchivePost(CHANNEL, 6, "ordinary", "text", ()),
            ]
        )
        self.provider.candidates = None
        await self.controller.handle(private(f"/archive preview {CHANNEL} 1 6")["message"])
        report = self.telegram.sent[-1][1]
        for message_id, reason in (
            (1, "Missing"),
            (2, "AI provider failed"),
            (3, "No text"),
            (4, "Unsupported"),
            (5, "All allowed"),
            (6, "AI provider failed"),
        ):
            with self.subTest(message_id=message_id):
                self.assertIn(f"#{message_id}: {reason}", report)

    async def test_repeated_provider_failures_pause_at_first_failure(self):
        self.reader.read_posts = AsyncMock(side_effect=lambda _, ids: archive_posts(ids))
        self.provider.candidates = None
        await self.controller.handle(private(f"/archive preview {CHANNEL} 5 20")["message"])
        button = self.telegram.sent_options[-1]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual((len(self.provider.calls), button["callback_data"]), (3, f"archive:next:{CHANNEL}:5:20"))

    async def test_successful_empty_answers_reset_the_failure_streak(self):
        self.reader.read_posts = AsyncMock(side_effect=lambda _, ids: archive_posts(ids))
        self.provider.generate_tags = AsyncMock(side_effect=[None, [], None, [], None, []])
        await self.controller.handle(private(f"/archive preview {CHANNEL} 1 6")["message"])
        self.assertEqual(self.provider.generate_tags.await_count, 6)

    async def test_no_new_relevant_candidates_reported(self):
        self.store.replace_allowed_tags(["AI", "Python"])
        self.reader.post = ArchivePost(CHANNEL, 1, "already #AI", "text", ())
        await self.preview()
        self.assertIn("#1: No relevant new tags", self.telegram.sent[-1][1])

    async def test_archive_quota_not_double_charged(self):
        await self.preview()
        await self.apply()
        self.assertEqual(self.store.usage(CHANNEL, channel=True), 1)

    def test_range_rejects_invalid_telegram_message_id(self):
        self.assertIsNone(parse_range(["preview", str(CHANNEL), "1", "2147483648"]))

    def test_caption_supported(self):
        post = ArchivePost(CHANNEL, 1, "caption", "caption", ())
        self.assertEqual(build_edit(post, ["AI"], ["AI"], 5).text, "caption\n\n#AI")


class StatisticsTests(unittest.TestCase):
    def test_actual_png_graph(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stats.png"
            render_graph({"registered_users": 2}, path)
            self.assertTrue(path.read_bytes().startswith(b"\x89PNG"))

    def test_counts_existing_db(self):
        with Store(":memory:") as store:
            store.register_user(OWNER)
            store.reserve_user(OWNER, 1)
            now = datetime.now(UTC)
            self.assertEqual(counts(store, now - timedelta(days=1), now + timedelta(days=1))["chat_requests"], 1)


class PollTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_dispatch_advances_offset_after_update(self):
        import asyncio

        from tgtagger.__main__ import poll

        offsets = []
        seen = []

        class FakePolling:
            async def updates(self, offset):
                offsets.append(offset)
                if offset is not None:
                    raise asyncio.CancelledError
                return [{"update_id": 8, "message": {"text": "fixture"}}]

        class FakeBot:
            async def dispatch(self, update):
                seen.append(update["update_id"])

        with self.assertRaises(asyncio.CancelledError):
            await poll(FakePolling(), FakeBot())
        self.assertEqual((offsets, seen), ([None, 9], [8]))


class StatsCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_stats_callback_date_range(self):
        from unittest.mock import AsyncMock

        from tgtagger.statistics import Statistics

        with Store(":memory:") as store:
            stats = Statistics(store, FakeTelegram())
            stats.show = AsyncMock()
            await stats.callback(OWNER, "/stats monthly 2026-02-01T00:00:00.000Z 2026-02-28T23:59:59.999Z")
            stats.show.assert_awaited_once_with(
                OWNER, "monthly", datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)
            )

    def test_calendar_month_boundary(self):
        from tgtagger.statistics import next_period

        self.assertEqual(next_period("monthly", datetime(2026, 2, 1, tzinfo=UTC)), datetime(2026, 3, 1, tzinfo=UTC))

    def test_active_users_include_channel_activity(self):
        with Store(":memory:") as store:
            store.register_user(OWNER)
            store.register_channel(CHANNEL)
            store.connect_channel(OWNER, CHANNEL)
            store.reserve_channel(CHANNEL, 1)
            now = datetime.now(UTC)
            self.assertEqual(counts(store, now - timedelta(days=1), now + timedelta(days=1))["active_users"], 1)
