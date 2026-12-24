"""Read visible Telegram profile text and active story links for review candidates."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
CACHE_FILE = ROOT / "runtime" / "profile_evidence_cache.json"
CACHE_TTL = 6 * 60 * 60
PARTIAL_TTL = 15 * 60
MAX_PROFILES_PER_RUN = 80
SESSION_BATCH = 4
REQUEST_GAP = 1.2

EXPLICIT = re.compile(
    r"порно|porn(?:hub)?|onlyfans|раздень|разден(?:у|ем|ете|ь)|нюдс|"
    r"nude(?:s)?\b|генерац\w*\s+(?:голых|обнаженных|обнажённых)", re.I,
)
CALL_TO_ACTION = re.compile(
    r"\b(?:переходи(?:те)?|перейди(?:те)?|жми(?:те)?|нажми(?:те)?|"
    r"смотри(?:те)?|подпишись|подпишитесь|ссылка\s+(?:в|на|ниже)|"
    r"по\s+ссылке|click\s+here|follow\s+the\s+link)\b", re.I,
)
URL = re.compile(r"(?:https?://|tg://|www\.|(?:t|telegram)\.me/)[^\s]+", re.I)


def _text_signal(text: str, links: list[str], source: str) -> str | None:
    text = str(text or "").strip()
    combined = " ".join([text, *[str(link or "") for link in links]])
    match = EXPLICIT.search(combined)
    if match:
        return f"{source}: явный маркер «{match.group(0)[:45]}»."
    has_link = bool(any(links) or URL.search(text))
    if has_link and CALL_TO_ACTION.search(text):
        return f"{source}: призыв перейти и ссылка. Проверьте вручную."
    return None


def _links(obj: Any) -> list[str]:
    links = []
    for field in ("entities", "media_areas"):
        for item in getattr(obj, field, None) or ():
            url = getattr(item, "url", None)
            if isinstance(url, str) and url:
                links.append(url)
    return links


def profile_signal(full_result: Any, stories: Any = None, channel_title: str = "",
                   weak_nickname: bool = False) -> str | None:
    """Use only returned text and links; never infer from a face or photo."""
    full = getattr(full_result, "full_user", None)
    if full is None:
        return None
    signal = _text_signal(getattr(full, "about", "") or "", [], "Био")
    if signal:
        return signal
    channel_id = getattr(full, "personal_channel_id", None)
    if channel_id is not None:
        for chat in getattr(full_result, "chats", None) or ():
            if getattr(chat, "id", None) == channel_id:
                signal = _text_signal(getattr(chat, "title", "") or "", [], "Связанный канал")
                if signal:
                    return signal
    if channel_title:
        signal = _text_signal(channel_title, [], "Связанный канал")
        if signal:
            return signal
    story_list = stories if stories is not None else getattr(full, "stories", None)
    for story in getattr(story_list, "stories", None) or ():
        caption = getattr(story, "caption", "") or ""
        links = _links(story)
        signal = _text_signal(caption, links, "Активная сторис")
        if signal:
            return signal
        if weak_nickname and (links or URL.search(caption)):
            return "Активная сторис содержит ссылку; вместе с оформлением ника требует проверки."
    return None


def _read_cache(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(path: Path, cache: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def enrich_candidates(
    candidates: list[dict[str, Any]], client_factory: Callable[[], Any],
    session_lock: Callable[[], Any], cache_path: Path = CACHE_FILE,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Enrich weak Telegram matches in bounded batches; retain uncertainty."""
    from telethon import functions, types

    cache = _read_cache(cache_path)
    now = int(time.time())
    cache = {key: value for key, value in cache.items()
             if isinstance(value, dict) and now - int(value.get("at") or 0) < CACHE_TTL}
    targets = [c for c in candidates if c.get("reason_code") in {"nickname_review", "profile_probe"}]
    waiting = []
    for candidate in targets:
        key = str(candidate["user_id"])
        entry = cache.get(key)
        ttl = CACHE_TTL if entry and entry.get("status") == "checked" else PARTIAL_TTL
        if entry and now - int(entry.get("at") or 0) < ttl:
            continue
        waiting.append(candidate)
    checked = 0
    halted = False
    for start in range(0, min(len(waiting), MAX_PROFILES_PER_RUN), SESSION_BATCH):
        if halted:
            break
        batch = waiting[start:min(start + SESSION_BATCH, MAX_PROFILES_PER_RUN)]
        with session_lock():
            client = client_factory()
            try:
                client.flood_sleep_threshold = 0
                client.connect()
                if not client.is_user_authorized():
                    raise RuntimeError("Telegram-сессия не авторизована.")
                for candidate in batch:
                    user_id = int(candidate["user_id"])
                    access_hash = candidate.get("access_hash")
                    signal = None
                    status = "checked"
                    try:
                        peer = (types.InputPeerUser(user_id=user_id, access_hash=int(access_hash))
                                if access_hash is not None else client.get_input_entity(user_id))
                        result = client(functions.users.GetFullUserRequest(id=peer))
                        time.sleep(REQUEST_GAP)
                        full = result.full_user
                        channel_title = ""
                        channel_id = getattr(full, "personal_channel_id", None)
                        if channel_id is not None and not any(getattr(chat, "id", None) == channel_id
                                                              for chat in getattr(result, "chats", ()) or ()):
                            try:
                                channel = client.get_entity(types.PeerChannel(channel_id))
                                channel_title = str(getattr(channel, "title", "") or "")
                            except Exception as exc:
                                status = "partial"
                                if type(exc).__name__ == "FloodWaitError":
                                    halted = True
                            time.sleep(REQUEST_GAP)
                        stories = getattr(full, "stories", None)
                        if stories is None and not halted:
                            try:
                                stories = client(functions.stories.GetPeerStoriesRequest(peer=peer)).stories
                            except Exception as exc:
                                status = "partial"
                                if type(exc).__name__ == "FloodWaitError":
                                    halted = True
                            time.sleep(REQUEST_GAP)
                        signal = profile_signal(result, stories, channel_title,
                                                weak_nickname=candidate.get("reason_code") == "nickname_review")
                    except Exception as exc:
                        status = "unavailable"
                        if type(exc).__name__ == "FloodWaitError":
                            halted = True
                        time.sleep(REQUEST_GAP)
                    cache[str(user_id)] = {"at": int(time.time()), "status": status, "signal": signal}
                    checked += 1
                    if halted:
                        break
            finally:
                if client.is_connected():
                    client.disconnect()
        _write_cache(cache_path, cache)
        if not halted:
            time.sleep(REQUEST_GAP)
    enriched = []
    stats = {"checked": 0, "unconfirmed": 0, "unavailable": 0, "deferred": 0}
    for candidate in candidates:
        item = dict(candidate)
        if item.get("reason_code") in {"nickname_review", "profile_probe"}:
            entry = cache.get(str(item["user_id"]))
            if not entry:
                stats["deferred"] += 1
            else:
                status = entry.get("status")
                if status == "checked":
                    stats["checked"] += 1
                else:
                    stats["unavailable"] += 1
                if entry.get("signal"):
                    item["reason_code"] = "profile_evidence"
                    item["reason"] = entry["signal"]
                else:
                    stats["unconfirmed"] += 1
            if not entry:
                stats["unconfirmed"] += 1
            if candidate.get("reason_code") == "profile_probe" and item.get("reason_code") != "profile_evidence":
                continue
        enriched.append(item)
    return enriched, stats
