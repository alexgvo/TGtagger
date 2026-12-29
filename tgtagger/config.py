"""Configuration for the Python runtime; keep the existing config.env contract."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _integer(env: Mapping[str, str], key: str, default: int = 0) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{key} must be an integer") from None
    if not 0 <= value <= 2**53 - 1:
        raise ValueError(f"{key} must be a non-negative safe integer")
    return value


def _keys(env: Mapping[str, str], key: str) -> tuple[str, ...]:
    raw = env.get(key, "").strip()
    if not raw:
        return ()
    try:
        values = json.loads(raw)
        if not isinstance(values, list) or not all(isinstance(value, str) and value.strip() for value in values):
            raise ValueError
        return tuple(value.strip() for value in values)
    except ValueError:
        raise ValueError(f"{key} must be a JSON array of non-empty strings") from None


def _enabled(env: Mapping[str, str], key: str, default: bool = False) -> bool:
    raw = env.get(key, "")
    return default if not raw else raw == "true"


@dataclass(frozen=True, slots=True)
class Settings:
    telegram_token: str = field(default="", repr=False)
    admin_id: int = 0
    telegram_url: str = "https://api.telegram.org"
    archive_api_id: int = 0
    archive_api_hash: str = field(default="", repr=False)
    gemini_keys: tuple[str, ...] = field(default=(), repr=False)
    gemini_url: str = "https://generativelanguage.googleapis.com/v1beta/models"
    gemini_model: str = "gemini-3.5-flash-lite"
    openrouter_keys: tuple[str, ...] = field(default=(), repr=False)
    openrouter_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "openrouter/free"
    textrazor_keys: tuple[str, ...] = field(default=(), repr=False)
    textrazor_url: str = "https://api.textrazor.com"
    tag_method: int = 1
    summary_enabled: bool = True
    summary_method: int = 1
    daily_rate_limit: int = 10
    max_connected_channels: int = 1
    max_tags_per_post: int = 5
    max_links: int = 2
    max_link_text_chars: int = 15000
    max_link_bytes: int = 10485760
    sponsor_enabled: bool = False
    sponsor_channel_id: str = ""
    sponsor_channel_link: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        def text(key, default=""):
            return env.get(key, "").strip() or default

        model = text("OPENROUTER_MODEL", "openrouter/free")
        if model != "openrouter/free" and not model.endswith(":free"):
            raise ValueError("OPENROUTER_MODEL must be the free router or a :free model")
        gemini_key = text("GEMINI_API_KEY")
        settings = cls(
            telegram_token=text("TELEGRAM_API_KEY"),
            admin_id=_integer(env, "BOT_ADMIN_USER_ID"),
            telegram_url=text("TELEGRAM_BASE_URL", "https://api.telegram.org"),
            archive_api_id=_integer(env, "TELEGRAM_MT_API_ID"),
            archive_api_hash=text("TELEGRAM_MT_API_HASH"),
            gemini_keys=(gemini_key,) if gemini_key else _keys(env, "GEMINI_API_KEYS"),
            gemini_url=text("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/models"),
            gemini_model=text("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            openrouter_keys=_keys(env, "OPENROUTER_API_KEYS"),
            openrouter_url=text("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
            openrouter_model=model,
            textrazor_keys=_keys(env, "TEXTRAZOR_API_KEYS"),
            textrazor_url=text("TEXTRAZOR_BASE_URL", "https://api.textrazor.com"),
            tag_method=_integer(env, "TAG_GENERATION_METHOD", 1),
            summary_enabled=_enabled(env, "ENABLE_SUMMARIZATION", True),
            summary_method=_integer(env, "SUMMARIZATION_METHOD", 1),
            daily_rate_limit=_integer(env, "DAILY_RATE_LIMIT", 10),
            max_connected_channels=_integer(env, "MAX_CONNECTED_CHANNELS", 1),
            max_tags_per_post=min(10, _integer(env, "MAX_TAGS_PER_POST", 5)),
            max_links=_integer(env, "MAX_LINKS_PER_POST", 2),
            max_link_text_chars=_integer(env, "MAX_LINK_TEXT_CHARS", 15000),
            max_link_bytes=_integer(env, "MAX_LINK_BYTES", 10485760),
            sponsor_enabled=_enabled(env, "ENABLE_SPONSOR_CHANNEL"),
            sponsor_channel_id=text("SPONSOR_CHANNEL_ID"),
            sponsor_channel_link=text("SPONSOR_CHANNEL_LINK"),
        )
        if settings.tag_method not in (1, 2, 3, 4):
            raise ValueError("TAG_GENERATION_METHOD must be 1–4")
        if settings.summary_method not in (1, 2, 3):
            raise ValueError("SUMMARIZATION_METHOD must be 1–3")
        return settings

    def is_admin(self, user_id: int) -> bool:
        return self.admin_id > 0 and user_id == self.admin_id

    def tag_limit(self, user_id: int) -> int | None:
        return None if self.is_admin(user_id) else self.max_tags_per_post

    @property
    def archive_enabled(self) -> bool:
        return bool(self.archive_api_id and self.archive_api_hash)

    def validate_startup(self) -> None:
        if not self.telegram_token:
            raise ValueError("TELEGRAM_API_KEY is required")
        if not self.admin_id:
            raise ValueError("BOT_ADMIN_USER_ID is required")
        if bool(self.archive_api_id) != bool(self.archive_api_hash):
            raise ValueError("Both Telegram MTProto settings are required to enable archive tagging")
        if self.sponsor_enabled and not (self.sponsor_channel_id and self.sponsor_channel_link):
            raise ValueError("Sponsor channel ID and link are required when sponsor mode is enabled")
        available_keys = {1: self.gemini_keys, 2: self.openrouter_keys, 4: self.textrazor_keys}
        methods = {self.tag_method}
        if self.summary_enabled:
            methods.add(self.summary_method)
        for method in methods:
            if method in available_keys and not available_keys[method]:
                raise ValueError("Missing API key for configured provider")


def load_settings() -> Settings:
    import os

    from dotenv import load_dotenv

    load_dotenv(ROOT / "config.env", override=False)
    return Settings.from_env(os.environ)
