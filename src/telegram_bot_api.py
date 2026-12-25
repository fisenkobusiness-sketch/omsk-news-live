"""Shared Telegram Bot API transport."""
from __future__ import annotations

from typing import Any
import requests

POLL_TIMEOUT = 15
TELEGRAM_API = "https://api.telegram.org"

def telegram_call(method: str, token: str, *, params=None, data=None) -> dict[str, Any]:
    url = f"{TELEGRAM_API}/bot{token}/{method}"
    try:
        response = requests.get(url, params=params, timeout=POLL_TIMEOUT + 10) if params is not None else requests.post(
            url, data=data, timeout=25
        )
    except requests.exceptions.RequestException as exc:
        safe_error = str(exc).replace(token, "[token скрыт]")
        raise RuntimeError(f"Telegram API {method}: {safe_error}") from exc

    try:
        result = response.json()
    except ValueError:
        result = {}
    if not response.ok or not result.get("ok"):
        description = result.get("description") or response.reason
        raise RuntimeError(
            f"Telegram API {method}: HTTP {response.status_code}: {description}"
        )
    return result


def telegram_text_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def truncate_telegram_text(value: str, max_units: int) -> str:
    chunks = []
    used = 0
    for char in value:
        units = 2 if ord(char) > 0xFFFF else 1
        if used + units > max_units:
            break
        chunks.append(char)
        used += units
    return "".join(chunks)


def send_message(token: str, chat_id: str, message: str) -> dict[str, Any]:
    return telegram_call(
        "sendMessage",
        token,
        data={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
    )["result"]


def answer_callback_query(token: str, callback_id: Any, text: str, *, show_alert: bool = False) -> None:
    try:
        telegram_call(
            "answerCallbackQuery",
            token,
            data={
                "callback_query_id": callback_id,
                "text": text,
                "show_alert": show_alert,
            },
        )
    except Exception as exc:
        # A queued callback can already be expired. The update must still be
        # consumed and its requested action must still run.
        print(f"[Telegram bot] Не удалось подтвердить нажатие кнопки: {exc}", flush=True)



