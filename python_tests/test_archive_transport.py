import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

from telethon.tl.functions.channels import GetChannelsRequest, GetMessagesRequest, GetParticipantRequest
from telethon.tl.functions.messages import EditMessageRequest
from telethon.tl.types import (
    Channel,
    ChannelParticipantAdmin,
    ChannelParticipantCreator,
    ChatAdminRights,
    InputPeerSelf,
    Message,
    MessageEntityBold,
    MessageMediaWebPage,
    PeerChannel,
    WebPageEmpty,
)

from tgtagger.archive import MTProtoArchive, build_edit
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

    async def test_web_preview_skipped(self):
        self.client.raw_messages = [
            Message(
                id=1,
                peer_id=PeerChannel(RAW_CHANNEL),
                post=True,
                message="web",
                media=MessageMediaWebPage(WebPageEmpty(1)),
            )
        ]
        await self.adapter.authorize(CHANNEL, OWNER)
        self.assertEqual(await self.adapter.read_posts(CHANNEL, [1]), [])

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
