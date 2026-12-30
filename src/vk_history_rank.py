"""Bounded editorial hints from cumulative VK exports, separate from timed ML labels."""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

from ml_model import TEXT_GROUPS

REPORT_PATH = Path(__file__).resolve().parents[1] / "runtime" / "vk_exports" / "analysis.json"
MIN_TOPIC_SAMPLES = 15
MAX_ADJUSTMENT = 5.0
METRICS = ("reach_non_subscribers", "reach_total", "views")


@lru_cache(maxsize=4)
def _read_report(path: str, modified: int, size: int) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) and value.get("version") == 1 else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def load_report(path: Path = REPORT_PATH) -> dict:
    try:
        stat = path.stat()
        return _read_report(str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}


def _median(data: Any, metric: str) -> tuple[float, int] | None:
    entry = data.get(metric) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return None
    value, count = entry.get("median"), entry.get("n")
    if (isinstance(value, (int, float)) and math.isfinite(value) and value >= 0
            and isinstance(count, int) and count >= MIN_TOPIC_SAMPLES):
        return float(value), count
    return None


def historical_hints(text: str, report: dict | None = None) -> dict:
    """Compare each topic with its own group's baseline, shrinking small samples."""
    report = load_report() if report is None else report
    audiences = report.get("audiences") or {}
    text = str(text or "").casefold().replace("ё", "е")
    topics = [name for name, words in TEXT_GROUPS.items() if any(word in text for word in words)]
    result = {}
    for audience in ("golos", "zhest"):
        record = audiences.get(audience) if isinstance(audiences, dict) else None
        medians = (record or {}).get("cumulative_medians") or {} if isinstance(record, dict) else {}
        evidence = []
        for topic in topics:
            for metric in METRICS:
                base = _median(medians.get("all"), metric)
                group = _median(medians.get(topic), metric)
                if not base or not group or base[0] <= 0:
                    continue
                ratio = (group[0] + 1) / (base[0] + 1)
                strength = max(-1.0, min(1.0, math.log2(ratio)))
                confidence = group[1] / (group[1] + 50.0)
                evidence.append({"topic": topic, "metric": metric, "n": group[1],
                                 "ratio": round(ratio, 3), "effect": strength * confidence})
                break
        if evidence:
            adjustment = MAX_ADJUSTMENT * sum(item["effect"] for item in evidence) / len(evidence)
            result[audience] = {"adjustment": round(adjustment, 2), "evidence": [
                {key: value for key, value in item.items() if key != "effect"} for item in evidence]}
    return result


def ranking_adjustment(hints: dict, audience: str) -> float:
    if audience in ("golos", "zhest"):
        return float((hints.get(audience) or {}).get("adjustment") or 0)
    values = [float((hints[key] or {}).get("adjustment") or 0)
              for key in ("golos", "zhest") if key in hints]
    return round(sum(values) / len(values), 2) if values else 0.0
