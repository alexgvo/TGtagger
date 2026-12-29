import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

from telethon.errors import rpc_message_to_error
from telethon.tl.functions.channels import GetChannelsRequest, GetMessagesRequest, GetParticipantRequest
from telethon.tl.functions.messages import EditMessageRequest
from telethon.tl.types import (
    Channel,
    ChannelParticipantAdmin,
    ChannelParticipantCreator,
    ChatAdminRights,
    InlineButtonTypeUrl,
    InputMediaWebPage,
    InputPeerSelf,
    KeyboardInlineButton,
    KeyboardInlineButtonRow,
    Message,
    MessageEntityBold,
    MessageEntityHashtag,
    MessageEntityUrl,
    MessageMediaWebPage,
    PeerChannel,
    ReplyInlineMarkup,
    RpcError,
    WebPage,
    WebPageEmpty,
)

from tgtagger.archive import (
    MTProtoArchive,
    build_edit,
    can_tag,
    entity_changes,
    error_name,
    precheck,
    valid_preview_url,
)
from tgtagger.config import Settings
from tgtagger.storage import Store

CHANNEL = -1001234567890
RAW_CHANNEL = 1234567890
OWNER = 42
BOT = 123


class FakeMTProto:
    def __init__(self):
        self.requests = []
        self.permissions = True
        self.reflect_edit = True
        self.raw_messages = [
            Message(
                id=1,
                peer_id=PeerChannel(RAW_CHANNEL),
                post=True,
                message="original",
                entities=[MessageEntityBold(0, 8)],
            )
        ]

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, GetChannelsRequest):
            return SimpleNamespace(
                chats=[
                    Channel(
                        id=RAW_CHANNEL,
                        title="channel",
                        photo=None,
                        date=datetime.now(UTC),
                        broadcast=True,
                        access_hash=777,
                    )
                ]
            )
        if isinstance(request, GetParticipantRequest):
            if isinstance(request.participant, InputPeerSelf):
                participant = ChannelParticipantAdmin(
                    BOT, OWNER, datetime.now(UTC), ChatAdminRights(edit_messages=self.permissions)
                )
            else:
                participant = ChannelParticipantCreator(OWNER, ChatAdminRights(edit_messages=True))
            return SimpleNamespace(participant=participant)
        if isinstance(request, GetMessagesRequest):
            return SimpleNamespace(messages=self.raw_messages)
        if isinstance(request, EditMessageRequest):
            if self.reflect_edit:
                target = next(message for message in self.raw_messages if message.id == request.id)
                target.message = request.message
                target.entities = request.entities
                target.reply_markup = request.reply_markup
                target.invert_media = request.invert_media
                if isinstance(request.media, InputMediaWebPage):
                    target.media.force_large_media = request.media.force_large_media
                    target.media.force_small_media = request.media.force_small_media
                    target.media.webpage.url = request.media.url
            return SimpleNamespace()
        raise AssertionError("Unexpected RPC")


class ArchiveTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(admin_id=OWNER, telegram_token="123:dummy", archive_api_id=1, archive_api_hash="dummy")
        self.store = Store(":memory:", self.settings)
        self.addCleanup(self.store.close)
        self.store.register_user(OWNER)
        self.store.register_channel(CHANNEL)
        self.store.connect_channel(OWNER, CHANNEL)
        self.adapter = MTProtoArchive(self.settings, self.store)
        self.client = FakeMTProto()
        self.adapter.client = self.client

    async def test_read_requires_verified_access(self):
        with self.assertRaises(RuntimeError):
            await self.adapter.read_posts(CHANNEL, [1])

    async def test_deprived_bot_permission(self):
        self.client.permissions = False
        self.assertFalse(await self.adapter.authorize(CHANNEL, OWNER))

    async def test_raw_known_id_read(self):
        await self.adapter.authorize(CHANNEL, OWNER)
        await self.adapter.read_posts(CHANNEL, [1, 2])
        read = self.client.requests[-1]
        self.assertEqual(([message.id for message in read.id], read.channel.access_hash), ([1, 2], 777))

    async def test_foreign_channel_response_skipped(self):
        self.client.raw_messages = [Message(id=1, peer_id=PeerChannel(RAW_CHANNEL + 1), post=True, message="foreign")]
        await self.adapter.authorize(CHANNEL, OWNER)
        self.assertEqual(await self.adapter.read_posts(CHANNEL, [1]), [])

    async def test_default_preview_stub_is_tagged_and_left_for_telegram_to_rebuild(self):
        for url in (None, "https://example.test/article"):
            with self.subTest(url=url):
                self.set_web_preview()
                self.client.raw_messages[0].media = MessageMediaWebPage(WebPageEmpty(1, url))
                await self.adapter.authorize(CHANNEL, OWNER)
                post = (await self.adapter.read_posts(CHANNEL, [1]))[0]
                await self.adapter.edit_post(CHANNEL, 1, build_edit(post, ["AI"], ["AI"], 5))
                request = [item for item in self.client.requests if isinstance(item, EditMessageRequest)][-1]
                self.assertEqual((request.message, request.media, request.no_webpage), ("original\n\n#AI", None, False))

    async def test_customized_preview_stub_without_url_is_skipped(self):
        self.set_web_preview()
        self.client.raw_messages[0].media = MessageMediaWebPage(WebPageEmpty(1), force_large_media=True)
        await self.adapter.authorize(CHANNEL, OWNER)
        post = (await self.adapter.read_posts(CHANNEL, [1]))[0]
        self.assertIn("(MessageMediaWebPage WebPageEmpty)", precheck(post, ["AI"]))

    def set_web_preview(self, url="https://example.test/article", large=True, small=False):
        markup = ReplyInlineMarkup([KeyboardInlineButtonRow([KeyboardInlineButton("Open", InlineButtonTypeUrl(url))])])
        self.client.raw_messages = [
            Message(
                id=1,
                peer_id=PeerChannel(RAW_CHANNEL),
                post=True,
                message="original",
                media=MessageMediaWebPage(
                    WebPage(10, url, "example.test", 20),
                    force_large_media=large,
                    force_small_media=small,
                    manual=True,
                    safe=True,
                ),
                entities=[MessageEntityBold(0, 8)],
                reply_markup=markup,
                invert_media=True,
            )
        ]

    async def test_explicit_native_webpage_edit_preserves_url_options_entities_and_buttons(self):
        self.set_web_preview()
        await self.adapter.authorize(CHANNEL, OWNER)
        post = (await self.adapter.read_posts(CHANNEL, [1]))[0]
        edit = build_edit(post, ["AI"], ["AI"], 5)
        await self.adapter.edit_post(CHANNEL, 1, edit)
        request = next(request for request in self.client.requests if isinstance(request, EditMessageRequest))
        self.assertEqual(
            (
                request.media,
                request.no_webpage,
                request.invert_media,
                request.message,
                request.entities[0],
                request.reply_markup,
            ),
            (
                InputMediaWebPage(
                    "https://example.test/article", force_large_media=True, force_small_media=False, optional=False
                ),
                False,
                True,
                "original\n\n#AI",
                MessageEntityBold(0, 8),
                post.reply_markup,
            ),
        )

    async def test_small_preview_size_is_preserved(self):
        self.set_web_preview(large=False, small=True)
        await self.adapter.authorize(CHANNEL, OWNER)
        post = (await self.adapter.read_posts(CHANNEL, [1]))[0]
        edit = build_edit(post, ["AI"], ["AI"], 5)
        await self.adapter.edit_post(CHANNEL, 1, edit)
        request = next(request for request in self.client.requests if isinstance(request, EditMessageRequest))
        self.assertTrue(request.media.force_small_media)

    async def test_unverified_webpage_edit_fails_closed(self):
        self.set_web_preview()
        await self.adapter.authorize(CHANNEL, OWNER)
        post = (await self.adapter.read_posts(CHANNEL, [1]))[0]
        self.client.reflect_edit = False
        with self.assertRaisesRegex(RuntimeError, "could not be verified: text, entities"):
            await self.adapter.edit_post(CHANNEL, 1, build_edit(post, ["AI"], ["AI"], 5))

    async def test_conflicting_preview_size_flags_unsupported(self):
        self.set_web_preview(large=True, small=True)
        await self.adapter.authorize(CHANNEL, OWNER)
        post = (await self.adapter.read_posts(CHANNEL, [1]))[0]
        self.assertFalse(can_tag(post))

    def test_strict_preview_url_validation(self):
        for url in (
            "javascript:alert(1)",
            "https://",
            "https://a@b.test/",
            "http://bad%40host.test/",
            "https://example.test:99999",
            "https://example.test/\npath",
            "https://a..test/",
            "https://example.test\\@evil.test/",
            "//example.test",
        ):
            with self.subTest(url=url):
                self.assertFalse(valid_preview_url(url))

    async def test_protected_album_stays_unsupported(self):
        self.set_web_preview()
        self.client.raw_messages[0].grouped_id = 123
        await self.adapter.authorize(CHANNEL, OWNER)
        post = (await self.adapter.read_posts(CHANNEL, [1]))[0]
        self.assertFalse(can_tag(post))

    async def test_native_edit_only_message_and_entities(self):
        await self.adapter.authorize(CHANNEL, OWNER)
        posts = await self.adapter.read_posts(CHANNEL, [1])
        edit = build_edit(posts[0], ["AI"], ["AI"], 5)
        await self.adapter.edit_post(CHANNEL, 1, edit)
        request = self.client.requests[-1]
        self.assertEqual(
            (request.id, request.message, request.entities[0], request.media),
            (1, "original\n\n#AI", MessageEntityBold(0, 8), None),
        )


class EntityVerificationTest(unittest.TestCase):
    def test_order_and_automatic_entities_are_accepted_but_lost_formatting_is_named(self):
        bold, link = MessageEntityBold(0, 4), MessageEntityUrl(5, 10)
        tag = MessageEntityHashtag(17, 3)
        self.assertEqual(entity_changes((bold, tag), (tag, link, bold)), "")
        error = rpc_message_to_error(RpcError(400, "WEBPAGE_NOT_FOUND"), None)
        self.assertEqual(error_name(error), "BadRequestError: WEBPAGE_NOT_FOUND")
        self.assertEqual(entity_changes((bold, tag), (tag,)), "-MessageEntityBold")
        self.assertEqual(entity_changes((tag,), (tag, bold)), "+MessageEntityBold")
