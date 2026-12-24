"""Read visible Telegram profile text and active story links for review candidates."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
CACHE_FILE = ROOT / "runtime" / "profile_evidence_v4_cache.json"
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


def _links(obj: Any) -> list[str]:
    links = []
    for field in ("entities", "media_areas"):
        for item in getattr(obj, field, None) or ():
            url = getattr(item, "url", None)
            if isinstance(url, str) and url:
                links.append(url)
    return links


def profile_signal(full_result: Any, stories: Any = None, channel_title: str = "",
                   weak_nickname: bool = False, photo_visible: bool = False) -> str | None:
    """Require photo, a matching nickname pattern and a visible link together."""
    full = getattr(full_result, "full_user", None)
    if full is None or not photo_visible or not weak_nickname:
        return None

    about = str(getattr(full, "about", "") or "")
    sources = [("био", about, [])]
    story_list = stories if stories is not None else getattr(full, "stories", None)
    for story in getattr(story_list, "stories", None) or ():
        sources.append(("активной сторис", str(getattr(story, "caption", "") or ""), _links(story)))
    channel_id = getattr(full, "personal_channel_id", None)
    if channel_id is not None:
        for chat in getattr(full_result, "chats", None) or ():
            if getattr(chat, "id", None) == channel_id:
                channel_title = str(getattr(chat, "title", "") or "")
                break
        # A linked channel is a link to a profile-owned channel. Require
        # explicit content in its title to avoid flagging ordinary channels.
        if channel_title and EXPLICIT.search(channel_title):
            return "Фото, вариант ника и ссылка на связанный канал с взрослым маркером. Проверьте вручную."

    for source, text, links in sources:
        if links or URL.search(text):
            return f"Фото, вариант ника и ссылка в {source}. Проверьте вручную."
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
    targets = [c for c in candidates if c.get("reason_code") in {"nickname_review", "profile_probe"}
               and c.get("target_nickname") and c.get("photo_visible") is not False]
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
                        photo_visible = bool(candidate.get("photo_visible"))
                        if not photo_visible:
                            for user in getattr(result, "users", None) or ():
                                if getattr(user, "id", None) == user_id:
                                    photo = getattr(user, "photo", None)
                                    photo_visible = photo is not None and type(photo).__name__ not in {"UserProfilePhotoEmpty", "PhotoEmpty"}
                                    break
                        signal = profile_signal(result, stories, channel_title,
                                                weak_nickname=bool(candidate.get("target_nickname")),
                                                photo_visible=photo_visible)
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
        if item.get("reason_code") in {"nickname_review", "profile_probe"} and item.get("target_nickname") and item.get("photo_visible") is not False:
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
        if item.get("reason_code") != "profile_probe":
            enriched.append(item)
    return enriched, stats
