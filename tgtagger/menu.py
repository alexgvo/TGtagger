"""Small Telegram inline navigation and plain-language prompts."""

import asyncio
from html import escape

from .i18n import tr
from .tags import utf16_length

HOME = (
    "🏷 <b>TG Tagger</b>\n\n"
    "Give your posts the right hashtags, without creating a forest of new ones.\n\n"
    "✍️ Send text or a link here to get matching tags.\n"
    "📣 Connect a channel to tag new posts automatically.\n"
    "🗂 Use the archive to organize older posts, with a preview before any change.\n\n"
    "Choose what you would like to do:"
)
HELP = (
    "💡 <b>How to use TG Tagger</b>\n\n"
    "<b>Get tags:</b> send text, a caption or a link here.\n"
    "<b>Connect a channel:</b> open Channels for the steps.\n"
    "<b>Daily usage:</b> view the Usage screen.\n"
    "<b>Summaries:</b> turn short link summaries on or off.\n"
    "The owner manages the tag vocabulary and archived posts. Existing commands remain available."
)
CONNECT = (
    "📣 <b>Connect a channel</b>\n\n"
    "1. Add TG Tagger as an administrator with permission to edit messages.\n"
    "2. Enable signed messages and author profiles in your channel.\n"
    "3. Send <code>/connect</code> as yourself in the channel.\n\n"
    "To disconnect or claim a channel, use <code>/disconnect</code> or <code>/claim</code> in that channel."
)
TAG_INPUT = (
    "✏️ <b>Replace your tag list</b>\n\n"
    "Send the complete list separated by spaces, commas or new lines. For example:\n"
    "<code>#AI #Python #DevOps</code>\n\n"
    "This replaces the current list. Cancel to leave it unchanged."
)
ARCHIVE_INPUT = (
    "🗂 <b>Select old posts</b>\n\n"
    "Send the first and last message IDs, separated by a space. For example: <code>48 57</code>.\n"
    "The last number in a Telegram post link is its message ID. Large ranges are processed in pages."
)


def button(text, action):
    return {"text": text, "callback_data": action}


def keyboard(*rows):
    return {"inline_keyboard": [list(row) for row in rows]}


def back():
    return [button(tr("↩ Main menu"), "menu:home")]


CHANNEL_PAGE_SIZE = 10
REPORT_PAGE_UNITS = 3500


def pagination(page: str, offset: int, has_next: bool):
    buttons = []
    if offset:
        buttons.append(button(tr("◀ Previous"), f"menu:{page}:{max(0, offset - CHANNEL_PAGE_SIZE)}"))
    if has_next:
        buttons.append(button(tr("Next ▶"), f"menu:{page}:{offset + CHANNEL_PAGE_SIZE}"))
    return [buttons] if buttons else []


def escaped_text_pages(text: str) -> list[str]:
    """Prepare plain report text before HTML escaping, without splitting an HTML entity."""
    pages, pieces = [], []
    units = 0
    for char in text:
        escaped = escape(char)
        size = utf16_length(escaped)
        if units + size > REPORT_PAGE_UNITS:
            pages.append("".join(pieces))
            pieces, units = [], 0
        pieces.append(escaped)
        units += size
    if pieces:
        pages.append("".join(pieces))
    return pages


async def send_report(telegram, user_id: int, heading: str, lines: list[str], footer: str, **kwargs):
    """Split technical reports, never the source post; display actions on the final page."""
    if any(utf16_length(part) > REPORT_PAGE_UNITS for part in [heading, *lines, footer]):
        raise ValueError("Unprepared oversized report part")
    current = heading
    for line in [*lines, footer]:
        if not line:
            continue
        if current and utf16_length(current + "\n" + line) > REPORT_PAGE_UNITS:
            await telegram.send(user_id, current, link_preview_options={"is_disabled": True})
            # Telegram limits message delivery per chat; pace only technical report pages.
            await asyncio.sleep(1)
            current = ""
        current = current + ("\n" if current else "") + line
    await telegram.send(user_id, current, **kwargs)


def home_keyboard(owner: bool, statistics: bool):
    rows = [
        [button(tr("📣 Channels"), "menu:channels"), button(tr("📊 Usage"), "menu:usage")],
        [button(tr("📝 Summaries"), "menu:summary"), button(tr("❔ Help"), "menu:help")],
        [button(tr("🌐 Language"), "menu:language")],
    ]
    if owner:
        rows.append([button(tr("🏷 Manage tags"), "menu:tags"), button(tr("🗂 Archive"), "menu:archive")])
        if statistics:
            rows.append([button(tr("📈 Statistics"), "menu:stats")])
    return keyboard(*rows)
