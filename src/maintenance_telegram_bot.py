"""Independent Telegram bot for community cleanup and promotion audits."""
from __future__ import annotations

import json
import threading
import time
from typing import Any

from maintenance_config import ROOT, load_maintenance_config
from member_cleanup import handle_member_cleanup_callback, member_cleanup_menu, restore_quick_waits
from promo_audit import (
    bind_batch_message, handle_promo_callback, parse_direct_command,
    parse_selection_callback, promo_selection_menu, release_batch, run_promo_audit,
)
from telegram_bot_api import (
    POLL_TIMEOUT, answer_callback_query, send_message, telegram_call, truncate_telegram_text,
)

OFFSET_FILE = ROOT / "runtime" / "maintenance_telegram_offset.txt"
_PROMO_AUDIT_LOCK = threading.Lock()

BOT_COMMANDS = (
    ("start", "Открыть главное меню"),
    ("clean", "Проверить участников"),
    ("gift", "Найти розыгрыши"),
    ("ad", "Найти рекламу и устаревшие анонсы"),
)
MENU_ACTIONS = {
    "clean": "🧹 Чистка участников",
    "gift": "🎁 Розыгрыши",
    "ad": "📢 Реклама и анонсы",
}


def main_menu() -> dict[str, Any]:
    return {
        "text": (
            "👻 Чистилище Жести\n\n"
            "Выбери нужную проверку или введи команду\n"
            "/clean — чистка участников\n"
            "/gift — поиск розыгрышей\n"
            "/ad — поиск рекламы и устаревших анонсов\n\n"
            "Удаление выполняется только после нажатия кнопки."
        ),
        "reply_markup": {"inline_keyboard": [
            [{"text": label, "callback_data": f"maint:cmd:{command}"}]
            for command, label in MENU_ACTIONS.items()
        ]},
    }


def register_command_menu(token: str) -> bool:
    """Register Telegram's native command menu; retry safely after transient errors."""
    try:
        telegram_call("setMyCommands", token, data={
            "commands": json.dumps(
                [{"command": name, "description": description} for name, description in BOT_COMMANDS],
                ensure_ascii=False,
            ),
        })
        telegram_call("setChatMenuButton", token, data={
            "menu_button": json.dumps({"type": "commands"}),
        })
    except Exception as exc:
        print(f"[Бот проверок] Не удалось обновить меню: {str(exc).replace(token, '[token скрыт]')}", flush=True)
        return False
    return True


def send_menu(token: str, chat_id: str, menu: dict[str, Any]) -> None:
    telegram_call("sendMessage", token, data={
        "chat_id": chat_id, "text": menu["text"],
        "reply_markup": json.dumps(menu["reply_markup"], ensure_ascii=False),
        "disable_web_page_preview": "true",
    })


def send_promo_audit_results(
    token: str,
    chat_id: str,
    category: str,
    platform: str,
    group_key: str,
) -> None:
    category_label = "розыгрыши" if category == "gift" else "рекламу"
    send_message(
        token,
        chat_id,
        f"🔎 Проверяю только {platform} · {group_key} на {category_label}. Удаление — только по кнопке.",
    )
    try:
        audit = run_promo_audit(category, platform=platform, group_key=group_key)
    except Exception as exc:
        send_message(token, chat_id, f"Проверка не завершилась: {str(exc)[:500]}")
        return
    sent_count = 0
    for batch in audit.get("batches", []):
        try:
            result = telegram_call(
                "sendMessage",
                token,
                data={
                    "chat_id": chat_id,
                    "text": batch["text"],
                    "reply_markup": json.dumps(batch["reply_markup"], ensure_ascii=False),
                    "disable_web_page_preview": "true",
                },
            )
            sent = result.get("result") or {}
            bind_batch_message(batch["batch_id"], chat_id, int(sent["message_id"]))
            sent_count += len(batch.get("keys", []))
        except Exception as exc:
            release_batch(batch["batch_id"])
            send_message(token, chat_id, f"Не удалось отправить часть списка: {str(exc)[:250]}")
    if not sent_count:
        pending_count = int(audit.get("pending_count") or 0)
        deferred_count = int(audit.get("deferred_count") or 0)
        if audit.get("batches"):
            reply_text = "Список не удалось доставить. Повтори команду, чтобы отправить его снова."
        elif audit.get("errors"):
            reply_text = "Проверка завершилась не полностью. Кандидатов пока нельзя считать отсутствующими; смотри ошибку ниже."
        elif pending_count:
            reply_text = f"Новых сообщений нет. В очереди уже есть {pending_count}; предыдущая карточка должна быть выше."
        elif deferred_count:
            reply_text = f"Новых кандидатов нет. {deferred_count} публикаций отложены на 3 дня."
        else:
            reply_text = f"Кандидатов на {category_label} в выбранной группе не найдено."
        send_message(token, chat_id, reply_text)
    errors = audit.get("errors") or []
    if errors:
        error_text = "Не удалось проверить источник:\n" + "\n".join(f"• {item}" for item in errors)
        send_message(token, chat_id, truncate_telegram_text(error_text, 3500))



def start_promo_audit_results(
    token: str,
    chat_id: str,
    category: str,
    platform: str,
    group_key: str,
) -> bool:
    """Run one promo scan in the background so Telegram updates keep polling."""
    if not _PROMO_AUDIT_LOCK.acquire(blocking=False):
        send_message(token, chat_id, "Проверка уже выполняется. Дождись её результата.")
        return False

    def worker() -> None:
        try:
            send_promo_audit_results(token, chat_id, category, platform, group_key)
        except Exception as exc:
            print(f"[Telegram bot] Ошибка фоновой проверки публикаций: {exc}", flush=True)
            try:
                send_message(token, chat_id, f"Проверка не завершилась: {str(exc)[:500]}")
            except Exception as send_exc:
                print(f"[Telegram bot] Не удалось сообщить об ошибке проверки: {send_exc}", flush=True)
        finally:
            _PROMO_AUDIT_LOCK.release()

    try:
        threading.Thread(target=worker, name="promo-audit", daemon=True).start()
    except Exception:
        _PROMO_AUDIT_LOCK.release()
        raise
    return True


def handle_promo_selection_callback(
    update: dict[str, Any],
    token: str,
    allowed_chat_ids: set[str],
    owner_user_id: str,
) -> bool:
    callback = update.get("callback_query") or {}
    data = str(callback.get("data") or "")
    if not data.startswith("pa:s:"):
        return False
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    if chat_id not in allowed_chat_ids:
        return True
    sender = callback.get("from") or {}
    callback_id = callback.get("id")
    if str(sender.get("id") or "") != str(owner_user_id):
        answer_callback_query(
            token, callback_id, "Эту команду может запускать владелец.", show_alert=True
        )
        return True
    selection = parse_selection_callback(data)
    if not selection:
        answer_callback_query(
            token, callback_id, "Не удалось определить сообщество.", show_alert=True
        )
        return True

    # Acknowledge first. The previous scan may have left this callback waiting
    # in Telegram's update queue; a stale acknowledgement must not block work.
    answer_callback_query(token, callback_id, "Начинаю проверку выбранной группы.")
    category, platform, group_key = selection
    start_promo_audit_results(token, chat_id, category, platform, group_key)
    return True


def show_command(token: str, chat_id: str, command: str) -> None:
    if command == "/start":
        send_menu(token, chat_id, main_menu())
        return
    if command == "/clean":
        menu = member_cleanup_menu()
    elif command in {"/gift", "/ad"}:
        menu = promo_selection_menu("gift" if command == "/gift" else "ad")
    else:
        selection = parse_direct_command(command)
        if selection:
            category, platform, group_key = selection
            start_promo_audit_results(token, chat_id, category, platform, group_key)
        elif command.startswith(("/gift_", "/ad_")):
            send_message(token, chat_id, "Не распознал группу. Выбери её через /gift или /ad.")
        return
    send_menu(token, chat_id, menu)


def allowed_chat(chat: dict[str, Any], sender_id: str, configured_chat_id: str) -> bool:
    incoming = str(chat.get("id") or "")
    return incoming == configured_chat_id or (
        chat.get("type") == "private" and incoming == sender_id
    )


def handle_update(
    update: dict[str, Any], token: str, chat_id: str, owner_id: str,
    admin_ids: frozenset[str] | None = None,
) -> None:
    permitted = admin_ids if admin_ids is not None else frozenset({owner_id})
    callback = update.get("callback_query") or {}
    if callback:
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        incoming = str(chat.get("id") or "")
        sender = str((callback.get("from") or {}).get("id") or "")
        if sender not in permitted or not allowed_chat(chat, sender, chat_id):
            answer_callback_query(token, callback.get("id"), "Нет доступа к проверкам.", show_alert=True)
            return
        data = str(callback.get("data") or "")
        if data.startswith("maint:cmd:"):
            command = data.removeprefix("maint:cmd:")
            if command in MENU_ACTIONS:
                answer_callback_query(token, callback.get("id"), "Открываю проверку.")
                show_command(token, incoming, "/" + command)
            else:
                answer_callback_query(token, callback.get("id"), "Кнопка устарела.")
            return
        allowed = {incoming}
        # The lower-level handlers also verify the acting user's ID.
        if handle_member_cleanup_callback(update, token, allowed, sender):
            return
        if handle_promo_selection_callback(update, token, allowed, sender):
            return
        if handle_promo_callback(update, token, allowed, sender):
            return
        answer_callback_query(token, callback.get("id"), "Кнопка устарела.")
        return

    message = update.get("message") or {}
    chat = message.get("chat") or {}
    incoming = str(chat.get("id") or "")
    sender = str((message.get("from") or {}).get("id") or "")
    text = str(message.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
    if sender == owner_id and chat.get("type") in {"group", "supergroup"} and incoming != chat_id and command == "/start":
        send_message(
            token, incoming,
            f"ID этой группы: {incoming}\nДля подключения укажи его в maintenance_telegram_chat_id.txt и перезапусти комбайн.",
        )
        return
    if sender not in permitted or not allowed_chat(chat, sender, chat_id):
        # A new administrator can obtain their own ID for the owner to add.
        if chat.get("type") == "private" and incoming == sender and sender and command == "/start":
            send_message(token, incoming, f"Ваш Telegram ID: {sender}\nПопросите владельца добавить его в список доступа.")
        return
    show_command(token, incoming, command)


def load_offset() -> int | None:
    try:
        return int(OFFSET_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def save_offset(offset: int) -> None:
    OFFSET_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = OFFSET_FILE.with_suffix(".tmp")
    temporary.write_text(str(offset), encoding="utf-8")
    temporary.replace(OFFSET_FILE)


def main() -> int:
    try:
        config = load_maintenance_config()
    except (OSError, ValueError) as exc:
        print(f"Бот проверок не запущен: {exc}", flush=True)
        return 1
    if config is None:
        print("Бот проверок не настроен: нужен maintenance_telegram_bot_token.txt.", flush=True)
        return 1
    offset = load_offset()
    restore_quick_waits(config.token, set(config.admin_ids) | {config.chat_id, config.owner_id})
    menu_registered = False
    next_menu_attempt = 0.0
    print("Telegram-бот проверок запущен.", flush=True)
    while True:
        try:
            if not menu_registered and time.monotonic() >= next_menu_attempt:
                menu_registered = register_command_menu(config.token)
                next_menu_attempt = time.monotonic() + 300
            params = {"timeout": POLL_TIMEOUT, "allowed_updates": json.dumps(["message", "callback_query"])}
            if offset is not None:
                params["offset"] = offset
            updates = telegram_call("getUpdates", config.token, params=params).get("result", [])
            for update in updates:
                handle_update(update, config.token, config.chat_id, config.owner_id, config.admin_ids)
                offset = int(update["update_id"]) + 1
                save_offset(offset)
        except KeyboardInterrupt:
            print("Бот проверок остановлен.", flush=True)
            return 0
        except Exception as exc:
            print(f"[Бот проверок] Ошибка цикла: {str(exc).replace(config.token, '[token скрыт]')}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
