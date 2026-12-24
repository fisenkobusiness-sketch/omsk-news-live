"""Configuration for the independent maintenance Telegram bot."""
from __future__ import annotations

import os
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
    return MaintenanceConfig(token=token, chat_id=str(chat_number), owner_id=str(owner_number))
