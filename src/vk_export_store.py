"""Local, append-only archive of VK CSV exports. Never treats totals as timed samples."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def _key(value: str) -> str:
    return re.sub(r"[^a-zа-я0-9]+", " ", value.casefold().replace("ё", "е")).strip()


def read_csv(data: bytes) -> list[dict[str, str]]:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            pass
    else:
        raise ValueError("Не удалось определить кодировку CSV")
    # VK occasionally puts a bare carriage return inside an unquoted
    # description. Keep real CRLF row endings and replace only those stray CRs.
    if "\n" in text:
        text = re.sub(r"\r(?!\n)", " ", text)
    else:
        text = text.replace("\r", "\n")
    header = next((line for line in text.split("\n", 20)[:20]
                   if any(delimiter in line for delimiter in ",;\t")
                   and re.search(r"дата|публикац|пост|охват|date|post|reach|просмотр", line, re.I)), None)
    if header is None:
        raise ValueError("Не найдена строка заголовков статистики VK")
    try:
        dialect = csv.Sniffer().sniff(header, delimiters=",;\t")
    except csv.Error:
        raise ValueError("Не удалось определить разделитель CSV") from None
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=dialect.delimiter,
                           quotechar='"', doublequote=True))
    for index, row in enumerate(rows[:20]):
        keys = [_key(cell) for cell in row]
        if len(keys) >= 2 and any(
            word in key for key in keys
            for word in ("дата", "публикац", "пост", "охват", "date", "post", "reach", "просмотр")
        ):
            if not all(keys) or len(set(keys)) != len(keys):
                raise ValueError("Пустые или повторяющиеся заголовки CSV")
            return [dict(zip(row, (cells + [""] * len(row))[:len(row)]))
                    for cells in rows[index + 1:] if any(cell.strip() for cell in cells)]
    raise ValueError("Не найдена строка заголовков статистики VK")


def post_id(row: dict[str, str], group_id: int) -> int | None:
    for name, value in row.items():
        key = _key(name)
        if key in {"id", "id поста", "id публикации", "ид публикации", "post id", "post_id"}:
            if value.strip().isdigit():
                return int(value.strip())
        match = re.search(r"wall-(\d+)_(\d+)", value)
        if match and int(match.group(1)) == group_id:
            return int(match.group(2))
    return None


METRIC_NAMES = {
    "reach_total": {"охват", "полный охват", "общий охват", "total reach"},
    "reach_subscribers": {"охват подписчиков", "subscriber reach"},
    "reach_non_subscribers": {"охват неподписчиков", "охват не подписчиков", "non subscriber reach"},
    "views": {"просмотры", "просмотрено", "views"},
    "likes": {"лайки", "likes"},
    "comments": {"комментарии", "comments"},
    "reposts": {"репосты", "поделились", "reposts"},
    "bookmarks": {"закладки", "добавили в закладки", "bookmarks"},
    "reach_viral": {"виральный охват", "viral reach"},
    "subscribed": {"подписались", "подписки"},
    "unsubscribed": {"отписались", "отписки"},
}


def metrics(row: dict[str, str]) -> dict[str, int | None]:
    result = dict.fromkeys(METRIC_NAMES)
    pairs = list(row.items())
    # VK also exports daily statistics as criterion/value pairs.
    normalized = {_key(k): v for k, v in row.items()}
    if "критерий" in normalized and "значение" in normalized:
        pairs.append((normalized["критерий"], normalized["значение"]))
    for label, value in pairs:
        if not isinstance(value, str) or not isinstance(label, str):
            continue
        key = _key(label)
        digits = re.sub(r"[\s\u00a0\u202f]", "", value)
        if not re.fullmatch(r"-?\d+", digits):
            continue
        for field, names in METRIC_NAMES.items():
            if key in names:
                result[field] = int(digits)
                break
    total, subscribers = result["reach_total"], result["reach_subscribers"]
    if result["reach_non_subscribers"] is None and total is not None and subscribers is not None and total >= subscribers:
        result["reach_non_subscribers"] = total - subscribers
    return result


def import_csv(path: Path, db_path: Path, group_id: int, kind: str) -> tuple[bool, int]:
    if group_id <= 0 or kind not in {"posts", "common"}:
        raise ValueError("Некорректная группа или тип выгрузки")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    rows = read_csv(data)
    if not rows:
        raise ValueError("Выгрузка не содержит строк данных")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=30)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS vk_export_files (
            id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL, kind TEXT NOT NULL,
            sha256 TEXT NOT NULL, imported_at INTEGER NOT NULL, filename TEXT NOT NULL,
            UNIQUE(group_id, kind, sha256))""")
        db.execute("""CREATE TABLE IF NOT EXISTS vk_export_rows (
            file_id INTEGER NOT NULL, row_number INTEGER NOT NULL, post_id INTEGER,
            raw_json TEXT NOT NULL, metrics_json TEXT NOT NULL, PRIMARY KEY(file_id, row_number))""")
        cursor = db.execute("""INSERT OR IGNORE INTO vk_export_files
            (group_id,kind,sha256,imported_at,filename) VALUES(?,?,?,?,?)""",
            (group_id, kind, digest, int(time.time()), path.name))
        if not cursor.rowcount:
            return False, len(rows)
        file_id = cursor.lastrowid
        db.executemany("INSERT INTO vk_export_rows VALUES(?,?,?,?,?)", [
            (file_id, i, post_id(row, group_id) if kind == "posts" else None,
             json.dumps(row, ensure_ascii=False), json.dumps(metrics(row), ensure_ascii=False))
            for i, row in enumerate(rows, 1)
        ])
    return True, len(rows)
