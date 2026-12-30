"""Fast human review for short visual traffic posts."""
from __future__ import annotations

import re
import time
from typing import Any

_TRAFFIC_SOURCE = re.compile(r"аварийн|дорожн|гибдд|дпс|пробк", re.I)
_TRAFFIC_CAPTION = re.compile(r"\b(?:движ|движени\w*|пробк\w*|затор\w*|трафик\w*|перекрыт\w*|проезд\w*)\b", re.I)
_FOOTER = re.compile(r"\s+[—–]\s+(?=.{0,100}(?:@\w+|https?://|max\.ru/))", re.I | re.S)


def city_photo_topic(topic: dict[str, Any]) -> bool:
    """Identify standalone photos from the dedicated Omsk photography source."""
    members = topic.get("members") or []
    return bool(members) and all(
        isinstance(post, dict) and post.get("source") == "tg_romansomskomphoto55"
        and post.get("media_type") in ("photo", "image") and bool(post.get("url"))
        for post in members
    )


def matching_text(value: Any) -> str:
    """Remove source signatures before comparing event descriptions."""
    text = str(value or "")
    text = _FOOTER.split(text, maxsplit=1)[0]
    return " ".join(text.split())


def has_event_detail(value: Any) -> bool:
    # Very short captions cannot establish that two images show the same event.
    words = set(re.findall(r"[a-zа-яё0-9]{3,}", matching_text(value).casefold()))
    return len(words) >= 5


def fast_traffic_media_review(topic: dict[str, Any], now: float | None = None) -> bool:
    """Flag a fresh, short traffic caption with media for human inspection."""
    prediction = topic.get("prediction") or {}
    signals = prediction.get("signals") or {}
    local = signals.get("local_relevance")
    if not isinstance(local, (int, float)) or local < 50:
        return False
    try:
        age = (time.time() if now is None else now) - float(topic.get("newest_source_timestamp") or 0)
    except (TypeError, ValueError):
        return False
    if not 0 <= age <= 45 * 60:
        return False
    # The first line is used even when a longer description is present.
    caption = matching_text(str(topic.get("text") or "").splitlines()[0] if topic.get("text") else "")
    if len(caption.split()) > 12 or not _TRAFFIC_CAPTION.search(caption):
        return False
    for member in topic.get("members") or []:
        if not isinstance(member, dict):
            continue
        post = member.get("post") if isinstance(member.get("post"), dict) else member
        if str(post.get("media_type") or "").casefold() not in ("photo", "video", "image"):
            continue
        source = str(member.get("source_name") or post.get("source_name") or "")
        if _TRAFFIC_SOURCE.search(source):
            return True
    return False
