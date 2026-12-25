# -*- coding: utf-8 -*-
"""Collect reader submissions from VK and OK and forward them to the editorial bot.

Rejected items are not added to PUBLISHED_TOPICS.json. Source IDs are kept in
runtime state only to avoid delivering the same inbox item again after restart.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

import requests

from vk_inbox_auth import VKAPIError, VKAuthError, get_vk_inbox_token, with_vk_inbox_token

ROOT = Path(__file__).resolve().parents[2]
SECRETS = ROOT / ".secrets"
RUNTIME = ROOT / "runtime"
STATE_FILE = RUNTIME / "community_inbox_state.json"
PUBLISH_JOURNAL = RUNTIME / "vk_suggestion_publications.sqlite3"
VK_API = "https://api.vk.com/method"
OK_API = "https://api.ok.ru/graph"
API_VERSION = "5.199"
VK_GROUPS: dict[str, dict[str, str]] = {
    "omskgolos": {
        "screen_name": "omskgolos",
        "label": "Голос Омска",
        "token_file": "vk_omskgolos_group_token.txt",
        "env": "VK_OMSKGOLOS_GROUP_TOKEN",
    },
    "ghest_omska": {
        "screen_name": "ghest_omska",
        "label": "Жесть Омска",
        "token_file": "vk_ghest_omska_group_token.txt",
        "env": "VK_GHEST_OMSKA_GROUP_TOKEN",
    },
    "you_love_omsk": {
        "screen_name": "you_love_omsk",
        "label": "Подслушано Омск | Левый берег",
        "token_file": "vk_you_love_omsk_group_token.txt",
        "env": "VK_YOU_LOVE_OMSK_GROUP_TOKEN",
    },
    "talking_omsk": {
        "screen_name": "talking_omsk",
        "label": "Говорящий Омск",
        "token_file": "vk_talking_omsk_group_token.txt",
        "env": "VK_TALKING_OMSK_GROUP_TOKEN",
    },
}
OK_GROUPS: dict[str, dict[str, str]] = {
    "omskgolos": {
        "label": "Голос Омска",
        "token_file": "ok_omskgolos_access_token.txt",
        "env": "OK_OMSKGOLOS_ACCESS_TOKEN",
    },
    "omsknosti": {
        "label": "Омскности — Новости Омск",
        "token_file": "ok_omsknosti_access_token.txt",
        "env": "OK_OMSKNOSTI_ACCESS_TOKEN",
    },
    "omskincident": {
        "label": "ЧП ОМСК",
        "token_file": "ok_omskincident_access_token.txt",
        "env": "OK_OMSKINCIDENT_ACCESS_TOKEN",
    },
    "omsknovosti": {
        "label": "Новости Омска",
        "token_file": "ok_omsknovosti_access_token.txt",
        "env": "OK_OMSKNOVOSTI_ACCESS_TOKEN",
    },
}
HTTP_TIMEOUT = 15
MAX_TELEGRAM_TEXT = 3900

_warned: set[str] = set()


def _secret(filename: str, env_name: str) -> str:
    value = os.getenv(env_name, "").strip()
    path = SECRETS / filename
    if not value and path.exists():
        value = path.read_text(encoding="utf-8").strip()
    return value


def _initial_state() -> dict[str, Any]:
    return {
        "vk_group_id": None,
        "vk_suggestions_initialized": False,
        "seen_ids": [],
        "items": {},
        "vk_read_pending": [],
        "vk_groups": {},
        "ok_marker": None,
        "ok_subscribed": False,
        "ok_pending_events": [],
        "ok_groups": {},
    }


def _load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return _initial_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _initial_state()
    if not isinstance(data, dict):
        return _initial_state()
    for key, default in _initial_state().items():
        data.setdefault(key, default)
    if not isinstance(data.get("items"), dict):
        data["items"] = {}
    if not isinstance(data.get("seen_ids"), list):
        data["seen_ids"] = []
    if not isinstance(data.get("vk_read_pending"), list):
        data["vk_read_pending"] = []
    if not isinstance(data.get("vk_groups"), dict):
        data["vk_groups"] = {}
    if not isinstance(data.get("ok_pending_events"), list):
        data["ok_pending_events"] = []
    if not isinstance(data.get("ok_groups"), dict):
        data["ok_groups"] = {}
    return data


def _save_state(state: dict[str, Any]) -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _remember_seen(state: dict[str, Any], source_key: str) -> None:
    seen = state["seen_ids"]
    if source_key not in seen:
        seen.append(source_key)
    state["seen_ids"] = seen[-5000:]


def _vk_call(token: str, method: str, **params: Any) -> Any:
    payload = {"access_token": token, "v": API_VERSION, **params}
    response = requests.post(f"{VK_API}/{method}", data=payload, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    body = response.json()
    if body.get("error"):
        error = body["error"]
        message = str(error.get("error_msg") or "API error").replace(token, "[скрыто]") if token else "API error"
        raise VKAPIError(method, int(error.get("error_code") or 0), message)
    if "response" not in body:
        raise RuntimeError(f"VK {method}: unexpected response")
    return body["response"]


def _ok_call(
    token: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    method: str = "GET",
) -> dict[str, Any]:
    url = f"{OK_API}/{path.lstrip('/')}"
    query = {"access_token": token, **(params or {})}
    if method.upper() == "POST":
        response = requests.post(
            url,
            params=query,
            json=body or {},
            headers={"Content-Type": "application/json;charset=utf-8"},
            timeout=HTTP_TIMEOUT,
        )
    else:
        response = requests.get(url, params=query, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    result = response.json()
    if isinstance(result, dict) and (result.get("error") or result.get("error_code")):
        raise RuntimeError(
            f"OK {path}: {result.get('error_description') or result.get('error_msg') or 'API error'}"
        )
    if not isinstance(result, dict):
        raise RuntimeError(f"OK {path}: unexpected response")
    return result


def _telegram_call(token: str, method: str, data: dict[str, Any]) -> dict[str, Any]:
    response = requests.post(
        f"https://api.telegram.org/bot{token}/{method}",
        json=data,
        timeout=HTTP_TIMEOUT,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram {method}: {result.get('description') or 'API error'}"
        )
    return result.get("result") or {}


def _plain_text(value: Any) -> str:
    text = str(value or "")
    text = re.sub(r"<[^>]*>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def _attachment_lines(attachments: Any) -> tuple[list[str], str]:
    lines: list[str] = []
    first_url = ""
    if not isinstance(attachments, list):
        return lines, first_url
    for attachment in attachments:
        if not isinstance(attachment, dict):
            continue
        kind = str(attachment.get("type") or "").lower()
        item = attachment.get(kind) or {}
        if not isinstance(item, dict):
            item = {}
        url = str(
            item.get("url")
            or item.get("src")
            or item.get("link_url")
            or item.get("external_url")
            or ""
        ).strip()
        if not url and kind == "video" and item.get("owner_id") and item.get("id"):
            url = f"https://vk.ru/video{item['owner_id']}_{item['id']}"
        if url and not first_url:
            first_url = url
        label = kind or "вложение"
        lines.append(f"[{label}]" + (f" {url}" if url else ""))
    return lines, first_url


def _telegram_text(title: str, body: str, platform: str) -> str:
    parts = [f"📨 Предложка · {platform}", title.strip()]
    if body.strip() and body.strip() != title.strip():
        parts.append(body.strip())
    value = "\n\n".join(part for part in parts if part)
    return value[:MAX_TELEGRAM_TEXT]


def _suggestion_buttons(item_id: str, url: str, fallback_url: str = "", *, vk: bool = False):
    keyboard = []
    if url:
        keyboard.append([{"text": "Открыть", "url": url}])
    if fallback_url and fallback_url != url:
        keyboard.append([{"text": "С телефона", "url": fallback_url}])
    if vk:
        keyboard.append([{"text": "✅ Опубликовать", "callback_data": f"ci:publish:{item_id}"}])
    keyboard.append([{"text": "Отклонить", "callback_data": f"ci:reject:{item_id}"}])
    return keyboard


def _send_item(
    token: str,
    chat_id: str,
    state: dict[str, Any],
    *,
    platform: str,
    kind: str,
    source_key: str,
    title: str,
    body: str,
    url: str,
    details: dict[str, Any],
    fallback_url: str = "",
) -> bool:
    item_id = uuid.uuid4().hex[:24]
    keyboard: list[list[dict[str, str]]] = []
    if url:
        keyboard.append([{"text": "Открыть", "url": url}])
    if fallback_url and fallback_url != url:
        keyboard.append([{"text": "С телефона", "url": fallback_url}])
    if kind == "suggestion":
        keyboard = _suggestion_buttons(item_id, url, fallback_url, vk=platform.startswith("ВК"))
    message = _telegram_text(title, body, platform)
    sent = _telegram_call(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": keyboard},
        },
    )
    details = dict(details)
    details.update(
        {
            "platform": platform,
            "kind": kind,
            "source_key": source_key,
            "telegram_chat_id": str(chat_id),
            "telegram_message_id": int(sent["message_id"]),
            "title": title[:240],
            "publish_button_version": 1 if kind == "suggestion" and platform.startswith("ВК") else 0,
        }
    )
    state["items"][item_id] = details
    _remember_seen(state, source_key)
    _save_state(state)
    return True


def _vk_group_state(state: dict[str, Any], group_key: str) -> dict[str, Any]:
    groups = state.setdefault("vk_groups", {})
    if not isinstance(groups, dict):
        groups = {}
        state["vk_groups"] = groups
    if group_key not in groups:
        if group_key == "omskgolos":
            # Preserve the old single-group cursor and unread-message retries.
            pending = [
                {**entry, "group_key": group_key}
                for entry in (state.get("vk_read_pending") or [])
                if isinstance(entry, dict)
            ]
            group_state = {
                "group_id": state.get("vk_group_id"),
                "suggestions_initialized": bool(state.get("vk_suggestions_initialized")),
                "read_pending": pending,
            }
        else:
            group_state = {
                "group_id": None,
                "suggestions_initialized": False,
                "read_pending": [],
            }
        groups[group_key] = group_state
    group_state = groups[group_key]
    if not isinstance(group_state, dict):
        group_state = {
            "group_id": None,
            "suggestions_initialized": False,
            "read_pending": [],
        }
        groups[group_key] = group_state
    group_state.setdefault("group_id", None)
    group_state.setdefault("suggestions_initialized", False)
    if not isinstance(group_state.get("read_pending"), list):
        group_state["read_pending"] = []
    return group_state


def _vk_group_id(
    token: str,
    state: dict[str, Any],
    group_key: str,
    screen_name: str,
    group_state: dict[str, Any],
) -> int:
    cached = group_state.get("group_id")
    if isinstance(cached, int) and cached > 0:
        return cached
    result = _vk_call(
        token,
        "groups.getById",
        group_ids=screen_name,
        fields="name,screen_name",
    )
    groups = result.get("groups") or []
    group_id = next(
        (
            int(item["id"])
            for item in groups
            if str(item.get("screen_name", "")).casefold() == screen_name.casefold()
        ),
        None,
    )
    if not group_id:
        raise RuntimeError(f"VK community not found: {screen_name}")
    group_state["group_id"] = group_id
    _save_state(state)
    return group_id


def _vk_message_text(message: dict[str, Any]) -> tuple[str, str]:
    text = _plain_text(message.get("text"))
    lines, attachment_url = _attachment_lines(message.get("attachments"))
    if lines:
        text = "\n".join(part for part in [text, *lines] if part)
    return text or "Подписчик прислал сообщение без текста.", attachment_url


def _mark_vk_read(
    token: str,
    group_id: int,
    state: dict[str, Any],
    group_state: dict[str, Any],
) -> None:
    pending = list(group_state.get("read_pending") or [])
    still_pending = []
    for entry in pending:
        try:
            _vk_call(
                token,
                "messages.markAsRead",
                group_id=group_id,
                peer_id=int(entry["peer_id"]),
                message_ids=[int(entry["message_id"])],
            )
        except Exception:
            still_pending.append(entry)
    group_state["read_pending"] = still_pending
    _save_state(state)


def _poll_vk_messages(
    token: str,
    group_id: int,
    chat_token: str,
    chat_id: str,
    state: dict[str, Any],
    group_key: str,
    group_label: str,
    group_state: dict[str, Any],
) -> None:
    result = _vk_call(
        token,
        "messages.getConversations",
        group_id=group_id,
        filter="unread",
        count=100,
        extended=1,
        fields="first_name,last_name",
    )
    profiles = {
        int(profile["id"]): " ".join(
            part for part in [profile.get("first_name"), profile.get("last_name")] if part
        )
        for profile in result.get("profiles", [])
        if profile.get("id")
    }
    for entry in result.get("items", []):
        message = entry.get("last_message") or {}
        peer_id = int(
            message.get("peer_id")
            or (entry.get("conversation") or {}).get("peer", {}).get("id")
            or 0
        )
        message_id = int(message.get("id") or 0)
        sender_id = int(message.get("from_id") or 0)
        if not peer_id or not message_id or sender_id <= 0:
            continue
        source_key = (
            f"vk:message:{peer_id}:{message_id}"
            if group_key == "omskgolos"
            else f"vk:message:{group_key}:{peer_id}:{message_id}"
        )
        if source_key not in state["seen_ids"]:
            body, _ = _vk_message_text(message)
            sender = profiles.get(sender_id, "").strip()
            source_url = f"https://vk.com/gim{group_id}?sel={peer_id}"
            if _send_item(
                chat_token,
                chat_id,
                state,
                platform=f"ВК · {group_label}",
                kind="message",
                source_key=source_key,
                title=f"Сообщение от {sender}" if sender else "",
                body=body,
                url=source_url,
                details={
                    "group_key": group_key,
                    "group_id": group_id,
                    "peer_id": peer_id,
                    "message_id": message_id,
                },
            ):
                group_state["read_pending"].append(
                    {"peer_id": peer_id, "message_id": message_id}
                )
                _save_state(state)
        else:
            pending = any(
                int(item.get("peer_id") or 0) == peer_id
                and int(item.get("message_id") or 0) == message_id
                for item in group_state["read_pending"]
            )
            if pending:
                _mark_vk_read(token, group_id, state, group_state)
    _mark_vk_read(token, group_id, state, group_state)


def _poll_vk_suggestions(
    token: str,
    group_id: int,
    chat_token: str,
    chat_id: str,
    state: dict[str, Any],
    group_key: str,
    group_label: str,
    group_state: dict[str, Any],
) -> None:
    result = _vk_call(
        token,
        "wall.get",
        owner_id=-group_id,
        filter="suggests",
        count=100,
    )
    posts = result.get("items", [])
    if not group_state.get("suggestions_initialized"):
        for post in posts:
            post_id = post.get("id")
            if post_id:
                _remember_seen(state, f"vk:suggestion:{group_id}:{post_id}")
        group_state["suggestions_initialized"] = True
        _save_state(state)
        return
    for post in reversed(posts):
        post_id = int(post.get("id") or 0)
        if not post_id:
            continue
        source_key = f"vk:suggestion:{group_id}:{post_id}"
        if source_key in state["seen_ids"]:
            continue
        body, attachment_url = _vk_message_text(post)
        url = f"https://vk.ru/wall-{group_id}_{post_id}"
        if attachment_url:
            body = "\n".join(part for part in [body, attachment_url] if part)
        _send_item(
            chat_token,
            chat_id,
            state,
            platform=f"ВК · {group_label}",
            kind="suggestion",
            source_key=source_key,
            title="Предложенная публикация",
            body=body or "Текст публикации отсутствует.",
            url=url,
            details={"group_key": group_key, "group_id": group_id, "post_id": post_id},
        )


def _ok_subscribe(token: str, state: dict[str, Any]) -> None:
    if state.get("ok_subscribed"):
        return
    _ok_call(
        token,
        "me/subscribe",
        method="POST",
        body={"types": ["MESSAGE_CREATED"], "longPolling": True},
    )
    state["ok_subscribed"] = True
    _save_state(state)


def _ok_event_key(event: dict[str, Any]) -> str:
    message = event.get("message") or {}
    return str(message.get("mid") or message.get("seq") or event.get("timestamp") or "")


def _ok_chat_id(event: dict[str, Any]) -> str:
    recipient = event.get("recipient") or {}
    chat_id = str(recipient.get("chat_id") or event.get("chat_id") or "")
    return chat_id.removeprefix("chat:")


def _ok_event_url(token: str, chat_id: str, message: dict[str, Any]) -> str:
    _, attachment_url = _attachment_lines(message.get("attachments"))
    if attachment_url:
        return attachment_url
    for attachment in message.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        payload = attachment.get("payload") or {}
        url = str(payload.get("url") or "").strip()
        if url:
            return url
    try:
        result = _ok_call(token, f"chat:{chat_id}/url")
        url = str(result.get("url") or "https://ok.ru/messages").strip()
        # OK returns canonical chat links as /messages/g<ID>; some responses
        # include a slash after "g", which breaks opening the chat on mobile.
        return re.sub(r"(?i)(https://(?:www\.)?ok\.ru/messages/g)/(?=[a-z0-9])", r"\1", url)
    except Exception:
        return "https://ok.ru/messages"


def _mark_ok_seen(token: str, chat_id: str) -> None:
    _ok_call(
        token,
        f"chat:{chat_id}/action",
        method="POST",
        body={"action": "MARK_SEEN"},
    )


def _ok_group_state(state: dict[str, Any], group_key: str) -> dict[str, Any]:
    groups = state.setdefault("ok_groups", {})
    if not isinstance(groups, dict):
        groups = {}
        state["ok_groups"] = groups
    if group_key not in groups:
        if group_key == "omskgolos":
            # Move the former single-group cursor forward without replaying old events.
            group_state = {
                "marker": state.get("ok_marker"),
                "subscribed": bool(state.get("ok_subscribed")),
                "pending_events": list(state.get("ok_pending_events") or []),
            }
        else:
            group_state = {"marker": None, "subscribed": False, "pending_events": []}
        groups[group_key] = group_state
    group_state = groups[group_key]
    if not isinstance(group_state, dict):
        group_state = {"marker": None, "subscribed": False, "pending_events": []}
        groups[group_key] = group_state
    group_state.setdefault("marker", None)
    group_state.setdefault("subscribed", False)
    if not isinstance(group_state.get("pending_events"), list):
        group_state["pending_events"] = []
    return group_state


def _process_ok_pending(
    token: str,
    chat_token: str,
    chat_id: str,
    state: dict[str, Any],
    group_state: dict[str, Any],
    group_key: str,
    group_label: str,
) -> None:
    pending = list(group_state.get("pending_events") or [])
    for event in pending:
        message = event.get("message") or {}
        chat_ref = _ok_chat_id(event)
        event_key = _ok_event_key(event)
        if not chat_ref or not event_key:
            group_state["pending_events"] = [
                item for item in group_state["pending_events"] if item is not event
            ]
            _save_state(state)
            continue
        source_key = f"ok:message:{group_key}:{event_key}"
        if source_key not in state["seen_ids"]:
            body = _plain_text(message.get("text"))
            attachment_lines, _ = _attachment_lines(message.get("attachments"))
            body = "\n".join(part for part in [body, *attachment_lines] if part)
            source_url = _ok_event_url(token, chat_ref, message)
            _send_item(
                chat_token,
                chat_id,
                state,
                platform=f"ОК · {group_label}",
                kind="message",
                source_key=source_key,
                title="",
                body=body or "Подписчик прислал сообщение без текста.",
                url=source_url,
                fallback_url=f"https://ok.ru/{group_key}/messages",
                details={
                    "chat_id": chat_ref,
                    "message_id": event_key,
                    "ok_group_key": group_key,
                    "ok_group_label": group_label,
                },
            )
        _mark_ok_seen(token, chat_ref)
        group_state["pending_events"] = [
            item for item in group_state["pending_events"]
            if _ok_event_key(item) != event_key
        ]
        _save_state(state)


def _poll_ok(
    token: str,
    chat_token: str,
    chat_id: str,
    state: dict[str, Any],
    group_state: dict[str, Any],
    group_key: str,
    group_label: str,
) -> None:
    _ok_subscribe(token, group_state)
    _process_ok_pending(
        token, chat_token, chat_id, state, group_state, group_key, group_label
    )
    result = _ok_call(
        token,
        "me/updates",
        params={
            "marker": group_state.get("marker") or "",
            "types": "MESSAGE_CREATED",
            "count": 50,
            "timeout": 1,
            "commit": "false",
        },
    )
    events = result.get("events") or result.get("updates") or result.get("items") or []
    marker = result.get("marker")
    existing = {_ok_event_key(item) for item in group_state["pending_events"]}
    for event in events:
        if isinstance(event, dict) and _ok_event_key(event) not in existing:
            group_state["pending_events"].append(event)
            existing.add(_ok_event_key(event))
    if marker is not None:
        group_state["marker"] = marker
    _save_state(state)
    _process_ok_pending(
        token, chat_token, chat_id, state, group_state, group_key, group_label
    )
    if marker is not None:
        _ok_call(
            token,
            "me/updates",
            params={
                "marker": marker,
                "types": "MESSAGE_CREATED",
                "count": 1,
                "timeout": 0,
                "commit": "true",
            },
        )


def _warn_vk_auth_once(state: dict[str, Any], telegram_token: str, chat_id: str, message: str) -> None:
    # Keep one notification per outage, even after a restart.
    if "vk:auth" not in _warned:
        print(f"[Inbox VK] Авторизация недоступна: {message}", flush=True)
        _warned.add("vk:auth")
    if state.get("vk_auth_warning_sent"):
        return
    try:
        _telegram_call(telegram_token, "sendMessage", {
            "chat_id": chat_id,
            "text": "⚠️ ВК: предложки временно недоступны. " + message +
                    " Личные сообщения групп продолжают проверяться, если доступны ключи групп.",
        })
        state["vk_auth_warning_sent"] = True
        _save_state(state)
    except Exception:
        # Retry the notification on the next poll if Telegram is unavailable.
        pass


def poll_inbox(telegram_token: str, telegram_chat_id: str) -> None:
    """Poll supported VK/OK inboxes once; errors never stop the editorial bot."""
    state = _load_state()
    _upgrade_suggestion_buttons(telegram_token, state)
    try:
        vk_user_token = get_vk_inbox_token()
        if not vk_user_token:
            raise VKAuthError("Выполни вход администратора через tools/connect_vk_admin.py.")
        vk_auth_failed = False
    except VKAuthError as exc:
        _warn_vk_auth_once(state, telegram_token, telegram_chat_id, str(exc))
        vk_auth_failed = True
    for group_key, config in VK_GROUPS.items():
        group_state = _vk_group_state(state, group_key)
        warning_key = f"vk:group-token:{group_key}"
        group_token = _secret(config["token_file"], config["env"])
        try:
            group_id = group_state.get("group_id")
            if not isinstance(group_id, int) or group_id <= 0:
                if vk_auth_failed:
                    if not group_token:
                        continue
                    group_id = _vk_group_id(group_token, state, group_key, config["screen_name"], group_state)
                else:
                    group_id = with_vk_inbox_token(lambda token: _vk_group_id(
                        token, state, group_key, config["screen_name"], group_state
                    ))
            if group_token:
                _poll_vk_messages(
                    group_token,
                    group_id,
                    telegram_token,
                    telegram_chat_id,
                    state,
                    group_key,
                    config["label"],
                    group_state,
                )
                if warning_key not in _warned:
                    print(
                        f"[Inbox VK] Личные сообщения подключены: {config['label']}.",
                        flush=True,
                    )
                    _warned.add(warning_key)
            elif warning_key not in _warned:
                print(
                    f"[Inbox VK] {config['label']}: настройте .secrets/{config['token_file']} "
                    "для чтения личных сообщений.",
                    flush=True,
                )
                _warned.add(warning_key)
            if not vk_auth_failed:
                with_vk_inbox_token(lambda token: _poll_vk_suggestions(
                    token, group_id, telegram_token, telegram_chat_id,
                    state, group_key, config["label"], group_state,
                ))
                if state.pop("vk_auth_warning_sent", False):
                    _save_state(state)
                _warned.discard("vk:auth")
        except VKAuthError as exc:
            vk_auth_failed = True
            _warn_vk_auth_once(state, telegram_token, telegram_chat_id, str(exc))
        except Exception as exc:
            print(f"[Inbox VK · {config['label']}] Не удалось получить новые обращения: {exc}", flush=True)
    for group_key, config in OK_GROUPS.items():
        warning_key = f"ok:{group_key}"
        ok_token = _secret(config["token_file"], config["env"])
        if not ok_token:
            if warning_key not in _warned:
                print(
                    f"[Inbox OK] {config['label']}: настройте "
                    f".secrets/{config['token_file']}.",
                    flush=True,
                )
                _warned.add(warning_key)
            continue
        try:
            group_state = _ok_group_state(state, group_key)
            _poll_ok(
                ok_token,
                telegram_token,
                telegram_chat_id,
                state,
                group_state,
                group_key,
                config["label"],
            )
            if warning_key not in _warned:
                print(
                    f"[Inbox OK] Личные сообщения подключены: {config['label']}.",
                    flush=True,
                )
                _warned.add(warning_key)
        except Exception as exc:
            print(
                f"[Inbox OK · {config['label']}] Не удалось получить новые обращения: {exc}",
                flush=True,
            )


def _publication_record(group_id: int, post_id: int, action: str = "read",
                        published_id: int = 0) -> tuple[str, int]:
    PUBLISH_JOURNAL.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(PUBLISH_JOURNAL, timeout=30)) as db:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS publications (
                group_id INTEGER NOT NULL, suggested_id INTEGER NOT NULL,
                status TEXT NOT NULL, published_id INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL, PRIMARY KEY (group_id, suggested_id))""")
            if action == "release":
                db.execute("DELETE FROM publications WHERE group_id=? AND suggested_id=?",
                           (group_id, post_id))
            elif action in {"published", "unknown"}:
                db.execute("""UPDATE publications SET status=?, published_id=?, updated_at=?
                    WHERE group_id=? AND suggested_id=?""",
                           (action, published_id, int(time.time()), group_id, post_id))
            row = db.execute("SELECT status, published_id FROM publications WHERE group_id=? AND suggested_id=?",
                             (group_id, post_id)).fetchone()
            return (str(row[0]), int(row[1])) if row else ("", 0)


def _publish_vk_suggestion(item: dict[str, Any]) -> str:
    if item.get("kind") != "suggestion" or not str(item.get("platform") or "").startswith("ВК"):
        raise ValueError("Это не предложенная публикация ВК.")
    group_id, post_id = int(item["group_id"]), int(item["post_id"])
    if group_id <= 0 or post_id <= 0:
        raise ValueError("Некорректный ID публикации.")
    # Claim in one transaction so repeated clicks cannot publish twice.
    PUBLISH_JOURNAL.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(PUBLISH_JOURNAL, timeout=30)) as db:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS publications (
                group_id INTEGER NOT NULL, suggested_id INTEGER NOT NULL,
                status TEXT NOT NULL, published_id INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL, PRIMARY KEY (group_id, suggested_id))""")
            claimed = db.execute("INSERT OR IGNORE INTO publications VALUES (?, ?, 'publishing', 0, ?)",
                                 (group_id, post_id, int(time.time()))).rowcount
    if not claimed:
        status, published_id = _publication_record(group_id, post_id)
        if status == "published" and published_id:
            return f"https://vk.ru/wall-{group_id}_{published_id}"
        raise RuntimeError("Результат предыдущей попытки неизвестен. Проверьте стену ВК перед повтором.")
    try:
        result = with_vk_inbox_token(lambda token: _vk_call(
            token, "wall.post", owner_id=-group_id, post_id=post_id, from_group=1,
        ))
        published_id = int(result.get("post_id") or 0) if isinstance(result, dict) else 0
        if published_id <= 0:
            raise RuntimeError("ВК не вернул ID опубликованного поста.")
    except (VKAuthError, VKAPIError) as exc:
        if isinstance(exc, VKAuthError) or exc.vk_error_code in {5, 7, 15, 100, 200, 214, 220}:
            _publication_record(group_id, post_id, "release")
        else:
            _publication_record(group_id, post_id, "unknown")
        raise
    except Exception:
        _publication_record(group_id, post_id, "unknown")
        raise
    _publication_record(group_id, post_id, "published", published_id)
    return f"https://vk.ru/wall-{group_id}_{published_id}"


def _upgrade_suggestion_buttons(token: str, state: dict[str, Any]) -> None:
    changed = False
    attempts = 0
    for item_id, item in state["items"].items():
        if attempts >= 20:
            break
        if (not isinstance(item, dict) or item.get("kind") != "suggestion"
                or not str(item.get("platform") or "").startswith("ВК")
                or item.get("publish_button_version") or not item.get("telegram_message_id")
                or not item.get("telegram_chat_id") or not item.get("group_id") or not item.get("post_id")):
            continue
        group_id, post_id = int(item["group_id"]), int(item["post_id"])
        if _publication_record(group_id, post_id)[0]:
            continue
        attempts += 1
        try:
            _telegram_call(token, "editMessageReplyMarkup", {
                "chat_id": item["telegram_chat_id"], "message_id": item["telegram_message_id"],
                "reply_markup": {"inline_keyboard": _suggestion_buttons(
                    item_id, f"https://vk.ru/wall-{group_id}_{post_id}", vk=True)},
            })
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                continue
        item["publish_button_version"] = 1
        changed = True
    if changed:
        _save_state(state)


def handle_callback(update: dict[str, Any], telegram_token: str) -> bool:
    """Handle only community inbox callbacks. Return False for unrelated callbacks."""
    callback = update.get("callback_query") or {}
    data = str(callback.get("data") or "")
    if not data.startswith(("ci:reject:", "ci:publish:")):
        return False
    item_id = data.rsplit(":", 1)[-1]
    state = _load_state()
    item = state["items"].get(item_id)
    if not isinstance(item, dict):
        _telegram_call(
            telegram_token,
            "answerCallbackQuery",
            {"callback_query_id": callback.get("id"), "text": "Уже обработано."},
        )
        return True
    if data.startswith("ci:publish:"):
        try:
            _telegram_call(telegram_token, "answerCallbackQuery", {
                "callback_query_id": callback.get("id"), "text": "Проверяю публикацию…",
            })
        except Exception:
            pass
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        try:
            url = _publish_vk_suggestion(item)
        except Exception as exc:
            if chat_id:
                _telegram_call(telegram_token, "sendMessage", {
                    "chat_id": chat_id, "text": f"Не удалось подтвердить публикацию: {str(exc)[:500]}",
                })
            return True
        if chat_id and message.get("message_id"):
            try:
                _telegram_call(telegram_token, "editMessageReplyMarkup", {
                    "chat_id": chat_id, "message_id": message["message_id"],
                    "reply_markup": {"inline_keyboard": [[{"text": "✅ Открыть публикацию", "url": url}]]},
                })
            except Exception:
                _telegram_call(telegram_token, "sendMessage", {
                    "chat_id": chat_id, "text": f"✅ Опубликовано: {url}",
                })
        return True
    try:
        if item.get("kind") == "suggestion" and str(item.get("platform") or "").startswith("ВК"):
            if _publication_record(int(item["group_id"]), int(item["post_id"]))[0]:
                raise RuntimeError("Для этой записи уже была попытка публикации. Проверьте стену ВК.")
            deleted = with_vk_inbox_token(lambda token: _vk_call(
                token, "wall.delete", owner_id=-int(item["group_id"]),
                post_id=int(item["post_id"]),
            ))
            if deleted != 1:
                raise RuntimeError("ВК не подтвердил удаление записи.")
            toast = "Удалено из предложки ВК."
        else:
            toast = "Убрано из очереди; исходное сообщение уже отмечено прочитанным."
        del state["items"][item_id]
        _save_state(state)
    except Exception as exc:
        _telegram_call(
            telegram_token,
            "answerCallbackQuery",
            {
                "callback_query_id": callback.get("id"),
                "text": f"Не получилось: {str(exc)[:180]}",
                "show_alert": True,
            },
        )
        return True

    message = callback.get("message") or {}
    if message.get("message_id") and message.get("chat"):
        try:
            _telegram_call(
                telegram_token,
                "editMessageReplyMarkup",
                {
                    "chat_id": message["chat"]["id"],
                    "message_id": message["message_id"],
                    "reply_markup": {"inline_keyboard": []},
                },
            )
        except Exception as exc:
            print(f"[Inbox] Не удалось убрать кнопку после действия: {exc}", flush=True)
    _telegram_call(
        telegram_token,
        "answerCallbackQuery",
        {"callback_query_id": callback.get("id"), "text": toast},
    )
    return True
