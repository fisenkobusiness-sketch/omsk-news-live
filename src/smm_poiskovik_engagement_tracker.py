# -*- coding: utf-8 -*-
"""СММ Поисковик: контроль вовлечённости для двух целевых VK-аудиторий."""
from __future__ import annotations
import hashlib, json, os, sqlite3, subprocess, sys, time
from datetime import datetime
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
import requests
from ml_model import evaluate_views as evaluate_views_model, train as train_engagement_model, train_views as train_views_model, train_metric
from measurement_timing import HORIZONS, TOLERANCE_SECONDS, migrate_measurements, publication_timestamp
from vk_group_analytics import collect_community_stats, resolve_communities
from community_inbox.service import VK_GROUPS

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
SECRETS = ROOT / ".secrets"
RUNTIME = ROOT / "runtime"
DB_PATH = RUNTIME / "smm_poiskovik_engagement.sqlite3"
LOG_PATH = RUNTIME / "smm_poiskovik_engagement.log"
VK_VERSION = "5.199"
POLL_SECONDS = 60
CHECKPOINTS_HOURS = HORIZONS
TRAIN_INTERVAL_SECONDS = 15 * 60
_LAST_STATS_ERROR = float("-inf")
_LAST_STATS_CALL = 0.0
POSTS_PER_GROUP = 100
VK_TIMEOUT = 20
AUDIENCES = {
    "golos": {"name": "Голос Омска", "group_id": 133335843},
    "zhest": {"name": "Новости Омска | Жесть", "group_id": 76091195},
}

def now_ts() -> int:
    return int(time.time())

def log(message: str) -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    line = f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}"
    print(line, flush=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")

def read_secret(filename: str, env_name: str) -> str:
    value = os.getenv(env_name, "").strip()
    path = SECRETS / filename
    if not value and path.exists():
        value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise RuntimeError(
            f"Не настроен секрет {env_name}. Создайте локальный файл .secrets/{filename}; "
            "не добавляйте его в Git."
        )
    return value

def vk_call(token: str, method: str, **params: Any) -> Any:
    params.update(access_token=token, v=VK_VERSION)
    try:
        response = requests.get(
            f"https://api.vk.com/method/{method}",
            params=params,
            timeout=VK_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except requests.exceptions.RequestException as exc:
        raise RuntimeError(f"VK API {method}: {str(exc).replace(token, '[скрыт]')}") from None
    if not isinstance(data, dict):
        raise RuntimeError(
            f"VK API {method}: ожидался JSON-объект, получен {type(data).__name__}"
        )
    if "error" in data:
        err = data["error"]
        if isinstance(err, dict):
            message = err.get("error_msg", str(err))
            code = err.get("error_code", "не указан")
        else:
            message = str(err)
            code = "не указан"
        raise RuntimeError(f"VK API {method}: ошибка {code}: {message}")
    if "response" not in data:
        raise RuntimeError(
            f"VK API {method}: в ответе отсутствует поле response; "
            f"поля ответа: {', '.join(data.keys())}"
        )
    return data["response"]

def fetch_wall(token: str, group_id: int) -> list[dict[str, Any]]:
    result = vk_call(token, "wall.get", owner_id=-abs(group_id), count=POSTS_PER_GROUP, filter="owner")
    return result.get("items", [])

def normalize_post(audience_key: str, raw: dict[str, Any]) -> dict[str, Any]:
    group_id = int(AUDIENCES[audience_key]["group_id"])
    post_id = int(raw["id"])
    timestamp = int(raw.get("date") or 0)
    return {
        "source": audience_key, "id": post_id,
        "date": datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S"),
        "timestamp": timestamp, "text": raw.get("text") or "",
        "likes": int((raw.get("likes") or {}).get("count", 0) or 0),
        "comments": int((raw.get("comments") or {}).get("count", 0) or 0),
        "reposts": int((raw.get("reposts") or {}).get("count", 0) or 0),
        "views": int((raw.get("views") or {}).get("count", 0) or 0),
        "url": f"https://vk.ru/wall-{group_id}_{post_id}",
        "source_type": "social", "confirmed": False, "flags": [],
        "editor_status": "Наблюдение", "publication_mode": "verification_required",
        "verification_required": True, "publish_disclaimer_required": True,
    }

def init_db(db_path: Path = DB_PATH) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS seen_posts (
            audience TEXT NOT NULL, post_id INTEGER NOT NULL, first_seen_at INTEGER NOT NULL,
            PRIMARY KEY (audience, post_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS observations (
            observation_id TEXT PRIMARY KEY, audience TEXT NOT NULL, audience_name TEXT NOT NULL,
            member_posts_json TEXT NOT NULL, member_ids_json TEXT NOT NULL,
            predicted_at INTEGER NOT NULL, score REAL NOT NULL, prediction TEXT NOT NULL,
            initial_views INTEGER NOT NULL DEFAULT 0, initial_likes INTEGER NOT NULL DEFAULT 0,
            initial_comments INTEGER NOT NULL DEFAULT 0, initial_reposts INTEGER NOT NULL DEFAULT 0,
            score_at_1h REAL, score_at_3h REAL,
            views_at_1h INTEGER, likes_at_1h INTEGER, comments_at_1h INTEGER, reposts_at_1h INTEGER,
            views_at_3h INTEGER, likes_at_3h INTEGER, comments_at_3h INTEGER, reposts_at_3h INTEGER,
            measured_at_1h INTEGER, measured_at_3h INTEGER,
            completed_1h INTEGER NOT NULL DEFAULT 0, completed_3h INTEGER NOT NULL DEFAULT 0,
            missed_1h INTEGER NOT NULL DEFAULT 0, missed_3h INTEGER NOT NULL DEFAULT 0,
            notified_1h INTEGER NOT NULL DEFAULT 0, notified_3h INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL)""")
        db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        migrate_measurements(db)
        db.commit()

@contextmanager
def db_connect(db_path: Path = DB_PATH):
    db = sqlite3.connect(db_path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def unseen_posts(db_path: Path, audience: str, posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """First poll bootstraps existing posts; only later posts enter the experiment."""
    with db_connect(db_path) as db:
        bootstrapped = db.execute("SELECT value FROM state WHERE key=?", (f"bootstrapped:{audience}",)).fetchone()
        if not bootstrapped:
            stamp = now_ts()
            db.executemany("INSERT OR IGNORE INTO seen_posts(audience,post_id,first_seen_at) VALUES(?,?,?)",
                           [(audience, int(p["id"]), stamp) for p in posts])
            db.execute("INSERT OR REPLACE INTO state(key,value) VALUES(?,?)", (f"bootstrapped:{audience}", str(stamp)))
            db.commit()
            log(f"{AUDIENCES[audience]['name']}: первичная загрузка {len(posts)} постов; старые посты не оцениваются.")
            return []
        fresh = []
        stamp = now_ts()
        for post in posts:
            cursor = db.execute("INSERT OR IGNORE INTO seen_posts(audience,post_id,first_seen_at) VALUES(?,?,?)",
                                (audience, int(post["id"]), stamp))
            if cursor.rowcount == 1:
                fresh.append(post)
        db.commit()
    return fresh

def isolated_prediction(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run existing analysis/predictor in a temporary runtime, isolated from live monitor."""
    import tempfile
    if not posts:
        return []
    with tempfile.TemporaryDirectory(prefix="smm_poiskovik_eval_") as tmp:
        work = Path(tmp)
        runtime = work / "runtime"
        runtime.mkdir()
        (runtime / "vk_today.json").write_text(json.dumps(posts, ensure_ascii=False, indent=2), encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        for script in (SRC / "analysis.py", SRC / "predictor.py"):
            result = subprocess.run([sys.executable, str(script)], cwd=work, env=env, capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=120)
            if result.returncode:
                raise RuntimeError(f"{script.name} завершился с кодом {result.returncode}: {(result.stderr or result.stdout)[-1200:]}")
        data = json.loads((runtime / "predictor_queue.json").read_text(encoding="utf-8"))
        return data.get("topics", [])

def store_observations(db_path: Path, audience: str, topics: list[dict[str, Any]]) -> int:
    """Store one observation per publication so each checkpoint has one publication time."""
    stored = 0
    with db_connect(db_path) as db:
        for topic in topics:
            prediction = topic.get("prediction") or {}
            for member in topic.get("members") or []:
                if not isinstance(member, dict):
                    continue
                post = member.get("post", member)
                if not isinstance(post, dict):
                    continue
                try:
                    post_id = int(post["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                published = publication_timestamp(post)
                if post_id <= 0 or published is None:
                    continue
                ids_json = json.dumps([post_id], separators=(",", ":"))
                observation_id = hashlib.sha256(f"{audience}|{ids_json}".encode("utf-8")).hexdigest()
                cursor = db.execute("""INSERT OR IGNORE INTO observations (
                    observation_id,audience,audience_name,member_posts_json,member_ids_json,
                    predicted_at,published_at,score,prediction,initial_views,initial_likes,
                    initial_comments,initial_reposts,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (observation_id, audience, AUDIENCES[audience]["name"],
                     json.dumps([post], ensure_ascii=False), ids_json, now_ts(), published,
                     float(prediction.get("priority_score", 0) or 0),
                     str(prediction.get("prediction", "unknown")),
                     *(int(post.get(key, 0) or 0) for key in ("views", "likes", "comments", "reposts")),
                     now_ts()))
                stored += max(0, cursor.rowcount)
    return stored

def include_unscored_posts(posts: list[dict[str, Any]], topics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Measure all own posts, including those rejected by editorial filtering."""
    represented = set()
    for topic in topics:
        for member in topic.get("members") or []:
            if isinstance(member, dict):
                post = member.get("post", member)
                if isinstance(post, dict) and post.get("id") is not None:
                    represented.add(str(post["id"]))
    return topics + [
        {"members": [post], "prediction": {"prediction": "unscored"}}
        for post in posts if str(post["id"]) not in represented
    ]

def fetch_post_counters(token: str, audience: str, post_ids: list[int]) -> dict[int, dict[str, int | None]]:
    group_id = int(AUDIENCES[audience]["group_id"])
    result: dict[int, dict[str, int | None]] = {}
    for offset in range(0, len(post_ids), 100):
        chunk = post_ids[offset:offset + 100]
        posts_param = ",".join(f"-{group_id}_{pid}" for pid in chunk)
        items = vk_call(token, "wall.getById", posts=posts_param)
        if isinstance(items, dict):
            items = items.get("items")
        if not isinstance(items, list):
            raise RuntimeError(f"VK API wall.getById: ожидался список постов или объект с items, получен {type(items).__name__}")
        for item in items:
            if not isinstance(item, dict):
                continue
            view_count = (item.get("views") or {}).get("count") if isinstance(item.get("views"), dict) else None
            if not isinstance(view_count, int) or isinstance(view_count, bool) or view_count < 0:
                continue
            def counter(key: str) -> int | None:
                value = item.get(key)
                count = value.get("count") if isinstance(value, dict) else None
                return count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None
            pid = int(item.get("id", 0) or 0)
            result[pid] = {
                key: counter(key) for key in ("views", "likes", "comments", "reposts")
            }
    return result

def parse_post_reach(payload: Any, post_id: int) -> dict[str, int | None] | None:
    """VK exposes total and subscriber reach; preserve missing values as unknown."""
    if not isinstance(payload, list):
        return None
    item = next((v for v in payload if isinstance(v, dict) and str(v.get("post_id")) == str(post_id)), None)
    if item is None:
        return None

    def count(*keys: str) -> int | None:
        for key in keys:
            value = item.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return None

    total = count("reach_total", "reach_total_count")
    subscribers = count("reach_subscribers", "reach_subscribers_count")
    non_subscribers = total - subscribers if total is not None and subscribers is not None and total >= subscribers else None
    return {"reach_total": total, "reach_subscribers": subscribers, "reach_non_subscribers": non_subscribers}


def stats_vk_call(token: str, method: str, **params: Any) -> Any:
    global _LAST_STATS_CALL
    # Share the rate limit between post and community statistics.
    wait = 0.35 - (time.monotonic() - _LAST_STATS_CALL)
    if wait > 0:
        time.sleep(wait)
    _LAST_STATS_CALL = time.monotonic()
    return vk_call(token, method, **params)


def fetch_post_reach(token: str, audience: str, post_id: int) -> dict[str, int | None] | None:
    group_id = int(AUDIENCES[audience]["group_id"])
    payload = stats_vk_call(token, "stats.getPostReach", owner_id=-abs(group_id), post_ids=str(post_id))
    return parse_post_reach(payload, post_id)


def optional_stats_token() -> str:
    value = os.getenv("VK_STATS_USER_TOKEN", "").strip()
    path = SECRETS / "vk_stats_user_token.txt"
    if not value and path.exists():
        value = path.read_text(encoding="utf-8").strip()
    return value


def process_due_observations(token: str, db_path: Path = DB_PATH, now: int | None = None,
                             stats_token: str | None = None) -> None:
    global _LAST_STATS_ERROR
    fixed_now = now
    now = now if now is not None else now_ts()
    with db_connect(db_path) as db:
        rows = db.execute("""
            SELECT * FROM observations WHERE published_at > 0 AND (
                (completed_1h=0 AND missed_1h=0) OR
                (completed_3h=0 AND missed_3h=0) OR
                (completed_24h=0 AND missed_24h=0)
            ) ORDER BY published_at
        """).fetchall()
    for row in rows:
        now = fixed_now if fixed_now is not None else now_ts()
        age = now - int(row["published_at"])
        due_hours = []
        for hours in CHECKPOINTS_HOURS:
            if row[f"completed_{hours}h"] or row[f"missed_{hours}h"]:
                continue
            delta = age - hours * 3600
            if 0 <= delta <= TOLERANCE_SECONDS:
                due_hours.append(hours)
            elif delta > TOLERANCE_SECONDS:
                with db_connect(db_path) as db:
                    db.execute(f"UPDATE observations SET missed_{hours}h=1 WHERE observation_id=?",
                               (row["observation_id"],))
                log(f"Пропущена точка {hours}ч для {row['audience_name']} {row['member_ids_json']}: "
                    f"возраст публикации {age / 3600:.2f} ч.")
        if not due_hours:
            continue
        audience = row["audience"]
        post_ids = json.loads(row["member_ids_json"])
        counters = fetch_post_counters(token, audience, post_ids)
        expected_ids = {int(pid) for pid in post_ids}
        if set(counters) != expected_ids:
            log(f"Неполный замер {row['audience_name']}: получено {len(counters)}/{len(expected_ids)}. Точка не засчитывается.")
            continue
        def total(key: str) -> int | None:
            values = [v.get(key) for v in counters.values()]
            return sum(values) if all(isinstance(v, int) for v in values) else None
        views, likes, comments, reposts = (total(key) for key in ("views", "likes", "comments", "reposts"))
        measured_at = fixed_now if fixed_now is not None else now_ts()
        due_hours = [h for h in due_hours
                     if 0 <= measured_at - int(row["published_at"]) - h * 3600 <= TOLERANCE_SECONDS]
        if not due_hours:
            continue
        reach = None
        if stats_token and len(expected_ids) == 1:
            try:
                reach = fetch_post_reach(stats_token, audience, next(iter(expected_ids)))
            except (RuntimeError, ValueError, OSError) as exc:
                if time.monotonic() - _LAST_STATS_ERROR > 600:
                    log(f"Статистика охвата VK недоступна: {str(exc).replace(stats_token, '[скрыт]')}. "
                        "Обычные замеры продолжаются.")
                    _LAST_STATS_ERROR = time.monotonic()
        reach = reach or {}
        score = ((likes + 2 * comments + 4 * reposts) / views
                 if views and all(v is not None for v in (likes, comments, reposts)) else None)
        with db_connect(db_path) as db:
            for hours in due_hours:
                db.execute(
                    f"""UPDATE observations SET score_at_{hours}h=?,
                        views_at_{hours}h=?, likes_at_{hours}h=?, comments_at_{hours}h=?,
                        reposts_at_{hours}h=?, measured_at_{hours}h=?, completed_{hours}h=1,
                        reach_total_at_{hours}h=?, reach_subscribers_at_{hours}h=?,
                        reach_non_subscribers_at_{hours}h=? WHERE observation_id=?""",
                    (score, views, likes, comments, reposts, measured_at, reach.get("reach_total"),
                     reach.get("reach_subscribers"), reach.get("reach_non_subscribers"), row["observation_id"]),
                )
        log(f"Контроль {row['audience_name']}: возраст публикации {age / 3600:.2f} ч., "
            f"просмотры={views}, лайки={likes}, комментарии={comments}, репосты={reposts}")

def main() -> None:
    init_db()
    vk_token = read_secret("vk_service_key.txt", "VK_SERVICE_KEY")
    stats_token = optional_stats_token()
    log("Трекер запущен. Точки от публикации: 1, 3 и 24 ч.")
    log("Охват VK подключён." if stats_token else
        "Охват неподписчиков не собирается: нужен VK_STATS_USER_TOKEN или .secrets/vk_stats_user_token.txt.")
    next_training = 0.0
    next_community_stats = 0.0
    while True:
        try:
            if stats_token and time.monotonic() >= next_community_stats:
                next_community_stats = time.monotonic() + 15 * 60
                groups = resolve_communities(VK_GROUPS, AUDIENCES, stats_token, stats_vk_call, log)
                collect_community_stats(stats_token, groups, DB_PATH, stats_vk_call, log)
            for key, audience in AUDIENCES.items():
                raw_posts = fetch_wall(vk_token, int(audience["group_id"]))
                posts = [normalize_post(key, p) for p in raw_posts]
                fresh = unseen_posts(DB_PATH, key, posts)
                if fresh:
                    try:
                        topics = isolated_prediction(fresh)
                    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                        log(f"Редакционная оценка недоступна: {exc}. Замеры постов продолжатся.")
                        topics = []
                    added = store_observations(DB_PATH, key, include_unscored_posts(fresh, topics))
                    log(f"{audience['name']}: новых постов {len(fresh)}, сохранено прогнозов {added}.")
            process_due_observations(vk_token, stats_token=stats_token)
            if time.monotonic() < next_training:
                time.sleep(POLL_SECONDS)
                continue
            next_training = time.monotonic() + TRAIN_INTERVAL_SECONDS
            for horizon in HORIZONS:
                model_update = train_engagement_model(horizon=horizon)
                if model_update.get("trained"):
                    log(f"ML-модель вовлечённости обновлена: {model_update['samples']} завершённых замеров, горизонт {horizon} ч.")
                for audience_key in AUDIENCES:
                    target_update = train_engagement_model(horizon=horizon, audience=audience_key)
                    if target_update.get("trained"):
                        log(f"ML-модель вовлечённости {AUDIENCES[audience_key]['name']} обновлена: {target_update['samples']} замеров, горизонт {horizon} ч.")
            for audience_key, audience in AUDIENCES.items():
                for horizon in (3, 24):
                    for metric in ("views", "likes", "comments", "reposts", "reach_non_subscribers"):
                        if horizon == 3 and metric == "views":
                            continue  # The existing 3-hour views model is trained below.
                        update = train_metric(metric=metric, horizon=horizon, audience=audience_key)
                        if update.get("trained"):
                            log(f"Модель {audience['name']}: {metric}, {horizon} ч., "
                                f"{update['samples']} замеров; "
                                f"{'в ранжировании' if update.get('ranking_enabled') else 'наблюдение'}.")
                views_update = train_views_model(audience=audience_key)
                if views_update.get("trained"):
                    mode = "включена в ранжирование" if views_update.get("ranking_enabled") else "пока в теневом режиме"
                    log(f"ML-модель прогнозирования просмотров {audience['name']} обновлена: {views_update['samples']} замеров, горизонт 3 ч.; {mode}.")
                    views_eval = views_update.get("validation") or evaluate_views_model(audience=audience_key)
                    if views_eval.get("test_samples"):
                        improvement = views_eval.get("mae_improvement_percent")
                        correlation = views_eval.get("spearman_ml")
                        log(
                            f"Проверка прогноза просмотров {audience['name']}: "
                            f"отложенных примеров {views_eval['test_samples']}, "
                            f"отклонение от медианного прогноза улучшено на {improvement}%, "
                            f"связь ранга с фактом Spearman={correlation}."
                        )
        except Exception as exc:
            log(f"ОШИБКА цикла трекера: {exc}")
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()

