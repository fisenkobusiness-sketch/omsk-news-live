"""Configuration for the independent maintenance Telegram bot."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / ".secrets"


def read_setting(filename: str, env_name: str) -> str:
    value = os.getenv(env_name, "").strip()
    path = SECRETS / filename
    return value or (path.read_text(encoding="utf-8-sig").strip() if path.exists() else "")


@dataclass(frozen=True)
class MaintenanceConfig:
    token: str = field(repr=False)
    chat_id: str
    owner_id: str
    admin_ids: frozenset[str]


def parse_admin_ids(value: str, owner_id: str) -> frozenset[str]:
    """Accept comma-, space- or newline-separated Telegram user IDs."""
    cleaned = "\n".join(line.split("#", 1)[0] for line in value.splitlines())
    entries = [part for part in re.split(r"[,;\s]+", cleaned.strip()) if part]
    if any(not part.isascii() or not part.isdigit() or int(part) <= 0 for part in entries):
        raise ValueError("ID администраторов должны быть положительными числами.")
    return frozenset({owner_id, *(str(int(part)) for part in entries)})


def load_maintenance_config() -> MaintenanceConfig | None:
    token = read_setting("maintenance_telegram_bot_token.txt", "MAINTENANCE_TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    news_token = read_setting("telegram_bot_token.txt", "TELEGRAM_BOT_TOKEN")
    if news_token and token == news_token:
        raise ValueError("Для бота проверок нужен отдельный токен BotFather.")
    chat = read_setting("maintenance_telegram_chat_id.txt", "MAINTENANCE_TELEGRAM_CHAT_ID")
    if not chat:
        chat = read_setting("telegram_chat_id.txt", "TELEGRAM_CHAT_ID")
    owner = read_setting("maintenance_telegram_owner_id.txt", "MAINTENANCE_TELEGRAM_OWNER_ID")
    if not owner and chat.isdigit():
        owner = chat
    try:
        chat_number, owner_number = int(chat), int(owner)
    except ValueError:
        raise ValueError("Укажи ID чата и владельца бота проверок в .secrets.") from None
    if chat_number == 0 or owner_number <= 0:
        raise ValueError("ID чата должен быть ненулевым, ID владельца — положительным.")
    owner_id = str(owner_number)
    admin_ids = parse_admin_ids(
        read_setting("maintenance_telegram_admin_ids.txt", "MAINTENANCE_TELEGRAM_ADMIN_IDS"),
        owner_id,
    )
    return MaintenanceConfig(token=token, chat_id=str(chat_number), owner_id=owner_id, admin_ids=admin_ids)
