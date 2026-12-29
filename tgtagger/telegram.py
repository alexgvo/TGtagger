"""Small async Bot API adapter with bounded requests and no credential logging."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings

log = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    def __init__(self, status: int = 0):
        self.status = status
        super().__init__(f"Telegram request failed ({status or 'network'})")


class PostTooLongError(TelegramError):
    code = "POST_TOO_LONG"

    def __init__(self):
        super().__init__(400)


def _request_error(method: str, status: int, description: object) -> TelegramError:
    length_errors = {
        "bad request: message is too long",
        "bad request: message caption is too long",
        "bad request: text is too long",
        "bad request: caption is too long",
    }
    if (
        method in ("editMessageText", "editMessageCaption")
        and status == 400
        and isinstance(description, str)
        and description.casefold() in length_errors
    ):
        return PostTooLongError()
    return TelegramError(status)


class Telegram:
    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        url = urlsplit(settings.telegram_url)
        if url.scheme != "https" or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise ValueError("Invalid Telegram API URL")
        self.base_url = settings.telegram_url.rstrip("/") + "/bot" + settings.telegram_token
        self.client = client
        self._concurrency = asyncio.Semaphore(20)
        self._identity: dict | None = None

    async def request(
        self, method: str, payload: dict[str, Any] | None = None, *, files=None, timeout: float = 30
    ) -> Any:
        async with self._concurrency:
            try:
                options = (
                    {"json": payload or {}}
                    if files is None
                    else {
                        "data": {
                            key: json.dumps(value, ensure_ascii=False)
                            if isinstance(value, (dict, list, bool))
                            else str(value)
                            for key, value in (payload or {}).items()
                        },
                        "files": files,
                    }
                )
                response = await self.client.post(
                    f"{self.base_url}/{method}", **options, follow_redirects=False, timeout=timeout
                )
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict) or result.get("ok") is not True:
                    status = result.get("error_code", 0) if isinstance(result, dict) else 0
                    status = status if isinstance(status, int) and 100 <= status <= 599 else 0
                    description = result.get("description") if isinstance(result, dict) else None
                    raise _request_error(method, status, description)
                return result.get("result")
            except httpx.HTTPStatusError as exc:
                try:
                    error = exc.response.json()
                except ValueError:
                    error = None
                description = error.get("description") if isinstance(error, dict) else None
                raise _request_error(method, exc.response.status_code, description) from None
            except (httpx.RequestError, ValueError):
                raise TelegramError() from None

    async def send(self, chat_id: int, text: str, **kwargs):
        return await self.request("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML", **kwargs})

    async def delete(self, chat_id: int, message_id: int):
        return await self.request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    async def answer(self, callback_id: str, text: str = "", *, alert=False):
        return await self.request(
            "answerCallbackQuery", {"callback_query_id": callback_id, "text": text, "show_alert": alert}
        )

    async def edit(self, chat_id: int, message_id: int, text: str, *, caption=False, **kwargs):
        method, key = ("editMessageCaption", "caption") if caption else ("editMessageText", "text")
        return await self.request(method, {"chat_id": chat_id, "message_id": message_id, key: text, **kwargs})

    async def member(self, chat_id: int | str, user_id: int):
        return await self.request("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    async def identity(self) -> dict:
        if self._identity is None:
            self._identity = await self.request("getMe")
        return self._identity

    async def bot_id(self) -> int:
        return (await self.identity())["id"]

    async def can_edit(self, channel_id: int, user_id: int) -> bool:
        try:
            user = await self.member(channel_id, user_id)
            bot = await self.member(channel_id, await self.bot_id())
            return (
                user["status"] in ("administrator", "creator")
                and (user["status"] == "creator" or user.get("can_edit_messages") is True)
                and bot["status"] == "administrator"
                and bot.get("can_edit_messages") is True
            )
        except (TelegramError, KeyError, TypeError):
            return False

    async def send_photo(self, chat_id: int, image: Path, caption: str, **kwargs):
        with image.open("rb") as stream:
            return await self.request(
                "sendPhoto",
                {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML", **kwargs},
                files={"photo": (image.name, stream, "image/png")},
            )

    async def updates(self, offset: int | None):
        payload = {"timeout": 25, "allowed_updates": ["message", "channel_post", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return await self.request("getUpdates", payload, timeout=35)
