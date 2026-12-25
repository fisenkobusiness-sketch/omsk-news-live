"""Extract Telegram link metadata and find repeated review signals without opening URLs."""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

URL_PATTERN = re.compile(r"(?:https?://|tg://|www\.|(?:t|telegram)\.me/)[^\s<>\"']+", re.I)
ACTION = re.compile(r"\b(?:клик\w*|откры\w*|перейд\w*|смотр\w*|ссылк\w*|click|open|visit|link|join|subscribe)\b", re.I)
MIN_REPEAT = 3


def _text(obj: Any) -> str:
    return str(getattr(obj, "caption", None) or getattr(obj, "message", None)
               or getattr(obj, "about", None) or "")


def _entity_text(text: str, offset: int, length: int) -> str:
    # Telegram offsets are measured in UTF-16 code units.
    if offset < 0 or length <= 0:
        return ""
    return text.encode("utf-16-le")[offset * 2:(offset + length) * 2].decode("utf-16-le", errors="ignore")


def extract_links(obj: Any) -> list[str]:
    if obj is None:
        return []
    text = _text(obj)
    links = [match.rstrip(".,;:!?)]}»") for match in URL_PATTERN.findall(text)]
    for field in ("entities", "media_areas"):
        for item in getattr(obj, field, None) or ():
            url = getattr(item, "url", None)
            if not url and type(item).__name__ == "MessageEntityUrl":
                url = _entity_text(text, int(getattr(item, "offset", 0)), int(getattr(item, "length", 0)))
            if isinstance(url, str):
                links.append(url)
    for row in getattr(getattr(obj, "reply_markup", None), "rows", None) or ():
        for button in getattr(row, "buttons", None) or ():
            url = getattr(button, "url", None)
            if isinstance(url, str):
                links.append(url)
    page = getattr(getattr(obj, "media", None), "webpage", None)
    if isinstance(getattr(page, "url", None), str):
        links.append(page.url)
    return list(dict.fromkeys(link for link in links if URL_PATTERN.match(link)))


def _destination(link: str) -> str | None:
    try:
        parsed = urlsplit(link if "://" in link else "https://" + link)
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        if not host or parsed.username or parsed.password:
            return None
        query = sorted((k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                       if not k.casefold().startswith("utm_") and k.casefold() not in {"fbclid", "gclid"})
        path = parsed.path.rstrip("/")
        if not path and not query:
            return None
        port = parsed.port
        authority = host + (f":{port}" if port and port not in (80, 443) else "")
        return f"{parsed.scheme.casefold()}://{authority}{path}" + ("?" + urlencode(query) if query else "")
    except ValueError:
        return None


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def link_facts(objects: list[Any]) -> dict[str, list[str]]:
    """Keep only hashes of destinations/templates in the short-lived cache."""
    links, actions, templates = set(), set(), set()
    for obj in objects:
        if obj is None:
            continue
        text = _text(obj)
        destinations = {_hash(dest) for link in extract_links(obj) if (dest := _destination(link))}
        links.update(destinations)
        if ACTION.search(text):
            actions.update(destinations)
        # A long repeated caption plus a destination is stronger than a common word.
        normalized = URL_PATTERN.sub(" ", text).casefold().replace("ё", "е")
        words = re.findall(r"\w+", normalized, re.UNICODE)
        template = " ".join(words)
        if destinations and len(template) >= 24 and len(words) >= 5:
            templates.add(_hash(template))
    return {"links": sorted(links), "actions": sorted(actions), "templates": sorted(templates)}


def repeated_signals(entries: dict[str, dict]) -> dict[str, str]:
    """Require multiple distinct accounts. Never turn a single link into a verdict."""
    buckets: dict[tuple[str, str], set[str]] = defaultdict(set)
    for uid, entry in entries.items():
        facts = entry.get("facts") or {}
        if entry.get("status") not in {"checked", "limited"} or not isinstance(facts, dict):
            continue
        for kind in ("actions", "templates"):
            for value in facts.get(kind, ()):
                if isinstance(value, str):
                    buckets[(kind, value)].add(uid)
    result = {}
    for (kind, _), users in buckets.items():
        if len(users) < MIN_REPEAT:
            continue
        reason = (f"Одинаковая ссылка с призывом встречается у {len(users)} профилей. Проверьте вручную."
                  if kind == "actions" else
                  f"Повторяется текст публикации со ссылкой у {len(users)} профилей. Проверьте вручную.")
        for uid in users:
            result.setdefault(uid, reason)
    return result
