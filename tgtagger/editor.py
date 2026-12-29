"""Optional dedicated Premium account that appends tags to captions too long for bots.

The session grants full access to that account, so it must never be the owner's own.
"""

import asyncio
import logging
import os
from pathlib import Path

from .archive import CHANNEL_OFFSET, ArchiveFloodWaitError, MTProtoArchive, archive_rpc, build_edit
from .config import ROOT, Settings
from .telegram import PostTooLongError

log = logging.getLogger(__name__)
EDITOR_SESSION = ROOT / "editor.session"


class EditorUnavailableError(PostTooLongError):
    """The bot could not edit the caption and the editor account did not attempt to."""

    def __init__(self, reason: str):
        super().__init__()
        self.code = f"POST_TOO_LONG, EDITOR_UNAVAILABLE ({reason})"


def editor_client(settings: Settings, session: Path):
    from telethon import TelegramClient

    return TelegramClient(
        str(session),
        settings.archive_api_id,
        settings.archive_api_hash,
        receive_updates=False,
        request_retries=1,
        connection_retries=1,
        flood_sleep_threshold=0,
    )


def validate_identity(identity, settings: Settings):
    if identity is None or identity.bot:
        raise ValueError("The editor must be a regular Telegram account, not a bot.")
    if identity.id == settings.admin_id:
        raise ValueError("Do not use the owner's own account as the editor. Log in with a dedicated account.")


async def login(settings: Settings, session: Path = EDITOR_SESSION):
    """Interactive terminal login. Telethon prompts for the phone, code and password."""
    if not settings.archive_enabled:
        raise ValueError("Set TELEGRAM_MT_API_ID and TELEGRAM_MT_API_HASH first.")
    if session.exists():
        raise ValueError(f"{session.name} already exists. Stop the bot and delete it to log in again.")
    os.umask(0o077)
    client = editor_client(settings, session)
    accepted = False
    try:
        await client.start()
        identity = await client.get_me()
        validate_identity(identity, settings)
        accepted = True
        return identity
    finally:
        if not accepted and client.is_connected() and await client.is_user_authorized():
            await client.log_out()
        await client.disconnect()
        if not accepted:
            session.unlink(missing_ok=True)


class Editor(MTProtoArchive):
    """Only appends tags; the post text always comes from Telegram and must match what was tagged."""

    def __init__(self, settings, store, session: Path = EDITOR_SESSION):
        super().__init__(settings, store)
        self.session = session

    @classmethod
    def configured(cls, settings, store, session: Path = EDITOR_SESSION):
        if not settings.archive_enabled or not session.exists():
            return None
        if session.stat().st_mode & 0o077:
            raise ValueError(f"{session.name} must be private: run chmod 600 {session.name}")
        return cls(settings, store, session)

    async def _client(self):
        if self.client is None:
            client = editor_client(self.settings, self.session)
            try:
                await archive_rpc(client.connect())
                validate_identity(await archive_rpc(client.get_me()), self.settings)
            except BaseException:
                await client.disconnect()
                raise
            self.client = client
        return self.client

    async def authorize(self, channel_id: int, owner_id: int) -> bool:
        from telethon.tl.functions.channels import GetParticipantRequest
        from telethon.tl.types import ChannelParticipantAdmin, InputPeerSelf, PeerChannel

        self.authorized_peers.pop(channel_id, None)
        if not self.settings.is_admin(owner_id) or self.store.channel_owner(channel_id) != owner_id:
            return False
        client = await self._client()
        target = PeerChannel(-channel_id - CHANNEL_OFFSET)
        try:
            peer = await archive_rpc(client.get_input_entity(target))
        except ValueError:
            # A new session learns channel access hashes from its own chat list.
            await archive_rpc(asyncio.wait_for(client.get_dialogs(), 30))
            try:
                peer = await archive_rpc(client.get_input_entity(target))
            except ValueError:
                raise EditorUnavailableError("channel not in editor account") from None
        response = await archive_rpc(asyncio.wait_for(client(GetParticipantRequest(peer, InputPeerSelf())), 15))
        participant = response.participant
        if not (isinstance(participant, ChannelParticipantAdmin) and participant.admin_rights.edit_messages is True):
            return False
        self.authorized_peers[channel_id] = peer
        return True

    async def append(self, channel_id: int, message_id: int, text: str, tags: list[str]):
        """Append tags once. Failures before the edit request mean the post is unchanged."""
        try:
            if not await self.authorize(channel_id, self.settings.admin_id):
                raise EditorUnavailableError("no edit right")
            post = next(
                (post for post in await self.read_posts(channel_id, [message_id]) if post.message_id == message_id),
                None,
            )
            if post is None or post.text != text:
                raise EditorUnavailableError("post changed")
            # A regular account cannot send inline buttons, so an edit could remove them.
            edit = build_edit(post, tags, tags, None) if post.reply_markup is None else None
            if edit is None or edit.tags != tags:
                raise EditorUnavailableError("unsupported post")
        except (ArchiveFloodWaitError, PostTooLongError):
            raise
        except Exception as exc:  # noqa: BLE001 - nothing was edited yet; report the type without its payload
            log.warning("Editor account unavailable (%s)", type(exc).__name__)
            raise EditorUnavailableError(type(exc).__name__) from None
        await self.edit_post(channel_id, message_id, edit)
