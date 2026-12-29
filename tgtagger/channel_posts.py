"""Shared Bot API entity-safe append operations."""

from typing import Any

from .tags import MAX_SELECTED_TAGS, filter_new_tags, utf16_length


def append_tags(
    post: dict[str, Any], candidates: list[str], allowlist: list[str], limit: int | None, summary: str = ""
) -> dict[str, Any] | None:
    caption = not bool(post.get("text"))
    text = post.get("caption" if caption else "text", "")
    entities = post.get("caption_entities" if caption else "entities", [])
    maximum = None if limit is None else MAX_SELECTED_TAGS
    tags = filter_new_tags(candidates, allowlist, text, entities, max_selected=maximum)[:limit]
    if not tags:
        return None
    added_entities = []
    updated = text + "\n\n"
    if summary:
        added_entities.append(
            {"type": "expandable_blockquote", "offset": utf16_length(updated), "length": utf16_length(summary)}
        )
        updated += summary + "\n\n"
    position = utf16_length(updated)
    for tag in tags:
        added_entities.append({"type": "hashtag", "offset": position, "length": utf16_length(tag)})
        position += utf16_length(tag) + 1
    updated += " ".join(tags)
    payload = {
        "caption": caption,
        "text": updated,
        "caption_entities" if caption else "entities": [*entities, *added_entities],
    }
    # Preserve the existing inline keyboard when present.
    if post.get("reply_markup") is not None:
        payload["reply_markup"] = post["reply_markup"]
    if not caption and post.get("link_preview_options") is not None:
        payload["link_preview_options"] = post["link_preview_options"]
    if caption and post.get("show_caption_above_media") is not None:
        payload["show_caption_above_media"] = post["show_caption_above_media"]
    return payload
