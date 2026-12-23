"""Actual loopback HTTP streaming fixture with a test-only resolver."""

import socket
import unittest

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver

from hypertag.config import Settings
from hypertag.content import ContentFetcher, UnsafeURL


class FixtureResolver(AbstractResolver):
    def __init__(self, port):
        self.port = port

    async def resolve(self, host, port=0, family=socket.AF_INET):
        assert host == "fixture.example", host
        return [
            {
                "hostname": host,
                "host": "127.0.0.1",
                "port": self.port,
                "family": socket.AF_INET,
                "proto": socket.IPPROTO_TCP,
                "flags": socket.AI_NUMERICHOST,
            }
        ]

    async def close(self):
        pass


class ContentTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []

        async def route(request):
            self.requests.append(request.path)
            if request.path == "/redirect":
                return web.Response(status=302, headers={"Location": "/split"})
            if request.path == "/loop":
                return web.Response(status=302, headers={"Location": "/loop"})
            if request.path == "/unsafe":
                return web.Response(status=302, headers={"Location": "http://127.0.0.1/"})
            if request.path == "/large":
                return web.Response(body=b"x" * 1000)
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write("Привет".encode()[:3])
            await response.write("Привет".encode()[3:])
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_get("/{path}", route)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.addAsyncCleanup(self.runner.cleanup)
        port = site._server.sockets[0].getsockname()[1]
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=FixtureResolver(port)), trust_env=False
        )
        self.addAsyncCleanup(self.session.close)
        self.fetcher = ContentFetcher(Settings(max_link_bytes=100), self.session)

    async def test_actual_split_utf8(self):
        text, _ = await self.fetcher.fetch_text("http://fixture.example/split")
        self.assertEqual(text, "Привет")

    async def test_actual_relative_redirect(self):
        _, url = await self.fetcher.fetch_text("http://fixture.example/redirect")
        self.assertEqual(url, "http://fixture.example/split")

    async def test_redirect_loop_fails(self):
        with self.assertRaises(UnsafeURL):
            await self.fetcher.fetch_text("http://fixture.example/loop")

    async def test_redirect_to_numeric_ip_fails(self):
        with self.assertRaises(UnsafeURL):
            await self.fetcher.fetch_text("http://fixture.example/unsafe")

    async def test_actual_oversize_response(self):
        text, _ = await self.fetcher.fetch_text("http://fixture.example/large")
        self.assertEqual(text, "")


class BrowserRouteTests(unittest.IsolatedAsyncioTestCase):
    def make_route(self, url, *, status=200, resource_type="script"):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        return SimpleNamespace(
            request=SimpleNamespace(url=url, resource_type=resource_type),
            abort=AsyncMock(),
            fetch=AsyncMock(return_value=SimpleNamespace(status=status)),
            fulfill=AsyncMock(),
        )

    async def test_untrusted_domain_never_contacted(self):
        from hypertag.content import caption_route

        route = self.make_route("https://youtube.com.evil.example/script")
        await caption_route(route)
        route.fetch.assert_not_awaited()

    async def test_allowed_host_redirect_not_followed(self):
        from hypertag.content import caption_route

        route = self.make_route("https://www.youtube.com/script", status=302)
        await caption_route(route)
        route.fetch.assert_awaited_once_with(max_redirects=0, timeout=15000)
        route.abort.assert_awaited_once()

    async def test_media_fetch_blocked(self):
        from hypertag.content import caption_route

        route = self.make_route("https://www.youtube.com/video", resource_type="media")
        await caption_route(route)
        route.fetch.assert_not_awaited()

    async def test_allowed_https_fulfilled(self):
        from hypertag.content import caption_route

        route = self.make_route("https://www.youtube.com/script")
        await caption_route(route)
        route.fulfill.assert_awaited_once()


class ShortenerTests(unittest.TestCase):
    def test_google_wrapper_target(self):
        from hypertag.content import wrapper_destination

        self.assertEqual(
            wrapper_destination("https://google.com/url?url=https%3A%2F%2Fexample.com"), "https://example.com"
        )

    def test_html_meta_refresh(self):
        from hypertag.content import html_shortener_destination

        self.assertEqual(
            html_shortener_destination('<meta http-equiv="refresh" content="0; url=/page">', "bit.ly"), "/page"
        )

    def test_untrusted_page_meta_redirect_not_followed(self):
        from hypertag.content import html_shortener_destination

        self.assertIsNone(
            html_shortener_destination('<meta http-equiv="refresh" content="0; url=/page">', "example.com")
        )
