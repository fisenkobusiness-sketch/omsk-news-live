"""Resumable, read-only Telegram participant discovery for configured channels."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "runtime" / "deep_members"
DB_FILE = DATA_DIR / "discovery.sqlite3"
SEARCH_CHARS = "абвгдеёжзийклмнопрстуфхцчшщъыьэюяabcdefghijklmnopqrstuvwxyz0123456789_"
RESULT_LIMIT = 200
MAX_DEPTH = 7
MAX_QUERIES = 10000
REQUEST_GAP = 1.5
REQUESTS_PER_SESSION = 10


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_FILE, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            group_key TEXT PRIMARY KEY, status TEXT NOT NULL,
            next_allowed INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL, member_total INTEGER,
            page_offset INTEGER NOT NULL DEFAULT 0, page_state TEXT NOT NULL DEFAULT 'new'
        );
        CREATE TABLE IF NOT EXISTS queries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, group_key TEXT NOT NULL,
            query TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', priority INTEGER NOT NULL DEFAULT 1,
            UNIQUE(group_key, query)
        );
        CREATE INDEX IF NOT EXISTS query_queue ON queries(group_key, state, id);
        CREATE TABLE IF NOT EXISTS page_seen (
            group_key TEXT NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(group_key, user_id)
        );
        CREATE TABLE IF NOT EXISTS profiles (
            group_key TEXT NOT NULL, user_id INTEGER NOT NULL,
            display_name TEXT NOT NULL, username TEXT NOT NULL, access_hash TEXT,
            reason_code TEXT, reason TEXT, updated_at INTEGER NOT NULL, photo_visible INTEGER,
            PRIMARY KEY(group_key, user_id)
        );
    """)
    # Migrate existing checkpoints without discarding profiles or pending queries.
    for table, column, definition in (
        ("jobs", "member_total", "INTEGER"),
        ("jobs", "page_offset", "INTEGER NOT NULL DEFAULT 0"),
        ("jobs", "page_state", "TEXT NOT NULL DEFAULT 'new'"),
        ("queries", "priority", "INTEGER NOT NULL DEFAULT 1"),
        ("profiles", "photo_visible", "INTEGER"),
    ):
        if column not in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}:
            try:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                db.commit()
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    db.execute("CREATE INDEX IF NOT EXISTS query_priority ON queries(group_key, state, priority, id)")
    return db


def _enqueue(db: sqlite3.Connection, group_key: str, terms: list[str], priority: int = 1) -> None:
    db.executemany(
        """INSERT INTO queries(group_key, query, priority) VALUES (?, ?, ?)
           ON CONFLICT(group_key, query) DO UPDATE SET
           priority=excluded.priority WHERE excluded.priority < queries.priority""",
        ((group_key, term, priority) for term in terms),
    )


def _ensure_job(db: sqlite3.Connection, group_key: str) -> None:
    if db.execute("SELECT 1 FROM jobs WHERE group_key=?", (group_key,)).fetchone():
        return
    db.execute("INSERT INTO jobs(group_key,status,updated_at) VALUES (?, 'paused', ?)",
               (group_key, int(time.time())))
    _enqueue(db, group_key, [""] + list(SEARCH_CHARS))
    db.commit()


def _status(db: sqlite3.Connection, group_key: str, status: str, next_allowed: int = 0) -> None:
    db.execute("UPDATE jobs SET status=?, next_allowed=?, updated_at=? WHERE group_key=?",
               (status, next_allowed, int(time.time()), group_key))
    db.commit()


def _stats(db: sqlite3.Connection, group_key: str) -> dict[str, Any]:
    job = db.execute("SELECT status,next_allowed,member_total,page_offset,page_state FROM jobs WHERE group_key=?", (group_key,)).fetchone()
    counts = dict(db.execute(
        "SELECT state, COUNT(*) FROM queries WHERE group_key=? GROUP BY state", (group_key,)
    ).fetchall())
    profiles = db.execute("SELECT COUNT(*) FROM profiles WHERE group_key=?", (group_key,)).fetchone()[0]
    return {"status": job["status"] if job else "new", "next_allowed": job["next_allowed"] if job else 0,
            "member_total": job["member_total"] if job else None,
            "profiles": profiles, "done": counts.get("done", 0) + counts.get("saturated", 0),
            "pending": counts.get("pending", 0), "saturated": counts.get("saturated", 0),
            "page_offset": job["page_offset"] if job else 0,
            "page_state": job["page_state"] if job else "new"}


def _participant_id(participant: Any) -> int | None:
    value = getattr(participant, "user_id", None)
    if value is None:
        value = getattr(getattr(participant, "peer", None), "user_id", None)
    return int(value) if value is not None else None


def _record_profiles(db: sqlite3.Connection, group_key: str, result: Any,
                     classify: Callable[[Any], Any]) -> list[Any]:
    members = {_participant_id(p) for p in getattr(result, "participants", ())}
    users = [u for u in getattr(result, "users", ()) if getattr(u, "id", None) in members]
    now = int(time.time())
    for user in users:
        user_id = int(user.id)
        name = " ".join(str(v) for v in (getattr(user, "first_name", ""), getattr(user, "last_name", "")) if v)
        username = str(getattr(user, "username", "") or "")
        reason = classify(user)
        access_hash = getattr(user, "access_hash", None)
        photo = getattr(user, "photo", None)
        if photo is not None:
            visible = int(type(photo).__name__ not in {"UserProfilePhotoEmpty", "PhotoEmpty"})
        else:
            visible = None if getattr(user, "min", False) or not hasattr(user, "photo") else 0
        db.execute("""INSERT INTO profiles
            (group_key,user_id,display_name,username,access_hash,reason_code,reason,updated_at,photo_visible)
            VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(group_key,user_id) DO UPDATE SET
            display_name=excluded.display_name, username=excluded.username,
            access_hash=COALESCE(excluded.access_hash,profiles.access_hash),
            reason_code=excluded.reason_code, reason=excluded.reason, updated_at=excluded.updated_at,
            photo_visible=COALESCE(excluded.photo_visible,profiles.photo_visible)""",
            (group_key, user_id, name or str(user_id), username,
             str(access_hash) if access_hash is not None else None,
             reason[0] if reason else None, reason[1] if reason else None, now, visible))
    return users

def _record_result(db: sqlite3.Connection, group_key: str, query_id: int, query: str,
                   result: Any, classify: Callable[[Any], Any]) -> None:
    users = _record_profiles(db, group_key, result, classify)
    saturated = len(getattr(result, "participants", ())) >= RESULT_LIMIT
    if saturated and len(query) < MAX_DEPTH:
        # Seed the next level with the common alphabet and observed Unicode continuations.
        extra = set()
        for user in users:
            for field in ("first_name", "last_name", "username"):
                value = str(getattr(user, field, "") or "").casefold()
                if value.startswith(query) and len(value) > len(query):
                    char = value[len(query)]
                    if char.isalnum() or char == "_":
                        extra.add(char)
        if query:
            # Try continuations already seen in the result first. Keep the
            # complete alphabet queued so prioritization does not drop work.
            _enqueue(db, group_key, [query + char for char in sorted(set(SEARCH_CHARS) | extra)])
            _enqueue(db, group_key, [query + char for char in sorted(extra)], priority=0)
        else:
            _enqueue(db, group_key, sorted(extra), priority=0)
    # A saturated leaf remains visible in the report even at the depth limit.
    state = "saturated" if saturated and len(query) >= MAX_DEPTH else "done"
    db.execute("UPDATE queries SET state=? WHERE id=?", (state, query_id))
    db.commit()


def _record_page(db: sqlite3.Connection, group_key: str, offset: int, result: Any,
                 classify: Callable[[Any], Any]) -> str:
    """Save a visible page and its checkpoint. Stop paging if Telegram repeats it."""
    users = _record_profiles(db, group_key, result, classify)
    before = db.total_changes
    db.executemany("INSERT OR IGNORE INTO page_seen(group_key,user_id) VALUES (?,?)",
                   ((group_key, int(user.id)) for user in users))
    added = db.total_changes - before
    participants = len(getattr(result, "participants", ()) or ())
    total = db.execute("SELECT member_total FROM jobs WHERE group_key=?", (group_key,)).fetchone()[0]
    seen = db.execute("SELECT COUNT(*) FROM page_seen WHERE group_key=?", (group_key,)).fetchone()[0]
    if total is not None and ((total > 0 and seen >= total) or (total == 0 and not participants)):
        state = "complete"
    elif not participants or not added:
        state = "partial"
    else:
        state = "active"
    db.execute("UPDATE jobs SET page_offset=?, page_state=? WHERE group_key=?",
               (offset + participants, state, group_key))
    db.commit()
    return state


def _next_work(db: sqlite3.Connection, group_key: str) -> tuple[str, Any]:
    job = db.execute("SELECT page_offset,page_state FROM jobs WHERE group_key=?", (group_key,)).fetchone()
    if job["page_state"] in {"new", "active"}:
        return "page", int(job["page_offset"])
    if job["page_state"] == "complete":
        return "done", None
    row = db.execute("""SELECT id,query FROM queries WHERE group_key=? AND state='pending'
                        ORDER BY priority,id LIMIT 1""", (group_key,)).fetchone()
    return ("query", row) if row is not None else ("done", None)


def _disable_paging(db: sqlite3.Connection, group_key: str) -> None:
    db.execute("UPDATE jobs SET page_state='partial' WHERE group_key=?", (group_key,))
    db.commit()


def _paging_unavailable(exc: Exception) -> bool:
    # Permission errors and FloodWait must stop the scan. These errors only
    # indicate that this particular pagination request cannot be used.
    return type(exc).__name__ in {"OffsetInvalidError", "FilterInvalidError", "LimitInvalidError"}


def export_path(group_key: str) -> Path:
    filename = hashlib.sha256(group_key.encode("utf-8")).hexdigest()[:16] + ".json"
    return DATA_DIR / filename


def _export_json(db: sqlite3.Connection, group_key: str) -> Path:
    # Do not export access hashes or Telegram session credentials.
    path = export_path(group_key)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as out:
        out.write("[\n")
        first = True
        for row in db.execute("""SELECT user_id,display_name,username,reason_code,reason,updated_at
                                 FROM profiles WHERE group_key=? ORDER BY user_id""", (group_key,)):
            if not first:
                out.write(",\n")
            json.dump(dict(row), out, ensure_ascii=False)
            first = False
        out.write("\n]\n")
    temporary.replace(path)
    return path


def get_candidates(group_key: str, group_name: str, *,
                   include_photo_probes: bool = False) -> list[dict[str, Any]]:
    """Include ordinary names in deep evidence review only when requested."""
    with closing(_connect()) as db:
        condition = "(reason_code IS NOT NULL OR photo_visible IS NOT 0)" if include_photo_probes else "reason_code IS NOT NULL"
        return [{
            "platform": "Telegram", "group_key": group_key, "group_name": group_name,
            "user_id": row["user_id"], "display_name": row["display_name"],
            "profile_url": ("https://t.me/" + row["username"]) if row["username"]
                           else ("tg://user?id=" + str(row["user_id"])),
            "access_hash": int(row["access_hash"]) if row["access_hash"] is not None else None,
            "photo_visible": bool(row["photo_visible"]) if row["photo_visible"] is not None else None,
            "reason_code": row["reason_code"] or "profile_probe",
            "reason": row["reason"] or "Проверка доступных признаков профиля.",
        } for row in db.execute(f"""SELECT * FROM profiles WHERE group_key=? AND {condition}
                                  ORDER BY CASE reason_code WHEN 'deleted' THEN 0 ELSE 1 END, user_id""", (group_key,))]


def review_name_rows(group_key: str) -> list[tuple[int, str]]:
    """Read only the fields needed for the live candidate counter."""
    with closing(_connect()) as db:
        return [(row[0], row[1]) for row in db.execute(
            """SELECT user_id,display_name FROM profiles WHERE group_key=?
               AND photo_visible IS NOT 0
               AND (reason_code IS NULL OR reason_code IN ('nickname_review','suspicious','profile_probe'))""",
            (group_key,))]

def scan_stats(group_key: str) -> dict[str, Any]:
    with closing(_connect()) as db:
        return _stats(db, group_key)


def reset_scan(group_key: str, *, clear_evidence: bool = False) -> None:
    with closing(_connect()) as db:
        if clear_evidence:
            from profile_evidence import invalidate_evidence
            ids = [row[0] for row in db.execute("SELECT user_id FROM profiles WHERE group_key=?", (group_key,))]
            invalidate_evidence(ids)
        for table in ("queries", "profiles", "page_seen", "jobs"):
            db.execute("DELETE FROM " + table + " WHERE group_key=?", (group_key,))
        db.commit()
        export_path(group_key).unlink(missing_ok=True)


def _refresh_member_total(db: sqlite3.Connection, group_key: str, client: Any, entity: Any,
                          functions: Any) -> None:
    """Cache an available Telegram count, falling back to the channel entity."""
    total = getattr(entity, "participants_count", None)
    try:
        result = client(functions.channels.GetFullChannelRequest(channel=entity))
        full_total = getattr(result.full_chat, "participants_count", None)
        if isinstance(full_total, int) and full_total >= 0:
            total = full_total
        elif total is None:
            for channel in getattr(result, "chats", ()) or ():
                if getattr(channel, "id", None) == getattr(entity, "id", None):
                    total = getattr(channel, "participants_count", None)
                    break
    except Exception as exc:
        # A FloodWait must stop the scan rather than trigger more requests.
        if type(exc).__name__ == "FloodWaitError":
            raise
        print(f"[Deep scan] Счётчик полного канала недоступен: {type(exc).__name__}", flush=True)
    if isinstance(total, int) and total >= 0:
        db.execute("UPDATE jobs SET member_total=? WHERE group_key=?", (total, group_key))
        db.commit()

def run_scan(group_key: str, stop: Any, classify: Callable[[Any], Any],
             client_factory: Callable[[], Any], session_lock: Callable[[], Any],
             progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    from telethon import functions, types

    with closing(_connect()) as db:
        _ensure_job(db, group_key)
        stats = _stats(db, group_key)
        if stats["next_allowed"] > int(time.time()):
            return stats
        _status(db, group_key, "running")
        requests_this_run = 0
        total_refreshed = False
        last_notify: float | None = None

        def notify_progress(force: bool = False) -> None:
            nonlocal last_notify
            if progress is None:
                return
            now = time.monotonic()
            if not force and last_notify is not None and now - last_notify < 45:
                return
            last_notify = now
            try:
                progress(_stats(db, group_key))
            except Exception as exc:
                print(f"[Deep scan] Не удалось обновить прогресс: {type(exc).__name__}", flush=True)

        try:
            while not stop.is_set():
                mode, _ = _next_work(db, group_key)
                if mode == "done":
                    _status(db, group_key, "completed")
                    break
                if requests_this_run >= MAX_QUERIES:
                    # The limit applies to this run. The next run resumes here.
                    _status(db, group_key, "limit")
                    break
                with session_lock():
                    client = client_factory()
                    try:
                        client.flood_sleep_threshold = 0
                        client.connect()
                        if not client.is_user_authorized():
                            raise RuntimeError("Пользовательская Telegram-сессия не авторизована.")
                        entity = client.get_entity(group_key)
                        if not total_refreshed:
                            _refresh_member_total(db, group_key, client, entity, functions)
                            total_refreshed = True
                            notify_progress(force=True)
                        for index in range(REQUESTS_PER_SESSION):
                            mode, item = _next_work(db, group_key)
                            if stop.is_set() or mode == "done" or requests_this_run >= MAX_QUERIES:
                                break
                            requests_this_run += 1
                            if mode == "page":
                                try:
                                    result = client(functions.channels.GetParticipantsRequest(
                                        channel=entity, filter=types.ChannelParticipantsSearch(q=""),
                                        offset=item, limit=RESULT_LIMIT, hash=0,
                                    ))
                                except Exception as exc:
                                    if not _paging_unavailable(exc):
                                        raise
                                    _disable_paging(db, group_key)
                                else:
                                    _record_page(db, group_key, item, result, classify)
                            else:
                                result = client(functions.channels.GetParticipantsRequest(
                                    channel=entity, filter=types.ChannelParticipantsSearch(q=item["query"]),
                                    offset=0, limit=RESULT_LIMIT, hash=0,
                                ))
                                _record_result(db, group_key, item["id"], item["query"], result, classify)
                            notify_progress()
                            if index + 1 < REQUESTS_PER_SESSION and stop.wait(REQUEST_GAP):
                                break
                    finally:
                        if client.is_connected():
                            client.disconnect()
                # Release the shared session between batches for other tasks.
                mode, _ = _next_work(db, group_key)
                if mode != "done" and requests_this_run < MAX_QUERIES:
                    stop.wait(REQUEST_GAP)
            if stop.is_set():
                _status(db, group_key, "paused")
        except Exception as exc:
            if type(exc).__name__ == "FloodWaitError":
                until = int(time.time()) + max(1, int(getattr(exc, "seconds", 60)))
                _status(db, group_key, "rate_limited", until)
            else:
                _status(db, group_key, "error")
                raise
        finally:
            _export_json(db, group_key)
        return _stats(db, group_key)
