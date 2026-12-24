"""Telegram update routing and workflows. External services are injected."""

import asyncio
import logging
import re
import time
from html import escape

from . import menu
from .archive import parse_range
from .channel_posts import append_tags
from .content import extract_urls
from .tags import (
    TagValidationError,
    filter_tags,
    is_owner_private_message,
    parse_tags,
    strip_generated_markers,
    utf16_length,
)
from .telegram import TelegramError

log = logging.getLogger(__name__)
TAG_HELP = "<b>/tags</b> — view tags\n<b>/tags set #AI #DevOps #Python</b> — replace list\n<b>/tags clear</b> — disable tagging"


class Bot:
    def __init__(self, settings, store, telegram, provider, content, archive, statistics=None):
        self.settings = settings
        self.store = store
        self.telegram = telegram
        self.provider = provider
        self.content = content
        self.archive = archive
        self.statistics = statistics
        self._updates = asyncio.Semaphore(8)
        self.owner_prompt = None

    async def dispatch(self, update: dict):
        async with self._updates:
            try:
                if message := update.get("message"):
                    if message.get("chat", {}).get("type") == "private":
                        await self.private(message)
                elif post := update.get("channel_post"):
                    await self.channel(post)
                elif callback := update.get("callback_query"):
                    await self.callback(callback)
            except Exception as exc:  # noqa: BLE001 - isolate an external operation, without logging its payload
                log.error("Update processing failed (%s)", type(exc).__name__)

    async def _sponsor(self, user_id: int) -> bool:
        if not self.settings.sponsor_enabled:
            return True
        try:
            member = await self.telegram.member(self.settings.sponsor_channel_id, user_id)
            if isinstance(member, dict) and (
                member.get("status") in ("member", "administrator", "creator")
                or (member.get("status") == "restricted" and member.get("is_member") is True)
            ):
                return True
        except TelegramError:
            pass
        await self.telegram.send(
            user_id,
            "🔒 <b>One last step</b>\n\nSubscribe to the channel to use TG Tagger, then check your subscription.",
            reply_markup=menu.keyboard(
                [{"text": "📣 Subscribe", "url": self.settings.sponsor_channel_link}],
                [menu.button("✅ Check subscription", "menu:sponsor_check")],
            ),
        )
        return False

    def _register_user(self, sender: dict):
        self.store.register_user(
            sender["id"],
            (sender.get("first_name", "") + " " + sender.get("last_name", "")).strip(),
            sender.get("username", ""),
        )

    async def _tags(self, message):
        sender_id = message["from"]["id"]
        if not is_owner_private_message(message, self.settings.admin_id):
            await self.telegram.send(sender_id, "Access denied. Only the bot owner can configure tags.")
            return
        argument = message["text"].split(maxsplit=1)[1] if len(message["text"].split(maxsplit=1)) == 2 else ""
        try:
            if argument == "clear":
                tags = self.store.replace_allowed_tags([])
            elif re.match(r"^set(?:\s|$)", argument):
                tags = self.store.replace_allowed_tags(parse_tags(argument[3:]))
            elif not argument:
                tags = self.store.get_allowed_tags()
            else:
                await self.telegram.send(sender_id, TAG_HELP)
                return
            description = " ".join(tags) if tags else "No allowed tags configured. Automatic tagging is disabled."
            await self.telegram.send(sender_id, description + "\n\n" + TAG_HELP)
        except TagValidationError as exc:
            await self.telegram.send(sender_id, escape(str(exc)) + "\n\n" + TAG_HELP)

    def _set_prompt(self, kind, value=None):
        self.owner_prompt = (kind, value, time.monotonic() + 600)

    def _prompt(self):
        if self.owner_prompt and time.monotonic() < self.owner_prompt[2]:
            return self.owner_prompt
        self.owner_prompt = None
        return None

    async def _owner_input(self, message):
        was_prompting = self.owner_prompt is not None
        prompt = self._prompt()
        user_id = message["from"]["id"]
        if prompt is None:
            if was_prompting:
                await self.telegram.send(
                    user_id, "This selection expired. Reopen the main menu.", reply_markup=menu.keyboard(menu.back())
                )
            return was_prompting
        if not is_owner_private_message(message, self.settings.admin_id):
            await self.telegram.send(user_id, "Send your own text or cancel.", reply_markup=menu.keyboard(menu.back()))
            return True
        kind, value, _ = prompt
        if kind == "tags":
            try:
                tags = parse_tags(message["text"])
            except TagValidationError as exc:
                await self.telegram.send(user_id, escape(str(exc)), reply_markup=menu.keyboard(menu.back()))
                return True
            self.owner_prompt = None
            self.store.replace_allowed_tags(tags)
            text, markup = self.menu_screen(user_id, "tags")
            await self.telegram.send(user_id, "✅ Tags updated.\n\n" + text, reply_markup=markup)
            return True
        if kind == "archive":
            ids = message["text"].split()
            if parse_range(["preview", str(value), *ids]) is None:
                await self.telegram.send(user_id, menu.ARCHIVE_INPUT, reply_markup=menu.keyboard(menu.back()))
                return True
            self.owner_prompt = None
            await self.archive.handle(dict(message, text=f"/archive preview {value} {' '.join(ids)}"))
            return True
        await self.telegram.send(
            user_id, "Confirm the clear action using its button, or cancel.", reply_markup=menu.keyboard(menu.back())
        )
        return True

    def usage_text(self, user_id):
        lines = [
            f"📊 <b>Daily usage</b>\nReset: 00:00 UTC.\nChat: {self.store.usage(user_id)}/{self.settings.daily_rate_limit}"
        ]
        lines.extend(
            f"{escape(row['channel_name'])}: {self.store.usage(row['channel_id'], channel=True)}/{self.settings.daily_rate_limit}"
            for row in self.store.user_channels(user_id)
        )
        return "\n".join(lines)

    def menu_screen(self, user_id, page):
        home = menu.keyboard(menu.back())
        owner = user_id == self.settings.admin_id
        if page == "home":
            return menu.HOME, menu.home_keyboard(owner, bool(self.statistics))
        if page == "help":
            return menu.HELP, home
        if page == "usage":
            return self.usage_text(user_id), home
        if page == "connect":
            return menu.CONNECT, menu.keyboard([menu.button("↩ Channels", "menu:channels")], menu.back())
        if page == "channels":
            rows = self.store.user_channels(user_id)
            channels = "\n".join(
                f"• {escape(row['channel_name'] or str(row['channel_id']))}: <code>{row['channel_id']}</code>"
                for row in rows
            )
            return (
                "📣 <b>Connected channels</b>\n" + (channels or "No connected channels yet."),
                menu.keyboard([menu.button("➕ Connect or disconnect", "menu:connect")], menu.back()),
            )
        if page == "summary":
            return self.summary_menu(user_id)
        if not owner:
            return None
        if page == "tags":
            tags = self.store.get_allowed_tags()
            text = "🏷 <b>Allowed tags</b>\n\n" + (
                " ".join(tags) if tags else "No tags configured. Automatic tagging is disabled."
            )
            return text, menu.keyboard(
                [menu.button("✏ Replace list", "menu:tags_edit")],
                [menu.button("🗑 Clear all", "menu:tags_clear")],
                menu.back(),
            )
        if page == "archive":
            if not self.settings.archive_enabled:
                return "🗂 <b>Archive</b>\nArchive tagging is not configured.", home
            channels = [row for row in self.store.user_channels(user_id) if row["is_active"]]
            rows = [
                [
                    menu.button(
                        row["channel_name"][:40] or str(row["channel_id"]), f"menu:archive_channel:{row['channel_id']}"
                    )
                ]
                for row in channels
            ]
            text = "🗂 <b>Archive tagging</b>\nChoose a connected channel. Changes are previewed before you apply them."
            if not rows:
                text += "\nNo active channels connected."
            return text, menu.keyboard(*rows, menu.back())
        return None

    async def _send_menu(self, user_id, page):
        screen = self.menu_screen(user_id, page)
        if screen is None:
            await self.telegram.send(user_id, "Access denied.")
            return
        text, markup = screen
        await self.telegram.send(user_id, text, reply_markup=markup)

    async def private(self, message: dict):
        sender = message.get("from") or {}
        user_id = sender.get("id")
        chat_id = message["chat"]["id"]
        if not user_id or user_id != chat_id or sender.get("is_bot"):
            return
        text = message.get("text") or message.get("caption") or ""
        if not text.strip():
            return
        parts = text.split(maxsplit=1)
        command = parts[0]
        argument = parts[1] if len(parts) == 2 else ""
        if command.startswith("/") and "@" in command:
            command, addressed = command.split("@", 1)
            if addressed.casefold() != (await self.telegram.identity()).get("username", "").casefold():
                return
            message = dict(message, text=command + (" " + argument if argument else ""))
        elif not command.startswith("/"):
            command = ""
        if command and user_id == self.settings.admin_id:
            self.owner_prompt = None
        if command == "/tags" and isinstance(message.get("text"), str):
            if await self._sponsor(user_id):
                await self._tags(message)
            return
        if command == "/archive" and isinstance(message.get("text"), str):
            if await self._sponsor(user_id):
                await self.archive.handle(message)
            return
        self._register_user(sender)
        if command in ("/start", "/help", "/commands", "/faq"):
            if await self._sponsor(user_id):
                await self._send_menu(user_id, "home" if command == "/start" else "help")
            return
        if command in ("/connect", "/disconnect", "/claim"):
            await self.telegram.send(user_id, "Use that command in the channel, with author profiles enabled.")
            return
        if not await self._sponsor(user_id):
            return
        if command in ("/tokens", "/channels", "/summary"):
            await self._send_menu(
                user_id, {"/tokens": "usage", "/channels": "channels", "/summary": "summary"}[command]
            )
        elif command in ("/stats", "/reachability", "/broadcast"):
            if not is_owner_private_message(message, self.settings.admin_id):
                await self.telegram.send(user_id, "Access denied.")
                return
            if command == "/stats" and self.statistics:
                await self.statistics.show(user_id)
            elif command == "/reachability":
                await self.reachability(user_id, argument.strip())
            elif command == "/broadcast":
                await self.broadcast(user_id, argument.strip())
        elif command:
            await self.telegram.send(user_id, "Unknown command. Use /commands.")
        else:
            if user_id == self.settings.admin_id and await self._owner_input(message):
                return
            await self.tag_message(message, user_id)

    async def channel(self, post: dict):
        chat = post.get("chat", {})
        channel_id = chat.get("id")
        if chat.get("type") != "channel" or not channel_id:
            return
        text = post.get("text") or post.get("caption") or ""
        if not text.strip():
            return
        command = text.split()[0] if text.startswith("/") else ""
        if "@" in command:
            command, addressed = command.split("@", 1)
            if addressed.casefold() != (await self.telegram.identity()).get("username", "").casefold():
                return
        if command in ("/tags", "/archive"):
            return
        if command in ("/connect", "/disconnect", "/claim"):
            await self.channel_command(post, command)
            return
        if command:
            return
        owner = self.store.channel_owner(channel_id)
        if owner is None:
            return
        if await self._sponsor(owner):
            await self.tag_message(post, owner, channel=True)

    async def channel_command(self, post, command):
        chat = post["chat"]
        channel_id = chat["id"]
        sender = post.get("from") or {}
        user_id = sender.get("id")
        if not user_id or sender.get("is_bot") or post.get("sender_chat") or post.get("forward_origin"):
            await self.telegram.send(channel_id, "Enable signed messages and author profiles before connecting.")
            return
        if not await self.telegram.can_edit(channel_id, user_id):
            return
        if command != "/disconnect" and not await self._sponsor(user_id):
            return
        self._register_user(sender)
        self.store.register_channel(channel_id, chat.get("title", ""), chat.get("username", ""))
        owner = self.store.channel_owner(channel_id)
        if command == "/connect":
            success = owner == user_id or (owner is None and self.store.connect_channel(user_id, channel_id))
        elif command == "/claim":
            success = owner == user_id or self.store.claim_channel(user_id, channel_id)
        else:
            success = self.store.disconnect_channel(user_id, channel_id)
        if success and command != "/disconnect":
            self.store.set_channel_active(channel_id, True)
        await self.telegram.send(
            user_id,
            f"{command[1:].capitalize()} completed."
            if success
            else "Channel operation rejected. Check ownership and connection limits.",
        )

    async def tag_message(self, message: dict, user_id: int, *, channel=False):
        allowed = self.store.get_allowed_tags()
        if not allowed or not self.settings.max_tags_per_post:
            await self.telegram.send(user_id, "Automatic tagging is disabled. No allowed tags are configured.")
            return
        chat_id = message["chat"]["id"]
        message_id = message["message_id"]
        caption = not bool(message.get("text"))
        text = message.get("caption" if caption else "text", "")
        entities = message.get("caption_entities" if caption else "entities", [])
        if channel and utf16_length(text) >= (
            self.settings.max_caption_chars if caption else self.settings.max_post_chars
        ):
            await self.telegram.send(user_id, "Post exceeds the configured character limit. Original unchanged.")
            return
        reserve = self.store.reserve_channel if channel else self.store.reserve_user
        refund = self.store.refund_channel if channel else self.store.refund_user
        reservation = reserve(chat_id, message_id)
        if reservation is None:
            if self.store.already_processed(chat_id, message_id, channel=channel):
                return
            await self.telegram.send(user_id, "Daily request limit reached. Use /tokens.")
            return
        provider_started = False
        progress = None
        try:
            try:
                progress = await self.telegram.send(user_id, "⏳ Processing your request…")
            except TelegramError:
                log.warning("Progress notification unavailable")
            links = await self.content.fetch(text, entities)
            urls = extract_urls(text, entities, self.settings.max_links)
            if len(urls) == 1 and text.strip() == urls[0] and not any(link.content for link in links):
                await self.telegram.send(user_id, "Unable to retrieve content from the link. Original unchanged.")
                return
            provider_started = True
            candidates = await self.provider.generate_tags(text, links, allowed)
            if candidates is None:
                await self.telegram.send(user_id, "Tag generation failed. Original unchanged.")
                return
            tags = filter_tags(candidates, self.store.get_allowed_tags())[: self.settings.max_tags_per_post]
            if not tags:
                await self.telegram.send(user_id, "No matching allowed tags. Original unchanged.")
                return
            actor = self.store.channel(chat_id) if channel else self.store.user(chat_id)
            summary = ""
            if (
                self.settings.summary_enabled
                and actor
                and actor["summary_feature"]
                and links
                and links[0].summarizable
                and len(links[0].content) >= 100
            ):
                generated = await self.provider.summarize(
                    links[0].content, links[0].source, "caption" if caption else "text"
                )
                if isinstance(generated, str):
                    summary = "AI-generated summary (check important info): " + strip_generated_markers(generated)
            # Never trust the stale allowlist or ownership after a provider call.
            current_allowed = self.store.get_allowed_tags()
            usage = self.store.usage(chat_id, channel=channel)
            if channel:
                if self.store.channel_owner(chat_id) != user_id:
                    return
                edit = append_tags(message, candidates, current_allowed, self.settings.max_tags_per_post, summary)
                summary_separate = False
                if edit is None and summary:
                    edit = append_tags(message, candidates, current_allowed, self.settings.max_tags_per_post)
                    summary_separate = edit is not None
                if not edit:
                    await self.telegram.send(user_id, "No new matching tags or post too long. Original unchanged.")
                    return
                await self.telegram.edit(chat_id, message_id, **edit)
                notice = f"Post edited. Tokens used: {usage}/{self.settings.daily_rate_limit}."
                if summary_separate:
                    notice += "\n\n" + escape(summary[:3000])
            else:
                tags = filter_tags(candidates, current_allowed)[: self.settings.max_tags_per_post]
                if not tags:
                    await self.telegram.send(user_id, "No matching allowed tags. Original unchanged.")
                    return
                notice = (
                    " ".join(tags)
                    + ("\n\n" + escape(summary[:3000]) if summary else "")
                    + f"\n\nTokens used: {usage}/{self.settings.daily_rate_limit}."
                )
            await self.telegram.send(user_id, notice)
        except TelegramError:
            log.warning("Tag response could not be delivered")
        finally:
            if not provider_started:
                refund(chat_id, reservation)
            if progress and progress.get("message_id"):
                try:
                    await self.telegram.delete(user_id, progress["message_id"])
                except TelegramError:
                    log.warning("Progress notification cleanup failed")

    async def tokens(self, user_id):
        await self._send_menu(user_id, "usage")

    async def channels(self, user_id):
        await self._send_menu(user_id, "channels")

    def summary_menu(self, user_id):
        rows = [(user_id, "Private chat", self.store.user(user_id)["summary_feature"])]
        rows.extend(
            (row["channel_id"], row["channel_name"], row["summary_feature"])
            for row in self.store.user_channels(user_id)
        )
        lines, keyboard = [], []
        for entity_id, name, enabled in rows:
            lines.append(f"{escape(name)}: {'enabled' if enabled else 'disabled'}")
            keyboard.append(
                [{"text": ("Disable " if enabled else "Enable ") + name[:40], "callback_data": f"/summary {entity_id}"}]
            )
        return "📝 <b>Summary settings</b>\n" + "\n".join(lines), menu.keyboard(*keyboard, menu.back())

    async def _menu_callback(self, sender, message, data):
        user_id = sender["id"]
        owner = user_id == self.settings.admin_id
        self._register_user(sender)
        page = data.removeprefix("menu:")
        if page == "sponsor_check":
            page = "home"
        if owner and page == "tags_edit":
            self._set_prompt("tags")
            screen = menu.TAG_INPUT, menu.keyboard(menu.back())
        elif owner and page == "tags_clear":
            self._set_prompt("clear")
            screen = (
                "⚠️ Clear every allowed tag? Automatic tagging will stop.",
                menu.keyboard([menu.button("Confirm clear", "menu:confirm_clear")], menu.back()),
            )
        elif owner and page == "confirm_clear":
            prompt = self._prompt()
            if not prompt or prompt[0] != "clear":
                return False
            self.owner_prompt = None
            self.store.replace_allowed_tags([])
            screen = self.menu_screen(user_id, "tags")
        elif owner and page.startswith("archive_channel:"):
            try:
                channel_id = int(page.split(":", 1)[1])
            except ValueError:
                return False
            channel = self.store.channel(channel_id)
            if (
                not self.settings.archive_enabled
                or not channel
                or not channel["is_active"]
                or self.store.channel_owner(channel_id) != user_id
            ):
                return False
            self._set_prompt("archive", channel_id)
            screen = menu.ARCHIVE_INPUT, menu.keyboard([menu.button("↩ Archive", "menu:archive")], menu.back())
        elif owner and page == "stats" and self.statistics:
            self.owner_prompt = None
            await self.statistics.show(user_id)
            return True
        else:
            screen = self.menu_screen(user_id, page)
            if screen is None:
                return False
            if owner:
                self.owner_prompt = None
        text, markup = screen
        await self.telegram.edit(user_id, message["message_id"], text, parse_mode="HTML", reply_markup=markup)
        return True

    async def callback(self, query):
        sender = query.get("from") or {}
        sender_id = sender.get("id")
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        data = query.get("data") or ""
        if chat.get("type") != "private" or not sender_id or sender.get("is_bot") or sender_id != chat.get("id"):
            await self.telegram.answer(query["id"], "Access denied.", alert=True)
            return
        if not await self._sponsor(sender_id):
            await self.telegram.answer(query["id"], "Subscribe first.", alert=True)
            return
        args = data.split()
        archive_action = re.fullmatch(r"archive:(apply|cancel):([0-9a-f]{16})", data)
        if data.startswith("menu:"):
            if not await self._menu_callback(sender, message, data):
                await self.telegram.answer(query["id"], "Access denied or expired action.", alert=True)
                return
        elif archive_action and sender_id == self.settings.admin_id:
            self.owner_prompt = None
            await self.telegram.answer(query["id"])
            await self.archive.handle(
                {"from": sender, "chat": chat, "text": f"/archive {archive_action[1]} {archive_action[2]}"}
            )
            return
        elif len(args) == 2 and args[0] == "/summary":
            try:
                target = int(args[1])
                state = self.store.toggle_summary(sender_id, target)
            except ValueError:
                state = None
            if state is None:
                await self.telegram.answer(query["id"], "Access denied.", alert=True)
                return
            text, markup = self.summary_menu(sender_id)
            await self.telegram.edit(sender_id, message["message_id"], text, parse_mode="HTML", reply_markup=markup)
        elif args and args[0] in ("/stats", "/toggle") and sender_id == self.settings.admin_id and self.statistics:
            await self.statistics.callback(sender_id, data)
        else:
            await self.telegram.answer(query["id"], "This action is no longer available.", alert=True)
            return
        await self.telegram.answer(query["id"])

    async def reachability(self, owner, argument):
        entities = []
        if argument != "-c":
            entities.extend((False, row["user_id"]) for row in self.store.all_users())
        if argument != "-u":
            entities.extend((True, row["channel_id"]) for row in self.store.all_channels())
        for channel, chat_id in entities:
            try:
                await self.telegram.request("sendChatAction", {"chat_id": chat_id, "action": "typing"})
                active = True
            except TelegramError as exc:
                if exc.status not in (400, 403):
                    continue
                active = False
            (self.store.set_channel_active if channel else self.store.set_user_active)(chat_id, active)
        await self.telegram.send(owner, "Reachability check finished.")

    async def broadcast(self, owner, text):
        if not text:
            await self.telegram.send(owner, "Usage: /broadcast MESSAGE")
            return
        sent = failed = 0
        for row in self.store.all_users():
            if not row["is_active"]:
                continue
            try:
                await self.telegram.send(row["user_id"], escape(text))
                sent += 1
            except TelegramError:
                failed += 1
            await asyncio.sleep(0.1)
        await self.telegram.send(owner, f"Broadcast finished: {sent} sent, {failed} failed.")
