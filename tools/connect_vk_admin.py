# -*- coding: utf-8 -*-
"""Authorize a VK administrator account and save its user access token locally."""
from __future__ import annotations

import secrets
import sys
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / ".secrets"
APP_ID_FILE = SECRETS / "vk_app_id.txt"
APP_SECRET_FILE = SECRETS / "vk_app_secret.txt"
TOKEN_FILE = SECRETS / "vk_inbox_user_token.txt"
REDIRECT_URI = "https://oauth.vk.com/blank.html"
OAUTH_AUTHORIZE = "https://oauth.vk.com/authorize"
OAUTH_TOKEN = "https://oauth.vk.com/access_token"


def read_required(path: Path, label: str) -> str:
    value = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    if not value:
        raise RuntimeError(f"Заполни локальный файл {path} ({label}).")
    return value


def authorization_code(value: str, expected_state: str) -> str:
    value = value.strip()
    if not value:
        raise RuntimeError("Код авторизации не введён.")
    parsed = urlparse(value)
    query = parse_qs(parsed.query)
    if parsed.fragment:
        query.update(parse_qs(parsed.fragment))
    if query.get("error"):
        raise RuntimeError("ВК отклонил авторизацию: " + query["error"][0])
    received_state = (query.get("state") or [""])[0]
    if received_state and received_state != expected_state:
        raise RuntimeError("Состояние OAuth не совпало; запусти подключение заново.")
    code = (query.get("code") or [value])[0]
    if code.startswith("http") or "code=" in code:
        raise RuntimeError("Не удалось извлечь код из адреса возврата ВК.")
    return code


def main() -> int:
    try:
        client_id = read_required(APP_ID_FILE, "ID приложения")
        client_secret = read_required(APP_SECRET_FILE, "защищённый ключ приложения")
        int(client_id)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Не удалось начать подключение: {exc}", flush=True)
        return 1

    state = secrets.token_urlsafe(24)
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "display": "page",
        "scope": "wall,groups,offline",
        "response_type": "code",
        "state": state,
    }
    url = f"{OAUTH_AUTHORIZE}?{urlencode(params)}"
    print("Откроется официальная страница ВК. Войди именно аккаунтом администратора группы.", flush=True)
    print("Разреши доступ к стене. Токен будет сохранён локально, в чат его вводить не нужно.", flush=True)
    webbrowser.open(url)
    print(
        "После согласия ВК перенаправит на страницу oauth.vk.com/blank.html. "
        "Скопируй полный адрес из браузера и вставь его сюда.",
        flush=True,
    )
    try:
        returned_url = input("Адрес возврата ВК: ").strip()
        code = authorization_code(returned_url, state)
        response = requests.get(
            OAUTH_TOKEN,
            params={
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": REDIRECT_URI,
                "code": code,
            },
            timeout=30,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("error"):
            raise RuntimeError(
                str(result.get("error_description") or result.get("error"))
            )
        access_token = str(result.get("access_token") or "").strip()
        if not access_token:
            raise RuntimeError("ВК не вернул пользовательский токен.")
        if TOKEN_FILE.exists() and TOKEN_FILE.read_text(encoding="utf-8").strip():
            confirmation = input(
                "В файле уже есть токен. Для замены введи REPLACE: "
            ).strip()
            if confirmation != "REPLACE":
                print("Существующий токен оставлен без изменений.", flush=True)
                return 1
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = TOKEN_FILE.with_suffix(".tmp")
        temporary.write_text(access_token + "\n", encoding="utf-8")
        temporary.replace(TOKEN_FILE)
    except (requests.RequestException, OSError, ValueError, RuntimeError) as exc:
        print(f"Не удалось получить токен ВК: {exc}", flush=True)
        return 1

    print(f"✅ Пользовательский токен сохранён в {TOKEN_FILE}", flush=True)
    print("В консоль сам токен не выводился.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
