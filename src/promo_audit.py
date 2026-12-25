# -*- coding: utf-8 -*-
"""Review and selectively remove old giveaways/ads from owned social pages."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from vk_inbox_auth import VKAPIError, with_vk_inbox_token

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / ".secrets"
RUNTIME = ROOT / "runtime"
STATE_FILE = RUNTIME / "promo_audit_state.json"
HTTP_TIMEOUT = 20
PAGE_SIZE = 100
MAX_REVIEW_ITEMS = 32
ITEMS_PER_MESSAGE = 1
PROMO_SCAN_REVISION = 2

TELEGRAM_TARGETS = {
    "ghest_omska": "Жесть Омска",
    "golosomska": "Голос Омска",
    "omsknewstrain": "Омский новостной поезд",
    "chp_omsk": "Омичи читают",
    "omsk_ed": "ОКД",
}
VK_TARGETS = {
    "omskgolos": ("Голос Омска", "vk_omskgolos_group_token.txt", "VK_OMSKGOLOS_GROUP_TOKEN"),
    "ghest_omska": ("Жесть Омска", "vk_ghest_omska_group_token.txt", "VK_GHEST_OMSKA_GROUP_TOKEN"),
    "talking_omsk": ("Говорящий Омск", "vk_talking_omsk_group_token.txt", "VK_TALKING_OMSK_GROUP_TOKEN"),
    "you_love_omsk": ("ПОЛБ", "vk_you_love_omsk_group_token.txt", "VK_YOU_LOVE_OMSK_GROUP_TOKEN"),
}
OK_TARGETS = {
    "omskgolos": "Голос Омска",
    "omskincident": "ЧП ОМСК",
    "omsknovosti": "Новости Омска",
    "omsknosti": "Омскности — Новости Омск",
}
VK_API = "https://api.vk.com/method"
OK_API = "https://api.ok.ru/fb.do"
VK_API_VERSION = "5.199"

sys_path_added = False
_PROMO_STATE_LOCK = threading.RLock()


def _secret(filename: str, env_name: str = "") -> str:
    value = os.getenv(env_name, "").strip() if env_name else ""
    if value:
        return value
    try:
        return (SECRETS / filename).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("cursors", {"telegram": {}, "vk": {}, "ok": {}})
    data.setdefault("candidates", {})
    data.setdefault("batches", {})
    if not isinstance(data["candidates"], dict):
        data["candidates"] = {}
    if not isinstance(data["batches"], dict):
        data["batches"] = {}
    # Recover a batch that was staged but never sent before a crash.
    for batch_id, batch in list(data["batches"].items()):
        if not isinstance(batch, dict) or batch.get("message_id") is not None:
            continue
        for key in batch.get("keys", []):
            candidate = data["candidates"].get(key)
            if isinstance(candidate, dict) and candidate.get("batch_id") == batch_id:
                candidate.pop("batch_id", None)
        data["batches"].pop(batch_id, None)
    return data


def _save_state(state: dict[str, Any]) -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STATE_FILE)


_ANNOUNCEMENT = re.compile(
    r"\b(?:приглашаем|приглашает|состоится|пройд[её]т|празднование|"
    r"анонс|афиша|начн[её]тся|откроется)\b", re.IGNORECASE,
)
_NUMERIC_DATE = re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](20\d{2})\b")
_MONTH_DATE = re.compile(
    r"\b(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|"
    r"августа|сентября|октября|ноября|декабря)\s+(20\d{2})\b", re.IGNORECASE,
)
_MONTHS = dict(zip(
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(),
    range(1, 13),
))


def _expired_announcement(text: str, today: date | None = None) -> bool:
    """Only flag announcements with an explicit, already past event date."""
    today = today or datetime.now(timezone(timedelta(hours=6))).date()
    for marker in _ANNOUNCEMENT.finditer(text):
        # Keep the date close to the announcement to avoid matching unrelated history.
        following = text[marker.end():marker.end() + 80]
        for pattern in (_NUMERIC_DATE, _MONTH_DATE):
            match = pattern.search(following)
            if not match:
                continue
            day, month, year = match.groups()
            month_number = int(month) if month.isdigit() else _MONTHS[month.casefold()]
            try:
                event_date = date(int(year), month_number, int(day))
            except ValueError:
                continue
            if event_date < today:
                return True
    return False


def _classify(text: str) -> set[str]:
    """Use the project's ad classifier; gifts are kept in their own category."""
    from ad_classifier import _assessment

    assessment = _assessment(text)
    giveaway_reason = "анонс или продвижение розыгрыша"
    if giveaway_reason in assessment.get("signals", []):
        return {"gift"}
    if assessment.get("excluded") or _expired_announcement(text):
        return {"ad"}
    return set()


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _title(text: str) -> str:
    return next((line.strip() for line in str(text or "").splitlines() if line.strip()), "Без заголовка")[:220]


def _candidate_key(platform: str, group: str, post_id: Any) -> str:
    return f"{platform}:{group}:{post_id}"


def _add_candidate(
    state: dict[str, Any], *, platform: str, group_key: str, group_name: str,
    post_id: Any, text: str, url: str, categories: set[str], extra: dict[str, Any] | None = None,
) -> None:
    if not categories:
        return
    for category in categories:
        key = _candidate_key(platform, group_key, post_id) + ":" + category
        if key in state["candidates"]:
            continue
        entry: dict[str, Any] = {
            "key": key,
            "platform": platform,
            "group_key": group_key,
            "group_name": group_name,
            "post_id": str(post_id),
            "category": category,
            "title": _title(text),
            "text": str(text or "")[:2500],
            "url": url,
            "status": "pending",
            "created_at": int(time.time()),
        }
        if extra:
            entry.update(extra)
        state["candidates"][key] = entry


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
        message = str(error.get("error_msg") or "ошибка API").replace(token, "[скрыто]") if token else "ошибка API"
        raise VKAPIError(method, int(error.get("error_code") or 0), message)
    return payload.get("response")


def _scan_vk(state: dict[str, Any], errors: list[str], group_filter: str | None = None) -> None:
    service_token = _secret("vk_service_key.txt", "VK_SERVICE_KEY")
    for screen_name, (label, token_file, env_name) in VK_TARGETS.items():
        if group_filter and screen_name != group_filter:
            continue
        token = _secret(token_file, env_name)
        if not token:
            errors.append(f"VK · {label}: не найден токен {token_file}.")
            continue
        try:
            if not service_token:
                raise RuntimeError("не найден сервисный ключ .secrets/vk_service_key.txt")
            groups_response = _vk_call(service_token, "groups.getById", group_ids=screen_name)
            if isinstance(groups_response, dict):
                groups = groups_response.get("groups")
                if groups is None and (groups_response.get("id") or groups_response.get("gid")):
                    groups = [groups_response]
            else:
                groups = groups_response
            if not isinstance(groups, list) or not groups:
                raise RuntimeError("groups.getById не вернул ID сообщества")
            group_id = groups[0].get("id") or groups[0].get("gid")
            if not group_id:
                raise RuntimeError("groups.getById вернул сообщество без ID")
            owner_id = -int(group_id)
            display_label = str(groups[0].get("name") or label)
            cursor = int(state["cursors"]["vk"].get(screen_name, 0) or 0)
            newest_id = cursor
            offset = 0
            seen_pages: set[tuple[str, str]] = set()
            while True:
                result = _vk_call(
                    service_token, "wall.get", owner_id=owner_id, count=PAGE_SIZE,
                    offset=offset, filter="owner",
                )
                posts = result.get("items", []) if isinstance(result, dict) else []
                if not posts:
                    break
                page_marker = (str(posts[0].get("id") or ""), str(posts[-1].get("id") or ""))
                if page_marker in seen_pages:
                    raise RuntimeError("wall.get повторил страницу; остановил обход")
                seen_pages.add(page_marker)
                reached_cursor = False
                for post in posts:
                    post_id = int(post.get("id") or 0)
                    if cursor and post_id <= cursor:
                        reached_cursor = True
                        continue
                    newest_id = max(newest_id, post_id)
                    text = str(post.get("text") or "").strip()
                    url = f"https://vk.ru/wall{owner_id}_{post_id}"
                    _add_candidate(
                        state, platform="VK", group_key=screen_name, group_name=display_label,
                        post_id=post_id, text=text, url=url, categories=_classify(text),
                        extra={"owner_id": owner_id},
                    )
                if reached_cursor or len(posts) < PAGE_SIZE:
                    break
                offset += len(posts)
                time.sleep(0.35)
            state["cursors"]["vk"][screen_name] = newest_id
        except Exception as exc:
            errors.append(f"VK · {label}: {str(exc)[:240]}")


def _scan_telegram(state: dict[str, Any], errors: list[str], group_filter: str | None = None) -> None:
    """Read history with the existing authorized user session, never external sources."""
    try:
        from external_sources import _new_telegram_client
        from telegram_session_lock import telegram_user_session_lock
    except Exception as exc:
        errors.append(f"Telegram: не удалось загрузить клиент: {str(exc)[:200]}")
        return
    try:
        # The regular monitor uses the same Telethon session. Hold its
        # cross-process lock through the full scan so both processes cannot
        # open the same SQLite session at once.
        with telegram_user_session_lock():
            client = _new_telegram_client()
            try:
                client.connect()
                if not client.is_user_authorized():
                    raise RuntimeError("сессия пользователя Telegram не авторизована")
                for username, label in TELEGRAM_TARGETS.items():
                    if group_filter and username != group_filter:
                        continue
                    cursor = int(state["cursors"]["telegram"].get(username, 0) or 0)
                    newest_id = cursor
                    try:
                        entity = client.get_entity(username)
                        reached_cursor = False
                        for message in client.iter_messages(entity, limit=None, wait_time=1):
                            post_id = int(getattr(message, "id", 0) or 0)
                            if cursor and post_id <= cursor:
                                reached_cursor = True
                                break
                            newest_id = max(newest_id, post_id)
                            text = str(getattr(message, "message", None) or "").strip()
                            if not text:
                                continue
                            _add_candidate(
                                state, platform="Telegram", group_key=username,
                                group_name=str(getattr(entity, "title", None) or label),
                                post_id=post_id, text=text,
                                url=f"https://t.me/{username}/{post_id}",
                                categories=_classify(text), extra={"channel": username},
                            )
                        if not reached_cursor:
                            state["cursors"]["telegram"][username] = newest_id
                        else:
                            state["cursors"]["telegram"][username] = max(cursor, newest_id)
                    except Exception as exc:
                        errors.append(f"Telegram · {label}: {str(exc)[:240]}")
            finally:
                if client.is_connected():
                    client.disconnect()
    except Exception as exc:
        errors.append(f"Telegram: {str(exc)[:240]}")

def _ok_signed_call(application_key: str, application_secret: str, token: str, method: str, **params: Any) -> Any:
    import hashlib

    request_params: dict[str, Any] = {
        "application_key": application_key,
        "format": "json",
        "method": method,
        "access_token": token,
        **params,
    }
    session_secret = hashlib.md5((token + application_secret).encode("utf-8")).hexdigest()
    sign_values = "".join(
        f"{key}={request_params[key]}"
        for key in sorted(request_params)
        if key not in {"access_token", "sig"} and request_params[key] is not None
    )
    request_params["sig"] = hashlib.md5((sign_values + session_secret).encode("utf-8")).hexdigest()
    response = requests.get(OK_API, params=request_params, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and (payload.get("error_code") or payload.get("error")):
        message = payload.get("error_msg") or payload.get("error_description") or "ошибка API"
        raise RuntimeError(f"OK {method}: {message}")
    return payload


def _ok_topics(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("topics", "mediatopics", "media_topics", "items", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _ok_topic_text(topic: dict[str, Any]) -> str:
    values = []
    for key in ("title", "text", "message", "description", "content"):
        value = topic.get(key)
        if isinstance(value, str) and value.strip():
            values.append(value.strip())
    if not values:
        blocks = topic.get("media")
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict):
                    for key in ("text", "title", "description"):
                        value = block.get(key)
                        if isinstance(value, str) and value.strip():
                            values.append(value.strip())
    return "\n".join(dict.fromkeys(values))


def _scan_ok(state: dict[str, Any], errors: list[str], group_filter: str | None = None) -> None:
    token = _secret("ok_content_access_token.txt", "OK_CONTENT_ACCESS_TOKEN")
    application_key = _secret("ok_application_key.txt", "OK_APPLICATION_KEY")
    application_secret = _secret("ok_application_secret.txt", "OK_APPLICATION_SECRET")
    ids_path = SECRETS / "ok_promo_group_ids.json"
    try:
        group_ids = json.loads(ids_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        group_ids = {}
    if not token or not application_key or not application_secret:
        errors.append(
            "OK: настройте .secrets/ok_content_access_token.txt, "
            "ok_application_key.txt и ok_application_secret.txt."
        )
        return
    if not isinstance(group_ids, dict):
        group_ids = {}
    if not group_ids:
        errors.append(
            "OK: добавьте числовые ID четырёх групп в "
            ".secrets/ok_promo_group_ids.json."
        )
        return

    for short_name, label in OK_TARGETS.items():
        if group_filter and short_name != group_filter:
            continue
        group_id = str(group_ids.get(short_name) or "").strip()
        if not group_id:
            errors.append(f"OK · {label}: нет числового ID в ok_promo_group_ids.json.")
            continue
        try:
            cursor = int(state["cursors"]["ok"].get(short_name, 0) or 0)
            newest_id = cursor
            offset = 0
            seen_pages: set[tuple[str, str]] = set()
            while True:
                payload = _ok_signed_call(
                    application_key, application_secret, token,
                    "mediatopic.getTopics", gid=group_id,
                    filter="GROUP_THEMES", count=PAGE_SIZE, offset=offset,
                )
                topics = _ok_topics(payload)
                if not topics:
                    if offset == 0:
                        errors.append(
                            f"OK · {label}: mediatopic.getTopics не вернул список публикаций "
                            "(старый метод может быть недоступен)."
                        )
                    break
                page_marker = (
                    str(topics[0].get("topic_id") or topics[0].get("topicId") or topics[0].get("id") or ""),
                    str(topics[-1].get("topic_id") or topics[-1].get("topicId") or topics[-1].get("id") or ""),
                )
                if page_marker in seen_pages:
                    errors.append(f"OK · {label}: старый метод повторил страницу; остановил обход.")
                    break
                seen_pages.add(page_marker)
                reached_cursor = False
                for topic in topics:
                    raw_id = topic.get("delete_id") or topic.get("topic_id") or topic.get("topicId") or topic.get("id")
                    if raw_id is None:
                        continue
                    topic_id = str(raw_id)
                    numeric_id = int(topic_id) if topic_id.isdigit() else 0
                    if cursor and numeric_id and numeric_id <= cursor:
                        reached_cursor = True
                        continue
                    newest_id = max(newest_id, numeric_id)
                    text = _ok_topic_text(topic)
                    _add_candidate(
                        state, platform="OK", group_key=short_name, group_name=label,
                        post_id=topic_id, text=text,
                        url=f"https://ok.ru/group/{group_id}/topic/{topic_id}",
                        categories=_classify(text),
                        extra={"group_id": group_id, "delete_id": topic_id},
                    )
                if reached_cursor or len(topics) < PAGE_SIZE:
                    break
                offset += len(topics)
                time.sleep(0.35)
            if newest_id:
                state["cursors"]["ok"][short_name] = newest_id
        except Exception as exc:
            errors.append(f"OK · {label}: {str(exc)[:240]}")


def _batch_text(category: str, entries: list[dict[str, Any]]) -> str:
    category_name = "Розыгрыши" if category == "gift" else "Реклама"
    first = entries[0]
    lines = [f"{first['group_name']}|{first['platform']}|{category_name}"]
    for item in entries:
        preview = _clean(item.get("text"))[:260]
        if len(_clean(item.get("text"))) > 260:
            preview += "…"
        lines.extend((item["title"], preview, item["url"], ""))
    lines.append("🗑 Удалить — удалить публикацию. ✅ Оставить — оставить её и больше не показывать. ⏳ Отложить на 3 дня — оставить и вернуть в проверку через 72 часа.")
    return "\n".join(lines).strip()


def _make_batches(
    state: dict[str, Any], category: str, platform: str | None = None,
    group_key: str | None = None,
) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    now = int(time.time())
    for item in state["candidates"].values():
        if (
            isinstance(item, dict)
            and item.get("category") == category
            and item.get("status") == "deferred"
            and int(item.get("review_after") or 0) <= now
        ):
            item["status"] = "pending"
            item.pop("review_after", None)
    pending = [
        item for item in state["candidates"].values()
        if isinstance(item, dict) and item.get("status") == "pending"
        and item.get("category") == category and not item.get("batch_id")
        and (platform is None or item.get("platform") == platform)
        and (group_key is None or item.get("group_key") == group_key)
    ]
    pending.sort(key=lambda item: (item.get("group_name", ""), item.get("platform", ""), item.get("created_at", 0)))
    for item in pending[:MAX_REVIEW_ITEMS]:
        key = (item["group_name"], item["platform"], category)
        groups.setdefault(key, []).append(item)
    batches = []
    for entries in groups.values():
        for start in range(0, len(entries), ITEMS_PER_MESSAGE):
            part = entries[start:start + ITEMS_PER_MESSAGE]
            batch_id = uuid.uuid4().hex[:10]
            keys = [item["key"] for item in part]
            state["batches"][batch_id] = {"keys": keys, "message_id": None, "chat_id": None}
            for item in part:
                item["batch_id"] = batch_id
            rows = []
            for item in part:
                short_key = hashlib.sha1(item["key"].encode("utf-8")).hexdigest()[:12]
                item["callback_key"] = short_key
                rows.append([
                    {"text": "🗑 Удалить", "callback_data": f"pa:d:{short_key}"},
                    {"text": "✅ Оставить", "callback_data": f"pa:i:{short_key}"},
                ])
                rows.append([
                    {"text": "⏳ Отложить на 3 дня", "callback_data": f"pa:t:{short_key}"},
                ])
            batches.append({
                "batch_id": batch_id,
                "keys": keys,
                "text": _batch_text(category, part),
                "reply_markup": {"inline_keyboard": rows},
            })
    _save_state(state)
    return batches


def _run_promo_audit_unlocked(
    category: str, platform: str | None = None, group_key: str | None = None,
) -> dict[str, Any]:
    """Scan all configured sources or one selected community, then stage matches."""
    if category not in {"gift", "ad"}:
        raise ValueError("Поддерживаются только gift и ad.")
    aliases = {"tg": "Telegram", "telegram": "Telegram", "vk": "VK", "ok": "OK"}
    if platform is not None:
        platform = aliases.get(str(platform).casefold(), str(platform))
        targets = {"Telegram": TELEGRAM_TARGETS, "VK": VK_TARGETS, "OK": OK_TARGETS}
        if platform not in targets:
            raise ValueError("Неизвестная площадка.")
        if group_key not in targets[platform]:
            raise ValueError("Неизвестное сообщество для выбранной площадки.")
    state = _load_state()
    if state.get("scan_revision") != PROMO_SCAN_REVISION:
        # Revisit archive posts once after classifier changes. Existing candidate
        # records remain intact, so deleted/skipped items are not reintroduced.
        state["cursors"] = {"telegram": {}, "vk": {}, "ok": {}}
        state["scan_revision"] = PROMO_SCAN_REVISION
    errors: list[str] = []
    if platform is None or platform == "Telegram":
        _scan_telegram(state, errors, group_filter=group_key if platform else None)
    if platform is None or platform == "VK":
        _scan_vk(state, errors, group_filter=group_key if platform else None)
    if platform is None or platform == "OK":
        _scan_ok(state, errors, group_filter=group_key if platform else None)
    batches = _make_batches(state, category, platform=platform, group_key=group_key)
    def in_scope(item: dict[str, Any]) -> bool:
        return (
            item.get("category") == category
            and (platform is None or item.get("platform") == platform)
            and (group_key is None or item.get("group_key") == group_key)
        )
    pending_count = sum(
        item.get("status") == "pending" and in_scope(item)
        for item in state["candidates"].values() if isinstance(item, dict)
    )
    deferred_count = sum(
        item.get("status") == "deferred" and in_scope(item)
        for item in state["candidates"].values() if isinstance(item, dict)
    )
    return {
        "batches": batches,
        "errors": errors,
        "pending_count": pending_count,
        "deferred_count": deferred_count,
    }



def run_promo_audit(
    category: str, platform: str | None = None, group_key: str | None = None,
) -> dict[str, Any]:
    # Scans and review actions share a JSON state file. Serialize them so a
    # scan cannot overwrite a just-completed delete/deferral.
    with _PROMO_STATE_LOCK:
        return _run_promo_audit_unlocked(category, platform=platform, group_key=group_key)


def promo_selection_menu(category: str) -> dict[str, Any]:
    if category not in {"gift", "ad"}:
        raise ValueError("Поддерживаются только gift и ad.")
    buttons: list[dict[str, str]] = []
    for short_name, label in TELEGRAM_TARGETS.items():
        display = label
        buttons.append({"text": f"TG · {display}", "callback_data": f"pa:s:{category}:tg:{short_name}"})
    for short_name, (label, _token_file, _env_name) in VK_TARGETS.items():
        buttons.append({"text": f"VK · {label}", "callback_data": f"pa:s:{category}:vk:{short_name}"})
    ids_path = SECRETS / "ok_promo_group_ids.json"
    try:
        group_ids = json.loads(ids_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        group_ids = {}
    ok_ready = bool(
        _secret("ok_content_access_token.txt", "OK_CONTENT_ACCESS_TOKEN")
        and _secret("ok_application_key.txt", "OK_APPLICATION_KEY")
        and _secret("ok_application_secret.txt", "OK_APPLICATION_SECRET")
        and isinstance(group_ids, dict)
        and all(str(group_ids.get(name) or "").strip() for name in OK_TARGETS)
    )
    if ok_ready:
        for short_name, label in OK_TARGETS.items():
            buttons.append({"text": f"ОК · {label}", "callback_data": f"pa:s:{category}:ok:{short_name}"})
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    action = "розыгрыши" if category == "gift" else "рекламу"
    text = f"Выбери одно сообщество — проверю только его публикации на {action}:"
    if not ok_ready:
        text += "\n\nСообщества ОК появятся после настройки отдельного REST-доступа и ID групп."
    return {"text": text, "reply_markup": {"inline_keyboard": rows}}

def parse_selection_callback(data: str) -> tuple[str, str, str] | None:
    parts = str(data or "").split(":", 4)
    if len(parts) != 5 or parts[0] != "pa" or parts[1] != "s":
        return None
    category, alias, group_key = parts[2], parts[3], parts[4]
    platform = {"tg": "Telegram", "vk": "VK", "ok": "OK"}.get(alias)
    if category not in {"gift", "ad"} or platform is None:
        return None
    targets = {"Telegram": TELEGRAM_TARGETS, "VK": VK_TARGETS, "OK": OK_TARGETS}[platform]
    if group_key not in targets:
        return None
    return category, platform, group_key


def parse_direct_command(command: str) -> tuple[str, str, str] | None:
    match = re.fullmatch(r"/(gift|ad)_(tg|vk|ok)_([a-z0-9_]+)", str(command or "").casefold())
    if not match:
        return None
    category, alias, group_key = match.groups()
    parsed = parse_selection_callback(f"pa:s:{category}:{alias}:{group_key}")
    return parsed

def bind_batch_message(batch_id: str, chat_id: str, message_id: int) -> None:
    with _PROMO_STATE_LOCK:
        state = _load_state()
        batch = state["batches"].get(batch_id)
        if not isinstance(batch, dict):
            return
        batch["chat_id"] = str(chat_id)
        batch["message_id"] = int(message_id)
        _save_state(state)


def release_batch(batch_id: str) -> None:
    with _PROMO_STATE_LOCK:
        state = _load_state()
        batch = state["batches"].pop(batch_id, None)
        if isinstance(batch, dict):
            for key in batch.get("keys", []):
                item = state["candidates"].get(key)
                if isinstance(item, dict) and item.get("batch_id") == batch_id:
                    item.pop("batch_id", None)
                    item.pop("callback_key", None)
            _save_state(state)


def _telegram_mtproto_delete(candidate: dict[str, Any]) -> None:
    try:
        from external_sources import _new_telegram_client
        from telegram_session_lock import telegram_user_session_lock
        from telethon.tl.functions.channels import DeleteMessagesRequest
        from telethon.tl.types import InputChannel
    except ImportError as exc:
        raise RuntimeError("Не установлена Telethon.") from exc

    # Delete as the already-authorized owner account, not as the bot account.
    # This is the same account that reads the channel history and avoids the
    # bot-session rejection observed for channel posts.
    with telegram_user_session_lock():
        client = _new_telegram_client()
        try:
            client.connect()
            if not client.is_user_authorized():
                raise RuntimeError("пользовательская Telegram-сессия не авторизована")
            entity = client.get_entity(str(candidate["channel"]))
            access_hash = getattr(entity, "access_hash", None)
            if access_hash is None:
                raise RuntimeError("не удалось получить канал для удаления")
            channel = InputChannel(int(entity.id), int(access_hash))
            client(DeleteMessagesRequest(channel=channel, id=[int(candidate["post_id"])]))
        finally:
            if client.is_connected():
                client.disconnect()

def _delete_candidate(candidate: dict[str, Any]) -> None:
    platform = candidate.get("platform")
    if platform == "Telegram":
        _telegram_mtproto_delete(candidate)
        return
    if platform == "VK":
        screen_name = str(candidate.get("group_key") or "")
        if screen_name not in VK_TARGETS:
            raise RuntimeError("неизвестное VK-сообщество")
        result = with_vk_inbox_token(lambda token: _vk_call(
            token, "wall.delete", owner_id=int(candidate["owner_id"]),
            post_id=int(candidate["post_id"]),
        ))
        if result != 1:
            raise RuntimeError(f"wall.delete вернул {result!r}")
        return
    if platform == "OK":
        token = _secret("ok_content_access_token.txt", "OK_CONTENT_ACCESS_TOKEN")
        key = _secret("ok_application_key.txt", "OK_APPLICATION_KEY")
        secret = _secret("ok_application_secret.txt", "OK_APPLICATION_SECRET")
        if not token or not key or not secret:
            raise RuntimeError("не настроен отдельный REST-доступ ОК")
        delete_id = str(candidate.get("delete_id") or candidate["post_id"])
        try:
            _ok_signed_call(key, secret, token, "mediatopic.deleteTopic", delete_id=delete_id)
        except Exception as first_error:
            try:
                _ok_signed_call(key, secret, token, "mediatopic.deleteTopic", topic_id=delete_id)
            except Exception:
                raise first_error
        return
    raise RuntimeError("неизвестная площадка")


def _bot_api(token: str, method: str, data: dict[str, Any]) -> dict[str, Any]:
    response = requests.post(
        f"https://api.telegram.org/bot{token}/{method}",
        json=data,
        timeout=HTTP_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description") or f"Telegram {method}: ошибка")
    return payload.get("result") or {}


def _keyboard_for_batch(state: dict[str, Any], batch_id: str) -> dict[str, Any]:
    batch = state["batches"].get(batch_id) or {}
    rows = []
    for key in batch.get("keys", []):
        item = state["candidates"].get(key) or {}
        if item.get("status") != "pending":
            continue
        short_key = item.get("callback_key") or hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        rows.append([
            {"text": "🗑 Удалить", "callback_data": f"pa:d:{short_key}"},
            {"text": "✅ Оставить", "callback_data": f"pa:i:{short_key}"},
        ])
        rows.append([
            {"text": "⏳ Отложить на 3 дня", "callback_data": f"pa:t:{short_key}"},
        ])
    return {"inline_keyboard": rows}


def handle_promo_callback(
    update: dict[str, Any],
    token: str,
    allowed_chat_ids: set[str],
    owner_user_id: str,
) -> bool:
    callback = update.get("callback_query") or {}
    data = str(callback.get("data") or "")
    if not data.startswith("pa:"):
        return False
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    if chat_id not in {str(value) for value in allowed_chat_ids}:
        return True
    callback_id = callback.get("id")

    def answer(text: str, *, alert: bool = False) -> None:
        try:
            _bot_api(token, "answerCallbackQuery", {
                "callback_query_id": callback_id,
                "text": text,
                "show_alert": alert,
            })
        except Exception as exc:
            # Even an expired callback must not block the requested action.
            print(f"[Telegram bot] Не удалось подтвердить кнопку списка: {exc}", flush=True)

    sender = callback.get("from") or {}
    if str(sender.get("id") or "") != str(owner_user_id):
        answer("Эту команду может запускать владелец.", alert=True)
        return True
    parts = data.split(":", 2)
    if len(parts) != 3 or parts[1] not in {"d", "i", "t", "l"}:
        answer("Кнопка устарела.", alert=True)
        return True

    action, short_key = parts[1], parts[2]
    answer("Удаляю публикацию…" if action == "d" else ("Оставляю публикацию…" if action == "i" else ("Отложу на 3 дня…" if action == "t" else "Отложу на сутки…")))

    def process_action() -> None:
        failure = ""
        missing = False
        with _PROMO_STATE_LOCK:
            state = _load_state()
            candidate = next(
                (item for item in state["candidates"].values()
                 if isinstance(item, dict) and item.get("callback_key") == short_key),
                None,
            )
            if not candidate or candidate.get("status") != "pending":
                missing = True
                batch_id = ""
                keyboard = None
            else:
                batch_id = str(candidate.get("batch_id") or "")
                if action == "d":
                    try:
                        _delete_candidate(candidate)
                        candidate["status"] = "deleted"
                        candidate.pop("last_error", None)
                    except Exception as exc:
                        candidate["last_error"] = str(exc)[:300]
                        failure = str(exc)[:250]
                elif action == "i":
                    candidate["status"] = "skipped"
                    candidate["reviewed_at"] = int(time.time())
                    candidate["review_action"] = "skip"
                    candidate.pop("review_after", None)
                    candidate.pop("last_error", None)
                    if candidate.get("category") == "ad":
                        try:
                            from ad_classifier import record_feedback

                            record_feedback(
                                f"{candidate.get('title') or ''} {candidate.get('text') or ''}",
                                0,
                                source_url=str(candidate.get("url") or ""),
                                title=str(candidate.get("title") or ""),
                            )
                        except Exception as exc:
                            failure = f"Пост скрыт, но метку фильтра не сохранил: {str(exc)[:180]}"
                elif action == "t":
                    candidate["status"] = "deferred"
                    candidate["review_after"] = int(time.time()) + 3 * 24 * 60 * 60
                    candidate["defer_days"] = 3
                    candidate.pop("batch_id", None)
                    candidate.pop("callback_key", None)
                else:
                    # Accept old one-day defer buttons in already-sent messages.
                    candidate["status"] = "deferred"
                    candidate["review_after"] = int(time.time()) + 24 * 60 * 60
                    candidate["defer_days"] = 1
                    candidate.pop("batch_id", None)
                    candidate.pop("callback_key", None)
                _save_state(state)
                batch = state["batches"].get(batch_id) or {}
                keyboard = _keyboard_for_batch(state, batch_id)
                try:
                    _bot_api(token, "editMessageReplyMarkup", {
                        "chat_id": str(batch.get("chat_id") or chat_id),
                        "message_id": int(batch.get("message_id") or message.get("message_id") or 0),
                        "reply_markup": keyboard,
                    })
                except Exception as exc:
                    print(f"[Telegram bot] Не удалось обновить кнопки списка: {exc}", flush=True)

        if missing:
            try:
                _bot_api(token, "sendMessage", {
                    "chat_id": chat_id,
                    "text": "Эта кнопка уже обработана или устарела.",
                    "disable_web_page_preview": True,
                })
            except Exception as exc:
                print(f"[Telegram bot] Не удалось сообщить об устаревшей кнопке: {exc}", flush=True)
        elif failure:
            try:
                _bot_api(token, "sendMessage", {
                    "chat_id": chat_id,
                    "text": (f"Не удалось удалить публикацию: {failure}" if action == "d" else failure),
                    "disable_web_page_preview": True,
                })
            except Exception as exc:
                print(f"[Telegram bot] Не удалось сообщить об ошибке удаления: {exc}", flush=True)

    try:
        threading.Thread(
            target=process_action,
            name="promo-review-action",
            daemon=True,
        ).start()
    except Exception as exc:
        print(f"[Telegram bot] Не удалось запустить действие по списку: {exc}", flush=True)
        try:
            _bot_api(token, "sendMessage", {
                "chat_id": chat_id,
                "text": f"Не удалось запустить действие: {str(exc)[:250]}",
            })
        except Exception:
            pass
    return True
