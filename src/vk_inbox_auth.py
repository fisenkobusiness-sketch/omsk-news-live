"""Local VK ID credentials for the community inbox. Never log token values."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

import requests

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / ".secrets"
OAUTH_FILE = SECRETS / "vk_inbox_oauth.json"
LEGACY_FILE = SECRETS / "vk_inbox_user_token.txt"
LOCK_FILE = SECRETS / "vk_inbox_oauth.lock"
TOKEN_URL = "https://id.vk.ru/oauth2/auth"
AUTHORIZE_URL = "https://id.vk.ru/authorize"
API_URL = "https://api.vk.com/method"
API_VERSION = "5.199"
DEFAULT_REDIRECT = "https://oauth.vk.com/blank.html"
REFRESH_EARLY = 60
REJECTED_RETRY_SECONDS = 300
HTTP_TIMEOUT = 20
_LOCAL_LOCK = threading.RLock()
_FAILURE: tuple[str, float, str] | None = None
_REJECTED: tuple[str, float] | None = None
T = TypeVar("T")


class VKAuthError(RuntimeError):
    """A safe-to-display authorization error."""


class VKAccessCheckError(VKAuthError):
    def __init__(self, message: str, code: int | None):
        self.vk_error_code = code
        super().__init__(message)


class VKAPIError(RuntimeError):
    def __init__(self, method: str, code: int, message: str):
        self.vk_error_code = code
        super().__init__(f"VK {method}: {message}")


def _read_record() -> dict[str, Any] | None:
    try:
        raw = OAUTH_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        raise VKAuthError("Не удалось прочитать локальные данные входа ВК.") from None
    try:
        record = json.loads(raw)
    except (ValueError, TypeError):
        raise VKAuthError("Локальные данные входа ВК повреждены. Повтори вход.") from None
    if not isinstance(record, dict) or not record.get("access_token"):
        raise VKAuthError("Локальные данные входа ВК неполны. Повтори вход.")
    return record


def save_record(record: dict[str, Any]) -> None:
    """Replace the entire credential set atomically, including rotated refresh tokens."""
    SECRETS.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=SECRETS,
                                         prefix="vk-inbox-", suffix=".tmp", delete=False) as out:
            name = out.name
            json.dump(record, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, OAUTH_FILE)
        name = None
    finally:
        if name:
            Path(name).unlink(missing_ok=True)


@contextmanager
def _credential_lock() -> Iterator[None]:
    SECRETS.mkdir(parents=True, exist_ok=True)
    with _LOCAL_LOCK, LOCK_FILE.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if not handle.tell():
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + 40
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise VKAuthError("Другое обновление ключа ВК ещё выполняется.") from None
                    time.sleep(0.25)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise VKAuthError("Другое обновление ключа ВК ещё выполняется.") from None
                    time.sleep(0.25)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _exchange(params: dict[str, str], form: dict[str, str], state: str) -> dict[str, Any]:
    try:
        response = requests.post(TOKEN_URL, params={**params, "state": state},
                                 data=form, timeout=HTTP_TIMEOUT)
        payload = response.json()
    except (requests.RequestException, ValueError):
        raise VKAuthError("Не удалось связаться с сервисом входа ВК.") from None
    if not isinstance(payload, dict) or response.status_code >= 400 or payload.get("error"):
        code = str(payload.get("error") or "") if isinstance(payload, dict) else ""
        code = code if re.fullmatch(r"[a-zA-Z0-9_]{1,60}", code) else ""
        raise VKAuthError("ВК отклонил обновление или вход" + (f" ({code})." if code else "."))
    if not hmac.compare_digest(str(payload.get("state") or ""), state):
        raise VKAuthError("Не совпало состояние авторизации ВК.")
    return payload


def make_record(payload: dict[str, Any], *, client_id: str, device_id: str, redirect_uri: str,
                previous: dict[str, Any] | None = None, now: int | None = None) -> dict[str, Any]:
    previous = previous or {}
    access = str(payload.get("access_token") or "").strip()
    refresh = str(payload.get("refresh_token") or previous.get("refresh_token") or "").strip()
    try:
        lifetime = int(payload.get("expires_in") or 0)
    except (TypeError, ValueError):
        lifetime = 0
    if not access or not refresh or not device_id or lifetime <= 0:
        raise VKAuthError("ВК не выдал полный набор данных для автоматического обновления.")
    return {"access_token": access, "refresh_token": refresh, "device_id": device_id,
            "client_id": client_id, "redirect_uri": redirect_uri,
            "expires_at": (int(time.time()) if now is None else now) + lifetime}


def exchange_code(code: str, device_id: str, verifier: str, client_id: str,
                  redirect_uri: str, state: str) -> dict[str, Any]:
    return _exchange({"grant_type": "authorization_code", "client_id": client_id,
                      "redirect_uri": redirect_uri, "device_id": device_id,
                      "code_verifier": verifier}, {"code": code}, state)


def _refresh(record: dict[str, Any]) -> dict[str, Any]:
    if not all(record.get(key) for key in ("refresh_token", "device_id", "client_id", "redirect_uri")):
        raise VKAuthError("Для обновления ключа ВК нужен повторный вход.")
    state = secrets.token_urlsafe(24)
    payload = _exchange({"grant_type": "refresh_token", "client_id": str(record["client_id"]),
                         "redirect_uri": str(record["redirect_uri"]),
                         "device_id": str(record["device_id"])},
                        {"refresh_token": str(record["refresh_token"])}, state)
    return make_record(payload, client_id=str(record["client_id"]), device_id=str(record["device_id"]),
                       redirect_uri=str(record["redirect_uri"]), previous=record)


def install_record(record: dict[str, Any]) -> None:
    with _credential_lock():
        save_record(record)


def get_vk_inbox_token(*, force_refresh: bool = False, rejected_token: str = "") -> str:
    global _FAILURE
    override = os.getenv("VK_INBOX_USER_TOKEN", "").strip()
    if override:
        if force_refresh:
            raise VKAuthError("Ключ задан через VK_INBOX_USER_TOKEN. Удали устаревшее значение из настроек запуска и выполни вход ВК.")
        return override
    record = _read_record()
    if record is None:
        if force_refresh:
            raise VKAuthError("Старый ключ ВК не поддерживает обновление. Выполни вход заново.")
        try:
            return LEGACY_FILE.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""
        except OSError:
            raise VKAuthError("Не удалось прочитать локальный ключ ВК.") from None
    token = str(record["access_token"])
    if force_refresh and rejected_token and token != rejected_token:
        return token
    if not force_refresh and int(record.get("expires_at") or 0) > time.time() + REFRESH_EARLY:
        return token
    with _credential_lock():
        record = _read_record()
        if record is None:
            raise VKAuthError("Локальные данные входа ВК отсутствуют.")
        token = str(record["access_token"])
        if force_refresh and rejected_token and token != rejected_token:
            return token
        if not force_refresh and int(record.get("expires_at") or 0) > time.time() + REFRESH_EARLY:
            return token
        fingerprint = hashlib.sha256(str(record.get("refresh_token") or "").encode()).hexdigest()
        if _FAILURE and _FAILURE[0] == fingerprint and _FAILURE[1] > time.monotonic():
            raise VKAuthError(_FAILURE[2])
        try:
            updated = _refresh(record)
            save_record(updated)
        except (VKAuthError, OSError) as exc:
            message = str(exc) if isinstance(exc, VKAuthError) else "Не удалось сохранить обновлённый ключ ВК."
            _FAILURE = (fingerprint, time.monotonic() + 300, message)
            raise VKAuthError(message) from None
        _FAILURE = None
        return str(updated["access_token"])


def with_vk_inbox_token(operation: Callable[[str], T]) -> T:
    global _REJECTED
    token = get_vk_inbox_token()
    if not token:
        raise VKAuthError("Не настроен пользовательский ключ ВК.")
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    with _LOCAL_LOCK:
        if _REJECTED and _REJECTED[0] == fingerprint and _REJECTED[1] > time.monotonic():
            raise VKAuthError("Повторная проверка ключа ВК отложена после отказа API.")
    try:
        result = operation(token)
        with _LOCAL_LOCK:
            if _REJECTED and _REJECTED[0] == fingerprint:
                _REJECTED = None
        return result
    except VKAPIError as exc:
        if exc.vk_error_code != 5:
            raise
        rejection = str(exc).replace(token, "[скрыто]")[:240]
    try:
        renewed = get_vk_inbox_token(force_refresh=True, rejected_token=token)
    except VKAuthError as exc:
        raise VKAuthError(f"{exc} Ответ API: {rejection}") from None
    try:
        result = operation(renewed)
        with _LOCAL_LOCK:
            _REJECTED = None
        return result
    except VKAPIError as exc:
        if exc.vk_error_code == 5:
            # VK can reject a newly issued token. Avoid rotating it on every poll.
            with _LOCAL_LOCK:
                _REJECTED = (hashlib.sha256(renewed.encode()).hexdigest(),
                             time.monotonic() + REJECTED_RETRY_SECONDS)
            raise VKAuthError("ВК отклонил обновлённый ключ. Выполни вход администратора заново.") from None
        raise


def authorization_url(client_id: str, redirect_uri: str, state: str, verifier: str) -> str:
    import base64
    from urllib.parse import urlencode

    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return AUTHORIZE_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri,
        "response_type": "code", "scope": "wall", "state": state,
        "code_challenge": challenge, "code_challenge_method": "s256", "sdk_type": "vkid",
    })


def parse_callback(url: str, expected_state: str, redirect_uri: str = DEFAULT_REDIRECT) -> tuple[str, str]:
    from urllib.parse import parse_qs, urlparse

    parsed = urlparse(url.strip())
    expected = urlparse(redirect_uri)
    if (parsed.scheme, parsed.netloc, parsed.path) != (expected.scheme, expected.netloc, expected.path):
        raise VKAuthError("Адрес возврата не совпадает с адресом подключения.")
    values = parse_qs(parsed.query)
    values.update(parse_qs(parsed.fragment))
    if values.get("error"):
        raise VKAuthError("ВК отклонил вход. Проверь доступ приложения к запрошенным правам.")
    if not hmac.compare_digest((values.get("state") or [""])[0], expected_state):
        raise VKAuthError("Не совпало состояние входа. Начни авторизацию заново.")
    code = (values.get("code") or [""])[0]
    device = (values.get("device_id") or [""])[0]
    if not code or not device:
        raise VKAuthError("В адресе возврата отсутствует код или device_id.")
    return code, device


def validate_suggestions(access_token: str, group_names: list[str]) -> None:
    """Read-only check before replacing credentials. Never submit or delete posts."""
    def call(method: str, **params: Any) -> Any:
        try:
            response = requests.post(f"{API_URL}/{method}",
                                     data={"access_token": access_token, "v": API_VERSION, **params},
                                     timeout=HTTP_TIMEOUT)
            payload = response.json()
        except (requests.RequestException, ValueError):
            raise VKAuthError("Не удалось проверить доступ к предложкам ВК.") from None
        if not isinstance(payload, dict) or response.status_code >= 400 or payload.get("error"):
            error = payload.get("error") if isinstance(payload, dict) else None
            code = error.get("error_code") if isinstance(error, dict) else None
            hints = {5: "ключ недействителен или истёк", 15: "нет доступа к сообществу или методу",
                     27: "ключ сообщества не подходит", 1051: "тип ключа не поддерживается"}
            detail = f" (код {code}: {hints.get(code, 'отказ API')})" if isinstance(code, int) else ""
            message = str(error.get("error_msg") or "").replace(access_token, "[скрыто]")[:180] if isinstance(error, dict) else ""
            suffix = f" Ответ API: {message}" if message else ""
            raise VKAccessCheckError(f"ВК не разрешил проверку {method}{detail}.{suffix}",
                                     code if isinstance(code, int) else None)
        if "response" not in payload:
            raise VKAuthError("Неожиданный ответ ВК при проверке предложек.")
        return payload["response"]

    result = call("groups.getById", group_ids=",".join(group_names), fields="screen_name")
    groups = result.get("groups", []) if isinstance(result, dict) else result
    ids = {str(group.get("screen_name") or "").casefold(): int(group["id"])
           for group in groups if isinstance(group, dict) and group.get("id")}
    for name in group_names:
        group_id = ids.get(name.casefold())
        if not group_id:
            raise VKAuthError(f"Не найдено сообщество {name}.")
        try:
            call("wall.get", owner_id=-group_id, filter="suggests", count=1)
        except VKAuthError as exc:
            raise VKAuthError(f"{name}: {exc}") from None
