import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx

from tgtagger.config import Settings
from tgtagger.providers import Provider, gemini_text
from tgtagger.telegram import Telegram, TelegramError


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, method, response, **settings):
        requests = []
        calls = []

        def transport(request):
            requests.append(request)
            return httpx.Response(200, json=response)

        config = replace(
            Settings(gemini_keys=("gem-secret",), openrouter_keys=("or-secret",), textrazor_keys=("tr-secret",)),
            tag_method=method,
            **settings,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
            provider = Provider(config, http, calls.append)
            result = await provider.generate_tags("text", [], ["#AI"])
        return result, requests, calls

    async def test_gemini_filters_unapproved_and_thought(self):
        response = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {"thought": True, "text": "secret thought"},
                            {"text": '{"hashtags":["AI","invented"]}'},
                        ]
                    },
                }
            ]
        }
        result, _, _ = await self.call(1, response)
        self.assertEqual(result, ["#AI"])

    async def test_gemini_key_header_only(self):
        response = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"hashtags":[] }'}]}}]}
        _, requests, _ = await self.call(1, response)
        request = requests[0]
        self.assertEqual((request.headers["x-goog-api-key"], "gem-secret" in str(request.url)), ("gem-secret", False))

    async def test_gemini_structured_output(self):
        _, requests, _ = await self.call(1, {})
        self.assertEqual(json.loads(requests[0].content)["generationConfig"]["responseMimeType"], "application/json")

    def test_gemini_blocked_response(self):
        self.assertIsNone(gemini_text({"promptFeedback": {"blockReason": "SAFETY"}}))

    async def test_openrouter_free_model(self):
        _, requests, _ = await self.call(
            2, {"choices": [{"finish_reason": "stop", "message": {"content": '{"hashtags":["AI"]}'}}]}
        )
        self.assertEqual(json.loads(requests[0].content)["model"], "openrouter/free")

    async def test_openrouter_output_filter(self):
        result, _, _ = await self.call(
            2, {"choices": [{"finish_reason": "stop", "message": {"content": '{"hashtags":["AI","other"]}'}}]}
        )
        self.assertEqual(result, ["#AI"])

    async def test_ollama_output_filter(self):
        result, _, _ = await self.call(3, {"done": True, "response": '{"hashtags":["AI","other"]}'})
        self.assertEqual(result, ["#AI"])

    async def test_textrazor_output_filter(self):
        result, _, _ = await self.call(4, {"response": {"topics": [{"label": "AI"}, {"label": "Other"}]}})
        self.assertEqual(result, ["#AI"])

    async def test_no_allowed_tags_no_provider(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: self.fail("unexpected network"))
        ) as client:
            result = await Provider(Settings(), client, lambda _: None).generate_tags("text", [], [])
        self.assertEqual(result, [])

    async def test_redirect_is_not_followed(self):
        requests = []

        async def handler(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://evil.invalid"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await Provider(Settings(gemini_keys=("key",)), client, lambda _: None).generate_tags("text", [], ["#AI"])
        self.assertEqual(len(requests), 1)

    async def test_summarization_gemini(self):
        response = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "Summary"}]}}]}
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
        ) as client:
            result = await Provider(Settings(gemini_keys=("key",)), client, lambda _: None).summarize("text")
        self.assertEqual(result, "Summary")


class TelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_edit_request_preserves_entity_payload(self):
        requests = []

        def transport(request):
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": {}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            telegram = Telegram(Settings(telegram_token="123:token"), client)
            await telegram.edit(-1001234567890, 1, "hello", entities=[{"type": "bold", "offset": 0, "length": 5}])
        self.assertEqual(json.loads(requests[0].content)["entities"], [{"type": "bold", "offset": 0, "length": 5}])

    async def test_transport_failure_redacts_token(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(403, json={"error": "123:token"}))
        ) as client:
            with self.assertRaises(TelegramError) as caught:
                await Telegram(Settings(telegram_token="123:token"), client).send(42, "hello")
        self.assertNotIn("token", str(caught.exception))


class GeminiContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_schema_includes_exact_allowed_enum(self):
        request_data = []

        def handler(request):
            request_data.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"hashtags":[]}'}]}}]},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await Provider(Settings(gemini_keys=("key",)), client, lambda _: None).generate_tags(
                "text", [], ["#AI", "#Python"]
            )
        self.assertEqual(
            request_data[0]["generationConfig"]["responseSchema"]["properties"]["hashtags"]["items"]["enum"],
            ["#AI", "#Python"],
        )

    async def test_empty_api_key_does_not_make_request(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP request"))
        ) as client:
            result = await Provider(Settings(), client, lambda _: None).generate_tags("text", [], ["#AI"])
        self.assertIsNone(result)

    async def test_invalid_non_https_endpoint_no_request(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP request"))
        ) as client:
            result = await Provider(
                Settings(gemini_keys=("key",), gemini_url="http://example.invalid"), client, lambda _: None
            ).generate_tags("text", [], ["#AI"])
        self.assertIsNone(result)

    async def test_gemini_transient_retry_bounded(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await Provider(Settings(gemini_keys=("key",)), client, lambda _: None, pause=AsyncMock()).generate_tags(
                "text", [], ["#AI"]
            )
        self.assertEqual(len(calls), 2)

    async def test_gemini_rate_limit_waits_as_requested_unless_daily_quota_is_spent(self):
        for quota, expected in (("PerMinute", [(36.0,)]), ("PerDay", [])):
            with self.subTest(quota=quota):
                pause = AsyncMock()
                details = [{"violations": [{"quotaId": f"Requests{quota}"}]}, {"retryDelay": "36s"}]
                transport = httpx.MockTransport(
                    lambda _, details=details: httpx.Response(429, json={"error": {"details": details}})
                )
                async with httpx.AsyncClient(transport=transport) as client:
                    await Provider(Settings(gemini_keys=("key",)), client, lambda _: None, pause=pause).generate_tags(
                        "text", [], ["#AI"]
                    )
                self.assertEqual([call.args for call in pause.await_args_list], expected)

    async def test_auth_failure_no_retry(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(401)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await Provider(Settings(gemini_keys=("key",)), client, lambda _: None).generate_tags("text", [], ["#AI"])
        self.assertEqual(len(calls), 1)
