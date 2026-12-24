"""Small, dependency-free engagement model trained from tracker checkpoints."""
from __future__ import annotations

import json
from contextlib import closing
import math
import sqlite3
from pathlib import Path
from measurement_timing import DATA_VERSION, checkpoint_clause

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "runtime" / "smm_poiskovik_engagement.sqlite3"
MODEL_PATH = ROOT / "runtime" / "engagement_model.json"
MODEL_PATH_1H = ROOT / "runtime" / "engagement_model_1h.json"
TEXT_GROUPS = {
    "incident": ("авари", "дтп", "пожар", "взрыв", "погиб", "пострад", "спасател"),
    "crime": ("полици", "суд", "следств", "подозрева", "арест", "мошен", "украл", "штраф"),
    "transport": ("дорог", "маршрут", "автобус", "трамва", "перекрест", "движени", "мост"),
    "weather": ("погод", "снег", "дожд", "мороз", "тепл", "ветер", "гололед"),
    "city_services": ("ремонт", "отключ", "вода", "отоплен", "благоустрой", "мусор", "коммунал"),
    "public_decision": ("мэр", "губернатор", "власти", "решили", "закон", "тариф", "запрет"),
    "sports": ("авангард", "хоккей", "матч", "спорт", "гол", "игрок"),
    "culture": ("театр", "концерт", "выставк", "фестиваль", "музей", "памятник"),
}
FEATURES = ("text_length", "hour_sin", "hour_cos") + tuple(f"topic_{key}" for key in TEXT_GROUPS)

VIEWS_MIN_RANKING_SAMPLES = 100
VIEWS_MIN_HOLDOUT_SAMPLES = 20
VIEWS_MIN_MAE_IMPROVEMENT_PERCENT = 5.0
VIEWS_MIN_SPEARMAN = 0.15
VIEWS_ACTIVATION_VERSION = 2
METRIC_NAMES = ("views", "likes", "comments", "reposts", "reach_non_subscribers")


def _semantic_features(text):
    normalized = str(text or "").lower().replace("ё", "е")
    return [float(any(word in normalized for word in words)) for words in TEXT_GROUPS.values()]


def _model_path(horizon, audience=None):
    if audience:
        return ROOT / "runtime" / f"engagement_model_{audience}_{horizon}h.json"
    return ROOT / "runtime" / f"engagement_model_{horizon}h.json" if horizon != 3 else MODEL_PATH


def _views_model_path(audience=None):
    suffix = f"_{audience}" if audience else ""
    return ROOT / "runtime" / f"views_model{suffix}_3h.json"


def _features(row):
    members = json.loads(row["member_posts_json"] or "[]")
    posts = [m.get("post", m) if isinstance(m, dict) else {} for m in members]
    text = " ".join(str(p.get("text") or "") for p in posts)
    ts = max((int(p.get("timestamp") or 0) for p in posts), default=0)
    hour = (ts // 3600 + 6) % 24
    vals = [min(len(text), 2000) / 2000, math.sin(2 * math.pi * hour / 24), math.cos(2 * math.pi * hour / 24)]
    vals += _semantic_features(text)
    return [1.0] + [float(v or 0) for v in vals]


def features_for_topic(topic):
    members = topic.get("members") or []
    posts = [m.get("post", m) if isinstance(m, dict) else {} for m in members]
    text = " ".join(str(p.get("text") or "") for p in posts) or str(topic.get("text") or "")
    timestamp = max((int(p.get("timestamp") or 0) for p in posts), default=0)
    hour = (timestamp // 3600 + 6) % 24
    values = [min(len(text), 2000) / 2000,
            math.sin(2 * math.pi * hour / 24), math.cos(2 * math.pi * hour / 24)]
    return values + _semantic_features(text)


def _solve(matrix, vector):
    n = len(vector)
    a = [list(map(float, matrix[i])) + [float(vector[i])] for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-12:
            continue
        a[col], a[pivot] = a[pivot], a[col]
        scale = a[col][col]
        a[col] = [x / scale for x in a[col]]
        for r in range(n):
            if r != col:
                factor = a[r][col]
                a[r] = [x - factor * y for x, y in zip(a[r], a[col])]
    return [a[i][-1] for i in range(n)]


def _fit(xs, ys):
    d = len(xs[0])
    gram = [[sum(x[i] * x[j] for x in xs) for j in range(d)] for i in range(d)]
    for i in range(1, d):
        gram[i][i] += 0.1
    rhs = [sum(x[i] * y for x, y in zip(xs, ys)) for i in range(d)]
    return _solve(gram, rhs)


def _rank(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i + 1
        while j < len(order) and values[order[j]] == values[order[i]]:
            j += 1
        for index in order[i:j]:
            ranks[index] = (i + j - 1) / 2
        i = j
    return ranks


def _spearman(a, b):
    if len(a) < 2:
        return None
    ra, rb = _rank(a), _rank(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    da = sum((x - ma) ** 2 for x in ra); db = sum((y - mb) ** 2 for y in rb)
    return cov / math.sqrt(da * db) if da and db else None


def evaluate(db_path: Path = DB_PATH, horizon: int = 3, test_fraction: float = 0.2, paired: bool = True):
    """Chronological holdout evaluation; does not write to the database or model file."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        other = 3 if horizon in (1, 24) else 1
        paired_clause = f" AND {checkpoint_clause(other)} AND score_at_{other}h IS NOT NULL" if paired else ""
        rows = db.execute(f"SELECT * FROM observations WHERE {checkpoint_clause(horizon)} AND score_at_{horizon}h IS NOT NULL{paired_clause} ORDER BY published_at,observation_id").fetchall()
    n = len(rows); split = max(1, min(n - 1, int(n * (1.0 - test_fraction))))
    if n < 30:
        return {"samples": n, "reason": "need_30_completed_samples"}
    train_rows, test_rows = rows[:split], rows[split:]
    xs_train = [_features(row) for row in train_rows]
    ys_train = [math.log1p(max(0.0, float(row[f"score_at_{horizon}h"]))) for row in train_rows]
    coefficients = _fit(xs_train, ys_train)
    xs_test = [_features(row) for row in test_rows]
    ys_test = [math.log1p(max(0.0, float(row[f"score_at_{horizon}h"]))) for row in test_rows]
    preds = [sum(c * x for c, x in zip(coefficients, row)) for row in xs_test]
    median = sorted(ys_train)[len(ys_train) // 2]
    mae_ml = sum(abs(y - p) for y, p in zip(ys_test, preds)) / len(ys_test)
    mae_baseline = sum(abs(y - median) for y in ys_test) / len(ys_test)
    baseline_scores = [float(row["score"] or 0) for row in test_rows]
    result = {
        "horizon_hours": horizon, "train_samples": len(train_rows), "test_samples": len(test_rows),
        "test_first_timestamp": int(test_rows[0]["predicted_at"]),
        "test_last_timestamp": int(test_rows[-1]["predicted_at"]),
        "mae_log_engagement_ml": round(mae_ml, 6),
        "mae_log_engagement_train_median": round(mae_baseline, 6),
        "mae_improvement_percent": round(100 * (mae_baseline - mae_ml) / mae_baseline, 2) if mae_baseline else None,
        "spearman_ml": round(_spearman(preds, ys_test), 4) if _spearman(preds, ys_test) is not None else None,
        "spearman_current_heuristic": round(_spearman(baseline_scores, ys_test), 4) if _spearman(baseline_scores, ys_test) is not None else None,
    }
    by_audience = {}
    for audience in sorted({row["audience"] for row in test_rows}):
        indices = [i for i, row in enumerate(test_rows) if row["audience"] == audience]
        ml_corr = _spearman([preds[i] for i in indices], [ys_test[i] for i in indices])
        baseline_corr = _spearman([baseline_scores[i] for i in indices], [ys_test[i] for i in indices])
        by_audience[audience] = {
            "test_samples": len(indices),
            "spearman_ml": round(ml_corr, 4) if ml_corr is not None else None,
            "spearman_current_heuristic": round(baseline_corr, 4) if baseline_corr is not None else None,
        }
    result["by_audience"] = by_audience
    return result


def train(db_path: Path = DB_PATH, model_path: Path | None = None, horizon: int = 3, audience: str | None = None):
    """Train ridge regression on completed checkpoints; persist coefficients atomically."""
    model_path = model_path or _model_path(horizon, audience)
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        where_audience = " AND audience=?" if audience else ""
        params = (audience,) if audience else ()
        rows = db.execute(f"SELECT * FROM observations WHERE {checkpoint_clause(horizon)} AND score_at_{horizon}h IS NOT NULL{where_audience} ORDER BY published_at,observation_id", params).fetchall()
    if len(rows) < 30:
        return {"trained": False, "samples": len(rows), "reason": "need_30_completed_samples"}
    try:
        current = json.loads(model_path.read_text(encoding="utf-8"))
        if current.get("data_version") == DATA_VERSION and current.get("samples") == len(rows) and current.get("horizon_hours") == horizon and current.get("audience") == audience and current.get("features") == list(FEATURES):
            return {"trained": False, "samples": len(rows), "reason": "up_to_date"}
    except (OSError, ValueError, TypeError):
        pass
    xs = [_features(row) for row in rows]
    ys = [math.log1p(max(0.0, float(row[f"score_at_{horizon}h"]))) for row in rows]
    coefficients = _fit(xs, ys)
    sorted_y = sorted(ys)
    scale = math.expm1(sorted_y[min(len(sorted_y) - 1, int(0.9 * len(sorted_y)))])
    payload = {"version": 1, "data_version": DATA_VERSION, "horizon_hours": horizon, "audience": audience, "samples": len(rows), "features": list(FEATURES), "coefficients": coefficients, "score_scale": max(scale, 1e-6)}
    model_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = model_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(model_path)
    return {"trained": True, "samples": len(rows), "model_path": str(model_path)}


def evaluate_views(db_path: Path = DB_PATH, test_fraction: float = 0.2, audience: str | None = None):
    """Chronologically evaluate the 3-hour views forecast against a training-median baseline."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        where_audience = " AND audience=?" if audience else ""
        params = (audience,) if audience else ()
        rows = db.execute(
            f"""SELECT * FROM observations
                WHERE {checkpoint_clause(3)} AND views_at_3h IS NOT NULL{where_audience}
                ORDER BY published_at,observation_id""",
            params,
        ).fetchall()

    n = len(rows)
    if n < 30:
        return {"samples": n, "reason": "need_30_completed_samples"}

    split = max(1, min(n - 1, int(n * (1.0 - test_fraction))))
    train_rows, test_rows = rows[:split], rows[split:]
    xs_train = [_features(row) for row in train_rows]
    ys_train = [math.log1p(max(0.0, float(row["views_at_3h"]))) for row in train_rows]
    coefficients = _fit(xs_train, ys_train)
    xs_test = [_features(row) for row in test_rows]
    ys_test = [math.log1p(max(0.0, float(row["views_at_3h"]))) for row in test_rows]
    preds = [sum(c * x for c, x in zip(coefficients, row)) for row in xs_test]
    median = sorted(ys_train)[len(ys_train) // 2]
    mae_ml = sum(abs(y - p) for y, p in zip(ys_test, preds)) / len(ys_test)
    mae_baseline = sum(abs(y - median) for y in ys_test) / len(ys_test)
    correlation = _spearman(preds, ys_test)
    return {
        "target": "views_at_3h",
        "audience": audience,
        "train_samples": len(train_rows),
        "test_samples": len(test_rows),
        "test_first_timestamp": int(test_rows[0]["predicted_at"]),
        "test_last_timestamp": int(test_rows[-1]["predicted_at"]),
        "mae_log_views_ml": round(mae_ml, 6),
        "mae_log_views_train_median": round(mae_baseline, 6),
        "mae_improvement_percent": round(100 * (mae_baseline - mae_ml) / mae_baseline, 2) if mae_baseline else None,
        "spearman_ml": round(correlation, 4) if correlation is not None else None,
    }


def train_views(db_path: Path = DB_PATH, model_path: Path | None = None, audience: str | None = None):
    """Train a separate model for views_at_3h without changing engagement scores."""
    model_path = model_path or _views_model_path(audience)
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        where_audience = " AND audience=?" if audience else ""
        params = (audience,) if audience else ()
        rows = db.execute(
            f"""SELECT * FROM observations
                WHERE {checkpoint_clause(3)} AND views_at_3h IS NOT NULL{where_audience}
                ORDER BY published_at,observation_id""",
            params,
        ).fetchall()

    if len(rows) < 30:
        return {"trained": False, "samples": len(rows), "reason": "need_30_completed_samples"}
    try:
        current = json.loads(model_path.read_text(encoding="utf-8"))
        if (
            current.get("data_version") == DATA_VERSION
            and current.get("target") == "views_at_3h"
            and current.get("samples") == len(rows)
            and current.get("audience") == audience
            and current.get("features") == list(FEATURES)
            and current.get("activation_version") == VIEWS_ACTIVATION_VERSION
        ):
            return {"trained": False, "samples": len(rows), "reason": "up_to_date"}
    except (OSError, ValueError, TypeError):
        pass

    validation = evaluate_views(db_path=db_path, audience=audience)
    improvement = validation.get("mae_improvement_percent")
    spearman = validation.get("spearman_ml")
    ranking_enabled = (
        len(rows) >= VIEWS_MIN_RANKING_SAMPLES
        and int(validation.get("test_samples") or 0) >= VIEWS_MIN_HOLDOUT_SAMPLES
        and isinstance(improvement, (int, float))
        and improvement >= VIEWS_MIN_MAE_IMPROVEMENT_PERCENT
        and isinstance(spearman, (int, float))
        and spearman >= VIEWS_MIN_SPEARMAN
    )

    xs = [_features(row) for row in rows]
    ys = [math.log1p(max(0.0, float(row["views_at_3h"]))) for row in rows]
    coefficients = _fit(xs, ys)
    sorted_y = sorted(ys)
    views_scale = math.expm1(sorted_y[min(len(sorted_y) - 1, int(0.9 * len(sorted_y)))])
    payload = {
        "version": 1,
        "data_version": DATA_VERSION,
        "model_type": "ridge_views_3h_v1",
        "target": "views_at_3h",
        "horizon_hours": 3,
        "audience": audience,
        "samples": len(rows),
        "features": list(FEATURES),
        "coefficients": coefficients,
        "views_scale": max(views_scale, 1.0),
        "ranking_enabled": ranking_enabled,
        "activation_version": VIEWS_ACTIVATION_VERSION,
        "validation": validation,
    }
    model_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = model_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(model_path)
    return {
        "trained": True,
        "samples": len(rows),
        "model_path": str(model_path),
        "ranking_enabled": ranking_enabled,
        "validation": validation,
    }


_MODEL_CACHE: dict[Path, tuple[tuple[int, int] | None, dict | None]] = {}


def _load_model(model_path: Path) -> dict | None:
    """Load each model once until its file changes."""
    model_path = Path(model_path)
    try:
        stat = model_path.stat()
        fingerprint = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        fingerprint = None

    cached = _MODEL_CACHE.get(model_path)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]

    model = None
    try:
        parsed = json.loads(model_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            model = parsed
    except (OSError, ValueError, TypeError):
        pass
    _MODEL_CACHE[model_path] = (fingerprint, model)
    return model


def predict(features: list[float], model_path: Path | None = None, horizon: int = 3, audience: str | None = None):
    model_path = model_path or _model_path(horizon, audience)
    model = _load_model(model_path)
    try:
        if model is None or model.get("data_version") != DATA_VERSION or model.get("features") != list(FEATURES):
            return None, 0, 1.0
        coeff = model["coefficients"]
        value = math.expm1(sum(c * x for c, x in zip(coeff, [1.0] + features)))
        return max(0.0, value), int(model["samples"]), float(model.get("score_scale", 1.0))
    except (ValueError, KeyError, TypeError, OverflowError):
        return None, 0, 1.0


def predict_views(features: list[float], model_path: Path | None = None, audience: str | None = None):
    """Return expected 3-hour views, sample count, and the model's 90th-percentile scale."""
    model_path = model_path or _views_model_path(audience)
    model = _load_model(model_path)
    try:
        if model is None or model.get("data_version") != DATA_VERSION or model.get("target") != "views_at_3h" or model.get("features") != list(FEATURES):
            return None, 0, 1.0, False
        coeff = model["coefficients"]
        value = math.expm1(sum(c * x for c, x in zip(coeff, [1.0] + features)))
        return (
            max(0.0, value),
            int(model["samples"]),
            float(model.get("views_scale", 1.0)),
            bool(model.get("ranking_enabled", False)),
        )
    except (ValueError, KeyError, TypeError):
        return None, 0, 1.0, False


def _metric_path(metric: str, horizon: int, audience: str | None) -> Path:
    if metric not in METRIC_NAMES or horizon not in (3, 24):
        raise ValueError("Unsupported metric or horizon")
    return ROOT / "runtime" / f"metric_{audience or 'all'}_{metric}_{horizon}h.json"


def train_metric(db_path: Path = DB_PATH, model_path: Path | None = None, *,
                 metric: str, horizon: int = 3, audience: str | None = None):
    """Fit independent count forecasts. Missing reach is never treated as zero."""
    default_path = _metric_path(metric, horizon, audience)
    model_path = model_path or default_path
    where_audience = " AND audience=?" if audience else ""
    params = (audience,) if audience else ()
    field = f"{metric}_at_{horizon}h"
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            f"SELECT * FROM observations WHERE {checkpoint_clause(horizon)} "
            f"AND {field} IS NOT NULL AND {field} >= 0{where_audience} "
            "ORDER BY published_at,observation_id", params
        ).fetchall()
    n = len(rows)
    if n < 30:
        return {"trained": False, "samples": n, "reason": "need_30_completed_samples"}
    target = f"{metric}_at_{horizon}h"
    try:
        old = json.loads(model_path.read_text(encoding="utf-8"))
        if (old.get("data_version") == DATA_VERSION and old.get("target") == target
            and old.get("audience") == audience and old.get("samples") == n
            and old.get("features") == list(FEATURES)):
            return {"trained": False, "samples": n, "reason": "up_to_date"}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    xs = [_features(row) for row in rows]
    ys = [math.log1p(row[field]) for row in rows]
    split = max(1, min(n - 1, int(n * 0.8)))
    hold_coeff = _fit(xs[:split], ys[:split])
    preds = [sum(c*x for c, x in zip(hold_coeff, row)) for row in xs[split:]]
    actual = ys[split:]
    baseline = sorted(ys[:split])[split // 2]
    base_mae = sum(abs(y-baseline) for y in actual) / len(actual)
    mae = sum(abs(y-p) for y, p in zip(actual, preds)) / len(actual)
    improvement = 100 * (base_mae-mae) / base_mae if base_mae else None
    corr = _spearman(preds, actual)
    enabled = (n >= VIEWS_MIN_RANKING_SAMPLES and len(actual) >= VIEWS_MIN_HOLDOUT_SAMPLES
               and improvement is not None and improvement >= VIEWS_MIN_MAE_IMPROVEMENT_PERCENT
               and corr is not None and corr >= VIEWS_MIN_SPEARMAN)
    sorted_y = sorted(ys)
    scale = math.expm1(sorted_y[min(n-1, int(0.9*n))])
    payload = {
        "data_version": DATA_VERSION, "target": target, "audience": audience,
        "samples": n, "features": list(FEATURES), "coefficients": _fit(xs, ys),
        "scale": max(1.0, scale), "ranking_enabled": enabled,
        "validation": {"test_samples": len(actual),
                       "mae_improvement_percent": round(improvement, 2) if improvement is not None else None,
                       "spearman": round(corr, 4) if corr is not None else None},
    }
    model_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = model_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(model_path)
    return {"trained": True, "samples": n, "ranking_enabled": enabled, "validation": payload["validation"]}


def predict_metric(features: list[float], *, metric: str, horizon: int = 3,
                   audience: str | None = None, model_path: Path | None = None):
    default_path = _metric_path(metric, horizon, audience)
    model = _load_model(model_path or default_path)
    try:
        if (not model or model.get("data_version") != DATA_VERSION
            or model.get("target") != f"{metric}_at_{horizon}h"
            or model.get("features") != list(FEATURES)):
            return None, 0, 1.0, False
        value = math.expm1(sum(c*x for c, x in zip(model["coefficients"], [1.0] + features)))
        return max(0.0, value), int(model["samples"]), float(model.get("scale", 1.0)), bool(model.get("ranking_enabled"))
    except (ValueError, KeyError, TypeError, OverflowError):
        return None, 0, 1.0, False

