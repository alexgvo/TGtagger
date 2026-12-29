"""Pure tag validation and selection shared by private, channel and archive flows."""

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from .i18n import tr

MAX_ALLOWED_TAGS = 100
MAX_TAG_LENGTH = 30
MAX_SELECTED_TAGS = 15


class TagValidationError(ValueError):
    pass


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def utf16_slice(text: str, offset: int, length: int) -> str:
    return text.encode("utf-16-le")[offset * 2 : (offset + length) * 2].decode("utf-16-le", errors="ignore")


def _is_tag_character(char: str) -> bool:
    return char == "_" or unicodedata.category(char)[0] in "LNM"


def _normalize_tag(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    tag = unicodedata.normalize("NFC", value.strip())
    if not tag.startswith("#"):
        tag = "#" + tag
    characters = tag[1:]
    if utf16_length(tag) > MAX_TAG_LENGTH or not characters:
        return None
    if not all(_is_tag_character(char) for char in characters):
        return None
    if not any(unicodedata.category(char).startswith("L") for char in characters):
        return None
    return tag


def _key(tag: str) -> str:
    return unicodedata.normalize("NFC", tag.casefold())


def validate_tags(values: object) -> list[str]:
    if not isinstance(values, list):
        raise TagValidationError(tr("Provide a list of hashtags."))
    if len(values) > MAX_ALLOWED_TAGS:
        raise TagValidationError(tr("At most {limit} hashtags are allowed.").format(limit=MAX_ALLOWED_TAGS))
    unique: dict[str, str] = {}
    for value in values:
        tag = _normalize_tag(value)
        if not tag:
            raise TagValidationError(
                tr(
                    "Each hashtag must include a letter, contain only letters, numbers or underscores, and be at most {limit} characters including #."
                ).format(limit=MAX_TAG_LENGTH)
            )
        unique.setdefault(_key(tag), tag)
    return list(unique.values())


def parse_tags(text: str) -> list[str]:
    values = [value for value in re.split(r"[\s,]+", text.strip()) if value]
    if not values:
        raise TagValidationError(tr("Provide at least one hashtag, or use /tags clear."))
    return validate_tags(values)


def filter_tags(
    candidates: object, allowed_tags: list[str], *, max_selected: int | None = MAX_SELECTED_TAGS
) -> list[str]:
    if not isinstance(candidates, list):
        return []
    allowed = {_key(tag): tag for tag in validate_tags(allowed_tags)}
    selected: dict[str, str] = {}
    for candidate in candidates:
        tag = _normalize_tag(candidate)
        if tag and (key := _key(tag)) in allowed:
            selected.setdefault(key, allowed[key])
    return list(selected.values())[:max_selected]


def _text_hashtags(text: str):
    for index, char in enumerate(text):
        if char != "#":
            continue
        end = index + 1
        while end < len(text) and _is_tag_character(text[end]):
            end += 1
        yield text[index:end]


def filter_new_tags(
    candidates: object,
    allowed_tags: list[str],
    text: str,
    entities: list[Mapping[str, Any]] | None = None,
    *,
    max_selected: int | None = MAX_SELECTED_TAGS,
) -> list[str]:
    detected = list(_text_hashtags(text))
    for entity in entities or []:
        if (
            entity.get("type") == "hashtag"
            and isinstance(entity.get("offset"), int)
            and isinstance(entity.get("length"), int)
        ):
            detected.append(utf16_slice(text, entity["offset"], entity["length"]))
    existing = {_key(tag) for item in detected if (tag := _normalize_tag(item))}
    return [
        tag for tag in filter_tags(candidates, allowed_tags, max_selected=max_selected) if _key(tag) not in existing
    ]


def strip_generated_markers(summary: str) -> str:
    return "".join(
        char
        for index, char in enumerate(summary)
        if not (char == "#" and index + 1 < len(summary) and _is_tag_character(summary[index + 1]))
    )


def is_owner_private_message(message: Mapping[str, Any], admin_id: int) -> bool:
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    return (
        admin_id > 0
        and chat.get("type") == "private"
        and chat.get("id") == admin_id
        and sender.get("id") == admin_id
        and not sender.get("is_bot")
        and isinstance(message.get("text"), str)
        and not any(
            message.get(field)
            for field in (
                "forward_origin",
                "forward_date",
                "forward_from",
                "forward_from_chat",
                "forward_sender_name",
                "is_automatic_forward",
                "sender_chat",
                "via_bot",
            )
        )
    )
