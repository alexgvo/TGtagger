"""Owner-only bounded archive previews and native MTProto edits."""

import asyncio
import ipaddress
import json
import logging
import re
import secrets
import time
from dataclasses import astuple, dataclass, replace
from hashlib import sha256
from html import escape
from math import ceil
from urllib.parse import urlsplit

from . import menu
from .i18n import tr
from .tags import MAX_SELECTED_TAGS, filter_new_tags, is_owner_private_message, utf16_length
from .telegram import PostTooLongError

log = logging.getLogger(__name__)
READ_CHUNK_SIZE = 50
PREVIEW_PAGE_SIZE = 100
PREVIEW_WORK_SECONDS = 90
PLAN_LIFETIME = 600
MAX_PROVIDER_FAILURES = 3
MAX_REJECTED_EDITS = 3
CHANNEL_OFFSET = 10**12
HELP = (
    "<b>Archive tagging</b>\n"
    "<code>/archive preview -1001234567890 100 109</code> — preview old posts by message ID; large ranges are processed in pages.\n"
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
    explicit: bool = True  # False: let Telegram rebuild its automatic preview.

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
    from telethon.tl.types import WebPage, WebPageEmpty, WebPagePending

    page = media.webpage
    if not isinstance(page, (WebPage, WebPageEmpty, WebPagePending)) or getattr(page, "attributes", None):
        return None
    if media.force_large_media and media.force_small_media:
        return None
    # Bots can receive a stub instead of the page even when readers see a preview.
    # Default previews need no URL; customized ones cannot be preserved without it.
    explicit = bool(media.manual or media.force_large_media or media.force_small_media)
    if explicit and not valid_preview_url(page.url):
        return None
    return WebPreview(
        page.url or "",
        page.id,
        getattr(page, "hash", 0),
        bool(media.force_large_media),
        bool(media.force_small_media),
        bool(media.manual),
        bool(media.safe),
        explicit,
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
    unsupported: str = ""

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


def unsupported_detail(post: ArchivePost) -> str:
    """Name the Telegram type for the owner's report, never the post content."""
    if post.unsupported:
        return post.unsupported
    return ", ".join(sorted({type(item).__name__ for item in (post.reply_markup, *post.entities) if item is not None}))


def error_name(exc: BaseException) -> str:
    """Name a failure by class and Telegram's error code, never by free-form payload."""
    code = getattr(exc, "message", None)
    name = type(exc).__name__
    return f"{name}: {code}" if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]+", code) else name


class ArchiveEditRejectedError(RuntimeError):
    """Telegram refused the edit request itself, so the post is unchanged."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(f"Telegram rejected the archive edit: {detail}")


class ArchiveVerificationError(RuntimeError):
    def __init__(self, detail: str):
        self.detail = f"unverified: {detail}"
        super().__init__(f"Archive preview edit could not be verified: {detail}")


# Telegram derives these from the text itself, so it may add them to an accepted edit.
AUTOMATIC_ENTITIES = {
    "MessageEntityUrl",
    "MessageEntityEmail",
    "MessageEntityPhone",
    "MessageEntityMention",
    "MessageEntityHashtag",
    "MessageEntityBotCommand",
    "MessageEntityCashtag",
    "MessageEntityBankCard",
}


def entity_changes(expected: tuple, current: tuple) -> str:
    """Name lost or unexpected formatting by Telegram type; order is not significant."""
    extra = list(current)
    lost = []
    for entity in expected:
        if entity in extra:
            extra.remove(entity)
        else:
            lost.append(entity)
    changes = [f"-{type(entity).__name__}" for entity in lost]
    changes += [f"+{name}" for entity in extra if (name := type(entity).__name__) not in AUTOMATIC_ENTITIES]
    return " ".join(sorted(set(changes)))


def preview_mismatch(current: ArchivePost | None, edit: ArchiveEdit) -> str:
    """Name the parts that differ after an accepted edit; empty when verified."""
    if current is None:
        return "post"
    before, after = edit.preview, current.preview
    lost = after is None and (before.explicit or before.url)
    changed = after is not None and before.explicit and after.options() != before.options()
    entities = entity_changes(edit.entities, current.entities)
    checks = {
        "preview": lost or changed,
        "text": current.text != edit.text,
        "entities": bool(entities),
        "buttons": current.reply_markup != edit.reply_markup,
        "position": current.invert_media != edit.invert_media,
    }
    return ", ".join(
        f"entities ({entities})" if name == "entities" else name for name, different in checks.items() if different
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
        return tr("Unsupported media, formatting or message type") + f" ({unsupported_detail(post)})"
    entities = existing_tag_entities(post)
    if not any(filter_new_tags([tag], [tag], post.text, entities) for tag in allowed):
        return tr("All allowed tags already present")
    return None


def build_edit(post: ArchivePost, candidates: list[str], allowed: list[str], limit: int | None) -> ArchiveEdit | None:
    from telethon.tl.types import MessageEntityHashtag

    if not can_tag(post):
        return None
    length = utf16_length(post.text)
    maximum = None if limit is None else MAX_SELECTED_TAGS
    tags = filter_new_tags(candidates, allowed, post.text, existing_tag_entities(post), max_selected=maximum)[:limit]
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


def parse_range(arguments: list[str]) -> tuple[int, range] | None:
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
    if not (-(2**53) < channel_id < -CHANNEL_OFFSET and 1 <= first <= last <= 2147483647):
        return None
    return channel_id, range(first, last + 1)


class ArchiveFloodWaitError(RuntimeError):
    """Telegram explicitly requested a delay for an archive RPC."""

    def __init__(self, seconds: int, *, verification_pending: bool = False):
        self.seconds = max(1, seconds)
        self.verification_pending = verification_pending
        super().__init__("ARCHIVE_FLOOD_WAIT")


async def archive_rpc(operation):
    from telethon.errors import FloodWaitError

    try:
        return await operation
    except FloodWaitError as exc:
        raise ArchiveFloodWaitError(exc.seconds) from None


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
                await archive_rpc(client.start(bot_token=self.settings.telegram_token))
                identity = await archive_rpc(client.get_me())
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
        response = await archive_rpc(asyncio.wait_for(client(GetChannelsRequest([InputChannel(raw_id, 0)])), 15))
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

        owner = await archive_rpc(
            asyncio.wait_for(client(GetParticipantRequest(verified, InputPeerUser(owner_id, 0))), 15)
        )
        bot = await archive_rpc(asyncio.wait_for(client(GetParticipantRequest(verified, InputPeerSelf())), 15))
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
        response = await archive_rpc(
            asyncio.wait_for(
                client(
                    GetMessagesRequest(
                        InputChannel(peer.channel_id, peer.access_hash), [InputMessageID(value) for value in ids]
                    )
                ),
                15,
            )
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
            blocked = [
                key
                for key in (
                    "grouped_id",
                    "via_bot_id",
                    "noforwards",
                    "from_scheduled",
                    "video_processing_pending",
                    "rich_message",
                    "suggested_post",
                )
                if getattr(message, key, None)
            ]
            if not blocked:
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
            page = type(media.webpage).__name__ if isinstance(media, MessageMediaWebPage) else ""
            unsupported = ", ".join(blocked) or " ".join(filter(None, (type(media).__name__, page)))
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
                    unsupported if kind == "unsupported" else "",
                )
            )
        return posts

    async def edit_post(self, channel_id: int, message_id: int, edit: ArchiveEdit):
        from telethon.errors import BadRequestError, MediaCaptionTooLongError, MessageTooLongError
        from telethon.tl.functions.messages import EditMessageRequest
        from telethon.tl.types import InputMediaWebPage

        client, peer = await self._peer(channel_id)
        preview = edit.preview
        # Telegram must reject the entire edit if an explicitly specified preview is unavailable.
        media = (
            InputMediaWebPage(
                preview.url,
                force_large_media=preview.force_large,
                force_small_media=preview.force_small,
                optional=False,
            )
            if preview and preview.explicit
            else None
        )
        try:
            await archive_rpc(
                asyncio.wait_for(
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
            )
        except (MediaCaptionTooLongError, MessageTooLongError):
            raise PostTooLongError() from None
        except BadRequestError as exc:
            raise ArchiveEditRejectedError(error_name(exc)) from None
        if preview is not None:
            try:
                current = next(
                    (post for post in await self.read_posts(channel_id, [message_id]) if post.message_id == message_id),
                    None,
                )
            except ArchiveFloodWaitError as exc:
                # The edit was already accepted; its result cannot be assumed unchanged.
                raise ArchiveFloodWaitError(exc.seconds, verification_pending=True) from None
            if mismatch := preview_mismatch(current, edit):
                raise ArchiveVerificationError(mismatch)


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
    continuation: tuple[int, int] | None = None


class ArchiveController:
    def __init__(
        self, settings, store, telegram, provider, reader, *, editor=None, clock=time.monotonic, pause=asyncio.sleep
    ):
        self.settings = settings
        self.store = store
        self.telegram = telegram
        self.provider = provider
        self.reader = reader
        self.editor = editor
        self.clock = clock
        self.pause = pause
        self.plan: Plan | None = None
        self.retry_at = 0.0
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
                            tr("Preview cancelled. No further channel posts will be edited."),
                            reply_markup=menu.keyboard([menu.button(tr("↩ Archive"), "menu:archive")], menu.back()),
                        )
                    else:
                        await self.telegram.send(owner, tr("No matching active preview."))
                else:
                    channels = "\n".join(
                        f"{escape(row['channel_name'][:80])}: <code>{row['channel_id']}</code>"
                        for row in self.store.user_channels(owner, limit=menu.CHANNEL_PAGE_SIZE, active_only=True)
                    )
                    await self.telegram.send(
                        owner,
                        tr(HELP) + tr("\n\n<b>Connected channels:</b>\n") + (channels or tr("None")),
                        reply_markup=menu.keyboard([menu.button(tr("🗂 Archive"), "menu:archive")], menu.back()),
                    )
            except ArchiveFloodWaitError as exc:
                self._record_flood_wait(exc)
                await self._report_flood_wait()
            except Exception as exc:  # noqa: BLE001 - isolate an external operation, without logging its payload
                self.plan = None
                log.warning("Archive operation failed (%s)", type(exc).__name__)
                await self.telegram.send(
                    owner,
                    tr(
                        "Archive operation failed. Confirm bot/channel access and edit rights. No further posts were edited; create a new preview."
                    ),
                )

    def _wait_seconds(self) -> int:
        return max(0, ceil(self.retry_at - self.clock()))

    def _record_flood_wait(self, error: ArchiveFloodWaitError):
        now = self.clock()
        self.retry_at = max(self.retry_at, now + error.seconds)
        log.warning("Archive FloodWait: retry after %d seconds", self._wait_seconds())
        if self.plan and self.plan.expires > now:
            self.plan = replace(self.plan, expires=max(self.plan.expires, self.retry_at + PLAN_LIFETIME))

    def _flood_wait_text(self) -> str:
        return "ARCHIVE_FLOOD_WAIT: " + tr(
            "Telegram requested a pause of {seconds} seconds. No automatic retry."
        ).format(seconds=self._wait_seconds())

    def _resume_rows(self):
        if not self.plan or self.clock() >= self.plan.expires:
            return []
        return [
            [
                menu.button(tr("Continue approved edits"), f"archive:apply:{self.plan.token}"),
                menu.button(tr("✖ Cancel"), f"archive:cancel:{self.plan.token}"),
            ]
        ]

    async def _report_flood_wait(self):
        text = self._flood_wait_text()
        if self._resume_rows():
            text += "\n" + tr("The remaining approved posts can be continued after the pause.")
        try:
            await self.telegram.send(
                self.settings.admin_id,
                text,
                reply_markup=menu.keyboard(
                    *self._resume_rows(), [menu.button(tr("↩ Archive"), "menu:archive")], menu.back()
                ),
            )
        except Exception as exc:  # noqa: BLE001 - reporting must not invalidate the pending plan or retry delivery
            log.warning("Archive pause report failed (%s)", type(exc).__name__)

    def _continuation_text(self, channel_id: int, continuation: tuple[int, int] | None) -> str:
        if continuation is None:
            return ""
        first, last = continuation
        return tr(
            "Remaining range: {first}–{last}. Continue with <code>/archive preview {channel} {first} {last}</code>."
        ).format(first=first, last=last, channel=channel_id)

    def _continuation_rows(self, channel_id: int, continuation: tuple[int, int] | None):
        if continuation is None:
            return []
        first, last = continuation
        return [[menu.button(tr("Continue archive"), f"archive:next:{channel_id}:{first}:{last}")]]

    async def _preview_post(self, post, channel_id, owner, allowlist):
        """Return entry, skip reason and provider failure; None means the provider was not called."""
        if reason := precheck(post, allowlist):
            return None, reason, None
        if not self.store.reserve_archive(channel_id, owner, post.message_id):
            return None, tr("Archive reservation rejected"), None
        candidates = await self.provider.generate_tags(post.text, [], allowlist, max_selected=None)
        if candidates is None:
            return None, tr("AI provider failed"), True
        edit = build_edit(post, candidates, allowlist, None)
        if not edit:
            return None, tr("No relevant new tags"), False
        return Entry(post.message_id, post.fingerprint(), edit.tags), None, False

    async def preview(self, selected):
        owner = self.settings.admin_id
        if self._wait_seconds():
            await self._report_flood_wait()
            return
        if selected is None:
            await self.telegram.send(owner, tr("Select a channel and a range of consecutive message IDs.\n") + tr(HELP))
            return
        channel_id, ids = selected
        if not await self.authorized(channel_id):
            await self.telegram.send(owner, tr("Access denied; bot and owner need edit rights in a connected channel."))
            return
        allowlist = self.store.get_allowed_tags()
        if not allowlist:
            await self.telegram.send(owner, tr("Tagging is disabled. Configure /tags first."))
            return
        deadline = self.clock() + PREVIEW_WORK_SECONDS
        page_end = min(ids.start + PREVIEW_PAGE_SIZE, ids.stop)
        next_id = ids.start
        entries, skipped, failed = [], {}, 0
        failure_streak = []
        while next_id < page_end:
            if next_id != ids.start and self.clock() >= deadline:
                break
            batch = list(range(next_id, min(next_id + READ_CHUNK_SIZE, page_end)))
            posts = {
                post.message_id: post
                for post in await self.reader.read_posts(channel_id, batch)
                if post.channel_id == channel_id
            }
            for message_id in batch:
                if message_id != ids.start and self.clock() >= deadline:
                    break
                post = posts.get(message_id)
                next_id = message_id + 1
                if post is None:
                    skipped[message_id] = tr("Missing or inaccessible post")
                    continue
                entry, reason, provider_failed = await self._preview_post(post, channel_id, owner, allowlist)
                if entry:
                    entries.append(entry)
                else:
                    skipped[message_id] = reason
                    failed += bool(provider_failed)
                if provider_failed:
                    failure_streak.append(message_id)
                elif provider_failed is False:
                    failure_streak.clear()
                if len(failure_streak) == MAX_PROVIDER_FAILURES:
                    # Leave the failed posts and everything after them to a later continuation.
                    next_id = page_end = failure_streak[0]
                    break
        continuation = (next_id, ids.stop - 1) if next_id < ids.stop else None
        total = tr("Skipped: {count}. Provider failures: {failed}.").format(count=len(skipped), failed=failed)
        if len(failure_streak) == MAX_PROVIDER_FAILURES:
            total += "\n" + tr("The AI provider keeps failing. Stopped; continue later from #{id}.").format(id=next_id)
        skip_lines = [f"#{message_id}: {reason}" for message_id, reason in skipped.items()]
        next_text = self._continuation_text(channel_id, continuation)
        if not entries:
            self.plan = None
            await menu.send_report(
                self.telegram,
                owner,
                tr("No changes proposed. ") + total,
                skip_lines,
                next_text,
                reply_markup=menu.keyboard(
                    *self._continuation_rows(channel_id, continuation),
                    [menu.button(tr("↩ Archive"), "menu:archive")],
                    menu.back(),
                ),
            )
            return
        self.plan = Plan(secrets.token_hex(8), channel_id, self.clock() + PLAN_LIFETIME, entries, continuation)
        lines = [
            f'<a href="https://t.me/c/{-channel_id - CHANNEL_OFFSET}/{entry.message_id}">#{entry.message_id}</a>: {" ".join(entry.tags)}'
            for entry in entries
        ]
        footer = total + ("\n" + next_text if next_text else "")
        footer += "\n" + tr(
            "Apply: <code>/archive apply {token}</code>\nCancel: <code>/archive cancel {token}</code>"
        ).format(token=self.plan.token)
        await menu.send_report(
            self.telegram,
            owner,
            tr("<b>Preview only — no channel posts changed.</b>"),
            lines + skip_lines,
            footer,
            link_preview_options={"is_disabled": True},
            reply_markup=menu.keyboard(
                [
                    menu.button(tr("✅ Apply tags"), f"archive:apply:{self.plan.token}"),
                    menu.button(tr("✖ Cancel"), f"archive:cancel:{self.plan.token}"),
                ],
                menu.back(),
            ),
        )

    async def _edit(self, channel_id: int, post: ArchivePost, edit: ArchiveEdit):
        try:
            try:
                await self.reader.edit_post(channel_id, post.message_id, edit)
            except ArchiveEditRejectedError:
                # Nothing changed, and a link preview that was not ready yet may be available now.
                await self.pause(3)
                await self.reader.edit_post(channel_id, post.message_id, edit)
        except PostTooLongError:
            if self.editor is None:
                raise
            await self.editor.append(channel_id, post.message_id, post.text, edit.tags)

    async def apply(self, token: str):
        owner = self.settings.admin_id
        if self._wait_seconds():
            await self._report_flood_wait()
            return
        plan = self.plan
        if not plan or self.clock() >= plan.expires or not secrets.compare_digest(token, plan.token):
            await self.telegram.send(owner, tr("No matching active preview. Create a new preview."))
            return
        self.plan = None
        updated = skipped = failed = rejected_streak = 0
        stopped = False
        flood_wait = False
        deferred = False
        details = []
        for index, entry in enumerate(plan.entries):
            try:
                if not await self.authorized(plan.channel_id):
                    details.append(f"#{entry.message_id}" + tr(": Edit access was lost; stopped"))
                    stopped = True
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
                edit = build_edit(post, entry.tags, self.store.get_allowed_tags(), None)
                if not edit or edit.tags != entry.tags:
                    skipped += 1
                    details.append(f"#{entry.message_id}" + tr(": Approved tags are no longer available"))
                    continue
                await self._edit(plan.channel_id, post, edit)
                updated += 1
                rejected_streak = 0
                await self.pause(1)
            except ArchiveFloodWaitError as exc:
                self._record_flood_wait(exc)
                stopped = True
                flood_wait = True
                if exc.verification_pending:
                    failed += 1
                    details.append(f"#{entry.message_id}" + tr(": Edit could not be verified; stopped"))
                else:
                    deferred = True
                    self.plan = replace(
                        plan,
                        entries=plan.entries[index:],
                        expires=max(plan.expires, self.retry_at + PLAN_LIFETIME),
                    )
                    details.append(f"#{entry.message_id}" + tr(": Telegram asked to delay this edit"))
                details.append(self._flood_wait_text())
                break
            except PostTooLongError as exc:
                failed += 1
                details.append(
                    f"#{entry.message_id}: {exc.code}: "
                    + tr("Telegram rejected the edit because it is too long. Original unchanged.")
                    + "\n"
                    + tr("Tags to add manually: {tags}").format(tags=" ".join(entry.tags))
                )
                continue
            except ArchiveEditRejectedError as exc:
                log.warning("Archive edit rejected (%s)", exc.detail)
                failed += 1
                rejected_streak += 1
                details.append(
                    f"#{entry.message_id}: {exc.detail}: "
                    + tr("Telegram rejected the edit. Original unchanged.")
                    + "\n"
                    + tr("Tags to add manually: {tags}").format(tags=" ".join(entry.tags))
                )
                # Repeated refusals point at the channel or account rather than at one post.
                if rejected_streak >= MAX_REJECTED_EDITS:
                    stopped = True
                    break
                continue
            except Exception as exc:  # noqa: BLE001 - isolate an external operation, without logging its payload
                detail = getattr(exc, "detail", None) or error_name(exc)
                log.warning("Archive edit failed (%s)", detail)
                failed += 1
                details.append(
                    f"#{entry.message_id}" + tr(": Edit failed or could not be verified; stopped") + f" ({detail})"
                )
                stopped = True
                break
        remaining = len(plan.entries) - updated - skipped - failed
        continuation = plan.continuation if remaining == 0 and not stopped else None
        footer = self._continuation_text(plan.channel_id, continuation)
        heading = tr(
            "<b>Archive tagging finished.</b>\nUpdated: {updated}. Skipped: {skipped}. Failed or uncertain: {failed}. Not attempted: {remaining}."
        )
        if deferred:
            heading = tr(
                "<b>Archive tagging paused by Telegram.</b>\nUpdated: {updated}. Skipped: {skipped}. Failed or uncertain: {failed}. Deferred: {remaining}."
            )
            footer = tr("Continue the same approved posts after the pause.")
        try:
            await menu.send_report(
                self.telegram,
                owner,
                heading.format(updated=updated, skipped=skipped, failed=failed, remaining=remaining),
                details,
                footer,
                reply_markup=menu.keyboard(
                    *self._resume_rows(),
                    *self._continuation_rows(plan.channel_id, continuation),
                    [menu.button(tr("↩ Archive"), "menu:archive")],
                    menu.back(),
                ),
            )
        except Exception as exc:
            # Do not retry delivery or discard a deferred plan after a confirmed wait.
            if not flood_wait:
                raise
            log.warning("Archive pause report failed (%s)", type(exc).__name__)
