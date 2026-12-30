"""Read accessible Telegram profile evidence for manual review of explicit adult promotion."""
from __future__ import annotations

import sqlite3
from contextlib import closing, ExitStack, nullcontext
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit
import json
import hashlib

from profile_links import extract_links, link_facts, repeated_signals
from story_ocr import StoryOCR

ROOT = Path(__file__).resolve().parents[1]
CACHE_FILE = ROOT / "runtime" / "profile_evidence_v8.sqlite3"
QUICK_CACHE_FILE = ROOT / "runtime" / "profile_evidence_quick_v7.sqlite3"
CACHE_TTL = 6 * 60 * 60
PARTIAL_TTL = 15 * 60
MAX_PROFILES_PER_RUN = 80
SESSION_BATCH = 20
QUICK_MAX_PROFILES = 200
REQUEST_GAP = 1.2

URL = re.compile(r"(?:https?://|tg://|www\.|(?:t|telegram)\.me/)[^\s]+", re.I)
ADULT = re.compile(r"🔞|18\s*\+|\b(?:порно\w*|porn\w*|onlyfans|эротик\w*|интим\w*|нюдс\w*|nude\w*|запретн\w*)", re.I)
INVITATION = re.compile(r"\b(?:тут|здесь|перейд\w*|найд[её]ш\w*|ссылк\w*|подпис\w*|смотр\w*|получ\w*|бесплатн\w*)\b", re.I)
LIMITED_ERRORS = {"UserPrivacyRestrictedError", "ChannelPrivateError", "ChannelInvalidError",
                  "MsgIdInvalidError", "PeerIdInvalidError", "UserIdInvalidError",
                  "UsernameNotOccupiedError", "StoriesNeverCreatedError"}
SEXUAL_BAIT = re.compile(
    r"\b(?:сними|снять|снима\w*|раздень|разден\w*)\s+(?:\w+\s+){0,2}"
    r"(?:трусик\w*|бель[её]\w*|одежд\w*)\b", re.I,
)
EXPLICIT_CHANNEL_TITLE = re.compile(r"\bгол(?:ая|ые|ый|ое)\b[\s\W_]*.{0,30}\bбез\s+одежд\w*\b", re.I)
GENERATION_PROMO = re.compile(r"\b(?:бесплатн\w*\s+генерац\w*|преврати\w*\s+фото\w*)\b", re.I)
PHOTO_BAIT = re.compile(r"\b(?:преврати|раздень|разден\w*)\s+(?:\w+\s+){0,2}фото\w*\b", re.I)
STORY_ACTION = re.compile(r"\b(?:клик\w*|открыть|открой\w*|перейд\w*|смотреть|смотри\w*)\b", re.I)
ADULT_LINK = re.compile(r"(?:^|[./_\-])(?:onlyfans|porn(?:hub)?|porno|эротик\w*|порно\w*)(?:[./_\-]|$)", re.I)


def _links(obj: Any) -> list[str]:
    return extract_links(obj)


def _promotion(text: str, links: list[str] | None = None) -> bool:
    # A link, a name, a photo or an age label alone never establishes a match.
    return bool((URL.search(text) or links) and ADULT.search(text) and INVITATION.search(text))


def profile_signal(full_result: Any, stories: Any = None, weak_nickname: bool = False,
                   photo_visible: bool = False, channel_message: Any = None) -> str | None:
    """Require a visible photo and an explicit adult invitation with a link in one source."""
    full = getattr(full_result, "full_user", None)
    if full is None or not photo_visible:
        return None
    if _promotion(str(getattr(full, "about", "") or "")):
        return "В био есть приглашение к взрослому контенту и ссылка. Проверьте вручную."
    if channel_message is not None and _promotion(
        str(getattr(channel_message, "message", "") or ""), _links(channel_message)
    ):
        return "В публикации привязанного канала есть приглашение к взрослому контенту и ссылка. Проверьте вручную."
    story_list = stories if stories is not None else getattr(full, "stories", None)
    for story in getattr(story_list, "stories", None) or ():
        if _promotion(str(getattr(story, "caption", "") or ""), _links(story)):
            return "В активной сторис есть приглашение к взрослому контенту и ссылка. Проверьте вручную."
    return None


def quick_channel_signal(full_result: Any, message: Any) -> str | None:
    """Use explicit textual evidence from the linked channel, never the avatar's appearance."""
    full = getattr(full_result, "full_user", None)
    channel_id = getattr(full, "personal_channel_id", None)
    if not channel_id or message is None:
        return None
    channel = next((c for c in getattr(full_result, "chats", ()) or ()
                    if getattr(c, "id", None) == channel_id), None)
    title = str(getattr(channel, "title", "") or "")
    caption = str(getattr(message, "message", "") or "")
    if ((SEXUAL_BAIT.search(title) and (PHOTO_BAIT.search(caption) or _promotion(caption, _links(message))))
            or (EXPLICIT_CHANNEL_TITLE.search(title) and GENERATION_PROMO.search(caption))):
        return "В названии связанного канала и его публикации есть признаки взрослой приманки. Проверьте вручную."
    return None


def quick_story_signal(stories: Any) -> str | None:
    """Flag explicit adult destination links with a call to action for manual review."""
    for story in getattr(stories, "stories", None) or ():
        caption = str(getattr(story, "caption", "") or "")
        if not STORY_ACTION.search(caption):
            continue
        links = _links(story) + URL.findall(caption)
        for link in links:
            try:
                parsed = urlsplit(link if "://" in link else "https://" + link)
                destination = unquote((parsed.hostname or "") + parsed.path)
            except ValueError:
                continue
            if ADULT_LINK.search(destination):
                return "В сторис есть призыв открыть ссылку с признаками взрослого контента. Проверьте вручную."
    return None


def quick_linked_story_review(stories: Any) -> str | None:
    """Send linked stories to a human without judging photos or opening links."""
    for story in getattr(stories, "stories", None) or ():
        if extract_links(story):
            return "В активной сторис есть ссылка. Проверьте вручную."
    return None


def quick_linked_channel_review(full_result: Any) -> str | None:
    """A linked channel is a review lead, not evidence of spam."""
    if getattr(getattr(full_result, "full_user", None), "personal_channel_id", None):
        return "К профилю привязан канал. Проверьте вручную."
    return None


def review_fingerprint(full_result: Any, stories: Any = None, channel_message: Any = None,
                       *, photo_visible: bool = False) -> list[str]:
    """Keep hashes of meaningful review signals, never names, raw bios or URLs."""
    if not photo_visible:
        return []
    full = getattr(full_result, "full_user", None)
    if full is None:
        return []
    found = set()

    def add(kind: str, obj: Any, links: list[str], qualifies: bool) -> None:
        if not qualifies or not links:
            return
        destinations = link_facts([obj])["links"]
        for destination in destinations:
            found.add(hashlib.sha256(f"{kind}:{destination}".encode()).hexdigest())

    bio = str(getattr(full, "about", "") or "")
    bio_links = _links(full)
    add("bio", full, bio_links, bool(ADULT.search(bio) or INVITATION.search(bio)))
    story_list = stories if stories is not None else getattr(full, "stories", None)
    for story in getattr(story_list, "stories", None) or ():
        caption = str(getattr(story, "caption", "") or "")
        links = _links(story)
        add("story", story, links,
            bool(STORY_ACTION.search(caption) or ADULT.search(caption) or INVITATION.search(caption)))
    if channel_message is not None:
        caption = str(getattr(channel_message, "message", "") or "")
        links = _links(channel_message)
        add("channel", channel_message, links,
            bool(ADULT.search(caption) or INVITATION.search(caption) or STORY_ACTION.search(caption)
                 or quick_channel_signal(full_result, channel_message)))
    return sorted(found)


def single_story_signal(story: Any, image_text: str = "") -> str | None:
    """Require a clickable destination and independent evidence of adult promotion."""
    links = extract_links(story)
    if not links:
        return None
    text = str(getattr(story, "caption", "") or "") + " " + image_text
    adult_destination = False
    for link in links:
        try:
            parsed = urlsplit(link if "://" in link else "https://" + link)
            adult_destination |= bool(ADULT_LINK.search(unquote((parsed.hostname or "") + parsed.path)))
        except ValueError:
            continue
    if ((ADULT.search(text) and (STORY_ACTION.search(text) or INVITATION.search(text) or PHOTO_BAIT.search(text)))
            or SEXUAL_BAIT.search(text)
            or (adult_destination and STORY_ACTION.search(text))):
        return "В сторис есть ссылка и признаки взрослой рекламной приманки. Проверьте вручную."
    return None


def linked_story_signal(stories: Any, *, target_nickname: bool) -> str | None:
    """A linked call to action is a review signal only with the agreed nickname."""
    if not target_nickname:
        return None
    for story in getattr(stories, "stories", None) or ():
        caption = str(getattr(story, "caption", "") or "")
        if STORY_ACTION.search(caption) and (_links(story) or URL.search(caption)):
            return "В публикации есть призыв открыть ссылку и характерный ник. Проверьте вручную."
    return None


def _cache_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("""CREATE TABLE IF NOT EXISTS evidence (
        user_id TEXT PRIMARY KEY, at INTEGER NOT NULL, status TEXT NOT NULL, signal TEXT, facts_json TEXT
    )""")
    if "facts_json" not in {row[1] for row in db.execute("PRAGMA table_info(evidence)")}:
        db.execute("ALTER TABLE evidence ADD COLUMN facts_json TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS evidence_age ON evidence(at)")
    db.execute("DELETE FROM evidence WHERE at < ?", (int(time.time()) - CACHE_TTL,))
    db.commit()
    return db


def _read_cache(path: Path, user_ids: list[int]) -> dict[str, Any]:
    with closing(_cache_db(path)) as db:
        result = {}
        for user_id in set(user_ids):
            row = db.execute("SELECT at,status,signal,facts_json FROM evidence WHERE user_id=?", (str(user_id),)).fetchone()
            if row:
                try:
                    facts = json.loads(row[3]) if row[3] else {}
                except (ValueError, TypeError):
                    facts = {}
                result[str(user_id)] = {"at": row[0], "status": row[1], "signal": row[2], "facts": facts}
        return result


def _write_cache(path: Path, cache: dict[str, Any]) -> None:
    with closing(_cache_db(path)) as db:
        with db:
            db.executemany("""INSERT INTO evidence(user_id,at,status,signal,facts_json) VALUES (?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET at=excluded.at,status=excluded.status,
                signal=excluded.signal,facts_json=excluded.facts_json""",
                ((key, entry["at"], entry["status"], entry.get("signal"),
                  json.dumps(entry.get("facts") or {})) for key, entry in cache.items()))


def invalidate_evidence(user_ids: list[int], *, quick_only: bool = False) -> None:
    """Forget cached observations for a fresh scan, preserving moderation decisions."""
    for path in ((QUICK_CACHE_FILE,) if quick_only else (CACHE_FILE, QUICK_CACHE_FILE)):
        if not path.exists():
            continue
        with closing(_cache_db(path)) as db, db:
            db.executemany("DELETE FROM evidence WHERE user_id=?", ((str(uid),) for uid in user_ids))

def _photo_visible(user: Any) -> bool | None:
    if user is None:
        return None
    photo = getattr(user, "photo", None)
    if photo is not None:
        return type(photo).__name__ not in {"UserProfilePhotoEmpty", "PhotoEmpty"}
    return None if getattr(user, "min", False) else False


class _Interrupted(Exception):
    pass


class EvidenceSession:
    """Reuse OCR and a lazily opened Telegram connection during one review."""

    def __init__(self, client_factory: Callable[[], Any], session_lock: Callable[[], Any]):
        self.client_factory = client_factory
        self.session_lock = session_lock
        self.stack = ExitStack()
        self.connection = ExitStack()
        self.client = None

    def __enter__(self):
        self.ocr = self.stack.enter_context(StoryOCR())
        return self

    def get_client(self):
        if self.client is None:
            try:
                self.connection.enter_context(self.session_lock())
                client = self.client_factory()
                self.connection.callback(lambda: client.disconnect() if client.is_connected() else None)
                client.flood_sleep_threshold = 0
                client.connect()
                if not client.is_user_authorized():
                    raise RuntimeError("Telegram-сессия не авторизована.")
                self.client = client
            except BaseException:
                self.release_client()
                raise
        return self.client

    def release_client(self):
        self.client = None
        self.connection.close()

    def __exit__(self, *exc):
        try:
            self.release_client()
        finally:
            self.stack.close()


def enrich_candidates(
    candidates: list[dict[str, Any]], client_factory: Callable[[], Any],
    session_lock: Callable[[], Any], cache_path: Path | None = None, *,
    stop_event: Any = None, quick: bool = False, review_all: bool = False,
    progress: Callable[[dict[str, int]], None] | None = None,
    session: EvidenceSession | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    if session is not None:
        return _enrich_candidates(candidates, client_factory, session_lock, cache_path,
                                  stop_event=stop_event, quick=quick, review_all=review_all,
                                  progress=progress, ocr=session.ocr, session=session)
    with StoryOCR() as ocr:
        return _enrich_candidates(candidates, client_factory, session_lock, cache_path,
                                  stop_event=stop_event, quick=quick, review_all=review_all,
                                  progress=progress, ocr=ocr)


def _enrich_candidates(
    candidates: list[dict[str, Any]], client_factory: Callable[[], Any],
    session_lock: Callable[[], Any], cache_path: Path | None = None, *,
    stop_event: Any = None, quick: bool = False, review_all: bool = False,
    progress: Callable[[dict[str, int]], None] | None = None, ocr: StoryOCR,
    session: EvidenceSession | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Inspect accessible sources in bounded sessions. Never ban or fetch external URLs."""
    from telethon import functions, types

    broad = quick or review_all
    cache_path = cache_path or (QUICK_CACHE_FILE if quick else CACHE_FILE)
    cache = _read_cache(cache_path, [int(item["user_id"]) for item in candidates])
    now = int(time.time())
    cache = {key: value for key, value in cache.items()
             if isinstance(value, dict) and now - int(value.get("at") or 0) < CACHE_TTL}

    def eligible(item: dict[str, Any]) -> bool:
        return (item.get("reason_code") in {"nickname_review", "profile_probe", "suspicious"}
                and (broad or item.get("target_nickname"))
                and item.get("photo_visible") is not False)

    targets = [item for item in candidates if eligible(item)]
    waiting = []
    for item in targets:
        entry = cache.get(str(item["user_id"]))
        ttl = CACHE_TTL if entry and entry.get("status") == "checked" else PARTIAL_TTL
        if not entry or now - int(entry.get("at") or 0) >= ttl:
            waiting.append(item)

    processed = len(targets) - len(waiting)

    def report() -> None:
        if progress is not None:
            progress({"processed": processed, "total": len(targets)})

    report()
    halted = False
    failed = False
    retry_after = 0

    def stopping() -> bool:
        return stop_event is not None and stop_event.is_set()

    def request(client: Any, req: Any) -> Any:
        if stopping():
            raise _Interrupted()
        try:
            return client(req)
        finally:
            if stop_event is None:
                time.sleep(REQUEST_GAP)
            else:
                stop_event.wait(REQUEST_GAP)

    def channel_message(client: Any, full_result: Any) -> tuple[Any, bool]:
        full = full_result.full_user
        channel_id = getattr(full, "personal_channel_id", None)
        message_id = getattr(full, "personal_channel_message", None)
        if not channel_id:
            return None, False
        if not message_id:
            return None, True
        chat = next((c for c in getattr(full_result, "chats", ()) or ()
                     if getattr(c, "id", None) == channel_id), None)
        access_hash = getattr(chat, "access_hash", None)
        if access_hash is None:
            return None, True
        channel = types.InputChannel(channel_id=channel_id, access_hash=access_hash)
        try:
            result = request(client, functions.channels.GetMessagesRequest(
                channel=channel, id=[types.InputMessageID(id=message_id)]))
        except Exception as exc:
            if type(exc).__name__ in LIMITED_ERRORS:
                return None, True
            raise
        messages = getattr(result, "messages", ()) or ()
        return next((m for m in messages if getattr(m, "id", None) == message_id), None), not bool(messages)

    max_profiles = QUICK_MAX_PROFILES if quick else MAX_PROFILES_PER_RUN
    for start in range(0, min(len(waiting), max_profiles), SESSION_BATCH):
        if halted or stopping():
            break
        batch = waiting[start:min(start + SESSION_BATCH, max_profiles)]
        with (nullcontext() if session is not None else session_lock()):
            client = session.get_client() if session is not None else client_factory()
            try:
                if session is None:
                    client.flood_sleep_threshold = 0
                    client.connect()
                    if not client.is_user_authorized():
                        raise RuntimeError("Telegram-сессия не авторизована.")
                for item in batch:
                    if stopping():
                        break
                    user_id = int(item["user_id"])
                    signal = None
                    sources = []
                    stories = None
                    message = None
                    result = None
                    visible = False
                    diagnostics = dict.fromkeys(("stories", "linked_stories", "ocr_read", "ocr_unavailable",
                                                 "ocr_failed", "download_failed", "media_skipped"), 0)
                    status = "checked"
                    try:
                        access_hash = item.get("access_hash")
                        if access_hash is not None:
                            peer = types.InputPeerUser(user_id=user_id, access_hash=int(access_hash))
                        else:
                            try:
                                peer = client.get_input_entity(user_id)
                            except ValueError:
                                peer = None
                        if peer is None:
                            status = "limited"
                            cache[str(user_id)] = {"at": int(time.time()), "status": status, "signal": None}
                            processed += 1
                            report()
                            continue
                        result = request(client, functions.users.GetFullUserRequest(id=peer))
                        if broad:
                            sources.append(getattr(result, "full_user", None))
                        visible = item.get("photo_visible")
                        user = next((u for u in getattr(result, "users", ()) or ()
                                     if getattr(u, "id", None) == user_id), None)
                        current_visible = _photo_visible(user)
                        if current_visible is not None:
                            visible = current_visible
                        if visible is None:
                            status = "limited"
                        elif visible:
                            signal = profile_signal(result, photo_visible=True)
                            if not signal:
                                message, limited = channel_message(client, result)
                                if broad:
                                    sources.append(message)
                                if limited:
                                    status = "limited"
                                signal = profile_signal(result, photo_visible=True, channel_message=message)
                                if broad and not signal and message is not None:
                                    signal = (profile_signal(result, photo_visible=True, channel_message=message)
                                              or quick_channel_signal(result, message))
                            if broad and not signal:
                                signal = quick_linked_channel_review(result)
                            if not signal:
                                stories = getattr(result.full_user, "stories", None)
                                if stories is None:
                                    try:
                                        stories = request(client, functions.stories.GetPeerStoriesRequest(peer=peer)).stories
                                    except Exception as exc:
                                        if type(exc).__name__ in LIMITED_ERRORS:
                                            status = "limited"
                                        else:
                                            raise
                                signal = profile_signal(result, stories, photo_visible=True)
                                if broad:
                                    story_items = getattr(stories, "stories", None) or ()
                                    sources.extend(story_items)
                                    diagnostics["stories"] = len(story_items)
                                    diagnostics["linked_stories"] = sum(bool(extract_links(s)) for s in story_items)
                                    if not signal:
                                        signal = quick_linked_story_review(stories)
                                if broad and not signal:
                                    signal = quick_story_signal(stories)
                                if not signal:
                                    signal = linked_story_signal(stories, target_nickname=bool(item.get("target_nickname")))
                            if not signal and item.get("target_nickname"):
                                try:
                                    pinned = request(client, functions.stories.GetPinnedStoriesRequest(
                                        peer=peer, offset_id=0, limit=10))
                                    if broad:
                                        sources.extend(getattr(pinned, "stories", None) or ())
                                    signal = linked_story_signal(pinned, target_nickname=True)
                                    if not signal:
                                        signal = profile_signal(result, pinned, photo_visible=True)
                                except Exception as exc:
                                    if type(exc).__name__ in LIMITED_ERRORS:
                                        status = "limited"
                                    else:
                                        raise
                            if signal:
                                status = "checked"
                    except _Interrupted:
                        halted = True
                        break
                    except Exception as exc:
                        if type(exc).__name__ == "FloodWaitError":
                            retry_after = max(1, int(getattr(exc, "seconds", 60)))
                            halted = True
                            break
                        if type(exc).__name__ in LIMITED_ERRORS:
                            status = "limited"
                        else:
                            failed = True
                            halted = True
                            break
                    facts = link_facts(sources) if broad else {}
                    if broad:
                        facts["diagnostics"] = diagnostics
                        facts["review_fingerprint"] = review_fingerprint(
                            result, stories, message, photo_visible=bool(visible)
                        )
                    cache[str(user_id)] = {"at": int(time.time()), "status": status, "signal": signal,
                                           "facts": facts}
                    processed += 1
                    report()
            finally:
                if session is None and client.is_connected():
                    client.disconnect()
        _write_cache(cache_path, cache)

    relevant_cache = {str(item["user_id"]): cache[str(item["user_id"])]
                      for item in targets if str(item["user_id"]) in cache}
    repeats = repeated_signals(relevant_cache) if broad else {}
    enriched = []
    stats = {"checked": 0, "unconfirmed": 0, "unavailable": 0, "deferred": 0, "limited": 0}
    if quick:
        for key in ("stories", "linked_stories", "ocr_read", "ocr_unavailable", "ocr_failed",
                    "download_failed", "media_skipped"):
            stats[key] = sum(int(((entry.get("facts") or {}).get("diagnostics") or {}).get(key) or 0)
                             for entry in relevant_cache.values())
    if failed:
        stats["unavailable"] = 1
    if retry_after:
        stats["retry_after"] = retry_after
    for candidate in candidates:
        item = dict(candidate)
        if eligible(item):
            entry = cache.get(str(item["user_id"]))
            if not entry:
                stats["deferred"] += 1
                stats["unconfirmed"] += 1
            else:
                if entry.get("status") == "checked":
                    stats["checked"] += 1
                else:
                    stats["limited"] += 1
                signal = entry.get("signal") or repeats.get(str(item["user_id"]))
                if signal:
                    item["reason_code"] = "profile_evidence"
                    item["reason"] = signal
                    item["review_fingerprint"] = list((entry.get("facts") or {}).get("review_fingerprint") or [])
                else:
                    stats["unconfirmed"] += 1
        if item.get("reason_code") != "profile_probe":
            enriched.append(item)
    return enriched, stats
