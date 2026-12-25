"""Daily aggregate VK community statistics. Missing API fields remain unknown."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

OMSK_TZ = timezone(timedelta(hours=6))
FIELDS = (
    "reach_total", "reach_subscribers", "reach_non_subscribers", "visitors", "views",
    "likes", "comments", "reposts", "subscribed", "unsubscribed", "hidden",
)


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def normalize_period(period: Any) -> dict[str, Any] | None:
    if not isinstance(period, dict):
        return None
    start, end = _count(period.get("period_from")), _count(period.get("period_to"))
    if start is None or end is None or end < start:
        return None
    reach = period.get("reach") if isinstance(period.get("reach"), dict) else {}
    activity = period.get("activity") if isinstance(period.get("activity"), dict) else {}
    visitors = period.get("visitors") if isinstance(period.get("visitors"), dict) else {}
    total, subscribers = _count(reach.get("reach")), _count(reach.get("reach_subscribers"))
    non_subscribers = (total - subscribers if total is not None and subscribers is not None
                       and total >= subscribers else None)
    return {
        "period_from": start, "period_to": end,
        "reach_total": total, "reach_subscribers": subscribers,
        "reach_non_subscribers": non_subscribers,
        "visitors": _count(visitors.get("visitors")), "views": _count(visitors.get("views")),
        "likes": _count(activity.get("likes")), "comments": _count(activity.get("comments")),
        "reposts": _count(activity.get("copies")), "subscribed": _count(activity.get("subscribed")),
        "unsubscribed": _count(activity.get("unsubscribed")), "hidden": _count(activity.get("hidden")),
    }


def save_periods(db_path: Path, group_id: int, name: str, periods: list[Any], collected_at: int) -> int:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=30)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS vk_community_daily (
            group_id INTEGER NOT NULL, group_name TEXT NOT NULL,
            period_from INTEGER NOT NULL, period_to INTEGER NOT NULL, collected_at INTEGER NOT NULL,
            reach_total INTEGER, reach_subscribers INTEGER, reach_non_subscribers INTEGER,
            visitors INTEGER, views INTEGER, likes INTEGER, comments INTEGER, reposts INTEGER,
            subscribed INTEGER, unsubscribed INTEGER, hidden INTEGER, raw_json TEXT NOT NULL,
            PRIMARY KEY (group_id, period_from)
        )""")
        columns = ("group_id", "group_name", "period_from", "period_to", "collected_at", *FIELDS, "raw_json")
        sql = (f"INSERT OR REPLACE INTO vk_community_daily ({','.join(columns)}) "
               f"VALUES ({','.join('?' for _ in columns)})")
        saved = 0
        for raw in periods:
            row = normalize_period(raw)
            if row is None:
                continue
            db.execute(sql, (group_id, name, row["period_from"], row["period_to"], collected_at,
                             *(row[field] for field in FIELDS), json.dumps(raw, ensure_ascii=False)))
            saved += 1
        return saved


def collect_community_stats(token: str, audiences: dict[str, dict[str, Any]], db_path: Path,
                            vk_call: Callable[..., Any], log: Callable[[str], None],
                            now: int | None = None) -> None:
    """Refresh recent daily periods; repeated polls update the same rows."""
    stamp = int(time.time()) if now is None else now
    start = datetime.fromtimestamp(stamp, OMSK_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    for audience in audiences.values():
        group_id, name = int(audience["group_id"]), str(audience["name"])
        try:
            periods = vk_call(token, "stats.get", group_id=group_id, interval="day", extended=1,
                              timestamp_from=int((start - timedelta(days=7)).timestamp()),
                              timestamp_to=stamp)
            if not isinstance(periods, list):
                raise ValueError("ожидался список периодов")
            saved = save_periods(db_path, group_id, name, periods, stamp)
            log(f"Статистика сообщества {name}: обновлено дневных периодов {saved}.")
        except (RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
            log(f"Статистика сообщества {name} недоступна: {str(exc).replace(token, '[скрыт]')}.")


def resolve_communities(configured: dict[str, dict[str, str]], known: dict[str, dict[str, Any]],
                        token: str, vk_call: Callable[..., Any], log: Callable[[str], None]
                        ) -> dict[str, dict[str, Any]]:
    """Resolve the other configured editorial communities without including monitored sources."""
    result = {key: dict(value) for key, value in known.items()}
    known_ids = {int(v["group_id"]) for v in result.values()}
    missing = configured
    if not missing:
        return result
    try:
        response = vk_call(token, "groups.getById",
                           group_ids=",".join(v["screen_name"] for v in missing.values()))
        groups = response.get("groups", []) if isinstance(response, dict) else response
        if not isinstance(groups, list):
            raise ValueError("ожидался список сообществ")
        for group in groups:
            if not isinstance(group, dict):
                continue
            screen = str(group.get("screen_name") or "").casefold()
            match = next((v for v in missing.values() if v["screen_name"].casefold() == screen), None)
            group_id = _count(group.get("id"))
            if match and group_id and group_id not in known_ids:
                result[screen] = {"name": match["label"], "group_id": group_id}
                known_ids.add(group_id)
    except (RuntimeError, ValueError, OSError) as exc:
        log(f"Не удалось определить ID дополнительных сообществ VK: {str(exc).replace(token, '[скрыт]')}.")
    return result
