"""Bounded public web extraction, with YouTube captions when available."""

import asyncio
import ipaddress
import json
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from bs4 import BeautifulSoup
from readability import Document

from .config import Settings
from .tags import utf16_slice

log = logging.getLogger(__name__)
SKIPPED_HOSTS = ("reddit.com", "redd.it", "imgur.com", "facebook.com", "twitter.com", "x.com")
SKIPPED_EXTENSIONS = frozenset(
    [
        "pdf",
        "doc",
        "docx",
        "ppt",
        "pptx",
        "xls",
        "xlsx",
        "odt",
        "ods",
        "odp",
        "rtf",
        "jpg",
        "jpeg",
        "png",
        "gif",
        "bmp",
        "tiff",
        "tif",
        "svg",
        "webp",
        "ico",
        "heic",
        "heif",
        "zip",
        "rar",
        "tar",
        "gz",
        "7z",
        "bz2",
        "xz",
        "tgz",
        "mp3",
        "wav",
        "flac",
        "aac",
        "ogg",
        "m4a",
        "wma",
        "aiff",
        "aif",
        "alac",
        "mid",
        "midi",
        "mp4",
        "avi",
        "mov",
        "wmv",
        "mkv",
        "webm",
        "flv",
        "mpeg",
        "mpg",
        "m4v",
        "3gp",
        "3g2",
        "iso",
        "img",
        "dmg",
        "vmdk",
        "vdi",
        "vhd",
        "vhdx",
        "bin",
        "cue",
        "nrg",
        "exe",
        "bat",
        "sh",
        "msi",
        "cmd",
        "com",
        "scr",
        "apk",
        "jar",
        "ttf",
        "otf",
        "woff",
        "woff2",
        "eot",
        "epub",
        "mobi",
        "azw",
        "azw3",
        "fb2",
        "lit",
        "dwg",
        "dxf",
        "step",
        "stp",
        "iges",
        "igs",
        "stl",
        "fbx",
        "obj",
        "3ds",
        "gltf",
        "glb",
        "db",
        "sql",
        "sqlite",
        "accdb",
        "mdb",
        "dbf",
        "ldf",
        "mdf",
        "dll",
        "sys",
        "ini",
        "cfg",
        "inf",
        "reg",
        "vbs",
        "ps1",
        "ksh",
        "dat",
        "pkg",
        "deb",
        "rpm",
        "bak",
        "tmp",
        "old",
        "bkp",
        "backup",
        "swp",
        "log",
        "swf",
        "xpi",
        "crx",
        "pem",
        "crt",
        "key",
        "der",
        "csr",
        "pfx",
        "p12",
    ]
)
SHORTENER_HOSTS = frozenset(
    [
        "0rz.tw",
        "alturl.com",
        "amzn.to",
        "bit.do",
        "bit.ly",
        "aaja.de",
        "adct.me",
        "archdai.ly",
        "aspt.co",
        "ccwc.me",
        "crks.me",
        "bcool.bz",
        "detne.ws",
        "digs.by",
        "drudge.tw",
        "emu.sc",
        "go72.de",
        "got.cr",
        "j.mp",
        "j-tv.me",
        "hnnng.de",
        "s.htc.com",
        "kon.gg",
        "livesi.de",
        "perez.ly",
        "rol.st",
        "scr.bi",
        "theatln.tc",
        "tgr.ph",
        "trib.in",
        "utsd.us",
        "yhoo.it",
        "chilp.it",
        "clck.ru",
        "cort.as",
        "cutt.us",
        "db.tt",
        "fave.co",
        "flic.kr",
        "goo.gl",
        "is.gd",
        "merky.de",
        "ow.ly",
        "owl.li",
        "ht.ly",
        "shorl.com",
        "smu.gs",
        "t.co",
        "tiny.cc",
        "tiny.pl",
        "tinyurl.com",
        "tmblr.co",
        "tumblr.com",
        "tw.gs",
        "url.ie",
        "v.gd",
        "vk.cc",
        "vurl.com",
        "wp.me",
        "xurl.es",
        "ift.tt",
    ]
)
REDIRECTS = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5


@dataclass(frozen=True, slots=True)
class LinkContent:
    content: str = ""
    summarizable: bool = False
    source: str = ""


class UnsafeURL(ValueError):
    pass


class PublicResolver(AbstractResolver):
    """Validate the actual DNS addresses aiohttp will connect to, not a preflight lookup."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        loop = asyncio.get_running_loop()
        answers = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        records = []
        for address_family, _, protocol, _, address in answers:
            ip = address[0]
            if not ipaddress.ip_address(ip).is_global:
                raise UnsafeURL("Non-public address")
            records.append(
                {
                    "hostname": host,
                    "host": ip,
                    "port": address[1],
                    "family": address_family,
                    "proto": protocol,
                    "flags": socket.AI_NUMERICHOST,
                }
            )
        if not records:
            raise UnsafeURL("Unresolved hostname")
        return records

    async def close(self):
        pass


def validate_public_url(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname
    if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password:
        raise UnsafeURL("Invalid public web URL")
    hostname = host.rstrip(".").lower()
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise UnsafeURL("Numeric hosts are not supported")
    if "." not in hostname or hostname.endswith((".localhost", ".local", ".internal")):
        raise UnsafeURL("Non-public hostname")
    if parsed.port not in (None, 80, 443):
        raise UnsafeURL("Unsupported web port")
    return url


def extract_urls(text: str, entities: list[dict], limit: int) -> list[str]:
    urls = []
    for entity in entities:
        kind = entity.get("type")
        if kind == "text_link":
            url = entity.get("url")
        elif kind == "url":
            url = utf16_slice(text, entity["offset"], entity["length"])
        else:
            continue
        if isinstance(url, str) and url not in urls:
            urls.append(url)
    # Telegram normally sets URL entities; accept plain HTTP links too.
    if not urls:
        urls = list(dict.fromkeys(re.findall(r"https?://[^\s<>]+", text)))
    return urls[:limit]


def youtube_video_id(url: str) -> str | None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").removeprefix("www.").removeprefix("m.")
    if host == "youtu.be":
        value = parsed.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "youtube-nocookie.com"):
        parts = parsed.path.strip("/").split("/")
        value = (
            parse_qs(parsed.query).get("v", [""])[0]
            if parsed.path == "/watch"
            else (parts[1] if len(parts) == 2 and parts[0] in ("shorts", "embed", "v", "live") else "")
        )
    else:
        return None
    return value if re.fullmatch(r"[a-zA-Z0-9_-]{11}", value) else None


def _normalize(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def extract_html(html: str, limit: int) -> LinkContent:
    try:
        primary = BeautifulSoup(Document(html).summary(), "html.parser")
        content = _normalize(primary.get_text(" ", strip=True), limit)
        if len(content) >= 500:
            return LinkContent(content, True, "article")
    except (ValueError, TypeError):
        log.warning("Main article extraction failed")
    fallback = BeautifulSoup(html, "html.parser")
    for unwanted in fallback.select("script, source, style, head, img, svg, form, link, iframe"):
        unwanted.decompose()
    candidates = fallback.select(
        "article, main, section, div[itemprop=articleBody], .content, #content, #main, .post, .article, .entry-content, .post-content, .story-body, #primary"
    )
    if candidates:
        content = max((candidate.get_text(" ", strip=True) for candidate in candidates), key=len)
    else:
        for unwanted in fallback.select("nav, footer, header, aside"):
            unwanted.decompose()
        content = fallback.get_text(" ", strip=True)
    return LinkContent(_normalize(content, limit), False, "html")


def _caption_track(html: str) -> str | None:
    match = re.search(r'"captionTracks"\s*:\s*', html)
    if not match:
        return None
    try:
        tracks, _ = json.JSONDecoder().raw_decode(html[match.end() :])
        english = [track for track in tracks if track.get("languageCode", "").startswith("en")]
        english.sort(key=lambda track: track.get("kind") == "asr")
        return english[0].get("baseUrl") if english else None
    except (ValueError, TypeError, AttributeError):
        return None


def wrapper_destination(url: str) -> str | None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").removeprefix("www.")
    query = parse_qs(parsed.query)
    if host in ("vk.com", "vkontakte.ru") and parsed.path == "/away.php":
        return query.get("to", [None])[0]
    if re.fullmatch(r"google\.[a-z]{2,3}(?:\.[a-z]{2})?", host) and parsed.path == "/url":
        return query.get("url", [None])[0]
    return None


def html_shortener_destination(html: str, host: str) -> str | None:
    if host not in SHORTENER_HOSTS and not host.endswith(".notlong.com"):
        return None
    document = BeautifulSoup(html, "html.parser")
    selector = {"tw.gs": "#lurllink > a", "v.gd": ".biglink", "vurl.com": ".padder a:nth-child(3)"}.get(host)
    if selector and (link := document.select_one(selector)) and link.get("href"):
        return str(link["href"]).strip()
    for element in document.find_all("meta", attrs={"http-equiv": re.compile("^refresh$", re.IGNORECASE)}):
        if match := re.search(r"^[^;]+;\s*url\s*=\s*(.+)$", element.get("content", ""), re.IGNORECASE):
            return match[1].strip().strip("\"'")
    return None


class ContentFetcher:
    def __init__(self, settings: Settings, session: aiohttp.ClientSession, browser_caption=None):
        self.settings = settings
        self.session = session
        self.browser_caption = browser_caption

    async def fetch_text(self, original_url: str, *, allowed_hosts: tuple[str, ...] | None = None) -> tuple[str, str]:
        url = original_url
        visited = set()
        for hop in range(MAX_REDIRECTS + 1):
            validate_public_url(url)
            if url in visited:
                raise UnsafeURL("Redirect loop")
            visited.add(url)
            parsed = urlsplit(url)
            host = parsed.hostname.lower()
            if allowed_hosts and host not in allowed_hosts:
                raise UnsafeURL("Unexpected destination host")
            if destination := wrapper_destination(url):
                if hop == MAX_REDIRECTS:
                    raise UnsafeURL("Redirect limit reached")
                url = urljoin(url, destination)
                continue
            if any(host == item or host.endswith("." + item) for item in SKIPPED_HOSTS):
                return "", url
            if parsed.path.rsplit(".", 1)[-1].lower() in SKIPPED_EXTENSIONS:
                return "", url
            async with self.session.get(url, allow_redirects=False) as response:
                if response.status in REDIRECTS:
                    location = response.headers.get("Location")
                    if not location or hop == MAX_REDIRECTS:
                        raise UnsafeURL("Invalid redirect")
                    url = urljoin(url, location)
                    if host == "clck.ru":
                        url = parse_qs(urlsplit(url).query).get("url", [url])[0]
                    continue
                response.raise_for_status()
                if response.content_length and response.content_length > self.settings.max_link_bytes:
                    return "", url
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > self.settings.max_link_bytes:
                        return "", url
                text = body.decode("utf-8", errors="replace")
                if destination := html_shortener_destination(text, host):
                    if hop == MAX_REDIRECTS:
                        raise UnsafeURL("Redirect limit reached")
                    url = urljoin(url, destination)
                    continue
                return text, url
        raise UnsafeURL("Redirect limit reached")

    async def _youtube(self, video_id: str) -> LinkContent:
        try:
            html, _ = await self.fetch_text(
                f"https://www.youtube.com/watch?v={video_id}", allowed_hosts=("youtube.com", "www.youtube.com")
            )
        except (aiohttp.ClientError, TimeoutError, ValueError, OSError):
            html = ""
        track = _caption_track(html)
        if track and urlsplit(track).hostname in ("youtube.com", "www.youtube.com"):
            xml, _ = await self.fetch_text(track, allowed_hosts=("youtube.com", "www.youtube.com"))
            captions = BeautifulSoup(xml, "html.parser").get_text(" ", strip=True)
            if captions:
                return LinkContent(_normalize(captions, self.settings.max_link_text_chars), True, "youtube")
        if self.browser_caption:
            captions = await self.browser_caption(video_id)
            return LinkContent(_normalize(captions, self.settings.max_link_text_chars), True, "youtube")
        return LinkContent()

    async def _fetch(self, url: str) -> LinkContent:
        try:
            validate_public_url(url)
            if video_id := youtube_video_id(url):
                return await self._youtube(video_id)
            html, final_url = await self.fetch_text(url)
            if video_id := youtube_video_id(final_url):
                return await self._youtube(video_id)
            return extract_html(html, self.settings.max_link_text_chars) if html else LinkContent()
        except (aiohttp.ClientError, TimeoutError, ValueError, OSError):
            log.warning("Link content unavailable")
            return LinkContent()

    async def fetch(self, text: str, entities: list[dict]) -> list[LinkContent]:
        urls = extract_urls(text, entities, self.settings.max_links)
        return list(await asyncio.gather(*(self._fetch(url) for url in urls)))


async def caption_route(route):
    allowed = ("youtube.com", "youtube-nocookie.com", "googlevideo.com", "ytimg.com")
    parsed = urlsplit(route.request.url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or route.request.resource_type in ("image", "media", "font")
        or not any(host == item or host.endswith("." + item) for item in allowed)
    ):
        await route.abort()
    else:
        # Never let the browser automatically follow a cross-origin redirect.
        response = await route.fetch(max_redirects=0, timeout=15000)
        if response.status in REDIRECTS:
            await route.abort()
        else:
            await route.fulfill(response=response)


async def browser_caption(video_id: str) -> str:
    """Optional isolated browser fallback; only load known YouTube hosts, never arbitrary user URLs."""
    from playwright.async_api import Error, async_playwright

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, chromium_sandbox=True)
            try:
                context = await browser.new_context(service_workers="block", accept_downloads=False)
                await context.route("**/*", caption_route)
                page = await context.new_page()
                await page.goto(
                    f"https://www.youtube.com/watch?v={video_id}", wait_until="domcontentloaded", timeout=25000
                )
                captions = await page.evaluate("""async () => {
                    let tracks = window.ytInitialPlayerResponse?.captions?.playerCaptionsTracklistRenderer?.captionTracks || [];
                    let track = tracks.find(t => t.languageCode === 'en' && t.kind !== 'asr') || tracks.find(t => t.languageCode === 'en');
                    if (!track) return '';
                    const url = new URL(track.baseUrl);
                    if (url.protocol !== 'https:' || !['youtube.com', 'www.youtube.com'].includes(url.hostname)) return '';
                    const response = await fetch(url, {redirect:'error'});
                    if (!response.ok) return '';
                    const body = await response.text();
                    if (body.length > 2000000) return '';
                    return new DOMParser().parseFromString(body, 'text/xml').documentElement.textContent || '';
                }""")
                return captions if isinstance(captions, str) else ""
            finally:
                await browser.close()
    except Error:
        log.warning("Browser caption retrieval unavailable")
        return ""
