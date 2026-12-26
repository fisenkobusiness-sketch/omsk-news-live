# -*- coding: utf-8 -*-
"""Review and selectively remove deleted or clearly spam-like community members."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

import requests

from vk_inbox_auth import get_vk_inbox_token

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / ".secrets"
RUNTIME = ROOT / "runtime"
STATE_FILE = RUNTIME / "member_cleanup_state.json"
COVERAGE_FILE = RUNTIME / "member_cleanup_coverage.json"
VK_API = "https://api.vk.com/method"
VK_API_VERSION = "5.199"
HTTP_TIMEOUT = 20
PAGE_SIZE = 1000
MAX_MESSAGES_PER_SCAN = 60
QUICK_RECENT_MEMBERS = 200
MAX_NICKNAME_REVIEWS_PER_SCAN = 10
REVIEW_PAGE_SIZE = 20
REVIEW_PAGE_TTL = 24 * 60 * 60

# Keep these targets aligned with the existing selective promo-audit menu.
from promo_audit import TELEGRAM_TARGETS, VK_TARGETS  # noqa: E402

# Only explicit adult/spam wording is a candidate signal. A photo, emoji, or
# ordinary personal name is never enough to suggest removal.
ADULT_SPAM_SIGNAL = re.compile(
    r"(?:порно|porn|onlyfans|(?:^|[^a-z])sex(?:$|[^a-z])|секс|интим|эротик|"
    r"раздень|разден|голая|нюдс|nude|strip|18\s*\+|бесплатн\w*\s+генерац|"
    r"генерац\w*\s+фото)",
    re.IGNORECASE,
)
FEMALE_NAME_SIGNAL = re.compile(
    r"(?<![а-яё])(?:аня|анна|анночка|вика|виктория|викочка|лера|лерочка|лерка|"
    r"валерия|катя|катюша|катюшка|екатерина|настя|настенька|анастасия|даша|"
    r"дашенька|дарья|маша|машенька|мария|оля|ольга|наташа|наталья|юля|юлия|"
    r"света|светлана|софия|соня|алина|алиса|полина|ксения|вероника|ева|милана|"
    r"диана|лиза|елизавета|карина|ира|ирина|таня|татьяна|лена|елена|марина|"
    r"оксана|галина|жанна|белла|элина)(?![а-яё])",
    re.IGNORECASE,
)
EMOJI_SIGNAL = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF]")
SWEET_ALIAS = re.compile(r"\b(?:конфетк\w*|зефирк\w*|сахароч\w*|плюшк\w*|лапочк\w*|"
                         r"зайка|зайчик|заинька|котик|котёнок|котенок|кошечка|киска|киса|"
                         r"мурочка|мурка|милашка|пупсик|солнышко)\b", re.I)
DIMINUTIVE_NAME = re.compile(r"[а-яё]{3,}(?:очка|ечка|енька|онька|ушка|юшка|уся)", re.I)
HANDLE_SUFFIX = re.compile(r"(?:^|_)[a-z]{1,6}\d{2,}[a-z]{0,3}$", re.I)
HOMOGLYPHS = str.maketrans("аеорсхуктмн", "aeopcxyktmh")


_STATE_LOCK = threading.RLock()
_SCAN_LOCK = threading.Lock()
_BULK_DELETE_LOCK = threading.Lock()
_REVIEW_PAGE_LOCK = threading.Lock()
_DEEP_REVIEW_LOCK = threading.Lock()
DEEP_REVIEW_BATCH = 20
DEEP_REVIEW_VERSION = 5
_DEEP_STOP = threading.Event()
_DEEP_ACTIVE_GROUP: str | None = None
_DEEP_PHASE: str | None = None
_DEEP_CARD: tuple[str, int] | None = None
_CONTROL_LOCK = threading.RLock()
_LIVE_MODERATION_CARDS: dict[tuple[str, str, str], tuple[int, str, dict[str, Any]]] = {}
_DEEP_REVIEW_STOP = threading.Event()
_DEEP_REVIEW_GROUP: str | None = None
_DEEP_REVIEW_MODE: str | None = None
_DEEP_REVIEW_PROGRESS: tuple[str, str, int] | None = None
_QUICK_STOP = threading.Event()
_QUICK_ACTIVE_GROUP: str | None = None
_QUICK_TIMERS_LOCK = threading.RLock()
_QUICK_TIMERS: dict[str, threading.Timer] = {}


def _secret(filename: str, env_name: str) -> str:
    value = os.getenv(env_name, "").strip()
    if value:
        return value
    try:
        return (SECRETS / filename).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _vk_member_token() -> str:
    return (
        _secret("vk_member_cleanup_user_token.txt", "VK_MEMBER_CLEANUP_USER_TOKEN")
        or get_vk_inbox_token()
    )


def _vk_call(token: str, method: str, **params: Any) -> Any:
    response = requests.post(
        f"{VK_API}/{method}",
        data={"access_token": token, "v": VK_API_VERSION, **params},
        timeout=HTTP_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("error"):
        error = payload["error"]
        raise RuntimeError(f"VK {method}: {error.get('error_msg') or 'ошибка API'}")
    if "response" not in payload:
        raise RuntimeError(f"VK {method}: неожиданный ответ API")
    return payload["response"]


class TelegramAPIError(RuntimeError):
    def __init__(self, method: str, code: int | None, description: str,
                 retry_after: int | None = None):
        self.method = method
        self.code = code
        self.description = description
        self.retry_after = retry_after
        suffix = f" ({code})" if code else ""
        retry = f" Повторить через {retry_after} с." if retry_after else ""
        super().__init__(f"Telegram {method}{suffix}: {description}.{retry}".rstrip("."))

    def invalid_button_url(self) -> bool:
        description = self.description.lower()
        return self.code == 400 and any(marker in description for marker in (
            "button_url_invalid", "button_user_invalid", "button url is invalid", "inline keyboard button url",
            "wrong http url", "url host is empty",
        ))


def _safe_telegram_description(value: Any, token: str) -> str:
    text = str(value or "ошибка API")
    if token:
        text = text.replace(token, "[скрыто]")
    return re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "[скрыто]", text)[:500]


def _bot_call(token: str, method: str, data: dict[str, Any]) -> Any:
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=data,
            timeout=HTTP_TIMEOUT,
        )
    except requests.exceptions.RequestException as exc:
        # Request exceptions may include the URL and therefore the bot token.
        raise TelegramAPIError(method, None, f"сетевая ошибка ({type(exc).__name__})") from None
    try:
        result = response.json()
    except ValueError:
        raise TelegramAPIError(method, response.status_code, "ответ API не в формате JSON") from None
    if not isinstance(result, dict):
        raise TelegramAPIError(method, response.status_code, "неожиданный ответ API")
    if not result.get("ok") or response.status_code >= 400:
        code = result.get("error_code") or response.status_code
        parameters = result.get("parameters") or {}
        retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        raise TelegramAPIError(
            method, int(code) if isinstance(code, int) else None,
            _safe_telegram_description(result.get("description"), token),
            int(retry_after) if isinstance(retry_after, int) and retry_after > 0 else None,
        )
    return result.get("result")

def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("candidates"), dict):
        data["candidates"] = {}
    if not isinstance(data.get("batches"), dict):
        data["batches"] = {}
    return data


def _save_state(state: dict[str, Any]) -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STATE_FILE)


def _ensure_moderation_totals(state: dict[str, Any]) -> dict[str, Any]:
    """Initialize once from retained decisions. Older overwritten decisions cannot be recovered."""
    totals = state.get("moderation_totals")
    if isinstance(totals, dict) and isinstance(totals.get("groups"), dict):
        return totals
    groups: dict[str, dict[str, int]] = {}
    for candidate in state.get("candidates", {}).values():
        if not isinstance(candidate, dict) or candidate.get("platform") != "Telegram":
            continue
        group_key = candidate.get("group_key")
        status = candidate.get("status")
        if not group_key or status not in {"removed", "excluded"}:
            continue
        group = groups.setdefault(str(group_key), {"blocked": 0, "amnestied": 0})
        group["blocked" if status == "removed" else "amnestied"] += 1
    totals = {"version": 1, "groups": groups}
    state["moderation_totals"] = totals
    return totals


def _transition_candidate(state: dict[str, Any], candidate: dict[str, Any], status: str) -> None:
    totals = _ensure_moderation_totals(state)
    previous = candidate.get("status")
    if candidate.get("platform") == "Telegram" and candidate.get("group_key"):
        metric = None
        if status == "removed" and previous == "deleting":
            metric = "blocked"
        elif status == "excluded" and previous == "pending":
            metric = "amnestied"
        if metric:
            group = totals["groups"].setdefault(
                str(candidate["group_key"]), {"blocked": 0, "amnestied": 0}
            )
            group[metric] = int(group.get(metric) or 0) + 1
    candidate["status"] = status
    if status in {"removed", "excluded", "absent"}:
        candidate["handled_at"] = int(time.time())
    if status == "excluded" and previous == "pending" and candidate.get("platform") == "Telegram":
        candidate.setdefault("amnesty_history", []).append({
            "at": candidate["handled_at"],
            "fingerprint": list(candidate.get("review_fingerprint") or []),
        })
        candidate.pop("reopened_after_amnesty", None)


def _moderation_totals(group_key: str) -> dict[str, int]:
    with _STATE_LOCK:
        state = _load_state()
        initialized = isinstance(state.get("moderation_totals"), dict) and isinstance(
            state["moderation_totals"].get("groups"), dict
        )
        totals = _ensure_moderation_totals(state)
        if not initialized:
            _save_state(state)
        group = totals["groups"].get(group_key) or {}
        return {"blocked": int(group.get("blocked") or 0), "amnestied": int(group.get("amnestied") or 0)}


def _moderation_lines(totals: dict[str, Any]) -> str:
    blocked = f"{int(totals.get('blocked') or 0):,}".replace(",", " ")
    amnestied = f"{int(totals.get('amnestied') or 0):,}".replace(",", " ")
    return f"🚫 Заблокировано: {blocked}\n🕊 Амнистировано: {amnestied}"


def _pending_decision_count(state: dict[str, Any], group_key: str, user_ids: set[int] | None = None) -> int:
    """Count unique sent profile cards still awaiting a moderator decision."""
    return sum(
        1 for candidate in state.get("candidates", {}).values()
        if isinstance(candidate, dict) and candidate.get("platform") == "Telegram"
        and candidate.get("group_key") == group_key and candidate.get("status") == "pending"
        and candidate.get("notified_at") and not _is_weak_telegram_candidate(candidate)
        and (user_ids is None or candidate.get("user_id") is not None and int(candidate["user_id"]) in user_ids)
    )


def _pending_review_cards(state: dict[str, Any], group_key: str, user_ids: set[int]) -> list[dict[str, Any]]:
    return [dict(candidate) for candidate in state.get("candidates", {}).values()
            if isinstance(candidate, dict) and candidate.get("platform") == "Telegram"
            and candidate.get("group_key") == group_key and candidate.get("status") == "pending"
            and candidate.get("notified_at") and not _is_weak_telegram_candidate(candidate)
            and candidate.get("user_id") is not None and int(candidate["user_id"]) in user_ids]


def _remember_moderation_card(mode: str, chat_id: str, group_key: str, message_id: int,
                              text: str, markup: dict[str, Any] | None = None) -> None:
    if message_id:
        with _CONTROL_LOCK:
            _LIVE_MODERATION_CARDS[(mode, str(chat_id), group_key)] = (
                message_id, text, markup or {"inline_keyboard": []}
            )


def _refresh_moderation_cards(token: str, group_key: str) -> None:
    """Refresh the latest quick and deep cards without changing their buttons."""
    with _CONTROL_LOCK:
        lines = _moderation_lines(_moderation_totals(group_key))
        with _STATE_LOCK:
            state = _load_state()
        for key, (message_id, text, markup) in list(_LIVE_MODERATION_CARDS.items()):
            if key[2] != group_key:
                continue
            awaiting = _pending_decision_count(state, group_key, _review_ids(group_key, key[0]))
            updated = re.sub(r"🚫 Заблокировано: [\d ]+\n🕊 Амнистировано: [\d ]+",
                             lambda _: lines, text, count=1)
            updated = re.sub(r"🟠 Требуют решения: [\d ]+\.",
                             f"🟠 Требуют решения: {awaiting:,}.".replace(",", " "), updated, count=1)
            if updated == text:
                continue
            try:
                _bot_call(token, "editMessageText", {
                    "chat_id": key[1], "message_id": message_id, "text": updated,
                    "disable_web_page_preview": True, "reply_markup": markup,
                })
                _LIVE_MODERATION_CARDS[key] = (message_id, updated, markup)
            except Exception as exc:
                print(f"[Member cleanup] Не удалось обновить счётчики: {type(exc).__name__}", flush=True)


def _quick_status_message(token: str, chat_id: str, group_key: str, message_id: int,
                          text: str, markup: dict[str, Any] | None = None) -> tuple[int, str]:
    with _CONTROL_LOCK:
        lines = _moderation_lines(_moderation_totals(group_key))
        pattern = r"🚫 Заблокировано: [\d ]+\n🕊 Амнистировано: [\d ]+"
        text = re.sub(pattern, lambda _: lines, text, count=1) if re.search(pattern, text) else text + "\n" + lines
        if message_id:
            _bot_call(token, "editMessageText", {
                "chat_id": str(chat_id), "message_id": message_id, "text": text,
                "disable_web_page_preview": True, "reply_markup": markup or {"inline_keyboard": []},
            })
        else:
            message_id = int(_bot_message(token, chat_id, text, markup).get("message_id") or 0)
        _remember_moderation_card("quick", chat_id, group_key, message_id, text, markup)
        return message_id, text


def _record_coverage(group_key: str, details: dict[str, Any]) -> None:
    """Keep a local, aggregate-only record of the latest read-only scan."""
    fields = ("total", "list_count", "log_count", "search_count", "list_warning", "log_warning", "search_warning")
    entry = {key: details.get(key) for key in fields}
    entry["checked_at_unix"] = int(time.time())
    with _STATE_LOCK:
        try:
            data = json.loads(COVERAGE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data[group_key] = entry
        RUNTIME.mkdir(parents=True, exist_ok=True)
        temporary = COVERAGE_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(COVERAGE_FILE)


def _coverage_summary(details: dict[str, Any]) -> str:
    listed = int(details.get("list_count") or 0)
    logged = int(details.get("log_count") or 0)
    searched = int(details.get("search_count") or 0)
    lines = [f"Из списка Telegram: {listed}; из журнала: {logged}; по поиску ников: {searched}."]
    for key in ("list_warning", "log_warning", "search_warning"):
        if details.get(key):
            lines.append("⚠️ " + str(details[key]))
    return "\n".join(lines)


def _candidate_key(platform: str, group_key: str, user_id: int) -> str:
    return f"{platform}:{group_key}:{user_id}"


def _candidate_button_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _upsert_candidate(
    state: dict[str, Any],
    *,
    platform: str,
    group_key: str,
    group_name: str,
    user_id: int,
    display_name: str,
    profile_url: str,
    reason: str,
    reason_code: str,
    access_hash: int | None = None,
    review_fingerprint: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    _ensure_moderation_totals(state)
    key = _candidate_key(platform, group_key, user_id)
    candidates = state["candidates"]
    candidate = candidates.get(key)
    new_for_review = False

    if isinstance(candidate, dict) and platform == "Telegram" and candidate.get("status") == "removed":
        return candidate, False
    if isinstance(candidate, dict) and candidate.get("status") == "excluded":
        current = set(review_fingerprint or [])
        previous = set(candidate.get("review_fingerprint") or [])
        if (platform != "Telegram" or reason_code != "profile_evidence"
                or not current or not current.difference(previous)):
            return candidate, False
        if not candidate.get("amnesty_history"):
            candidate["amnesty_history"] = [{
                "at": int(candidate.get("handled_at") or 0),
                "fingerprint": sorted(previous),
            }]
        candidate["status"] = "pending"
        candidate["reopened_after_amnesty"] = True
        candidate.pop("notified_at", None)
        candidate.pop("telegram_message_id", None)
        candidate.pop("deep_deleted_offered", None)
        new_for_review = True
    if isinstance(candidate, dict) and candidate.get("status") == "removed":
        candidate["status"] = "pending"
        candidate.pop("notified_at", None)
        candidate.pop("telegram_message_id", None)
        new_for_review = True
    elif not isinstance(candidate, dict):
        candidate = {
            "key": key,
            "button_key": _candidate_button_key(key),
            "platform": platform,
            "group_key": group_key,
            "group_name": group_name,
            "user_id": int(user_id),
            "status": "pending",
            "created_at": int(time.time()),
        }
        candidates[key] = candidate
        new_for_review = True

    candidate.update(
        {
            "platform": platform,
            "group_key": group_key,
            "group_name": group_name,
            "user_id": int(user_id),
            "display_name": str(display_name or f"ID {user_id}")[:180],
            "profile_url": str(profile_url or "")[:300],
            "reason": str(reason or "подозрительный профиль")[:300],
            "reason_code": reason_code,
            "last_seen_at": int(time.time()),
        }
    )
    if access_hash is not None:
        candidate["access_hash"] = int(access_hash)
    if review_fingerprint is not None:
        candidate["review_fingerprint"] = list(review_fingerprint)
    if candidate.get("reopened_after_amnesty") and candidate.get("status") == "pending":
        candidate["reason"] = "Ранее оставлен. Появились новые признаки. " + str(candidate["reason"])
    if candidate.get("status") not in {"pending", "deleting"}:
        candidate["status"] = "pending"
    if candidate.get("status") == "pending" and not candidate.get("notified_at"):
        new_for_review = True
    return candidate, new_for_review


def _profile_signal(value: str) -> str | None:
    normalized = unicodedata.normalize("NFKC", value or "")
    match = ADULT_SPAM_SIGNAL.search(normalized)
    if not match:
        # Check Latin spam words with visually similar Cyrillic characters.
        match = ADULT_SPAM_SIGNAL.search(normalized.casefold().translate(HOMOGLYPHS))
    return match.group(0) if match else None


def _female_name_with_emoji(value: str) -> bool:
    value = str(value or "")
    return bool(FEMALE_NAME_SIGNAL.search(value) and EMOJI_SIGNAL.search(value))


def _nickname_review_signal(display_name: str, username: str = "") -> str | None:
    """Weak style cues for manual review only. They do not establish spam."""
    name = unicodedata.normalize("NFKC", str(display_name or "")).strip()
    handle = unicodedata.normalize("NFKC", str(username or "")).lstrip("@").strip()
    plain = EMOJI_SIGNAL.sub(" ", name)
    words = re.findall(r"[a-zа-яё]{3,}", plain, re.I)
    decorated = bool(EMOJI_SIGNAL.search(name))
    sweet = bool(SWEET_ALIAS.search(name))
    suffix = bool(HANDLE_SUFFIX.search(handle))
    if decorated and (len(words) == 1 or _female_name_with_emoji(name)):
        detail = "Имя с эмодзи"
    elif sweet:
        detail = "Ласковое прозвище в имени"
    elif len(words) == 1 and DIMINUTIVE_NAME.fullmatch(words[0]):
        detail = "Уменьшительная форма имени"
    elif suffix and decorated:
        detail = "Эмодзи и буквенно-цифровой суффикс username"
    else:
        return None
    return (detail + " — слабый признак оформления ника. Сам по себе не доказывает "
            "спам; проверьте профиль вручную.")


def _target_nickname(name: str) -> bool:
    """Match the agreed nickname styles, never infer from a profile photo."""
    name = unicodedata.normalize("NFKC", str(name or "")).strip()
    plain = EMOJI_SIGNAL.sub(" ", name)
    words = re.findall(r"[а-яё]{3,}", plain, re.I)
    if not words:
        return False
    if any(DIMINUTIVE_NAME.fullmatch(word) for word in words):
        return True
    if SWEET_ALIAS.search(plain) and len(words) >= 2:
        return True
    extra_names = re.search(r"\b(?:анюта|тася|стася|флора|каролина|милена|полина|алина)\b", plain, re.I)
    return bool(EMOJI_SIGNAL.search(name) and (FEMALE_NAME_SIGNAL.search(plain) or extra_names))


def _telegram_reason(user: Any) -> tuple[str, str] | None:
    if bool(getattr(user, "deleted", False)):
        return "deleted", "Telegram помечает аккаунт как удалённый."
    display_name = " ".join(
        str(value or "")
        for value in (
            getattr(user, "first_name", ""),
            getattr(user, "last_name", ""),
        )
    )
    name = " ".join(
        str(value or "")
        for value in (
            getattr(user, "first_name", ""),
            getattr(user, "last_name", ""),
            getattr(user, "username", ""),
        )
    )
    signal = _profile_signal(name)
    if signal:
        prefix = "бот" if bool(getattr(user, "bot", False)) else "профиль"
        return "nickname_review", f"В имени или username {prefix} найден маркер «{signal}»; требуется дополнительный признак."
    nickname = _nickname_review_signal(display_name, getattr(user, "username", "") or "")
    if nickname:
        return "nickname_review", nickname
    return None


def _vk_reason(user: dict[str, Any]) -> tuple[str, str] | None:
    deactivated = str(user.get("deactivated") or "").casefold()
    if deactivated == "deleted":
        return "deleted", "ВК помечает аккаунт как удалённый."
    if deactivated == "banned":
        return "banned", "ВК помечает аккаунт как заблокированный."
    display_name = " ".join(
        str(user.get(field) or "")
        for field in ("first_name", "last_name")
    )
    profile_text = " ".join(
        str(user.get(field) or "")
        for field in ("first_name", "last_name", "screen_name", "status", "site")
    )
    signal = _profile_signal(profile_text)
    if signal:
        return "suspicious", f"В публичных данных профиля есть маркер «{signal}»."
    nickname = _nickname_review_signal(display_name, str(user.get("screen_name") or ""))
    if nickname:
        return "nickname_review", nickname
    return None


def _recent_telegram_members(
    client: Any, entity: Any, limit: int | None = None, *,
    current_only: bool = False, details: dict[str, Any] | None = None,
) -> dict[int, Any]:
    """Read recent joins, optionally confirming each current membership."""
    from telethon import functions, types

    latest: dict[int, tuple[bool, Any]] = {}
    details = details if details is not None else {}
    confirmed = 0
    max_id = 0
    while True:
        try:
            result = client(functions.channels.GetAdminLogRequest(
                channel=entity, q="",
                events_filter=types.ChannelAdminLogEventsFilter(join=True, invite=True, leave=True),
                max_id=max_id, min_id=0, limit=100,
            ))
        except Exception as exc:
            if not current_only:
                raise
            details["log_warning"] = f"Чтение журнала прервано ({type(exc).__name__})."
            break
        events = result.events
        if not events:
            break
        users = {int(user.id): user for user in result.users}
        for event in sorted(events, key=lambda item: int(item.id), reverse=True):
            action = event.action
            kind = type(action).__name__
            if kind == "ChannelAdminLogEventActionParticipantInvite":
                participant = action.participant
                user_id = getattr(participant, "user_id", None)
                if user_id is None:
                    user_id = getattr(getattr(participant, "peer", None), "user_id", None)
                joined = True
            elif kind in (
                "ChannelAdminLogEventActionParticipantJoin",
                "ChannelAdminLogEventActionParticipantJoinByInvite",
                "ChannelAdminLogEventActionParticipantJoinByRequest",
                "ChannelAdminLogEventActionParticipantLeave",
            ):
                user_id = event.user_id
                joined = kind != "ChannelAdminLogEventActionParticipantLeave"
            else:
                continue
            if user_id is not None and int(user_id) not in latest:
                user_id = int(user_id)
                user = users.get(user_id)
                if current_only and joined and user is not None:
                    try:
                        joined = _current_telegram_participant(client, entity, user) is not None
                    except Exception as exc:
                        if isinstance(exc, ValueError) or type(exc).__name__ in {
                            "UserIdInvalidError", "PeerIdInvalidError", "UserPrivacyRestrictedError",
                        }:
                            details["quick_unconfirmed"] = int(details.get("quick_unconfirmed") or 0) + 1
                            latest[user_id] = (False, None)
                            continue
                        details["log_warning"] = (
                            f"Не удалось подтвердить членство ({type(exc).__name__})."
                        )
                        break
                    finally:
                        time.sleep(0.5)
                latest[user_id] = (joined, user)
                if joined and user is not None:
                    confirmed += 1
                    if current_only and confirmed % 10 == 0 and details.get("_progress"):
                        details["_progress"]("collecting", {"found": confirmed, "total": limit})
                    if current_only and limit and confirmed >= limit:
                        break
        if details.get("log_warning") and current_only:
            break
        if limit and sum(joined and user is not None for joined, user in latest.values()) >= limit:
            break
        next_id = min(int(event.id) for event in events)
        if max_id and next_id >= max_id:
            break
        max_id = next_id
    members = [(user_id, user) for user_id, (joined, user) in latest.items()
               if joined and user is not None]
    return dict(members[:limit] if limit else members)


class _MemberAbsentError(RuntimeError):
    """Telegram confirmed that the account is no longer a member."""


def _current_telegram_participant(client: Any, entity: Any, participant: Any) -> Any:
    from telethon import functions, types

    try:
        current = client(functions.channels.GetParticipantRequest(
            channel=entity, participant=participant,
        )).participant
    except Exception as exc:
        if type(exc).__name__ == "UserNotParticipantError":
            return None
        raise
    if isinstance(current, types.ChannelParticipantLeft) or (
        isinstance(current, types.ChannelParticipantBanned) and
        (current.left or getattr(getattr(current, "banned_rights", None), "view_messages", False))
    ):
        return None
    return current


def _scan_telegram(
    group_key: str, group_name: str, details: dict[str, Any] | None = None, *,
    recent_limit: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    try:
        from external_sources import _new_telegram_client
        from telegram_session_lock import telegram_user_session_lock
        from telethon import functions, types
    except Exception as exc:
        raise RuntimeError(f"Не удалось загрузить Telegram-сессию: {exc}") from exc

    details = details if details is not None else {}
    found: list[dict[str, Any]] = []
    profile_pool: list[dict[str, Any]] = []
    details["_profile_pool"] = profile_pool
    seen: set[int] = set()
    details.update(list_count=0, log_count=0, search_count=0)

    def inspect_user(user: Any, include_profile: bool = True) -> None:
        classification = _telegram_reason(user)
        user_id = int(getattr(user, "id", 0) or 0)
        if not user_id or (not classification and (not include_profile or bool(getattr(user, "bot", False)))):
            return
        reason_code, reason = classification or ("profile_probe", "Проверка доступного профиля.")
        username = str(getattr(user, "username", "") or "").strip()
        profile_url = f"https://t.me/{username}" if username else f"tg://user?id={user_id}"
        photo = getattr(user, "photo", None)
        candidate = {
            "platform": "Telegram", "group_key": group_key, "group_name": group_name,
            "user_id": user_id,
            "display_name": " ".join(
                str(value or "").strip()
                for value in (getattr(user, "first_name", ""), getattr(user, "last_name", ""))
                if str(value or "").strip()
            ) or (f"@{username}" if username else f"ID {user_id}"),
            "profile_url": profile_url, "reason": reason, "reason_code": reason_code,
            "access_hash": getattr(user, "access_hash", None),
            "photo_visible": (None if photo is None and getattr(user, "min", False) else
                              photo is not None and type(photo).__name__ not in {"UserProfilePhotoEmpty", "PhotoEmpty"}),
        }
        if classification:
            found.append(candidate)
        else:
            profile_pool.append(candidate)

    with telegram_user_session_lock():
        client = _new_telegram_client()
        try:
            if recent_limit:
                client.flood_sleep_threshold = 0
            client.connect()
            if not client.is_user_authorized():
                raise RuntimeError("пользовательская Telegram-сессия не авторизована")
            entity = client.get_entity(group_key)
            try:
                full = client(functions.channels.GetFullChannelRequest(entity)).full_chat
                details["total"] = getattr(full, "participants_count", None)
            except Exception as exc:
                if type(exc).__name__ == "FloodWaitError":
                    raise
                details["total"] = None
            if recent_limit:
                # Use exactly the participant list returned by Telegram.
                # Its order is controlled by Telegram and is not join order.
                try:
                    for user in client.iter_participants(entity, limit=recent_limit):
                        if details.get("_stop") and details["_stop"].is_set():
                            break
                        user_id = int(getattr(user, "id", 0) or 0)
                        if not user_id or user_id in seen:
                            continue
                        seen.add(user_id)
                        details["list_count"] += 1
                        inspect_user(user)
                        if len(seen) % 10 == 0 and details.get("_checkpoint"):
                            details["_checkpoint"](found + profile_pool, len(seen))
                        if len(seen) % 10 == 0 and details.get("_progress"):
                            details["_progress"]("collecting", {"found": len(seen), "total": recent_limit})
                        if len(seen) >= recent_limit:
                            break
                except Exception as exc:
                    details["list_warning"] = f"Чтение списка Telegram прервано ({type(exc).__name__})."
                    if type(exc).__name__ == "FloodWaitError" and getattr(exc, "seconds", None):
                        details["retry_after"] = int(exc.seconds)
                return found, len(seen)
            try:
                for user in client.iter_participants(entity, limit=None):
                    user_id = int(getattr(user, "id", 0) or 0)
                    if user_id and user_id not in seen:
                        seen.add(user_id)
                        details["list_count"] += 1
                        inspect_user(user)
                        if details["list_count"] % 50 == 0:
                            report = details.get("_progress")
                            if report:
                                report("collecting", {"found": len(seen), "total": details.get("total")})
            except Exception as exc:
                details["list_warning"] = (
                    f"Чтение списка прервано ({type(exc).__name__}); сохранены доступные результаты."
                )
                if type(exc).__name__ == "FloodWaitError":
                    return found, len(seen)

            # The recent log can expose members omitted by getParticipants.
            # Only retain users whose latest visible join/leave action is a join.
            try:
                recent = _recent_telegram_members(client, entity)
                for user_id, user in recent.items():
                    if user_id in seen:
                        continue
                    classification = _telegram_reason(user)
                    if classification:
                        # The admin log is historical. Check even weak nickname
                        # matches before showing a card for a current member.
                        try:
                            if _current_telegram_participant(client, entity, user) is None:
                                _mark_candidate_absent(_candidate_key("Telegram", group_key, user_id))
                                continue
                        except Exception as exc:
                            details["log_warning"] = "Не удалось подтвердить часть участников журнала."
                            if type(exc).__name__ == "FloodWaitError":
                                details["rate_limited"] = True
                                break
                            continue
                        finally:
                            time.sleep(0.5)
                    seen.add(user_id)
                    details["log_count"] += 1
                    inspect_user(user, include_profile=False)
            except Exception as exc:
                details["log_warning"] = f"Журнал вступлений недоступен ({type(exc).__name__})."
                if type(exc).__name__ == "FloodWaitError":
                    details["rate_limited"] = True
        finally:
            if client.is_connected():
                client.disconnect()
    return found, len(seen)


def _vk_group_id(group_key: str, user_token: str) -> int:
    lookup_token = _secret("vk_service_key.txt", "VK_SERVICE_KEY") or user_token
    result = _vk_call(lookup_token, "groups.getById", group_ids=group_key)
    if isinstance(result, dict):
        groups = result.get("groups") or ([result] if result.get("id") else [])
    else:
        groups = result
    if not isinstance(groups, list) or not groups:
        raise RuntimeError("ВК не вернул ID выбранного сообщества.")
    group_id = groups[0].get("id") or groups[0].get("gid")
    if not group_id:
        raise RuntimeError("ВК вернул сообщество без ID.")
    return int(group_id)


def _scan_vk(group_key: str, group_name: str) -> tuple[list[dict[str, Any]], int]:
    token = _vk_member_token()
    if not token:
        raise RuntimeError(
            "Не найден пользовательский токен ВК. Настрой .secrets/vk_inbox_user_token.txt "
            "или .secrets/vk_member_cleanup_user_token.txt."
        )
    group_id = _vk_group_id(group_key, token)
    found: list[dict[str, Any]] = []
    scanned = 0
    offset = 0
    while True:
        response = _vk_call(
            token,
            "groups.getMembers",
            group_id=group_id,
            # Omitting filter requests the full member list; VK accepts only named subsets.
            count=PAGE_SIZE,
            offset=offset,
            # Include deactivated so VK returns deleted and banned account markers.
            fields="first_name,last_name,domain,status,site,deactivated",
        )
        items = response.get("items") or []
        if not items:
            break
        for item in items:
            scanned += 1
            user = item if isinstance(item, dict) else {"id": item}
            try:
                user_id = int(user.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if not user_id:
                continue
            classification = _vk_reason(user)
            if not classification:
                continue
            reason_code, reason = classification
            domain = str(user.get("domain") or "").strip()
            profile_url = (
                f"https://vk.ru/{domain}"
                if domain
                else f"https://vk.ru/id{user_id}"
            )
            display_name = " ".join(
                str(user.get(field) or "").strip()
                for field in ("first_name", "last_name")
                if str(user.get(field) or "").strip()
            ) or f"ID {user_id}"
            found.append(
                {
                    "platform": "VK",
                    "group_key": group_key,
                    "group_id": group_id,
                    "group_name": group_name,
                    "user_id": user_id,
                    "display_name": display_name,
                    "profile_url": profile_url,
                    "reason": reason,
                    "reason_code": reason_code,
                }
            )
        offset += len(items)
        if len(items) < PAGE_SIZE:
            break
        time.sleep(0.15)
    return found, scanned


def member_cleanup_menu() -> dict[str, Any]:
    buttons: list[dict[str, str]] = []
    for group_key, label in TELEGRAM_TARGETS.items():
        buttons.append(
            {
                "text": label,
                "callback_data": f"mc:s:tg:{group_key}",
            }
        )
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    rows.append([{"text": "🔍 Глубокая проверка", "callback_data": "mc:deep"}])
    return {
        "text": (
            "Выбери Telegram-сообщество. Проверю удалённые аккаунты и подозрительных "
            "пользователей среди 200 последних вступивших, доступных в журнале. "
            "Кандидатов покажу для ручного решения."
        ),
        "reply_markup": {"inline_keyboard": rows},
    }


def _scan_group(platform: str, group_key: str, details: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], int]:
    if platform == "Telegram":
        group_name = TELEGRAM_TARGETS[group_key]
        return _scan_telegram(group_key, group_name, details, recent_limit=QUICK_RECENT_MEMBERS)
    if platform == "VK":
        raise RuntimeError("Очистка участников ВК отключена: нет рабочего API-доступа.")
    raise RuntimeError("Неизвестная площадка.")


def _bot_message(token: str, chat_id: str, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "chat_id": str(chat_id),
        "text": text[:3900],
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        data["reply_markup"] = reply_markup
    return _bot_call(token, "sendMessage", data) or {}


def _candidate_message(token: str, chat_id: str, candidate: dict[str, Any]) -> int:
    label = candidate.get("group_name") or candidate.get("group_key") or "сообщество"
    platform = candidate.get("platform") or "?"
    profile_url = str(candidate.get("profile_url") or "").strip()
    display_name = str(candidate.get("display_name") or "").strip()
    text = (
        f"🔎 Проверка участников · {platform} · {label}\n\n"
        f"{candidate.get('display_name') or 'Без имени'}\n"
        f"Причина: {candidate.get('reason') or 'подозрительный профиль'}\n"
        f"ID: {candidate.get('user_id')}"
    )
    keyboard = {
        "inline_keyboard": [[
            {
                "text": "🚫 Забанить",
                "callback_data": f"mc:b:{candidate['button_key']}",
            },
            {
                "text": "✅ Оставить",
                "callback_data": f"mc:i:{candidate['button_key']}",
            },
        ]]
    }
    profile_button_added = False
    copy_button = ({"text": "📋 Копировать имя", "copy_text": {"text": display_name[:256]}}
                   if display_name else None)
    if platform == "Telegram":
        user_id = str(candidate.get("user_id") or "")
        has_public_name = profile_url.startswith("https://t.me/")
        if not has_public_name and user_id.isdigit():
            profile_url = f"tg://user?id={user_id}"
        if profile_url.startswith(("https://t.me/", "tg://user?id=")):
            profile_row = [{"text": "👤 Профиль", "url": profile_url}]
            profile_button_added = True
            if copy_button and not has_public_name:
                profile_row.append(copy_button)
            keyboard["inline_keyboard"].append(profile_row)
        elif copy_button:
            keyboard["inline_keyboard"].append([copy_button])
    elif profile_url:
        text += f"\nПрофиль: {profile_url}"
    try:
        sent = _bot_message(token, chat_id, text, keyboard)
    except TelegramAPIError as exc:
        if not (platform == "Telegram" and profile_button_added and exc.invalid_button_url()):
            raise
        # A rejected URL means Telegram did not send the message. Keep the
        # moderation buttons and ID, then retry once without the profile link.
        fallback = {"inline_keyboard": keyboard["inline_keyboard"][:1]}
        if copy_button:
            fallback["inline_keyboard"].append([copy_button])
        sent = _bot_message(token, chat_id, text + "\nСсылка на профиль недоступна.", fallback)
    return int(sent.get("message_id") or 0)


def _store_candidates(
    found: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    new_for_review: list[dict[str, Any]] = []
    current_pending: list[dict[str, Any]] = []
    with _STATE_LOCK:
        state = _load_state()
        for item in found:
            candidate, is_new = _upsert_candidate(
                state,
                platform=str(item["platform"]),
                group_key=str(item["group_key"]),
                group_name=str(item["group_name"]),
                user_id=int(item["user_id"]),
                display_name=str(item.get("display_name") or ""),
                profile_url=str(item.get("profile_url") or ""),
                reason=str(item.get("reason") or ""),
                reason_code=str(item.get("reason_code") or "suspicious"),
                access_hash=item.get("access_hash"),
                review_fingerprint=item.get("review_fingerprint"),
            )
            if candidate.get("status") != "pending":
                continue
            current_pending.append(dict(candidate))
            if (
                candidate.get("reason_code") != "deleted"
                and is_new
                and not candidate.get("notified_at")
            ):
                new_for_review.append(dict(candidate))
        _save_state(state)
    return new_for_review, current_pending


def _create_deleted_batch(
    candidates: list[dict[str, Any]],
    *,
    chat_id: str,
    summary_text: str,
) -> str:
    batch_key = uuid.uuid4().hex[:12]
    with _STATE_LOCK:
        state = _load_state()
        state["batches"][batch_key] = {
            "status": "pending",
            "candidate_keys": [str(item["key"]) for item in candidates],
            "chat_id": str(chat_id),
            "platform": str(candidates[0].get("platform") or "") if candidates else "",
            "group_key": str(candidates[0].get("group_key") or "") if candidates else "",
            "summary_text": summary_text,
            "summary_message_id": 0,
            "created_at": int(time.time()),
            "total": len(candidates),
            "removed": 0,
        }
        # Keep the local state small; old completed batches are no longer actionable.
        batches = state["batches"]
        completed = sorted(
            (
                key for key, value in batches.items()
                if isinstance(value, dict) and value.get("status") == "completed"
            ),
            key=lambda key: int((batches[key] or {}).get("created_at") or 0),
        )
        for old_key in completed[:-50]:
            batches.pop(old_key, None)
        _save_state(state)
    return batch_key


def _bind_deleted_batch_message(batch_key: str, message_id: int) -> None:
    with _STATE_LOCK:
        state = _load_state()
        batch = state.get("batches", {}).get(batch_key)
        if isinstance(batch, dict):
            batch["summary_message_id"] = int(message_id or 0)
            _save_state(state)


def _mark_candidate_absent(candidate_key: str) -> None:
    with _STATE_LOCK:
        state = _load_state()
        candidate = state.get("candidates", {}).get(candidate_key)
        if isinstance(candidate, dict) and candidate.get("status") == "pending":
            candidate["status"] = "absent"
            candidate["handled_at"] = int(time.time())
            _save_state(state)


def _set_candidate_cleanup_status(candidate_key: str, status: str) -> None:
    with _STATE_LOCK:
        state = _load_state()
        candidate = state.get("candidates", {}).get(candidate_key)
        if isinstance(candidate, dict):
            _transition_candidate(state, candidate, status)
            _save_state(state)


def _edit_deleted_batch_summary(
    token: str,
    chat_id: str,
    message_id: int,
    text: str,
    batch_key: str | None = None,
    remaining: int = 0,
) -> None:
    if not message_id:
        _bot_message(token, chat_id, text)
        return
    keyboard = (
        {
            "inline_keyboard": [[
                {
                    "text": f"🚫 Повторить бан для оставшихся ({remaining})",
                    "callback_data": f"mc:ba:{batch_key}",
                }
            ]]
        }
        if batch_key and remaining > 0
        else {"inline_keyboard": []}
    )
    _bot_call(
        token,
        "editMessageText",
        {
            "chat_id": str(chat_id),
            "message_id": int(message_id),
            "text": text[:3900],
            "disable_web_page_preview": True,
            "reply_markup": keyboard,
        },
    )


def start_deleted_batch(token: str, chat_id: str, batch_key: str) -> bool:
    if not _BULK_DELETE_LOCK.acquire(blocking=False):
        _bot_message(token, chat_id, "Массовое удаление уже выполняется. Дождись результата.")
        return False

    with _STATE_LOCK:
        state = _load_state()
        batch = state.get("batches", {}).get(batch_key)
        if (
            not isinstance(batch, dict)
            or str(batch.get("chat_id") or "") != str(chat_id)
            or batch.get("status") != "pending"
        ):
            _BULK_DELETE_LOCK.release()
            _bot_message(token, chat_id, "Этот список уже обработан или устарел. Запусти /clean ещё раз.")
            return False

        candidate_keys = [str(key) for key in batch.get("candidate_keys", [])]
        candidates: list[dict[str, Any]] = []
        for key in candidate_keys:
            candidate = state.get("candidates", {}).get(key)
            # Bulk action is deliberately restricted to exact platform-deleted status.
            if (
                not isinstance(candidate, dict)
                or candidate.get("status") != "pending"
                or candidate.get("reason_code") != "deleted"
                or candidate.get("platform") != batch.get("platform")
                or candidate.get("group_key") != batch.get("group_key")
            ):
                continue
            candidates.append(dict(candidate))
        if not candidates:
            batch["status"] = "completed"
            batch["candidate_keys"] = []
            _save_state(state)
            _BULK_DELETE_LOCK.release()
            message_id = int(batch.get("summary_message_id") or 0)
            _edit_deleted_batch_summary(
                token,
                chat_id,
                message_id,
                "Удалённых аккаунтов для обработки больше нет. Запусти /clean для новой проверки.",
            )
            return False

        valid_keys = {str(candidate["key"]) for candidate in candidates}
        batch["candidate_keys"] = [key for key in candidate_keys if key in valid_keys]
        batch["status"] = "deleting"
        batch["started_at"] = int(time.time())
        for candidate in candidates:
            state["candidates"][candidate["key"]]["status"] = "deleting"
        snapshot = dict(batch)
        snapshot["key"] = batch_key
        _save_state(state)

    def worker() -> None:
        try:
            _process_deleted_batch(token, snapshot, candidates)
        finally:
            _BULK_DELETE_LOCK.release()

    try:
        threading.Thread(
            target=worker,
            name="member-cleanup-bulk-delete",
            daemon=True,
        ).start()
    except Exception:
        with _STATE_LOCK:
            state = _load_state()
            current = state.get("batches", {}).get(batch_key)
            if isinstance(current, dict):
                current["status"] = "pending"
            for candidate in candidates:
                saved = state.get("candidates", {}).get(candidate["key"])
                if isinstance(saved, dict) and saved.get("status") == "deleting":
                    saved["status"] = "pending"
            _save_state(state)
        _BULK_DELETE_LOCK.release()
        raise
    return True


def _process_deleted_batch(
    token: str,
    batch: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> None:
    batch_key = str(batch.get("key") or "")
    # The key is included in callback state at runtime and passed separately below if absent.
    if not batch_key:
        with _STATE_LOCK:
            batch_key = next(
                (
                    key for key, value in _load_state().get("batches", {}).items()
                    if isinstance(value, dict)
                    and value.get("status") == "deleting"
                    and value.get("candidate_keys") == [item["key"] for item in candidates]
                ),
                "",
            )
    chat_id = str(batch.get("chat_id") or "")
    message_id = int(batch.get("summary_message_id") or 0)
    removed_now = 0
    absent_now = 0
    failed_index: int | None = None
    failure = ""

    try:
        platform = str(candidates[0].get("platform") or "") if candidates else ""
        if platform == "Telegram":
            from external_sources import _new_telegram_client
            from telegram_session_lock import telegram_user_session_lock
            from telethon import functions, types
            from telethon.tl.types import InputPeerUser

            with telegram_user_session_lock():
                client = _new_telegram_client()
                try:
                    client.connect()
                    if not client.is_user_authorized():
                        raise RuntimeError("пользовательская Telegram-сессия не авторизована")
                    entity = client.get_entity(str(candidates[0]["group_key"]))
                    for index, candidate in enumerate(candidates):
                        try:
                            user_id = int(candidate["user_id"])
                            access_hash = candidate.get("access_hash")
                            participant = (
                                client.get_input_entity(user_id)
                                if access_hash is None
                                else InputPeerUser(user_id=user_id, access_hash=int(access_hash))
                            )
                            _ban_telegram_participant(client, entity, participant)
                            _set_candidate_cleanup_status(str(candidate["key"]), "removed")
                            removed_now += 1
                        except _MemberAbsentError:
                            _set_candidate_cleanup_status(str(candidate["key"]), "absent")
                            absent_now += 1
                            continue
                        except Exception as exc:
                            failed_index = index
                            failure = str(exc)
                            break
                finally:
                    if client.is_connected():
                        client.disconnect()
        elif platform == "VK":
            raise RuntimeError("Массовая очистка участников ВК отключена: нет рабочего API-доступа.")
        else:
            raise RuntimeError("Неизвестная площадка для массового удаления.")
    except Exception as exc:
        failed_index = 0
        failure = str(exc)

    if failed_index is None:
        remaining: list[dict[str, Any]] = []
    else:
        remaining = candidates[failed_index:]
        for candidate in remaining:
            _set_candidate_cleanup_status(str(candidate["key"]), "pending")

    with _STATE_LOCK:
        state = _load_state()
        saved_batch = state.get("batches", {}).get(batch_key)
        if isinstance(saved_batch, dict):
            saved_batch["removed"] = int(saved_batch.get("removed") or 0) + removed_now
            saved_batch["absent"] = int(saved_batch.get("absent") or 0) + absent_now
            saved_batch["candidate_keys"] = [str(item["key"]) for item in remaining]
            saved_batch["status"] = "pending" if remaining else "completed"
            saved_batch["finished_at"] = int(time.time())
            _save_state(state)
            batch = dict(saved_batch)

    total = int(batch.get("total") or len(candidates))
    removed_total = int(batch.get("removed") or removed_now)
    absent_total = int(batch.get("absent") or absent_now)
    if remaining:
        result_text = (
            f"{batch.get('summary_text') or 'Проверка завершена.'}\n\n"
            f"Заблокировано: {removed_total} из {total}. Не удалось обработать оставшиеся: "
            f"{len(remaining)}. Причина: {failure[:450]}"
        )
    else:
        result_text = (
            f"{batch.get('summary_text') or 'Проверка завершена.'}\n\n"
            f"🚫 Заблокировано аккаунтов: {removed_total}. Уже отсутствовали: {absent_total}."
        )
    if candidates and candidates[0].get("platform") == "Telegram":
        group_key = str(candidates[0]["group_key"])
        # The batch summary replaces the quick card, so keep its snapshot in sync.
        with _CONTROL_LOCK:
            result_text += "\n" + _moderation_lines(_moderation_totals(group_key))
            keyboard = ({"inline_keyboard": [[{"text": f"🚫 Повторить бан для оставшихся ({len(remaining)})",
                         "callback_data": f"mc:ba:{batch_key}"}]]} if remaining else {"inline_keyboard": []})
            try:
                _edit_deleted_batch_summary(token, chat_id, message_id, result_text[:3900],
                                            batch_key, len(remaining))
                if message_id:
                    _remember_moderation_card("quick", chat_id, group_key, message_id, result_text[:3900], keyboard)
            except Exception as exc:
                print(f"[Member cleanup] Не удалось обновить итоги: {type(exc).__name__}", flush=True)
            _refresh_moderation_cards(token, group_key)
    else:
        _edit_deleted_batch_summary(token, chat_id, message_id, result_text, batch_key, len(remaining))


def _create_review_page(chat_id: str, candidates: list[dict[str, Any]], *,
                        skip_notified: bool = False, replace_existing: bool = False) -> str:
    """Snapshot pending candidate keys for a resumable, owner-only review."""
    page_key = uuid.uuid4().hex[:12]
    now = int(time.time())
    with _STATE_LOCK:
        state = _load_state()
        pages = state.setdefault("review_pages", {})
        if not isinstance(pages, dict):
            pages = state["review_pages"] = {}
        for key in list(pages):
            page = pages[key]
            if not isinstance(page, dict) or now - int(page.get("created_at") or 0) > REVIEW_PAGE_TTL:
                pages.pop(key, None)
        pages[page_key] = {
            "chat_id": str(chat_id), "keys": [str(item["key"]) for item in candidates],
            "offset": 0, "sent": 0, "skip_notified": skip_notified,
            "replace_existing": replace_existing, "created_at": now,
        }
        _save_state(state)
    return page_key


def _is_weak_telegram_candidate(candidate: dict[str, Any]) -> bool:
    """Do not reopen old Telegram cards based only on nickname markers."""
    return candidate.get("platform") == "Telegram" and candidate.get("reason_code") in {
        "nickname_review", "suspicious"
    }


def _send_review_page(token: str, chat_id: str, page_key: str) -> bool:
    if not _REVIEW_PAGE_LOCK.acquire(blocking=False):
        _bot_message(token, chat_id, "Карточки уже отправляются. Дождись окончания.")
        return False
    try:
        sent_count = 0
        while sent_count < REVIEW_PAGE_SIZE:
            with _STATE_LOCK:
                state = _load_state()
                page = state.get("review_pages", {}).get(page_key)
                if (not isinstance(page, dict) or str(page.get("chat_id")) != str(chat_id)
                    or int(time.time()) - int(page.get("created_at") or 0) > REVIEW_PAGE_TTL):
                    _bot_message(token, chat_id, "Список устарел. Запусти /clean заново.")
                    return False
                keys = page.get("keys") or []
                offset = int(page.get("offset") or 0)
                if offset >= len(keys):
                    return True
                candidate = state["candidates"].get(keys[offset])
                if (not isinstance(candidate, dict) or candidate.get("status") != "pending"
                    or _is_weak_telegram_candidate(candidate)
                    or (page.get("skip_notified") and candidate.get("notified_at"))):
                    page["offset"] = offset + 1
                    _save_state(state)
                    continue
                candidate = dict(candidate)
                replace_existing = bool(page.get("replace_existing"))
            message_id = _candidate_message(token, chat_id, candidate)
            with _STATE_LOCK:
                state = _load_state()
                page = state.get("review_pages", {}).get(page_key)
                if not isinstance(page, dict):
                    return False
                page["offset"] = offset + 1
                page["sent"] = int(page.get("sent") or 0) + 1
                stored = state["candidates"].get(candidate["key"])
                if isinstance(stored, dict):
                    stored["notified_at"] = int(time.time())
                    stored["telegram_chat_id"] = str(chat_id)
                    stored["telegram_message_id"] = message_id
                _save_state(state)
            if replace_existing and candidate.get("telegram_message_id") and candidate.get("telegram_chat_id"):
                try:
                    _bot_call(token, "editMessageReplyMarkup", {
                        "chat_id": candidate["telegram_chat_id"], "message_id": candidate["telegram_message_id"],
                        "reply_markup": {"inline_keyboard": []},
                    })
                except Exception:
                    pass  # The old message may have been deleted.
            if candidate.get("platform") == "Telegram":
                _refresh_moderation_cards(token, str(candidate["group_key"]))
            sent_count += 1
            time.sleep(3.2 if str(chat_id).startswith("-") else 1.1)
        with _STATE_LOCK:
            state = _load_state()
            page = state.get("review_pages", {}).get(page_key) or {}
            remaining = len(page.get("keys") or []) - int(page.get("offset") or 0)
        if remaining > 0:
            _bot_message(token, chat_id, f"Осталось карточек в списке: {remaining}.",
                         {"inline_keyboard": [[{"text": "➡️ Следующие карточки",
                         "callback_data": f"mc:n:{page_key}"}]]})
        return True
    finally:
        _REVIEW_PAGE_LOCK.release()


def _review_page_sent_count(page_key: str) -> int:
    with _STATE_LOCK:
        page = (_load_state().get("review_pages") or {}).get(page_key) or {}
        return int(page.get("sent") or 0)


def _deep_menu() -> dict[str, Any]:
    buttons = [{"text": label, "callback_data": f"mc:di:{key}"}
               for key, label in TELEGRAM_TARGETS.items()]
    return {"text": ("Выбери канал для глубокой проверки. Поиск идёт путём перебора символов "
                     "в именах, поэтому он дольше обычного. Так можно найти подписчиков, "
                     "которых нет в обычной выдаче Telegram."),
            "reply_markup": {"inline_keyboard": [buttons[i:i + 2] for i in range(0, len(buttons), 2)]}}


def _format_deep_progress(found: int, total: int | None) -> str:
    def number(value: int) -> str:
        return f"{value:,}".replace(",", " ")

    def percent(value: int, denominator: int) -> str:
        return f"{100 * value / denominator:.1f}".replace(".", ",")

    if total is None:
        return f"Найдено: {number(found)}.\nОстаток пока неизвестен."
    if total == 0:
        if found == 0:
            return "Найдено: 0 из 0.\nОсталось найти: 0."
        return f"Найдено: {number(found)}.\nЧисло подписчиков изменилось, остаток неизвестен."
    if found > total:
        return (f"Найдено: {number(found)}. По последнему счётчику подписчиков: {number(total)}.\n"
                "Остаток неизвестен, состав группы мог измениться.")
    remaining = total - found
    return (f"Найдено: {number(found)} из {number(total)} ({percent(found, total)}%).\n"
            f"Осталось найти: {number(remaining)} ({percent(remaining, total)}%).")


def _deep_status_payload(group_key: str, stats: dict[str, Any],
                         phase: str | None = None) -> tuple[str, dict[str, Any]]:
    status = stats["status"]
    names = {
        "new": "🆕 Ещё не запускалась", "paused": "⏸ На паузе",
        "rate_limited": "⚠️ Ограничение Telegram", "completed": "✅ Поиск завершён",
        "limit": "⚠️ Достигнут предел запросов", "error": "⚠️ Прервана из-за ошибки",
        "running": "⏸ Прервана после перезапуска",
    }
    if phase == "starting":
        title = "🟡 Запускается"
    elif phase == "stopping":
        title = "🟠 Останавливается"
    elif phase == "running":
        title = "🟢 Выполняется"
    else:
        title = names.get(status, "⚠️ Неизвестное состояние")
    text = (f"🔍 {TELEGRAM_TARGETS[group_key]} · {title}\n"
            + _format_deep_progress(stats["profiles"], stats.get("member_total")))
    text += "\n" + _moderation_lines(stats.get("moderation_totals") or {})
    if stats.get("saturated"):
        text += "\nЧасть поисковых совпадений ограничена Telegram."
    if stats.get("next_allowed", 0) > int(time.time()):
        text += "\nПовторить после " + time.strftime("%H:%M:%S", time.localtime(stats["next_allowed"])) + "."
    rows = []
    if phase:
        if phase != "stopping":
            rows.append([{"text": "⏸ Остановить", "callback_data": f"mc:dp:{group_key}"}])
    else:
        if status in {"new", "paused", "rate_limited", "running", "error"}:
            rows.append([{"text": "▶️ Запустить / продолжить", "callback_data": f"mc:ds:{group_key}"}])
        if stats["profiles"]:
            rows.append([{"text": "📋 Показать кандидатов", "callback_data": f"mc:dv:{group_key}"}])
        if status != "new":
            rows.append([{"text": "🔄 Новая проверка", "callback_data": f"mc:dr:{group_key}"}])
    return text, {"inline_keyboard": rows}


def _control_key(chat_id: str, group_key: str) -> str:
    return f"{chat_id}:{group_key}"


def _control_message_id(chat_id: str, group_key: str, mode: str = "deep") -> int:
    with _STATE_LOCK:
        cards = _load_state().get(f"{mode}_control_cards") or {}
        return int(cards.get(_control_key(chat_id, group_key)) or 0)


def _save_control_message_id(chat_id: str, group_key: str, message_id: int, mode: str = "deep") -> None:
    with _STATE_LOCK:
        state = _load_state()
        state.setdefault(f"{mode}_control_cards", {})[_control_key(chat_id, group_key)] = message_id
        _save_state(state)


def _quick_collection(group_key: str) -> dict[str, Any]:
    with _STATE_LOCK:
        return dict((_load_state().get("quick_collections") or {}).get(group_key) or {})


def _save_quick_collection(group_key: str, collection: dict[str, Any]) -> None:
    with _STATE_LOCK:
        state = _load_state()
        state.setdefault("quick_collections", {})[group_key] = collection
        _save_state(state)


def _review_sources(group_key: str, mode: str = "deep") -> tuple[list[dict[str, Any]], set[int]]:
    """Read candidates from the selected collection only."""
    from deep_member_scan import get_candidates
    if mode == "quick":
        items = _quick_collection(group_key).get("items") or []
    else:
        items = get_candidates(group_key, TELEGRAM_TARGETS[group_key], include_photo_probes=True)
    by_id = {int(item["user_id"]): item for item in items}
    items = list(by_id.values())
    ids = {int(item["user_id"]) for item in items
           if item.get("reason_code") in {"nickname_review", "suspicious", "profile_probe"}
           and item.get("photo_visible") is not False}
    return items, ids


def _review_ids(group_key: str, mode: str = "deep") -> set[int]:
    from deep_member_scan import review_name_rows
    if mode == "deep":
        return {int(uid) for uid, _ in review_name_rows(group_key)}
    return {int(item["user_id"]) for item in _quick_collection(group_key).get("items", [])
            if item.get("reason_code") in {"nickname_review", "suspicious", "profile_probe"}
            and item.get("photo_visible") is not False}


def _control_views(token: str, group_key: str) -> None:
    """Update the latest cards for this group as either worker progresses."""
    with _STATE_LOCK:
        state = _load_state()
        views = [(mode, key.rsplit(":", 1)[0], int(mid))
                 for mode in ("quick", "deep")
                 for key, mid in (state.get(f"{mode}_control_cards") or {}).items()
                 if key.endswith(":" + group_key) and mid]
    for mode, chat, mid in views:
        try:
            _deep_status_message(token, chat, group_key, edit_message_id=mid, mode=mode)
        except Exception as exc:
            print(f"[Member cleanup] Не удалось обновить управление: {type(exc).__name__}", flush=True)


def _deep_control_payload(group_key: str, stats: dict[str, Any],
                          scan_phase: str | None, cursor: dict[str, Any],
                          mode: str = "deep") -> tuple[str, dict[str, Any]]:
    if cursor and cursor.get("version") != DEEP_REVIEW_VERSION:
        cursor = {}
    collection = stats.get("quick_collection") or {} if mode == "quick" else stats
    phase = scan_phase
    if mode == "quick":
        phase = ("stopping" if _QUICK_STOP.is_set() else "running") if _QUICK_ACTIVE_GROUP == group_key else None
    collection_status = str(collection.get("status") or "new")
    if collection_status == "running" and not phase:
        collection_status = "paused"
    labels = {"new": "🆕 Не запускался", "starting": "🟡 Запускается", "running": "🟢 Выполняется",
              "stopping": "🟠 Останавливается", "paused": "⏸️ На паузе",
              "completed": "✅ Завершён", "rate_limited": "⚠️ Ограничение Telegram",
              "limit": "⚠️ Достигнут предел", "error": "⚠️ Прерван"}
    collection_label = labels.get(phase or collection_status, "⚠️ Неизвестный статус")
    if mode == "quick" and phase == "running":
        collection_label = "🟢 Проверка профилей"
    found = int(collection.get("found" if mode == "quick" else "profiles") or 0)
    total = collection.get("total" if mode == "quick" else "member_total")
    heading = "Сбор участников · " if mode == "deep" else ""
    text = f"🔍 {TELEGRAM_TARGETS[group_key]} · {heading}{collection_label}\n"
    if mode == "quick" and collection_status == "rate_limited":
        until = int(collection.get("retry_until") or 0)
        if until:
            remaining_seconds = max(0, until - int(time.time()))
            deadline = time.strftime("%d.%m %H:%M", time.localtime(until))
            text += f"⏳ Telegram попросил подождать до {deadline}.\n"
            text += f"Осталось ждать: {remaining_seconds // 60} мин {remaining_seconds % 60} сек.\n"
            text += "Сбор продолжится автоматически.\n"
    if total is not None and int(total) >= found and int(total) > 0:
        total = int(total)
        text += (f"Проверено профилей: {found:,} из {total:,} ({100 * found / total:.1f}%).\n"
                 f"Осталось: {total - found:,}.").replace(",", " ")
    else:
        text += f"Проверено профилей: {found:,}.".replace(",", " ")
    remaining = max(0, int(stats.get("review_remaining") or 0))
    text += f"\n📋 Кандидатов на проверку: {remaining:,}.".replace(",", " ")
    status = str(cursor.get("status") or "new")
    if _DEEP_REVIEW_GROUP == group_key and _DEEP_REVIEW_MODE == mode:
        status = "stopping" if _DEEP_REVIEW_STOP.is_set() else "running"
    elif status == "running":
        status = "paused"
    if status == "completed" and (
        stats.get("review_remaining", 0) > 0 if "review_remaining" in stats else
        int(stats.get("profiles") or 0) > int(cursor.get("source_profiles") or 0)
    ):
        status = "new"
    review_labels = {"new": "🆕 Не запускалась", "running": "🟢 Выполняется",
                     "stopping": "🟠 Останавливается", "paused": "⏸️ На паузе",
                     "completed": "✅ Завершена", "error": "⚠️ Прервана"}
    text += "\n\n📋 Проверка кандидатов · " + review_labels.get(status, "⚠️ Неизвестный статус")
    retry_until = int(cursor.get("retry_until") or 0)
    if retry_until > int(time.time()):
        text += f"\nTelegram попросил подождать ещё {retry_until - int(time.time())} сек."
    if cursor or "review_total" in stats:
        offset = int(stats.get("review_checked", cursor.get("offset") or 0))
        total = int(stats.get("review_total", cursor.get("total") or 0))
        percent = min(100, 100 * offset / total) if total else 0
        text += (f"\nПроверено записей: {offset:,} из {total:,} ({percent:.1f}%).".replace(",", " ")
                 + f"\n\n🟠 Требуют решения: {int(stats.get('awaiting_decisions') or 0):,}.".replace(",", " ")
                 + f"\nКарточек отправлено: {int(cursor.get('sent') or 0):,}.".replace(",", " "))
        if cursor.get("limited"):
            text += f"\nЧасть данных недоступна: {int(cursor['limited']):,}.".replace(",", " ")
        if cursor.get("error"):
            text += "\nЧасть профилей не удалось проверить. Можно продолжить позже."
    text += "\n\n" + _moderation_lines(stats.get("moderation_totals") or {})
    rows = []
    start_action, stop_action = ("qs", "qp") if mode == "quick" else ("ds", "dp")
    waiting = mode == "quick" and collection_status == "rate_limited"
    rows.append([{"text": "⏸ Остановить сбор" if phase or waiting else "▶️ Запустить / продолжить сбор",
                  "callback_data": f"mc:{stop_action if phase or waiting else start_action}:{group_key}"}])
    if status in {"running", "stopping"}:
        rows.append([{"text": "⏸ Остановить проверку кандидатов", "callback_data": f"mc:{'qx' if mode == 'quick' else 'dx'}:{group_key}"}])
    else:
        rows.append([{"text": "▶️ Проверить кандидатов", "callback_data": f"mc:{'qv' if mode == 'quick' else 'dv'}:{group_key}"}])
    awaiting = int(stats.get("awaiting_decisions") or 0)
    if awaiting:
        rows.append([{"text": f"📨 Открыть нерешённые ({awaiting})",
                      "callback_data": f"mc:{'qu' if mode == 'quick' else 'du'}:{group_key}"}])
    if not (waiting or _DEEP_ACTIVE_GROUP == group_key or _QUICK_ACTIVE_GROUP == group_key or _DEEP_REVIEW_GROUP == group_key
            or status in {"running", "stopping"}):
        reset_action = "qr" if mode == "quick" else "dr"
        rows.append([{"text": "🔄 Новая проверка", "callback_data": f"mc:{reset_action}:{group_key}"}])
    return text, {"inline_keyboard": rows}


def _deep_status_message(token: str, chat_id: str, group_key: str, *,
                         stats: dict[str, Any] | None = None, edit_message_id: int = 0,
                         final: bool = False, status_override: str | None = None,
                         mode: str = "deep") -> int:
    global _DEEP_CARD
    if stats is None and mode == "quick":
        stats = {}
    if stats is None:
        from deep_member_scan import scan_stats
        stats = scan_stats(group_key)
    if status_override:
        stats = {**stats, "status": status_override}
    phase = None
    if _DEEP_ACTIVE_GROUP == group_key:
        phase = "stopping" if _DEEP_STOP.is_set() else (_DEEP_PHASE or "starting")
    with _CONTROL_LOCK:
        with _STATE_LOCK:
            state = _load_state()
            cursor = dict((state.get(f"{mode}_review") or {}).get(group_key) or {})
            quick_collection = dict((state.get("quick_collections") or {}).get(group_key) or {})
        live_ids = _review_ids(group_key, mode)
        awaiting = _pending_decision_count(state, group_key, live_ids)
        if cursor.get("version") == DEEP_REVIEW_VERSION:
            checked = len(live_ids.intersection(cursor.get("reviewed_ids") or []))
        else:
            checked = 0
        if _DEEP_REVIEW_PROGRESS and _DEEP_REVIEW_PROGRESS[:2] == (group_key, mode):
            checked = min(len(live_ids), checked + _DEEP_REVIEW_PROGRESS[2])
        stats = {**stats, "review_total": len(live_ids), "review_checked": checked,
                 "review_remaining": len(live_ids) - checked, "awaiting_decisions": awaiting,
                 "quick_collection": quick_collection}
        stats = {**stats, "moderation_totals": _moderation_totals(group_key)}
        text, markup = _deep_control_payload(group_key, stats, phase, cursor, mode)
        old_id = _control_message_id(chat_id, group_key, mode) or edit_message_id
        if old_id and not final:
            try:
                _bot_call(token, "editMessageText", {
                    "chat_id": str(chat_id), "message_id": old_id, "text": text,
                    "disable_web_page_preview": True, "reply_markup": markup,
                })
                _remember_moderation_card(mode, chat_id, group_key, old_id, text, markup)
                if phase and mode == "deep":
                    _DEEP_CARD = (str(chat_id), old_id)
                return old_id
            except Exception as exc:
                if isinstance(exc, TelegramAPIError) and exc.code == 400 and "message is not modified" in exc.description.lower():
                    _remember_moderation_card(mode, chat_id, group_key, old_id, text, markup)
                    if phase and mode == "deep":
                        _DEEP_CARD = (str(chat_id), old_id)
                    return old_id
                # A failed edit may simply mean the text has not changed.
                print(f"[Deep scan] Не удалось обновить карточку: {type(exc).__name__}", flush=True)
                if not (isinstance(exc, TelegramAPIError) and exc.code == 400
                        and "message to edit not found" in exc.description.lower()):
                    if phase and mode == "deep":
                        _DEEP_CARD = (str(chat_id), old_id)
                    return old_id
        sent = _bot_message(token, chat_id, text, markup)
        message_id = int(sent.get("message_id") or 0)
        if message_id:
            _save_control_message_id(chat_id, group_key, message_id, mode)
            _remember_moderation_card(mode, chat_id, group_key, message_id, text, markup)
            if old_id and old_id != message_id:
                try:
                    _bot_call(token, "editMessageReplyMarkup", {
                        "chat_id": str(chat_id), "message_id": old_id,
                        "reply_markup": {"inline_keyboard": []},
                    })
                except Exception as exc:
                    print(f"[Deep scan] Не удалось отключить старые кнопки: {type(exc).__name__}", flush=True)
            if phase and mode == "deep":
                _DEEP_CARD = (str(chat_id), message_id)
        return message_id


def _update_deep_card(token: str, group_key: str, stats: dict[str, Any] | None = None) -> None:
    card = _DEEP_CARD
    if card and _DEEP_ACTIVE_GROUP == group_key:
        _deep_status_message(token, card[0], group_key, stats=stats, edit_message_id=card[1])


def _request_deep_stop(token: str, chat_id: str, group_key: str) -> None:
    global _DEEP_PHASE
    _DEEP_PHASE = "stopping"
    _DEEP_STOP.set()
    if _DEEP_CARD:
        _update_deep_card(token, group_key)
    else:
        _deep_status_message(token, chat_id, group_key)


def _cancel_quick_wait(group_key: str) -> None:
    with _QUICK_TIMERS_LOCK:
        timer = _QUICK_TIMERS.pop(group_key, None)
        if timer:
            timer.cancel()


def _schedule_quick_wait(token: str, chat_id: str, group_key: str, delay: float | None = None) -> None:
    """Wait outside the scan lock so other work and the stop button remain available."""
    with _QUICK_TIMERS_LOCK:
        _cancel_quick_wait(group_key)
        collection = _quick_collection(group_key)
        if collection.get("status") != "rate_limited":
            return
        until = int(collection.get("retry_until") or 0)
        if not until:
            return
        seconds = max(0.0, until - time.time()) if delay is None else delay

        def resume() -> None:
            with _QUICK_TIMERS_LOCK:
                if _QUICK_TIMERS.get(group_key) is not timer:
                    return
                _QUICK_TIMERS.pop(group_key, None)
                current = _quick_collection(group_key)
                if current.get("status") != "rate_limited":
                    return
                if int(current.get("retry_until") or 0) > time.time():
                    _schedule_quick_wait(token, chat_id, group_key)
                    return
                if not _start_quick_collection(token, chat_id, group_key, automatic=True):
                    _schedule_quick_wait(token, chat_id, group_key, delay=10)

        timer = threading.Timer(seconds, resume)
        timer.daemon = True
        _QUICK_TIMERS[group_key] = timer
        timer.start()


def restore_quick_waits(token: str, allowed_chats: set[str]) -> None:
    """Restore only waits belonging to a still-authorized chat after a restart."""
    with _STATE_LOCK:
        collections = dict(_load_state().get("quick_collections") or {})
    for group_key, collection in collections.items():
        chat_id = str(collection.get("wait_chat_id") or "")
        if (group_key in TELEGRAM_TARGETS and chat_id in allowed_chats
                and collection.get("status") == "rate_limited" and collection.get("retry_until")):
            _schedule_quick_wait(token, chat_id, group_key)


def _start_quick_collection(token: str, chat_id: str, group_key: str, *, automatic: bool = False) -> bool:
    global _QUICK_ACTIVE_GROUP
    collection = _quick_collection(group_key)
    if int(collection.get("retry_until") or 0) > time.time():
        if not automatic:
            collection["status"] = "rate_limited"
            _save_quick_collection(group_key, collection)
            _deep_status_message(token, chat_id, group_key, mode="quick")
            _schedule_quick_wait(token, chat_id, group_key)
        return False
    if not _SCAN_LOCK.acquire(blocking=False):
        if not automatic:
            _bot_message(token, chat_id, "Другой сбор уже выполняется. Дождись его остановки.")
        return False
    _cancel_quick_wait(group_key)
    _QUICK_ACTIVE_GROUP = group_key
    _QUICK_STOP.clear()
    collection.pop("retry_until", None)
    collection.pop("wait_chat_id", None)
    collection["status"] = "running"
    collection.setdefault("items", [])
    collection["total"] = QUICK_RECENT_MEMBERS
    _save_quick_collection(group_key, collection)

    def worker() -> None:
        global _QUICK_ACTIVE_GROUP
        last_update = 0.0
        previous = {int(item["user_id"]): item for item in collection["items"]}

        def checkpoint(items: list[dict[str, Any]], found: int) -> None:
            nonlocal last_update
            merged = dict(previous)
            merged.update({int(item["user_id"]): item for item in items})
            member_total = details.get("total")
            if member_total is not None and int(member_total) > 0:
                collection["total"] = min(QUICK_RECENT_MEMBERS, int(member_total))
            collection.update(items=list(merged.values()), found=max(int(collection.get("found") or 0), found))
            _save_quick_collection(group_key, collection)
            if time.monotonic() - last_update >= 10:
                last_update = time.monotonic()
                _control_views(token, group_key)

        try:
            details = {"_stop": _QUICK_STOP, "_checkpoint": checkpoint}
            found, scanned = _scan_group("Telegram", group_key, details)
            checkpoint(found + details.get("_profile_pool", []), scanned)
            if details.get("retry_after") and not _QUICK_STOP.is_set():
                collection["status"] = "rate_limited"
                collection["retry_until"] = int(time.time()) + int(details["retry_after"])
                collection["wait_chat_id"] = str(chat_id)
            elif _QUICK_STOP.is_set() or details.get("list_warning"):
                collection["status"] = "paused"
            else:
                collection["status"] = "completed"
                collection["total"] = scanned
        except Exception as exc:
            if type(exc).__name__ == "FloodWaitError" and getattr(exc, "seconds", None) and not _QUICK_STOP.is_set():
                collection["status"] = "rate_limited"
                collection["retry_until"] = int(time.time()) + int(exc.seconds)
                collection["wait_chat_id"] = str(chat_id)
            else:
                collection["status"] = "error"
            print(f"[Member cleanup] Быстрый сбор прерван: {type(exc).__name__}", flush=True)
        finally:
            _save_quick_collection(group_key, collection)
            _QUICK_ACTIVE_GROUP = None
            _SCAN_LOCK.release()
            if collection.get("status") == "rate_limited":
                _schedule_quick_wait(token, chat_id, group_key)
            _control_views(token, group_key)

    try:
        _deep_status_message(token, chat_id, group_key, mode="quick")
        _control_views(token, group_key)
        threading.Thread(target=worker, name="member-cleanup-quick-collect", daemon=True).start()
    except Exception:
        _QUICK_ACTIVE_GROUP = None
        _SCAN_LOCK.release()
        raise
    return True


def _start_deep_scan(token: str, chat_id: str, group_key: str) -> None:
    global _DEEP_ACTIVE_GROUP, _DEEP_PHASE, _DEEP_CARD
    if not _SCAN_LOCK.acquire(blocking=False):
        _bot_message(token, chat_id, "Другая проверка уже выполняется. Дождись её или останови глубокую проверку.")
        return
    _DEEP_ACTIVE_GROUP = group_key
    _DEEP_PHASE = "starting"
    _DEEP_CARD = None
    _DEEP_STOP.clear()

    def worker() -> None:
        global _DEEP_ACTIVE_GROUP, _DEEP_PHASE, _DEEP_CARD
        failed = False
        result = None

        def progress(stats: dict[str, Any]) -> None:
            global _DEEP_PHASE
            if not _DEEP_STOP.is_set():
                _DEEP_PHASE = "running"
            _control_views(token, group_key)

        try:
            from deep_member_scan import run_scan
            from external_sources import _new_telegram_client
            from telegram_session_lock import telegram_user_session_lock

            result = run_scan(group_key, _DEEP_STOP, _telegram_reason, _new_telegram_client,
                              telegram_user_session_lock, progress=progress)
        except Exception as exc:
            failed = True
            try:
                _bot_message(token, chat_id, f"Глубокая проверка прервана: {type(exc).__name__}. Прогресс сохранён.")
            except Exception:
                pass
        finally:
            card = _DEEP_CARD
            _DEEP_ACTIVE_GROUP = None
            _DEEP_PHASE = None
            _DEEP_CARD = None
            try:
                target_chat, message_id = card if card else (chat_id, 0)
                _deep_status_message(token, target_chat, group_key, stats=result, edit_message_id=message_id,
                                     status_override="error" if failed else None)
                _control_views(token, group_key)
            except Exception as exc:
                print(f"[Member cleanup] Не удалось показать статус: {type(exc).__name__}", flush=True)
            finally:
                _SCAN_LOCK.release()

    try:
        _deep_status_message(token, chat_id, group_key)
        threading.Thread(target=worker, name="member-cleanup-deep", daemon=True).start()
    except Exception:
        _DEEP_ACTIVE_GROUP = None
        _DEEP_PHASE = None
        _DEEP_CARD = None
        _SCAN_LOCK.release()
        raise


def _enrich_profile_candidates(
    found: list[dict[str, Any]], probes: list[dict[str, Any]] | None = None, *,
    stop_event: Any = None, quick: bool = False, review_all: bool = False,
    progress: Callable[[dict[str, int]], None] | None = None,
    session: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    found = [dict(item) for item in found]
    probes = [dict(item) for item in (probes or [])]
    for item in found + probes:
        if item.get("reason_code") == "suspicious":
            item["reason_code"] = "nickname_review"
        item["target_nickname"] = _target_nickname(str(item.get("display_name") or ""))
    probes = [item for item in probes if (quick or review_all or item["target_nickname"])
              and item.get("photo_visible") is not False]
    targets = sum(item.get("reason_code") in {"nickname_review", "profile_probe"}
                  and (quick or review_all or item["target_nickname"]) and item.get("photo_visible") is not False
                  for item in found + probes)
    if not targets:
        return found, {"checked": 0, "unavailable": 0, "deferred": 0}
    try:
        from external_sources import _new_telegram_client
        from telegram_session_lock import telegram_user_session_lock
        from profile_evidence import enrich_candidates

        return enrich_candidates(found + probes, _new_telegram_client, telegram_user_session_lock,
                                 stop_event=stop_event, quick=quick, review_all=review_all, progress=progress,
                                 session=session)
    except Exception as exc:
        print(f"[Member cleanup] Проверка профилей недоступна: {type(exc).__name__}", flush=True)
        return found, {"checked": 0, "unavailable": 1, "deferred": targets}

def _deep_review_cursor(group_key: str, signature: str, names: list[dict[str, Any]], mode: str = "deep") -> dict[str, Any]:
    with _STATE_LOCK:
        state = _load_state()
        cursors = state.setdefault(f"{mode}_review", {})
        if not isinstance(cursors, dict):
            cursors = state[f"{mode}_review"] = {}
        cursor = cursors.get(group_key)
        if not isinstance(cursor, dict) or cursor.get("version") != DEEP_REVIEW_VERSION:
            cursor = cursors[group_key] = {
                "signature": signature, "version": DEEP_REVIEW_VERSION,
                "offset": 0, "reviewed_ids": [], "deleted_offered": False,
            }
            _save_state(state)
        cursor["signature"] = signature
        return dict(cursor)


def _save_deep_review_cursor(group_key: str, cursor: dict[str, Any], mode: str = "deep") -> None:
    with _STATE_LOCK:
        state = _load_state()
        state.setdefault(f"{mode}_review", {})[group_key] = dict(cursor)
        _save_state(state)


def _show_deep_candidates(token: str, chat_id: str, group_key: str, mode: str = "deep") -> None:
    global _DEEP_REVIEW_GROUP, _DEEP_REVIEW_MODE, _DEEP_REVIEW_PROGRESS
    from deep_member_scan import scan_stats

    if not _DEEP_REVIEW_LOCK.acquire(blocking=False):
        _bot_message(token, chat_id, "Проверка кандидатов уже выполняется в другом окне.")
        return
    _DEEP_REVIEW_GROUP = group_key
    _DEEP_REVIEW_MODE = mode
    _DEEP_REVIEW_STOP.clear()
    cursor: dict[str, Any] | None = None
    last_update = 0.0
    resources = ExitStack()

    def update_control(*, final: bool = False) -> None:
        nonlocal last_update
        now = time.monotonic()
        if not final and last_update and now - last_update < 8:
            return
        last_update = now
        try:
            _control_views(token, group_key)
        except Exception as exc:
            print(f"[Member cleanup] Не удалось обновить управление: {type(exc).__name__}", flush=True)

    try:
        from external_sources import _new_telegram_client
        from profile_evidence import EvidenceSession
        from telegram_session_lock import telegram_user_session_lock, telegram_session_has_waiters

        session = resources.enter_context(EvidenceSession(
            _new_telegram_client, lambda: telegram_user_session_lock(stop_event=_DEEP_REVIEW_STOP)))
        label = TELEGRAM_TARGETS[group_key]
        try:
            source_profiles = int((_quick_collection(group_key).get("found") if mode == "quick"
                                   else scan_stats(group_key).get("profiles")) or 0)
        except Exception:
            source_profiles = 0
        found, _ = _review_sources(group_key, mode)
        deleted = [item for item in found if item.get("reason_code") == "deleted"]
        names = sorted(
            (item for item in found
             if item.get("reason_code") in {"nickname_review", "suspicious", "profile_probe"}
             and item.get("photo_visible") is not False),
            key=lambda item: int(item["user_id"]),
        )
        signature = hashlib.sha256(json.dumps(
            [(item["user_id"], item.get("reason_code"), item.get("display_name")) for item in deleted + names],
            ensure_ascii=False, sort_keys=True,
        ).encode("utf-8")).hexdigest()
        cursor = _deep_review_cursor(group_key, signature, names, mode)
        if int(cursor.get("retry_until") or 0) > int(time.time()):
            _deep_status_message(token, chat_id, group_key, mode=mode)
            return
        cursor.pop("retry_until", None)
        reviewed = {int(value) for value in cursor.get("reviewed_ids") or []}
        pending_names = [item for item in names if int(item["user_id"]) not in reviewed]
        offset = len(names) - len(pending_names)
        cursor.update(status="running", total=len(names), offset=offset)
        cursor.pop("error", None)
        cursor.setdefault("sent", 0)
        cursor.setdefault("limited", 0)
        cursor["source_profiles"] = source_profiles
        _save_deep_review_cursor(group_key, cursor, mode)
        update_control()
        with _STATE_LOCK:
            known = _load_state()["candidates"]

        def still_pending(item: dict[str, Any], *, skip_notified: bool) -> bool:
            key = _candidate_key("Telegram", group_key, item["user_id"])
            previous = known.get(key)
            if isinstance(previous, dict) and previous.get("status") == "excluded":
                # Reinspect the profile; _upsert_candidate only reopens it for new evidence.
                return item.get("reason_code") != "deleted"
            return (not isinstance(previous, dict) or
                    (previous.get("status") == "pending" and
                     not previous.get("deep_deleted_offered") and
                     (not skip_notified or not previous.get("notified_at"))))

        if not cursor.get("deleted_offered") and not _DEEP_REVIEW_STOP.is_set():
            _, pending_deleted = _store_candidates(
                [item for item in deleted if still_pending(item, skip_notified=False)]
            )
            if pending_deleted:
                summary = f"🚫 {label} · удалённых аккаунтов: {len(pending_deleted)}."
                batch_key = _create_deleted_batch(pending_deleted, chat_id=chat_id, summary_text=summary)
                sent = _bot_message(token, chat_id, summary, {"inline_keyboard": [[{
                    "text": f"🚫 Забанить удалённые ({len(pending_deleted)})",
                    "callback_data": f"mc:ba:{batch_key}",
                }]]})
                _bind_deleted_batch_message(batch_key, int(sent.get("message_id") or 0))
                with _STATE_LOCK:
                    state = _load_state()
                    for item in pending_deleted:
                        stored = state["candidates"].get(item["key"])
                        if isinstance(stored, dict):
                            stored["deep_deleted_offered"] = True
                    _save_state(state)
            cursor["deleted_offered"] = True
            _save_deep_review_cursor(group_key, cursor, mode)

        paused = False
        position = 0
        while not _DEEP_REVIEW_STOP.is_set():
            if position >= len(pending_names):
                session.release_client()
                if (_QUICK_ACTIVE_GROUP if mode == "quick" else _DEEP_ACTIVE_GROUP) != group_key:
                    break
                if _DEEP_REVIEW_STOP.wait(2):
                    break
                latest, _ = _review_sources(group_key, mode)
                known_ids = {int(item["user_id"]) for item in names}
                extra = [item for item in latest
                         if item.get("reason_code") in {"nickname_review", "suspicious", "profile_probe"}
                         and item.get("photo_visible") is not False and int(item["user_id"]) not in known_ids]
                names.extend(extra)
                pending_names.extend(extra)
                cursor["total"] = len(names)
                update_control()
                continue
            chunk = pending_names[position:position + DEEP_REVIEW_BATCH]
            eligible = [item for item in chunk if still_pending(item, skip_notified=True)]
            skipped = len(chunk) - len(eligible)

            def progress(info: dict[str, int]) -> None:
                global _DEEP_REVIEW_PROGRESS
                _DEEP_REVIEW_PROGRESS = (group_key, mode, skipped + int(info.get("processed") or 0))
                update_control()

            enriched, stats = _enrich_profile_candidates(
                eligible, stop_event=_DEEP_REVIEW_STOP, review_all=True, progress=progress, session=session)
            # The shared session file must remain available to an active collector.
            if _QUICK_ACTIVE_GROUP or _DEEP_ACTIVE_GROUP or telegram_session_has_waiters():
                session.release_client()
                _DEEP_REVIEW_STOP.wait(0.3)
            matches = [item for item in enriched if item.get("reason_code") == "profile_evidence"]
            _, pending = _store_candidates(matches)
            cards = [item for item in pending if not item.get("notified_at")]
            if cards:
                page_key = _create_review_page(chat_id, cards, skip_notified=True)
                try:
                    page_done = _send_review_page(token, chat_id, page_key)
                finally:
                    cursor["sent"] = int(cursor.get("sent") or 0) + _review_page_sent_count(page_key)
                    _save_deep_review_cursor(group_key, cursor, mode)
                if not page_done:
                    paused = True
                    break
            if stats.get("unavailable") or stats.get("deferred"):
                if stats.get("retry_after"):
                    cursor["retry_until"] = int(time.time()) + int(stats["retry_after"])
                elif stats.get("unavailable"):
                    cursor["error"] = "profile_unavailable"
                paused = True
                break
            cursor.pop("retry_until", None)
            cursor["limited"] = int(cursor.get("limited") or 0) + int(stats.get("limited") or 0)
            reviewed.update(int(item["user_id"]) for item in chunk)
            cursor["reviewed_ids"] = sorted(reviewed)
            position += len(chunk)
            offset += len(chunk)
            cursor["offset"] = offset
            _save_deep_review_cursor(group_key, cursor, mode)
            _DEEP_REVIEW_PROGRESS = None
            update_control()
        cursor["status"] = "paused" if (paused or _DEEP_REVIEW_STOP.is_set() or offset < len(names)
                                         or not cursor.get("deleted_offered")) else "completed"
        _save_deep_review_cursor(group_key, cursor, mode)
    except Exception as exc:
        if cursor is not None:
            cursor["status"] = "error"
            cursor["error"] = str(exc) if isinstance(exc, TelegramAPIError) else type(exc).__name__
            _save_deep_review_cursor(group_key, cursor, mode)
        raise
    finally:
        _DEEP_REVIEW_GROUP = None
        _DEEP_REVIEW_MODE = None
        _DEEP_REVIEW_PROGRESS = None
        try:
            try:
                resources.close()
            finally:
                update_control(final=True)
        finally:
            _DEEP_REVIEW_LOCK.release()

def _scan_and_report(token: str, chat_id: str, platform: str, group_key: str, *, fresh: bool = False) -> None:
    group_name = (
        TELEGRAM_TARGETS[group_key]
        if platform == "Telegram"
        else VK_TARGETS[group_key][0]
    )
    message_id = 0
    last_update = 0.0
    last_phase = ""

    def update_status(phase: str, data: dict[str, Any], *, force: bool = False) -> None:
        nonlocal message_id, last_update, last_phase
        now = time.monotonic()
        if not force and phase == last_phase and now - last_update < 10:
            return
        last_update, last_phase = now, phase
        if phase == "collecting":
            found, total = int(data.get("found") or 0), data.get("total")
            count = f"{found:,}".replace(",", " ")
            if total:
                count += f" из {int(total):,} ({min(100, found / int(total) * 100):.1f}%)".replace(",", " ")
            detail = f"👥 Найдено: {count}."
            title = "🟢 Сбор участников"
        else:
            processed, total = int(data.get("processed") or 0), int(data.get("total") or 0)
            percent = min(100, processed / total * 100) if total else 0
            detail = (f"Проверено профилей: {processed:,} из {total:,} ({percent:.1f}%).\n"
                      f"Осталось: {max(0, total - processed):,}.").replace(",", " ")
            title = "🟢 Проверка профилей"
        text = f"🔍 {group_name} · {title}\n{detail}"
        try:
            if platform == "Telegram":
                message_id, _ = _quick_status_message(token, chat_id, group_key, message_id, text)
            else:
                if message_id:
                    _bot_call(token, "editMessageText", {
                        "chat_id": str(chat_id), "message_id": message_id, "text": text,
                        "disable_web_page_preview": True,
                    })
                else:
                    message_id = int(_bot_message(token, chat_id, text).get("message_id") or 0)
        except Exception as exc:
            print(f"[Member cleanup] Не удалось обновить статус: {type(exc).__name__}", flush=True)

    if platform == "Telegram":
        update_status("collecting", {}, force=True)
    try:
        details: dict[str, Any] = {}
        if platform == "Telegram":
            details["_progress"] = update_status
        found, scanned = _scan_group(platform, group_key, details)
        details.pop("_progress", None)
        profile_stats = {"checked": 0, "unavailable": 0, "deferred": 0}
        if platform == "Telegram":
            probes = details.pop("_profile_pool", [])
            if fresh:
                from profile_evidence import invalidate_evidence
                invalidate_evidence([int(item["user_id"]) for item in found + probes], quick_only=True)
            if probes or any(item.get("reason_code") == "nickname_review" for item in found):
                found, profile_stats = _enrich_profile_candidates(
                    found, probes, quick=True,
                    progress=lambda data: update_status("checking", data),
                )
        if platform == "Telegram":
            found = [item for item in found if item.get("reason_code") in {"deleted", "profile_evidence"}]
        _, current_pending = _store_candidates(found)
        deleted = [candidate for candidate in current_pending if candidate.get("reason_code") == "deleted"]
        suspicious = [candidate for candidate in current_pending
                      if candidate.get("reason_code") not in {"deleted", "nickname_review"}]
        result_status = "на паузе" if profile_stats.get("deferred") or profile_stats.get("unavailable") else "завершена"
        if details.get("log_warning") or details.get("list_warning"):
            result_status = "завершена частично"
        population = (f"Получено из списка Telegram: {scanned} из {QUICK_RECENT_MEMBERS}."
                      if platform == "Telegram" else f"Найдено профилей: {scanned}.")
        summary_text = (
            f"Проверка «{group_name}» {result_status}.\n"
            f"{population}\n"
            f"Удалённых аккаунтов: {len(deleted)}.\n"
            f"Кандидатов на проверку: {len(suspicious)}."
        )
        if platform == "Telegram":
            if scanned < QUICK_RECENT_MEMBERS and not details.get("list_warning"):
                summary_text += "\nTelegram вернул меньше 200 участников."
            summary_text += f"\nПроверено профилей: {int(profile_stats.get('checked') or 0)}."
            if "stories" in profile_stats:
                summary_text += (f"\nСторис получено: {profile_stats['stories']}, "
                                 f"со ссылками: {profile_stats['linked_stories']}.")
            if profile_stats.get("deferred"):
                summary_text += f"\n⏸ Осталось проверить: {int(profile_stats['deferred'])}."
            if profile_stats.get("unavailable"):
                summary_text += f"\nЧасть профилей недоступна для проверки: {profile_stats['unavailable']}."
            if profile_stats.get("deferred"):
                summary_text += "\nЕсть ещё профили для проверки."
            if details.get("list_warning"):
                summary_text += "\n⚠️ " + str(details["list_warning"])
            elif details.get("log_warning"):
                summary_text += "\n⚠️ " + str(details["log_warning"])
            elif any(details.get(key) for key in ("list_warning", "search_warning")):
                summary_text += "\n⚠️ Часть источников участников недоступна."
            try:
                _record_coverage(group_key, details)
            except OSError:
                summary_text += "\n⚠️ Не удалось сохранить локальный отчёт о полноте."
        rows = []
        batch_key = None
        if deleted:
            batch_key = _create_deleted_batch(deleted, chat_id=chat_id, summary_text=summary_text)
            rows.append([{"text": f"🚫 Забанить удалённые ({len(deleted)})",
                          "callback_data": f"mc:ba:{batch_key}"}])
        if platform == "Telegram" and profile_stats.get("deferred"):
            rows.append([{"text": "▶️ Продолжить проверку профилей", "callback_data": f"mc:s:tg:{group_key}"}])
        if platform == "Telegram":
            rows.append([{"text": "🔄 Новая проверка", "callback_data": f"mc:qr:{group_key}"}])
        markup = {"inline_keyboard": rows} if rows else {"inline_keyboard": []}
        summary = None
        if platform == "Telegram":
            final_text = ("⏸ " if result_status == "на паузе" else "✅ ") + summary_text
            try:
                message_id, _ = _quick_status_message(token, chat_id, group_key, message_id, final_text, markup)
                summary = {"message_id": message_id}
            except Exception as exc:
                print(f"[Member cleanup] Не удалось завершить карточку: {type(exc).__name__}", flush=True)
                message_id, _ = _quick_status_message(token, chat_id, group_key, 0, final_text, markup)
                summary = {"message_id": message_id}
        if message_id and summary is None:
            try:
                _bot_call(token, "editMessageText", {
                    "chat_id": str(chat_id), "message_id": message_id,
                    "text": ("⏸ " if result_status == "на паузе" else "✅ ") + summary_text, "reply_markup": markup,
                    "disable_web_page_preview": True,
                })
                summary = {"message_id": message_id}
            except Exception as exc:
                print(f"[Member cleanup] Не удалось завершить карточку: {type(exc).__name__}", flush=True)
        if summary is None:
            summary = _bot_message(token, chat_id, summary_text, markup if rows else None)
        if batch_key:
            _bind_deleted_batch_message(batch_key, int(summary.get("message_id") or 0))
        review = suspicious
        if review:
            _send_review_page(token, chat_id, _create_review_page(chat_id, review))
    except Exception as exc:
        error_text = f"⚠️ Проверка «{group_name}» не завершилась: {str(exc)[:700]}"
        if message_id:
            try:
                _bot_call(token, "editMessageText", {
                    "chat_id": str(chat_id), "message_id": message_id, "text": error_text,
                })
                return
            except Exception:
                pass
        _bot_message(token, chat_id, error_text)


def start_member_cleanup_scan(token: str, chat_id: str, platform: str, group_key: str, *, fresh: bool = False) -> bool:
    if platform != "Telegram":
        _bot_message(token, chat_id, "Очистка участников ВК отключена: нет рабочего API-доступа.")
        return False
    if not _SCAN_LOCK.acquire(blocking=False):
        _bot_message(token, chat_id, "Проверка участников уже выполняется. Дождись её результата.")
        return False

    def worker() -> None:
        try:
            _scan_and_report(token, chat_id, platform, group_key, fresh=fresh)
        finally:
            _SCAN_LOCK.release()

    try:
        threading.Thread(
            target=worker,
            name="member-cleanup-scan",
            daemon=True,
        ).start()
    except Exception:
        _SCAN_LOCK.release()
        raise
    return True


def _answer_callback(token: str, callback_id: Any, text: str, show_alert: bool = False) -> None:
    try:
        _bot_call(
            token,
            "answerCallbackQuery",
            {
                "callback_query_id": callback_id,
                "text": text[:180],
                "show_alert": show_alert,
            },
        )
    except Exception as exc:
        print(f"[Member cleanup] Не удалось подтвердить кнопку: {exc}", flush=True)


def _ban_telegram_participant(client: Any, entity: Any, participant: Any) -> None:
    """Permanently ban a current member after an explicit moderator action."""
    from telethon import functions, types

    current = _current_telegram_participant(client, entity, participant)
    if current is None:
        raise _MemberAbsentError("Аккаунт уже не состоит в сообществе.")
    if isinstance(current, (types.ChannelParticipantAdmin, types.ChannelParticipantCreator)):
        raise RuntimeError("Блокировка администратора или владельца через этот модуль запрещена.")
    client(functions.channels.EditBannedRequest(
        channel=entity,
        participant=participant,
        banned_rights=types.ChatBannedRights(until_date=0, view_messages=True),
    ))


def _remove_candidate(candidate: dict[str, Any]) -> None:
    platform = str(candidate.get("platform") or "")
    if platform == "VK":
        raise RuntimeError("Удаление участников ВК отключено: нет рабочего API-доступа.")

    if platform == "Telegram":
        try:
            from external_sources import _new_telegram_client
            from telegram_session_lock import telegram_user_session_lock
            from telethon.tl.types import InputPeerUser
        except Exception as exc:
            raise RuntimeError(f"Не удалось загрузить Telegram-сессию: {exc}") from exc

        with telegram_user_session_lock():
            client = _new_telegram_client()
            try:
                client.connect()
                if not client.is_user_authorized():
                    raise RuntimeError("пользовательская Telegram-сессия не авторизована")
                entity = client.get_entity(str(candidate["group_key"]))
                user_id = int(candidate["user_id"])
                access_hash = candidate.get("access_hash")
                participant: Any = (
                    client.get_input_entity(user_id)
                    if access_hash is None
                    else InputPeerUser(user_id=user_id, access_hash=int(access_hash))
                )
                _ban_telegram_participant(client, entity, participant)
            finally:
                if client.is_connected():
                    client.disconnect()
        return

    raise RuntimeError("Неизвестная площадка для удаления.")


def _finish_action(
    token: str,
    callback: dict[str, Any],
    candidate: dict[str, Any],
    action: str,
) -> None:
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    message_id = message.get("message_id")
    chat_id = str(chat.get("id") or "")
    try:
        if action == "delete":
            _remove_candidate(candidate)
    except _MemberAbsentError:
        _set_candidate_cleanup_status(str(candidate["key"]), "absent")
        if candidate.get("platform") == "Telegram":
            _refresh_moderation_cards(token, str(candidate["group_key"]))
        if chat_id and message_id:
            try:
                _bot_call(token, "editMessageText", {
                    "chat_id": chat_id, "message_id": message_id,
                    "text": ((message.get("text") or "") + "\n\n✅ Аккаунт уже не состоит в сообществе.")[:3900],
                    "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": []},
                })
            except Exception as exc:
                print(f"[Member cleanup] Не удалось обновить карточку: {exc}", flush=True)
        return
    except Exception as exc:
        with _STATE_LOCK:
            state = _load_state()
            current = state["candidates"].get(candidate["key"])
            if isinstance(current, dict) and current.get("status") == "deleting":
                current["status"] = "pending"
                _save_state(state)
        if candidate.get("platform") == "Telegram":
            _refresh_moderation_cards(token, str(candidate["group_key"]))
        try:
            _bot_message(
                token,
                chat_id,
                f"Не удалось обработать участника {candidate.get('display_name')}: {str(exc)[:500]}",
            )
        except Exception as send_exc:
            print(f"[Member cleanup] Не удалось сообщить об ошибке: {send_exc}", flush=True)
        return

    with _STATE_LOCK:
        state = _load_state()
        current = state["candidates"].get(candidate["key"])
        if isinstance(current, dict):
            _transition_candidate(state, current, "removed" if action == "delete" else "excluded")
            _save_state(state)
    if candidate.get("platform") == "Telegram":
        _refresh_moderation_cards(token, str(candidate["group_key"]))
    if chat_id and message_id:
        result_label = (
            "🚫 Участник заблокирован в сообществе."
            if action == "delete"
            else "⏭ Исключён из следующих проверок."
        )
        final_text = f"{message.get('text') or ''}\n\n{result_label}".strip()
        try:
            _bot_call(
                token,
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": final_text[:3900],
                    "disable_web_page_preview": True,
                    "reply_markup": {"inline_keyboard": []},
                },
            )
        except Exception as exc:
            print(f"[Member cleanup] Не удалось обновить карточку: {exc}", flush=True)


def handle_member_cleanup_callback(
    update: dict[str, Any],
    token: str,
    allowed_chat_ids: set[str],
    owner_user_id: str,
) -> bool:
    callback = update.get("callback_query") or {}
    data = str(callback.get("data") or "")
    if not data.startswith("mc:"):
        return False
    message = callback.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id") or "")
    if chat_id not in {str(value) for value in allowed_chat_ids}:
        return True
    callback_id = callback.get("id")
    sender_id = str((callback.get("from") or {}).get("id") or "")
    if sender_id != str(owner_user_id):
        _answer_callback(token, callback_id, "Команду может запускать владелец.", True)
        return True

    parts = data.split(":")
    if len(parts) == 2 and parts[1] == "deep":
        _answer_callback(token, callback_id, "Выбери канал.")
        menu = _deep_menu()
        _bot_message(token, chat_id, menu["text"], menu["reply_markup"])
        return True

    if len(parts) == 3 and parts[1] in {"qr", "qc"}:
        action, group_key = parts[1], parts[2]
        if group_key not in TELEGRAM_TARGETS:
            _answer_callback(token, callback_id, "Неизвестный канал.", True)
            return True
        if _SCAN_LOCK.locked() or _DEEP_REVIEW_LOCK.locked():
            _answer_callback(token, callback_id, "Сначала останови сбор и проверку кандидатов.", True)
            return True
        _answer_callback(token, callback_id, "Открываю новую проверку.")
        control_key = _control_key(chat_id, group_key)
        if action == "qr":
            confirmation = _bot_message(
                token, chat_id, "Начать новую проверку? Результаты анализа профилей обновятся. "
                "Решения «Оставить» и история блокировок сохранятся.",
                {"inline_keyboard": [[{"text": "🔄 Подтвердить", "callback_data": f"mc:qc:{group_key}"}]]},
            )
            with _STATE_LOCK:
                state = _load_state()
                state.setdefault("quick_reset_confirmations", {})[control_key] = int(confirmation.get("message_id") or 0)
                _save_state(state)
            return True
        with _STATE_LOCK:
            state = _load_state()
            expected = int((state.get("quick_reset_confirmations") or {}).get(control_key) or 0)
            if not expected or int(message.get("message_id") or 0) != expected:
                _bot_message(token, chat_id, "Подтверждение устарело. Открой новую проверку.")
                return True
        if not _SCAN_LOCK.acquire(blocking=False):
            _bot_message(token, chat_id, "Сначала останови сбор.")
            return True
        if not _DEEP_REVIEW_LOCK.acquire(blocking=False):
            _SCAN_LOCK.release()
            _bot_message(token, chat_id, "Сначала останови проверку кандидатов.")
            return True
        try:
            from profile_evidence import invalidate_evidence
            with _STATE_LOCK:
                state = _load_state()
                old = (state.get("quick_collections") or {}).pop(group_key, {})
                ids = {int(item["user_id"]) for item in old.get("items", [])}
                (state.get("quick_review") or {}).pop(group_key, None)
                state.get("quick_reset_confirmations", {}).pop(control_key, None)
                _save_state(state)
            invalidate_evidence(list(ids))
            try:
                _bot_call(token, "editMessageReplyMarkup", {
                    "chat_id": chat_id, "message_id": expected,
                    "reply_markup": {"inline_keyboard": []},
                })
            except Exception:
                pass
        finally:
            _DEEP_REVIEW_LOCK.release()
            _SCAN_LOCK.release()
        _deep_status_message(token, chat_id, group_key, mode="quick")
        _control_views(token, group_key)
        return True

    if len(parts) == 3 and parts[1] in {"di", "ds", "dp", "qs", "qp", "qv", "qx", "dv", "dx", "dr", "dc", "qu", "du"}:
        action, group_key = parts[1], parts[2]
        if group_key not in TELEGRAM_TARGETS:
            _answer_callback(token, callback_id, "Неизвестный канал.", True)
            return True
        # Cards sent before the split used dv/dx for both modes.
        if action in {"dv", "dx"} and int(message.get("message_id") or 0) == _control_message_id(chat_id, group_key, "quick"):
            action = "qv" if action == "dv" else "qx"
        if action in {"ds", "dp", "qs", "qp", "qv", "qx", "dv", "dx", "dr", "qu", "du"}:
            valid_modes = ("quick",) if action in {"qs", "qp", "qv", "qx", "qu"} else ("deep",)
            current_ids = {_control_message_id(chat_id, group_key, mode) for mode in valid_modes}
            clicked_id = int(message.get("message_id") or 0)
            if any(current_ids) and clicked_id and clicked_id not in current_ids:
                _answer_callback(token, callback_id, "Эта карточка устарела. Открой актуальное меню.", True)
                try:
                    _bot_call(token, "editMessageReplyMarkup", {
                        "chat_id": chat_id, "message_id": clicked_id,
                        "reply_markup": {"inline_keyboard": []},
                    })
                except Exception:
                    pass
                return True
        _answer_callback(token, callback_id, "Открываю проверку.")
        if action in {"qu", "du"}:
            mode = "quick" if action == "qu" else "deep"
            def reopen_pending() -> None:
                try:
                    with _STATE_LOCK:
                        pending = _pending_review_cards(_load_state(), group_key, _review_ids(group_key, mode))
                        page = _create_review_page(chat_id, pending, replace_existing=True) if pending else None
                    if not page:
                        _bot_message(token, chat_id, "Нерешённых карточек больше нет.")
                        _control_views(token, group_key)
                        return
                    _send_review_page(token, chat_id, page)
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, TelegramAPIError) else type(exc).__name__
                    _bot_message(token, chat_id, f"Не удалось открыть нерешённые карточки: {reason}")
            threading.Thread(target=reopen_pending, name="member-cleanup-reopen", daemon=True).start()
        elif action == "di":
            _deep_status_message(token, chat_id, group_key, final=True)
        elif action == "ds":
            _start_deep_scan(token, chat_id, group_key)
        elif action == "qs":
            _start_quick_collection(token, chat_id, group_key)
        elif action == "qp":
            if _QUICK_ACTIVE_GROUP == group_key:
                _QUICK_STOP.set()
            else:
                with _QUICK_TIMERS_LOCK:
                    collection = _quick_collection(group_key)
                    if collection.get("status") == "rate_limited":
                        _cancel_quick_wait(group_key)
                        collection["status"] = "paused"
                        _save_quick_collection(group_key, collection)
            _control_views(token, group_key)
        elif action == "dp":
            if _DEEP_ACTIVE_GROUP == group_key:
                _request_deep_stop(token, chat_id, group_key)
            else:
                _deep_status_message(token, chat_id, group_key)
            _control_views(token, group_key)
        elif action in {"dx", "qx"}:
            mode = "quick" if action == "qx" else "deep"
            if _DEEP_REVIEW_GROUP == group_key and _DEEP_REVIEW_MODE == mode:
                _DEEP_REVIEW_STOP.set()
                _control_views(token, group_key)
            else:
                _deep_status_message(token, chat_id, group_key, mode=mode)
        elif action in {"dv", "qv"}:
            mode = "quick" if action == "qv" else "deep"
            def show_deep() -> None:
                try:
                    _show_deep_candidates(token, chat_id, group_key, mode)
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, TelegramAPIError) else type(exc).__name__
                    _bot_message(token, chat_id, f"Не удалось показать кандидатов: {reason}")
            threading.Thread(target=show_deep, name="member-cleanup-deep-review", daemon=True).start()
        elif action == "dr":
            if _SCAN_LOCK.locked() or _DEEP_REVIEW_LOCK.locked():
                _bot_message(token, chat_id, "Сначала останови сбор и проверку кандидатов.")
                return True
            confirmation = _bot_message(token, chat_id, "Сбросить найденные профили и результаты проверки этого сообщества? Следующий сбор проверит их заново. Решения «Оставить» и история блокировок сохранятся.",
                         {"inline_keyboard": [[{"text": "🔄 Подтвердить сброс", "callback_data": f"mc:dc:{group_key}"}]]})
            with _STATE_LOCK:
                state = _load_state()
                state.setdefault("deep_reset_confirmations", {})[_control_key(chat_id, group_key)] = int(confirmation.get("message_id") or 0)
                _save_state(state)
        elif action == "dc":
            with _STATE_LOCK:
                state = _load_state()
                expected = int((state.get("deep_reset_confirmations") or {}).get(_control_key(chat_id, group_key)) or 0)
            if not expected or int(message.get("message_id") or 0) != expected:
                _bot_message(token, chat_id, "Подтверждение устарело. Открой актуальное меню проверки.")
                return True
            if not _SCAN_LOCK.acquire(blocking=False):
                _bot_message(token, chat_id, "Сначала останови текущую проверку.")
                return True
            if not _DEEP_REVIEW_LOCK.acquire(blocking=False):
                _SCAN_LOCK.release()
                _bot_message(token, chat_id, "Сначала дождись показа кандидатов.")
                return True
            try:
                from deep_member_scan import reset_scan
                reset_scan(group_key, clear_evidence=True)
                with _STATE_LOCK:
                    state = _load_state()
                    (state.get("deep_review") or {}).pop(group_key, None)
                    state.get("deep_reset_confirmations", {}).pop(_control_key(chat_id, group_key), None)
                    _save_state(state)
                try:
                    _bot_call(token, "editMessageReplyMarkup", {
                        "chat_id": chat_id, "message_id": expected,
                        "reply_markup": {"inline_keyboard": []},
                    })
                except Exception:
                    pass
            finally:
                _DEEP_REVIEW_LOCK.release()
                _SCAN_LOCK.release()
            _deep_status_message(token, chat_id, group_key)
            _control_views(token, group_key)
        return True

    if len(parts) == 4 and parts[1] == "s":
        alias, group_key = parts[2], parts[3]
        platform = {"tg": "Telegram"}.get(alias)
        if alias == "vk":
            _answer_callback(token, callback_id, "Очистка участников ВК отключена: нет рабочего API-доступа.", True)
            return True
        targets = TELEGRAM_TARGETS
        if platform is None or group_key not in targets:
            _answer_callback(token, callback_id, "Не удалось определить сообщество.", True)
            return True
        _answer_callback(token, callback_id, "Открываю быструю проверку.")
        if group_key in TELEGRAM_TARGETS:
            # Opening the menu must put the card at the bottom of the chat.
            # Editing a previous card can leave it far above the current menu.
            _deep_status_message(token, chat_id, group_key, mode="quick", final=True)
        return True

    if len(parts) == 3 and parts[1] == "n":
        _answer_callback(token, callback_id, "Отправляю следующие карточки.")
        page_key = parts[2]

        def send_next_page() -> None:
            try:
                _send_review_page(token, chat_id, page_key)
            except Exception as exc:
                print(f"[Member cleanup] Не удалось отправить карточки: {exc}", flush=True)

        threading.Thread(target=send_next_page, name="member-cleanup-review-page", daemon=True).start()
        return True

    if len(parts) == 3 and parts[1] in {"a", "d"}:
        _answer_callback(token, callback_id, "Старая кнопка удаления. Запусти /clean заново для блокировки.", True)
        return True

    if len(parts) == 3 and parts[1] == "ba":
        batch_key = parts[2]
        _answer_callback(token, callback_id, "Блокирую подтверждённые удалённые аккаунты…")
        start_deleted_batch(token, chat_id, batch_key)
        return True

    if len(parts) == 3 and parts[1] in {"b", "i"}:
        action = "delete" if parts[1] == "b" else "exclude"
        button_key = parts[2]
        with _STATE_LOCK:
            state = _load_state()
            candidate = next(
                (
                    dict(value)
                    for value in state["candidates"].values()
                    if isinstance(value, dict)
                    and value.get("button_key") == button_key
                ),
                None,
            )
            if not candidate or candidate.get("status") != "pending":
                _answer_callback(token, callback_id, "Эта карточка уже обработана.", True)
                return True
            if action == "delete" and _is_weak_telegram_candidate(candidate):
                _answer_callback(token, callback_id, "Слабое совпадение больше не проверяется.", True)
                return True
            if action == "delete":
                state["candidates"][candidate["key"]]["status"] = "deleting"
            else:
                _transition_candidate(state, state["candidates"][candidate["key"]], "excluded")
            _save_state(state)
        if candidate.get("platform") == "Telegram":
            _refresh_moderation_cards(token, str(candidate["group_key"]))
        if action == "exclude":
            try:
                result_text = f"{message.get('text') or ''}\n\n⏭ Исключён из следующих проверок.".strip()
                _bot_call(
                    token,
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": (message.get("message_id") or 0),
                        "text": result_text[:3900],
                        "disable_web_page_preview": True,
                        "reply_markup": {"inline_keyboard": []},
                    },
                )
            except Exception as exc:
                print(f"[Member cleanup] Не удалось обновить карточку: {exc}", flush=True)
            _answer_callback(token, callback_id, "Исключил из следующих проверок.")
            return True
        _answer_callback(token, callback_id, "Блокирую участника…")

        def worker() -> None:
            _finish_action(token, callback, candidate, action)

        threading.Thread(
            target=worker,
            name="member-cleanup-action",
            daemon=True,
        ).start()
        return True

    _answer_callback(token, callback_id, "Кнопка устарела.", True)
    return True
