"""Owner-only bounded archive previews and native MTProto edits."""

import asyncio
import ipaddress
import json
import logging
import re
import secrets
import time
from dataclasses import astuple, dataclass
from hashlib import sha256
from html import escape
from urllib.parse import urlsplit

from . import menu
from .i18n import tr
from .tags import filter_new_tags, is_owner_private_message, utf16_length
from .telegram import PostTooLongError

log = logging.getLogger(__name__)
MAX_BATCH = 10
PLAN_LIFETIME = 600
PREVIEW_COOLDOWN = 60
CHANNEL_OFFSET = 10**12
HELP = (
    "<b>Archive tagging</b>\n"
    "<code>/archive preview -1001234567890 100 109</code> — preview up to 10 old posts by message ID.\n"
    "<code>/archive apply TOKEN</code> — apply exactly the proposed tags; no posts are republished.\n"
    "<code>/archive cancel TOKEN</code> — discard the preview. It expires after 10 minutes."
)


@dataclass(frozen=True)
class WebPreview:
    url: str
    webpage_id: int
    webpage_hash: int
    force_large: bool
    force_small: bool
    manual: bool
    safe: bool

    def options(self):
        return self.url, self.force_large, self.force_small


def valid_preview_url(value: object) -> bool:
    if (
        not isinstance(value, str)
        or not value
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
        or "\\" in value
    ):
        return False
    try:
        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or (url.port is not None and not 1 <= url.port <= 65535)
            or "%" in url.hostname
        ):
            return False
        try:
            ipaddress.ip_address(url.hostname)
            return True
        except ValueError:
            host = url.hostname.encode("idna").decode("ascii").rstrip(".")
            return bool(
                host
                and len(host) <= 253
                and all(
                    re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label, re.IGNORECASE)
                    for label in host.split(".")
                )
            )
    except (ValueError, UnicodeError):
        return False


def web_preview(media) -> WebPreview | None:
    from telethon.tl.types import WebPage

    if not isinstance(media.webpage, WebPage) or media.webpage.attributes or not valid_preview_url(media.webpage.url):
        return None
    if media.force_large_media and media.force_small_media:
        return None
    return WebPreview(
        media.webpage.url,
        media.webpage.id,
        media.webpage.hash,
        bool(media.force_large_media),
        bool(media.force_small_media),
        bool(media.manual),
        bool(media.safe),
    )


@dataclass(frozen=True)
class ArchivePost:
    channel_id: int
    message_id: int
    text: str
    kind: str
    entities: tuple
    reply_markup: object = None
    invert_media: bool = False
    media_identity: str = ""
    preview: WebPreview | None = None

    def fingerprint(self) -> str:
        # MTProto objects implement bytes() for lossless wire representation.
        def native(value):
            return bytes(value).hex() if value is not None else ""

        data = (
            self.channel_id,
            self.message_id,
            self.text,
            self.kind,
            [native(entity) for entity in self.entities],
            native(self.reply_markup),
            self.invert_media,
            self.media_identity,
            astuple(self.preview) if self.preview else None,
        )
        return sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class ArchiveEdit:
    text: str
    tags: list[str]
    entities: tuple
    reply_markup: object
    invert_media: bool
    preview: WebPreview | None = None


def can_tag(post: ArchivePost) -> bool:
    from telethon.tl.types import ReplyInlineMarkup

    if not post.text.strip() or post.kind not in ("text", "caption", "webpage"):
        return False
    if post.kind != "webpage" and post.preview is not None:
        return False
    if post.kind == "webpage" and (
        post.preview is None
        or not valid_preview_url(post.preview.url)
        or (post.preview.force_large and post.preview.force_small)
    ):
        return False
    if post.reply_markup is not None and not isinstance(post.reply_markup, ReplyInlineMarkup):
        return False
    supported = {
        "MessageEntityUnknown",
        "MessageEntityMention",
        "MessageEntityHashtag",
        "MessageEntityBotCommand",
        "MessageEntityUrl",
        "MessageEntityEmail",
        "MessageEntityBold",
        "MessageEntityItalic",
        "MessageEntityCode",
        "MessageEntityPre",
        "MessageEntityTextUrl",
        "MessageEntityPhone",
        "MessageEntityCashtag",
        "MessageEntityUnderline",
        "MessageEntityStrike",
        "MessageEntityBlockquote",
        "MessageEntityBankCard",
        "MessageEntitySpoiler",
        "MessageEntityCustomEmoji",
    }
    length = utf16_length(post.text)
    return not any(
        type(entity).__name__ not in supported
        or entity.offset < 0
        or entity.length < 1
        or entity.offset + entity.length > length
        for entity in post.entities
    )


def existing_tag_entities(post: ArchivePost) -> list[dict]:
    from telethon.tl.types import MessageEntityHashtag

    return [
        {"type": "hashtag", "offset": entity.offset, "length": entity.length}
        for entity in post.entities
        if isinstance(entity, MessageEntityHashtag)
    ]


def precheck(post: ArchivePost, allowed: list[str]) -> str | None:
    if not post.text.strip():
        return tr("No text or caption")
    if not can_tag(post):
        return tr("Unsupported media, formatting or message type")
    entities = existing_tag_entities(post)
    available = [candidate for tag in allowed for candidate in filter_new_tags([tag], [tag], post.text, entities)]
    if not available:
        return tr("All allowed tags already present")
    return None


def build_edit(post: ArchivePost, candidates: list[str], allowed: list[str], limit: int) -> ArchiveEdit | None:
    from telethon.tl.types import MessageEntityHashtag

    if not can_tag(post):
        return None
    length = utf16_length(post.text)
    tags = filter_new_tags(candidates, allowed, post.text, existing_tag_entities(post))[:limit]
    if not tags:
        return None
    text = post.text + "\n\n" + " ".join(tags)
    offset = length + 2
    new_entities = list(post.entities)
    for tag in tags:
        tag_length = utf16_length(tag)
        new_entities.append(MessageEntityHashtag(offset, tag_length))
        offset += tag_length + 1
    return ArchiveEdit(text, tags, tuple(new_entities), post.reply_markup, post.invert_media, post.preview)


def parse_range(arguments: list[str]) -> tuple[int, list[int]] | None:
    if (
        len(arguments) != 4
        or not re.fullmatch(r"-[0-9]+", arguments[1])
        or not all(re.fullmatch(r"[0-9]+", value) for value in arguments[2:])
    ):
        return None
    try:
        channel_id, first, last = map(int, arguments[1:])
    except ValueError:
        return None
    if not (-(2**53) < channel_id < -CHANNEL_OFFSET and 1 <= first <= last <= 2147483647 and last - first < MAX_BATCH):
        return None
    return channel_id, list(range(first, last + 1))


class MTProtoArchive:
    """Authenticate in memory with the bot token; never use a personal session."""

    def __init__(self, settings, store):
        self.settings = settings
        self.store = store
        self.client = None
        self.authorized_peers = {}

    async def close(self):
        if self.client is not None:
            await self.client.disconnect()
            self.client = None

    async def _client(self):
        if self.client is None:
            from telethon import TelegramClient
            from telethon.sessions import MemorySession

            client = TelegramClient(
                MemorySession(),
                self.settings.archive_api_id,
                self.settings.archive_api_hash,
                receive_updates=False,
                request_retries=1,
                connection_retries=1,
                flood_sleep_threshold=0,
            )
            try:
                await client.start(bot_token=self.settings.telegram_token)
                identity = await client.get_me()
                if not identity.bot or identity.id != int(self.settings.telegram_token.split(":")[0]):
                    raise RuntimeError("Archive requires a bot account")
            except BaseException:
                await client.disconnect()
                raise
            self.client = client
        return self.client

    async def authorize(self, channel_id: int, owner_id: int) -> bool:
        from telethon.tl.functions.channels import GetChannelsRequest, GetParticipantRequest
        from telethon.tl.types import (
            Channel,
            ChannelParticipantAdmin,
            ChannelParticipantCreator,
            InputChannel,
            InputPeerChannel,
            InputPeerSelf,
            InputPeerUser,
        )

        self.authorized_peers.pop(channel_id, None)
        if self.store.channel_owner(channel_id) != owner_id or channel_id >= -CHANNEL_OFFSET:
            return False
        client = await self._client()
        raw_id = -channel_id - CHANNEL_OFFSET
        # Bot accounts can supply a zero access hash. Telegram still verifies
        # the channel and bot membership; never use a personal session.
        response = await asyncio.wait_for(client(GetChannelsRequest([InputChannel(raw_id, 0)])), 15)
        channel = next(
            (chat for chat in response.chats if isinstance(chat, Channel) and chat.id == raw_id and chat.broadcast),
            None,
        )
        if channel is None:
            return False
        verified = InputChannel(raw_id, channel.access_hash or 0)

        def can_edit(participant, user_id):
            return getattr(participant, "user_id", None) == user_id and (
                isinstance(participant, ChannelParticipantCreator)
                or (isinstance(participant, ChannelParticipantAdmin) and participant.admin_rights.edit_messages is True)
            )

        owner = await asyncio.wait_for(client(GetParticipantRequest(verified, InputPeerUser(owner_id, 0))), 15)
        bot = await asyncio.wait_for(client(GetParticipantRequest(verified, InputPeerSelf())), 15)
        if not (
            can_edit(owner.participant, owner_id)
            and can_edit(bot.participant, int(self.settings.telegram_token.split(":")[0]))
        ):
            return False
        self.authorized_peers[channel_id] = InputPeerChannel(raw_id, verified.access_hash)
        return True

    async def _peer(self, channel_id):
        if channel_id not in self.authorized_peers:
            raise RuntimeError("Archive channel not authorized")
        return await self._client(), self.authorized_peers[channel_id]

    async def read_posts(self, channel_id: int, ids: list[int]) -> list[ArchivePost]:
        from telethon.tl.functions.channels import GetMessagesRequest
        from telethon.tl.types import (
            Document,
            InputChannel,
            InputMessageID,
            Message,
            MessageMediaDocument,
            MessageMediaEmpty,
            MessageMediaPhoto,
            MessageMediaWebPage,
            PeerChannel,
            Photo,
        )

        client, peer = await self._peer(channel_id)
        response = await asyncio.wait_for(
            client(
                GetMessagesRequest(
                    InputChannel(peer.channel_id, peer.access_hash), [InputMessageID(value) for value in ids]
                )
            ),
            15,
        )
        posts = []
        for message in response.messages:
            if (
                not isinstance(message, Message)
                or not message.post
                or not isinstance(message.peer_id, PeerChannel)
                or message.peer_id.channel_id != peer.channel_id
                or message.id not in ids
            ):
                continue
            media = message.media
            preview = None
            kind, identity = "unsupported", ""
            if not any(
                getattr(message, key, None)
                for key in (
                    "grouped_id",
                    "via_bot_id",
                    "noforwards",
                    "from_scheduled",
                    "video_processing_pending",
                    "rich_message",
                    "suggested_post",
                )
            ):
                if media is None or isinstance(media, MessageMediaEmpty):
                    kind, identity = "text", ""
                elif isinstance(media, MessageMediaPhoto) and isinstance(media.photo, Photo) and not media.ttl_seconds:
                    kind, identity = "caption", f"photo:{media.photo.id}:{bool(media.spoiler)}"
                elif (
                    isinstance(media, MessageMediaDocument)
                    and isinstance(media.document, Document)
                    and not media.ttl_seconds
                    and not getattr(media, "round", False)
                ):
                    kind, identity = "caption", f"document:{media.document.id}:{bool(media.spoiler)}"
                elif isinstance(media, MessageMediaWebPage) and (preview := web_preview(media)) is not None:
                    kind, identity = "webpage", "webpage"
            identity += f":{message.edit_date}"
            posts.append(
                ArchivePost(
                    channel_id,
                    message.id,
                    message.message or "",
                    kind,
                    tuple(message.entities or ()),
                    message.reply_markup,
                    bool(getattr(message, "invert_media", False)),
                    identity,
                    preview,
                )
            )
        return posts

    async def edit_post(self, channel_id: int, message_id: int, edit: ArchiveEdit):
        from telethon.errors import MediaCaptionTooLongError, MessageTooLongError
        from telethon.tl.functions.messages import EditMessageRequest
        from telethon.tl.types import InputMediaWebPage

        client, peer = await self._peer(channel_id)
        preview = edit.preview
        if preview is not None and (
            not valid_preview_url(preview.url) or (preview.force_large and preview.force_small)
        ):
            raise ValueError("Invalid archive preview")
        # Telegram must reject the entire edit if the specified preview is unavailable.
        media = (
            InputMediaWebPage(
                preview.url,
                force_large_media=preview.force_large,
                force_small_media=preview.force_small,
                optional=False,
            )
            if preview
            else None
        )
        try:
            await asyncio.wait_for(
                client(
                    EditMessageRequest(
                        peer=peer,
                        id=message_id,
                        message=edit.text,
                        entities=list(edit.entities),
                        reply_markup=edit.reply_markup,
                        no_webpage=preview is None,
                        media=media,
                        invert_media=edit.invert_media,
                    )
                ),
                15,
            )
        except (MediaCaptionTooLongError, MessageTooLongError):
            raise PostTooLongError() from None
        if preview is not None:
            current = next(
                (post for post in await self.read_posts(channel_id, [message_id]) if post.message_id == message_id),
                None,
            )
            if (
                current is None
                or current.preview is None
                or current.preview.options() != preview.options()
                or current.preview.safe != preview.safe
                or current.text != edit.text
                or current.entities != edit.entities
                or current.reply_markup != edit.reply_markup
                or current.invert_media != edit.invert_media
            ):
                raise RuntimeError("Archive preview edit could not be verified")


@dataclass(frozen=True)
class Entry:
    message_id: int
    fingerprint: str
    tags: list[str]


@dataclass(frozen=True)
class Plan:
    token: str
    channel_id: int
    expires: float
    entries: list[Entry]


class ArchiveController:
    def __init__(self, settings, store, telegram, provider, reader, *, clock=time.monotonic, pause=asyncio.sleep):
        self.settings = settings
        self.store = store
        self.telegram = telegram
        self.provider = provider
        self.reader = reader
        self.clock = clock
        self.pause = pause
        self.plan: Plan | None = None
        self.last_preview = -float("inf")
        self.lock = asyncio.Lock()

    async def authorized(self, channel_id: int) -> bool:
        if self.store.channel_owner(channel_id) != self.settings.admin_id:
            return False
        channel = self.store.channel(channel_id)
        if not channel or not channel["is_active"]:
            return False
        return await self.reader.authorize(channel_id, self.settings.admin_id)

    async def handle(self, message: dict):
        owner = self.settings.admin_id
        if not is_owner_private_message(message, owner):
            return
        if not self.settings.archive_enabled:
            await self.telegram.send(
                owner, tr("Archive tagging is disabled. Configure TELEGRAM_MT_API_ID and TELEGRAM_MT_API_HASH first.")
            )
            return
        if self.lock.locked():
            await self.telegram.send(owner, tr("An archive operation is already in progress."))
            return
        async with self.lock:
            args = message["text"].split()[1:]
            try:
                if args and args[0] == "preview":
                    await self.preview(parse_range(args))
                elif len(args) == 2 and args[0] == "apply":
                    await self.apply(args[1])
                elif len(args) == 2 and args[0] == "cancel":
                    if self.plan and secrets.compare_digest(args[1], self.plan.token):
                        self.plan = None
                        await self.telegram.send(
                            owner,
                            tr("Preview cancelled. No channel posts changed."),
                            reply_markup=menu.keyboard([menu.button(tr("↩ Archive"), "menu:archive")], menu.back()),
                        )
                    else:
                        await self.telegram.send(owner, tr("No matching active preview."))
                else:
                    channels = "\n".join(
                        f"{escape(row['channel_name'][:80])}: <code>{row['channel_id']}</code>"
                        for row in self.store.user_channels(owner)[:20]
                        if row["is_active"]
                    )
                    await self.telegram.send(
                        owner, tr(HELP) + tr("\n\n<b>Connected channels:</b>\n") + (channels or tr("None"))
                    )
            except Exception as exc:  # noqa: BLE001 - isolate an external operation, without logging its payload
                self.plan = None
                log.warning("Archive operation failed (%s)", type(exc).__name__)
                await self.telegram.send(
                    owner,
                    tr(
                        "Archive operation failed. Confirm bot/channel access and edit rights. No further posts were edited; create a new preview."
                    ),
                )

    async def preview(self, selected):
        owner = self.settings.admin_id
        if selected is None:
            await self.telegram.send(owner, tr("Select a channel and up to 10 consecutive message IDs.\n") + tr(HELP))
            return
        channel_id, ids = selected
        if self.clock() - self.last_preview < PREVIEW_COOLDOWN:
            await self.telegram.send(owner, tr("Please wait one minute between previews."))
            return
        if not await self.authorized(channel_id):
            await self.telegram.send(owner, tr("Access denied; bot and owner need edit rights in a connected channel."))
            return
        allowlist = self.store.get_allowed_tags()
        if not allowlist or not self.settings.max_tags_per_post:
            await self.telegram.send(owner, tr("Tagging is disabled. Configure /tags first."))
            return
        self.plan = None
        self.last_preview = self.clock()
        posts = {
            post.message_id: post
            for post in await self.reader.read_posts(channel_id, ids)
            if post.channel_id == channel_id
        }
        entries, skipped, failed, exhausted = [], {}, 0, False
        for message_id in ids:
            post = posts.get(message_id)
            if post is None:
                skipped[message_id] = tr("Missing or inaccessible post")
                continue
            if reason := precheck(post, allowlist):
                skipped[message_id] = reason
                continue
            if exhausted or not self.store.reserve_archive(channel_id, owner, message_id):
                exhausted = True
                skipped[message_id] = tr("Daily channel request limit reached")
                continue
            candidates = await self.provider.generate_tags(post.text, [], allowlist)
            if candidates is None:
                failed += 1
                skipped[message_id] = tr("AI provider failed")
                continue
            tags = filter_new_tags(candidates, allowlist, post.text, existing_tag_entities(post))
            if not tags:
                skipped[message_id] = tr("No relevant new tags")
                continue
            edit = build_edit(post, candidates, allowlist, self.settings.max_tags_per_post)
            if edit:
                entries.append(Entry(message_id, post.fingerprint(), edit.tags))
            else:
                skipped[message_id] = tr("No relevant new tags")
        total = tr("Skipped: {count}. Provider failures: {failed}.").format(count=len(skipped), failed=failed)
        if skipped:
            total += "\n" + "\n".join(f"#{message_id}: {reason}" for message_id, reason in skipped.items())
        if not entries:
            await self.telegram.send(
                owner,
                tr("No changes proposed. ") + total,
                reply_markup=menu.keyboard([menu.button(tr("↩ Archive"), "menu:archive")], menu.back()),
            )
            return
        self.plan = Plan(secrets.token_hex(8), channel_id, self.clock() + PLAN_LIFETIME, entries)
        lines = "\n".join(
            f'<a href="https://t.me/c/{-channel_id - CHANNEL_OFFSET}/{entry.message_id}">#{entry.message_id}</a>: {" ".join(entry.tags)}'
            for entry in entries
        )
        await self.telegram.send(
            owner,
            tr(
                "<b>Preview only — no channel posts changed.</b>\n{lines}\n{total}\nApply: <code>/archive apply {token}</code>\nCancel: <code>/archive cancel {token}</code>"
            ).format(lines=lines, total=total, token=self.plan.token),
            link_preview_options={"is_disabled": True},
            reply_markup=menu.keyboard(
                [
                    menu.button(tr("✅ Apply tags"), f"archive:apply:{self.plan.token}"),
                    menu.button(tr("✖ Cancel"), f"archive:cancel:{self.plan.token}"),
                ],
                menu.back(),
            ),
        )

    async def apply(self, token: str):
        owner = self.settings.admin_id
        plan = self.plan
        if not plan or self.clock() >= plan.expires or not secrets.compare_digest(token, plan.token):
            await self.telegram.send(owner, tr("No matching active preview. Create a new preview."))
            return
        self.plan = None
        updated = skipped = failed = 0
        details = []
        for entry in plan.entries:
            try:
                if not await self.authorized(plan.channel_id):
                    details.append(f"#{entry.message_id}" + tr(": Edit access was lost; stopped"))
                    break
                posts = await self.reader.read_posts(plan.channel_id, [entry.message_id])
                post = next(
                    (
                        post
                        for post in posts
                        if post.channel_id == plan.channel_id and post.message_id == entry.message_id
                    ),
                    None,
                )
                if not post or post.fingerprint() != entry.fingerprint:
                    skipped += 1
                    details.append(f"#{entry.message_id}" + tr(": Post changed or is no longer available"))
                    continue
                edit = build_edit(post, entry.tags, self.store.get_allowed_tags(), self.settings.max_tags_per_post)
                if not edit or edit.tags != entry.tags:
                    skipped += 1
                    details.append(f"#{entry.message_id}" + tr(": Approved tags are no longer available"))
                    continue
                await self.reader.edit_post(plan.channel_id, entry.message_id, edit)
                updated += 1
                await self.pause(1)
            except PostTooLongError as exc:
                failed += 1
                details.append(
                    f"#{entry.message_id}: {exc.code}: "
                    + tr("Telegram rejected the edit because it is too long. Original unchanged.")
                    + "\n"
                    + tr("Tags to add manually: {tags}").format(tags=" ".join(entry.tags))
                )
                continue
            except Exception as exc:  # noqa: BLE001 - isolate an external operation, without logging its payload
                log.warning("Archive edit failed (%s)", type(exc).__name__)
                failed += 1
                details.append(f"#{entry.message_id}" + tr(": Edit failed or could not be verified; stopped"))
                break
        remaining = len(plan.entries) - updated - skipped - failed
        await self.telegram.send(
            owner,
            tr(
                "<b>Archive tagging finished.</b>\nUpdated: {updated}. Skipped: {skipped}. Failed or uncertain: {failed}. Not attempted: {remaining}."
            ).format(updated=updated, skipped=skipped, failed=failed, remaining=remaining)
            + ("\n" + "\n".join(details) if details else ""),
            reply_markup=menu.keyboard([menu.button(tr("↩ Archive"), "menu:archive")], menu.back()),
        )
