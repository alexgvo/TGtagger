"""Offline acceptance using production polling, Telegram HTTP adapter, Gemini, and SQLite."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from tgtagger.__main__ import run
from tgtagger.config import Settings
from tgtagger.storage import Store

OWNER = 42
BOT = 1234
CHANNEL = -1001234567890


def private(update_id, text, *, user=OWNER):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "chat": {"type": "private", "id": user},
            "from": {"id": user},
            "text": text,
        },
    }


def channel(update_id, message_id, text, **fields):
    return {
        "update_id": update_id,
        "channel_post": {
            "message_id": message_id,
            "chat": {"type": "channel", "id": CHANNEL, "title": "Test"},
            "text": text,
            **fields,
        },
    }


class AcceptanceFixture:
    def __init__(self, updates):
        self.updates = updates
        self.offsets = []
        self.requests = []
        self.provider_calls = 0

    async def transport(self, request):
        payload = json.loads(request.content)
        if request.url.host == "generativelanguage.googleapis.com":
            self.provider_calls += 1
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"parts": [{"text": '{"hashtags":["Python","invented","python"]}'}]},
                        }
                    ]
                },
            )
        assert request.url.host == "api.telegram.org", "unexpected network destination"
        method = request.url.path.rsplit("/", 1)[-1]
        self.requests.append((method, payload))
        if method == "getUpdates":
            self.offsets.append(payload.get("offset"))
            if len(self.offsets) > 1:
                raise asyncio.CancelledError
            result = self.updates
        elif method == "getMe":
            result = {"id": BOT, "is_bot": True, "username": "FixtureBot"}
        elif method == "getChatMember":
            result = {
                "status": "creator" if payload["user_id"] == OWNER else "administrator",
                "can_edit_messages": True,
            }
        elif method == "sendMessage":
            result = {"message_id": 9000 + len(self.requests)}
        else:
            result = True
        return httpx.Response(200, json={"ok": True, "result": result})


class RuntimeAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def execute(self, updates, **settings):
        fixture = AcceptanceFixture(updates)
        config = Settings(telegram_token="fixture-token", admin_id=OWNER, gemini_keys=("fixture-key",), **settings)
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "acceptance.sqlite"
            actual_client = httpx.AsyncClient

            def client(**kwargs):
                return actual_client(transport=httpx.MockTransport(fixture.transport), **kwargs)

            with patch("httpx.AsyncClient", side_effect=client), self.assertRaises(asyncio.CancelledError):
                await run(config, database)
            with Store(database, config) as store:
                persisted = {
                    "tags": store.get_allowed_tags(),
                    "owner": store.channel_owner(CHANNEL),
                    "usage": store.usage(CHANNEL, channel=True),
                }
        return fixture, persisted

    def scenario(self):
        keyboard = {"inline_keyboard": [[{"text": "Link", "url": "https://example.invalid"}]]}
        post = channel(3, 10, "Python 🐍", entities=[{"type": "bold", "offset": 0, "length": 6}], reply_markup=keyboard)
        updates = [
            private(1, "/tags set #Python"),
            channel(2, 9, "/connect", **{"from": {"id": OWNER}}),
            post,
            {**post, "update_id": 4},
        ]
        return updates, keyboard

    async def test_complete_polling_flow_persists_owner_and_tags(self):
        updates, _ = self.scenario()
        _, stored = await self.execute(updates)
        self.assertEqual(stored, {"tags": ["#Python"], "owner": OWNER, "usage": 1})

    async def test_complete_polling_flow_preserves_original_entities_and_keyboard(self):
        updates, keyboard = self.scenario()
        fixture, _ = await self.execute(updates)
        edits = [payload for method, payload in fixture.requests if method == "editMessageText"]
        self.assertEqual(
            edits,
            [
                {
                    "chat_id": CHANNEL,
                    "message_id": 10,
                    "text": "Python 🐍\n\n#Python",
                    "entities": [
                        {"type": "bold", "offset": 0, "length": 6},
                        {"type": "hashtag", "offset": 11, "length": 7},
                    ],
                    "reply_markup": keyboard,
                }
            ],
        )

    async def test_complete_polling_flow_deduplicates_before_provider(self):
        updates, _ = self.scenario()
        fixture, _ = await self.execute(updates)
        self.assertEqual(fixture.provider_calls, 1)

    async def test_complete_polling_flow_acknowledges_last_update(self):
        updates, _ = self.scenario()
        fixture, _ = await self.execute(updates)
        self.assertEqual(fixture.offsets, [None, 5])

    async def test_complete_polling_flow_rejects_nonowner_tag_change(self):
        _, stored = await self.execute([private(1, "/tags set #Python"), private(2, "/tags clear", user=99)])
        self.assertEqual(stored["tags"], ["#Python"])

    async def test_complete_polling_flow_reserves_only_available_quota(self):
        updates, _ = self.scenario()
        updates[1]["channel_post"]["from"] = {"id": 99}
        updates.append(channel(5, 11, "Second post"))
        fixture, _ = await self.execute(updates, daily_rate_limit=1)
        self.assertEqual(fixture.provider_calls, 1)
