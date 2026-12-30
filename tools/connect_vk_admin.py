# -*- coding: utf-8 -*-
"""Authorize a VK administrator account and save its user access token locally."""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import tempfile
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import vk_inbox_auth as auth  # noqa: E402
from community_inbox.service import VK_GROUPS  # noqa: E402
SECRETS = ROOT / ".secrets"
APP_ID_FILE = SECRETS / "vk_app_id.txt"
APP_SECRET_FILE = SECRETS / "vk_app_secret.txt"
VK_ID_CLIENT_ID_FILE = SECRETS / "vk_id_client_id.txt"
TOKEN_FILE = SECRETS / "vk_inbox_user_token.txt"
REDIRECT_URI = "https://oauth.vk.com/blank.html"
OAUTH_AUTHORIZE = "https://oauth.vk.com/authorize"
OAUTH_TOKEN = "https://oauth.vk.com/access_token"


def read_required(path: Path, label: str) -> str:
    value = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    if not value:
        raise RuntimeError(f"Заполни локальный файл {path} ({label}).")
    return value


def vk_id_client_id(argument: str | None = None) -> str:
    """VK ID and legacy VK applications can have different IDs."""
    value = (argument or os.getenv("VK_ID_CLIENT_ID", "")).strip()
    if not value:
        value = read_required(VK_ID_CLIENT_ID_FILE, "ID приложения VK ID")
    if not value.isdigit():
        raise RuntimeError("ID приложения VK ID должен состоять из цифр.")
    return value


def check_current_access() -> int:
    try:
        token = auth.get_vk_inbox_token()
        if not token:
            raise RuntimeError("Пользовательский ключ ВК не настроен.")
        print("Проверяю доступ к предложкам без изменений в сообществах…", flush=True)
        groups = [g["screen_name"] for g in VK_GROUPS.values()]
        try:
            auth.validate_suggestions(token, groups)
        except auth.VKAccessCheckError as exc:
            if exc.vk_error_code != 5 or not auth.OAUTH_FILE.exists():
                raise
            token = auth.get_vk_inbox_token(force_refresh=True, rejected_token=token)
            auth.validate_suggestions(token, groups)
    except (OSError, RuntimeError) as exc:
        print(f"Проверка ВК не прошла: {exc}", flush=True)
        return 1
    print("✅ Доступ к предложкам проверен.", flush=True)
    return 0


def authorization_code(value: str, expected_state: str) -> str:
    value = value.strip()
    if not value:
        raise RuntimeError("Код авторизации не введён.")
    parsed = urlparse(value)
    query = parse_qs(parsed.query)
    fragment = parse_qs(parsed.fragment)
    if set(query) & set(fragment):
        raise RuntimeError("Адрес возврата содержит повторяющиеся параметры.")
    query.update(fragment)
    if (parsed.scheme != "https" or parsed.netloc not in {"oauth.vk.com", "oauth.vk.ru"}
            or parsed.path != "/blank.html"):
        raise RuntimeError("Вставь полный адрес возврата oauth.vk.com/blank.html или oauth.vk.ru/blank.html.")
    if query.get("error"):
        raise RuntimeError("ВК отклонил авторизацию. Начни вход заново.")
    if any(len(query.get(key, [])) != 1 for key in ("code", "state")):
        raise RuntimeError("В адресе возврата отсутствует код или состояние входа.")
    received_state = (query.get("state") or [""])[0]
    if not secrets.compare_digest(received_state, expected_state):
        raise RuntimeError("Состояние OAuth не совпало; запусти подключение заново.")
    code = (query.get("code") or [""])[0]
    if not code:
        raise RuntimeError("Не удалось извлечь код из адреса возврата ВК.")
    return code


def save_legacy_token(token: str) -> None:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=TOKEN_FILE.parent,
                                         prefix="vk-inbox-", suffix=".tmp", delete=False) as out:
            name = out.name
            out.write(token + "\n")
        os.replace(name, TOKEN_FILE)
        name = None
    finally:
        if name:
            Path(name).unlink(missing_ok=True)


def legacy_main() -> int:
    try:
        if os.getenv("VK_INBOX_USER_TOKEN", "").strip():
            raise RuntimeError("Удали VK_INBOX_USER_TOKEN из настроек запуска перед подключением.")
        if auth.OAUTH_FILE.exists():
            raise RuntimeError("Уже настроен вход VK ID. Для него используй --vk-id.")
        client_id = read_required(APP_ID_FILE, "ID приложения")
        client_secret = read_required(APP_SECRET_FILE, "защищённый ключ приложения")
        if not client_id.isdigit():
            raise RuntimeError("ID приложения должен состоять из цифр.")
    except (OSError, RuntimeError) as exc:
        print(f"Не удалось начать подключение: {exc}", flush=True)
        return 1

    state = secrets.token_urlsafe(24)
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "display": "page",
        "scope": "wall",
        "response_type": "code",
        "state": state,
        "v": auth.API_VERSION,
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
        response = requests.post(
            OAUTH_TOKEN,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": REDIRECT_URI,
                "code": code,
                "v": auth.API_VERSION,
            },
            timeout=30,
        )
        result = response.json()
        if not isinstance(result, dict) or response.status_code >= 400 or result.get("error"):
            error = result.get("error") if isinstance(result, dict) else None
            safe_code = error if isinstance(error, str) and error.replace("_", "").isalnum() and len(error) <= 60 else ""
            raise RuntimeError("ВК не выдал ключ через этот способ входа" +
                               (f" ({safe_code})" if safe_code else "") + ".")
        access_token = str(result.get("access_token") or "").strip()
        if not access_token:
            raise RuntimeError("ВК не вернул пользовательский токен.")
        print("Проверяю чтение предложки «Голоса» и «Жести» без изменений в группах…", flush=True)
        auth.validate_suggestions(access_token, [
            VK_GROUPS["omskgolos"]["screen_name"], VK_GROUPS["ghest_omska"]["screen_name"],
        ])
        if TOKEN_FILE.exists() and TOKEN_FILE.read_text(encoding="utf-8").strip():
            confirmation = input(
                "В файле уже есть токен. Для замены введи REPLACE: "
            ).strip()
            if confirmation != "REPLACE":
                print("Существующий токен оставлен без изменений.", flush=True)
                return 1
        save_legacy_token(access_token)
    except (requests.RequestException, ValueError):
        print("Не удалось прочитать ответ ВК. Прежний ключ сохранён.", flush=True)
        return 1
    except (OSError, RuntimeError, EOFError) as exc:
        print(f"Не удалось подключить ВК: {exc} Прежний ключ сохранён.", flush=True)
        return 1

    print(f"✅ Пользовательский токен сохранён в {TOKEN_FILE}", flush=True)
    print("В консоль сам токен не выводился.", flush=True)
    return 0



def main() -> int:
    parser = argparse.ArgumentParser(description="Подключение администратора ВК")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--legacy", action="store_true", help="Вход существующего приложения VK")
    mode.add_argument("--vk-id", action="store_true", help="Вход через отдельное приложение VK ID")
    mode.add_argument("--check", action="store_true", help="Проверить текущий доступ к предложкам")
    parser.add_argument("--client-id", help="ID приложения VK ID")
    parser.add_argument("--redirect-uri", default=os.getenv("VK_ID_REDIRECT_URI", auth.DEFAULT_REDIRECT))
    args = parser.parse_args()
    if args.client_id and not args.vk_id:
        parser.error("--client-id используется вместе с --vk-id")
    if args.check:
        return check_current_access()
    if not args.vk_id:
        return legacy_main()
    try:
        if os.getenv("VK_INBOX_USER_TOKEN", "").strip():
            raise auth.VKAuthError("Удали VK_INBOX_USER_TOKEN из настроек запуска перед подключением VK ID.")
        client_id = vk_id_client_id(args.client_id)
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        url = auth.authorization_url(client_id, args.redirect_uri, state, verifier)
        print("Откроется вход ВК. Используй аккаунт администратора сообществ.", flush=True)
        print("Если браузер не открылся, открой адрес:", url, flush=True)
        webbrowser.open(url)
        returned = input("Вставь сюда полный адрес возврата из браузера: ").strip()
        code, device_id = auth.parse_callback(returned, state, args.redirect_uri)
        payload = auth.exchange_code(code, device_id, verifier, client_id, args.redirect_uri, state)
        record = auth.make_record(payload, client_id=client_id, device_id=device_id,
                                  redirect_uri=args.redirect_uri)
        print("Проверяю доступ к предложкам без изменений в сообществах…", flush=True)
        auth.validate_suggestions(record["access_token"], [g["screen_name"] for g in VK_GROUPS.values()])
        if auth.OAUTH_FILE.exists() or (TOKEN_FILE.exists() and TOKEN_FILE.read_text(encoding="utf-8").strip()):
            if input("Для замены сохранённого входа введи REPLACE: ").strip() != "REPLACE":
                print("Сохранённый вход не изменён.", flush=True)
                return 1
        auth.install_record(record)
    except (RuntimeError, OSError, ValueError, EOFError) as exc:
        print(f"Не удалось подключить VK ID: {exc}", flush=True)
        print("Прежние данные входа сохранены. Если приложение не поддерживает wall, "
              "проверь его настройки. Старый вход доступен через --legacy до настройки VK ID.", flush=True)
        return 1
    print(f"✅ Вход сохранён локально в {auth.OAUTH_FILE}. Ключи в консоль не выводились.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
