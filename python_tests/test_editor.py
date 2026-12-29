import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.tl.functions.channels import GetMessagesRequest, GetParticipantRequest
from telethon.tl.functions.messages import EditMessageRequest
from telethon.tl.types import (
    ChannelParticipantAdmin,
    ChatAdminRights,
    InputPeerChannel,
    Message,
    MessageMediaPhoto,
    PeerChannel,
    Photo,
)

from tgtagger.config import Settings
from tgtagger.editor import Editor, EditorUnavailableError, validate_identity
from tgtagger.storage import Store

OWNER = 42
CHANNEL = -1001234567890
RAW_CHANNEL = 1234567890
CAPTION = "AI engineering " * 100


class FakeAccount:
    def __init__(self):
        self.edits = []
        self.can_edit = True
        self.known = False

    async def get_input_entity(self, _):
        if not self.known:
            raise ValueError("unknown entity")
        return InputPeerChannel(RAW_CHANNEL, 777)

    async def get_dialogs(self):
        self.known = True

    async def __call__(self, request):
        now = datetime.now(UTC)
        if isinstance(request, GetParticipantRequest):
            rights = ChatAdminRights(edit_messages=self.can_edit)
            return SimpleNamespace(participant=ChannelParticipantAdmin(7, OWNER, now, rights))
        if isinstance(request, GetMessagesRequest):
            media = MessageMediaPhoto(photo=Photo(1, 2, b"", now, [], 1))
            return SimpleNamespace(
                messages=[Message(id=1, peer_id=PeerChannel(RAW_CHANNEL), post=True, message=CAPTION, media=media)]
            )
        assert isinstance(request, EditMessageRequest)
        self.edits.append(request.message)


class EditorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(admin_id=OWNER, archive_api_id=1, archive_api_hash="dummy")
        self.store = Store(":memory:", self.settings)
        self.addCleanup(self.store.close)
        self.store.register_user(OWNER)
        self.store.register_channel(CHANNEL)
        self.store.connect_channel(OWNER, CHANNEL)
        self.editor = Editor(self.settings, self.store)
        self.account = self.editor.client = FakeAccount()

    async def test_long_caption_gets_only_the_tags_appended(self):
        await self.editor.append(CHANNEL, 1, CAPTION, ["#AI"])
        self.assertEqual(self.account.edits, [CAPTION + "\n\n#AI"])

    async def test_changed_post_is_not_edited(self):
        with self.assertRaises(EditorUnavailableError) as caught:
            await self.editor.append(CHANNEL, 1, "older text", ["#AI"])
        self.assertEqual((self.account.edits, "post changed" in caught.exception.code), ([], True))

    async def test_missing_edit_right_is_not_attempted(self):
        self.account.can_edit = False
        with self.assertRaises(EditorUnavailableError):
            await self.editor.append(CHANNEL, 1, CAPTION, ["#AI"])
        self.assertEqual(self.account.edits, [])

    async def test_channel_of_another_user_is_refused(self):
        self.store.register_user(99)
        self.store.claim_channel(99, CHANNEL)
        with self.assertRaises(EditorUnavailableError):
            await self.editor.append(CHANNEL, 1, CAPTION, ["#AI"])
        self.assertEqual(self.account.edits, [])

    async def test_connection_failure_reports_unchanged_post(self):
        self.editor.client = None
        self.editor._client = AsyncMock(side_effect=ConnectionError)
        with self.assertRaises(EditorUnavailableError):
            await self.editor.append(CHANNEL, 1, CAPTION, ["#AI"])

    async def test_channel_unknown_to_the_account_is_named(self):
        self.account.get_dialogs = AsyncMock()
        with self.assertRaises(EditorUnavailableError) as caught:
            await self.editor.append(CHANNEL, 1, CAPTION, ["#AI"])
        self.assertIn("channel not in editor account", caught.exception.code)

    def test_owner_account_is_refused(self):
        with self.assertRaisesRegex(ValueError, "dedicated account"):
            validate_identity(SimpleNamespace(id=OWNER, bot=False), self.settings)

    def test_session_readable_by_others_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "editor.session"
            session.touch()
            session.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "chmod 600"):
                Editor.configured(self.settings, self.store, session)
