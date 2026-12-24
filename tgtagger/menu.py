"""Small Telegram inline navigation and plain-language prompts."""

from .i18n import tr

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
    "The last number in a Telegram post link is its message ID. Select at most 10 consecutive IDs."
)


def button(text, action):
    return {"text": text, "callback_data": action}


def keyboard(*rows):
    return {"inline_keyboard": [list(row) for row in rows]}


def back():
    return [button(tr("↩ Main menu"), "menu:home")]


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
