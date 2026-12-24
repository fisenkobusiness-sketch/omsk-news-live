# -*- coding: utf-8 -*-
"""Forward high-priority editorial topics to Telegram and record '+' replies."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"
SECRETS = ROOT / ".secrets"
TOKEN_FILE = SECRETS / "telegram_bot_token.txt"
CHAT_ID_FILE = SECRETS / "telegram_chat_id.txt"
STATE_FILE = RUNTIME / "editorial_telegram_state.json"
OFFSET_FILE = RUNTIME / "editorial_telegram_offset.txt"
QUEUE_FILE = RUNTIME / "predictor_queue.json"
DUPLICATE_AUDIT_FILE = RUNTIME / "duplicate_skips.jsonl"
QUALITY_AUDIT_FILE = RUNTIME / "editorial_quality_audit.jsonl"
POLL_TIMEOUT = 15
MAX_INITIAL_TOPICS = 3
OMSK_TZ = timezone(timedelta(hours=6), name="Asia/Omsk")
GITHUB_REPO = "fisenkobusiness-sketch/omsk-news-live"
GITHUB_BRANCH = "main"
PUBLISHED_PATH = "PUBLISHED_TOPICS.json"
TELEGRAM_API = "https://api.telegram.org"
_PROMO_AUDIT_LOCK = threading.Lock()
_BOT_STATE_LOCK = threading.RLock()
_MAINTENANCE_LOCK = threading.Lock()

sys.path.insert(0, str(ROOT / "src"))
from live_monitor import get_github_token, github_request  # noqa: E402
from editorial_rules import is_excluded_topic, is_promotional, sports_match_relation  # noqa: E402
from analysis import similar as content_similar  # noqa: E402
from ad_classifier import record_feedback as record_ad_feedback  # noqa: E402
from editorial_quality import calculate_editorial_quality
from editorial_audience import classify_editorial_audience  # noqa: E402
from community_inbox import handle_callback as handle_inbox_callback, poll_inbox  # noqa: E402
from promo_audit import (  # noqa: E402
    bind_batch_message,
    handle_promo_callback,
    parse_direct_command,
    parse_selection_callback,
    promo_selection_menu,
    release_batch,
    run_promo_audit,
)
from member_cleanup import (  # noqa: E402
    handle_member_cleanup_callback,
    member_cleanup_menu,
)


def read_secret(filename: str, env_name: str) -> str:
    value = os.getenv(env_name, "").strip()
    path = SECRETS / filename
    if not value and path.exists():
        value = path.read_text(encoding="utf-8").strip()
    return value


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_state(state: dict[str, Any]) -> None:
    with _BOT_STATE_LOCK:
        RUNTIME.mkdir(parents=True, exist_ok=True)
        temp = STATE_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(STATE_FILE)


def load_update_offset(default: Any = None) -> int | None:
    offsets = []
    try:
        if default is not None:
            offsets.append(int(default))
    except (TypeError, ValueError):
        pass
    try:
        offsets.append(int(OFFSET_FILE.read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        pass
    return max(offsets) if offsets else None


def save_update_offset(offset: int) -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    temp = OFFSET_FILE.with_suffix(".tmp")
    temp.write_text(str(int(offset)), encoding="utf-8")
    temp.replace(OFFSET_FILE)


def telegram_call(method: str, token: str, *, params=None, data=None) -> dict[str, Any]:
    url = f"{TELEGRAM_API}/bot{token}/{method}"
    try:
        response = requests.get(url, params=params, timeout=POLL_TIMEOUT + 10) if params is not None else requests.post(
            url, data=data, timeout=25
        )
    except requests.exceptions.RequestException as exc:
        safe_error = str(exc).replace(token, "[token скрыт]")
        raise RuntimeError(f"Telegram API {method}: {safe_error}") from exc

    try:
        result = response.json()
    except ValueError:
        result = {}
    if not response.ok or not result.get("ok"):
        description = result.get("description") or response.reason
        raise RuntimeError(
            f"Telegram API {method}: HTTP {response.status_code}: {description}"
        )
    return result


def telegram_text_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def truncate_telegram_text(value: str, max_units: int) -> str:
    chunks = []
    used = 0
    for char in value:
        units = 2 if ord(char) > 0xFFFF else 1
        if used + units > max_units:
            break
        chunks.append(char)
        used += units
    return "".join(chunks)


def send_message(token: str, chat_id: str, message: str) -> dict[str, Any]:
    return telegram_call(
        "sendMessage",
        token,
        data={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
    )["result"]


def current_date() -> str:
    return datetime.now(OMSK_TZ).date().isoformat()


def topic_title(topic: dict[str, Any]) -> str:
    text = str(topic.get("text") or "").strip()
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def source_for(topic: dict[str, Any]) -> tuple[str, str, str]:
    primary_url = str(topic.get("primary_url") or "").strip()
    primary_source = str(topic.get("primary_source") or "")
    members = [m for m in topic.get("members", []) if isinstance(m, dict)]
    selected = next(
        (m for m in members if (primary_url and m.get("url") == primary_url)
         or (primary_source and m.get("source") == primary_source)),
        members[0] if members else {},
    )
    url = primary_url or str(selected.get("url") or "").strip()
    if not url:
        urls = topic.get("source_urls") or []
        url = str(urls[0]).strip() if urls else ""
    text = str(selected.get("text") or topic.get("text") or "").strip()
    source_name = str(selected.get("source_name") or primary_source or "Источник").strip()
    return text, source_name, url


MIN_AUDIENCE_MODEL_SAMPLES = 30
MAX_RANKED_CANDIDATES = 10
MAX_NEW_TOPICS_PER_CYCLE = 3
MIN_EDITORIAL_QUALITY_SCORE = 42.0
RAPID_SPREAD_WINDOW_SECONDS = 30 * 60
RAPID_SPREAD_MIN_SOURCES = 3
MAX_SENT_STORY_HISTORY = 3000


def audience_model_scores(topic: dict[str, Any]) -> dict[str, float]:
    """Return usable 3-hour ML scores only for models trained on enough data."""
    models = (topic.get("prediction") or {}).get("audience_model_predictions") or {}
    scores = {}
    for key in ("golos", "zhest"):
        value = models.get(key)
        if not isinstance(value, dict):
            continue
        score = value.get("priority_score")
        samples = value.get("training_samples_3h")
        if (
            isinstance(score, (int, float))
            and isinstance(samples, int)
            and samples >= MIN_AUDIENCE_MODEL_SAMPLES
        ):
            scores[key] = float(score)
    return scores


def audience_label(topic: dict[str, Any]) -> str:
    labels = {
        "golos": "Голос Омска",
        "zhest": "Жесть Омска",
        "both": "Подходит обоим пабликам",
    }
    prediction = topic.get("prediction") or {}
    profile = prediction.get("editorial_audience")
    if not isinstance(profile, dict):
        profile = classify_editorial_audience(
            topic, prediction.get("audience_model_predictions") or {}
        )
    return labels.get(profile.get("audience"), "Аудиторию выбери по ситуации")


def topic_keys(topic: dict[str, Any]) -> tuple[str, set[str]]:
    title = topic_title(topic)
    source_text, _, source_url = source_for(topic)
    primary_url = str(topic.get("primary_url") or source_url).strip()
    member_keys = set()
    for member in topic.get("members", []) or []:
        if not isinstance(member, dict):
            continue
        source = str(member.get("source") or "").strip()
        post_id = str(member.get("id") or "").strip()
        url = str(member.get("url") or "").strip()
        if source and post_id:
            member_keys.add(f"{source}:{post_id}")
        elif url:
            member_keys.add(url)
    if primary_url:
        member_keys.add(primary_url)
    return primary_url or title.casefold()[:240], member_keys


def recent_source_count(topic: dict[str, Any], now: float | None = None) -> int:
    """Count distinct monitored source accounts reporting the topic in the last 30 minutes."""
    now = time.time() if now is None else now
    sources = set()
    for member in topic.get("members", []) or []:
        if not isinstance(member, dict):
            continue
        try:
            timestamp = float(member.get("timestamp") or 0)
        except (TypeError, ValueError):
            continue
        if not 0 <= now - timestamp <= RAPID_SPREAD_WINDOW_SECONDS:
            continue
        source = str(
            member.get("source_name") or member.get("source") or member.get("url") or ""
        ).strip().casefold()
        if source:
            sources.add(source)
    return len(sources)


def has_source_link(topic: dict[str, Any]) -> bool:
    return bool(
        topic.get("primary_url")
        or topic.get("source_urls")
        or any(
            isinstance(member, dict) and member.get("url")
            for member in topic.get("members", []) or []
        )
    )


def is_actionable(topic: Any) -> bool:
    if not isinstance(topic, dict):
        return False
    prediction = topic.get("prediction") or {}
    newest = topic.get("newest_source_timestamp")
    try:
        age_seconds = time.time() - float(newest or 0)
    except (TypeError, ValueError):
        return False

    # Only locally relevant stories enter this regional feed. A named city
    # route is recognized by Predictor even when the source omits "Omsk".
    signals = prediction.get("signals") or {}
    local_relevance = signals.get("local_relevance")
    if not isinstance(local_relevance, (int, float)) or local_relevance < 50:
        return False

    # A "reject" from the editorial score is not absolute: allow a strong
    # audience-model prediction or rapid spread across independent sources.
    strong_viral_signal = (
        recent_source_count(topic) >= RAPID_SPREAD_MIN_SOURCES
        or (audience_model_score(topic) or 0.0) >= 60.0
    )
    below_editorial_threshold = (
        topic.get("status") == "reject"
        or prediction.get("editorial_exclusion_reason") == "below_priority_threshold"
    )

    return (
        0 <= age_seconds <= 180 * 60
        and prediction.get("eligible") is True
        and (not below_editorial_threshold or strong_viral_signal)
        and not is_excluded_topic(topic)
        and not is_promotional(topic)
        and bool(audience_model_scores(topic))
        and audience_label(topic) in ("Голос Омска", "Жесть Омска", "Подходит обоим пабликам")
        and has_source_link(topic)
    )


def audience_model_score(topic: dict[str, Any]) -> float | None:
    scores = audience_model_scores(topic)
    label = audience_label(topic)
    if label == "Голос Омска":
        return scores.get("golos")
    if label == "Жесть Омска":
        return scores.get("zhest")
    return max(scores.values()) if scores else None


def audience_views_rank_score(topic: dict[str, Any]) -> float | None:
    """Return an activated views score for the audience selected by the engagement model."""
    models = (topic.get("prediction") or {}).get("audience_model_predictions") or {}
    label = audience_label(topic)
    if label == "Голос Омска":
        keys = ("golos",)
    elif label == "Жесть Омска":
        keys = ("zhest",)
    else:
        keys = ("golos", "zhest")

    scores = []
    for key in keys:
        model = models.get(key)
        if not isinstance(model, dict) or model.get("views_model_active") is not True:
            continue
        score = model.get("views_rank_score")
        if isinstance(score, (int, float)):
            scores.append(float(score))
    return max(scores) if scores else None


def secondary_metric_rank_score(topic: dict[str, Any]) -> float | None:
    """Use only validated three-hour forecasts for the selected audience."""
    models = (topic.get("prediction") or {}).get("audience_model_predictions") or {}
    label = audience_label(topic)
    keys = ("golos",) if label == "Голос Омска" else ("zhest",) if label == "Жесть Омска" else ("golos", "zhest")
    weights = {"reposts": 0.45, "comments": 0.30, "reach_non_subscribers": 0.20, "likes": 0.05}
    scores = []
    for key in keys:
        model = models.get(key) or {}
        forecasts = (model.get("metric_forecasts") or {}).get("3h") or {}
        weighted = []
        for metric, weight in weights.items():
            value = forecasts.get(metric) or {}
            score = value.get("rank_score")
            if value.get("active") is True and isinstance(score, (int, float)):
                weighted.append((weight, float(score)))
        if weighted:
            scores.append(sum(w*s for w,s in weighted) / sum(w for w,_ in weighted))
    return max(scores) if scores else None


def candidate_rank_score(topic: dict[str, Any]) -> float:
    """Blend validated forecasts and editorial fit, with existing fallback scores."""
    editorial_score = editorial_quality(topic)["score"]
    views_score = audience_views_rank_score(topic)
    base = editorial_score if views_score is None else 0.8 * editorial_score + 0.2 * views_score
    prediction = topic.get("prediction") or {}
    profile = prediction.get("editorial_audience")
    if not isinstance(profile, dict):
        profile = classify_editorial_audience(
            topic, prediction.get("audience_model_predictions") or {}
        )
    audience = profile.get("audience")
    fit_scores = profile.get("fit_scores") or {}
    if audience in ("golos", "zhest"):
        fit = fit_scores.get(audience)
    elif audience == "both":
        fit = min((fit_scores.get(key, 0) for key in ("golos", "zhest")), default=0)
    else:
        fit = None
    if isinstance(fit, (int, float)):
        base = 0.9 * base + 0.1 * fit
    secondary = secondary_metric_rank_score(topic)
    return base if secondary is None else 0.85 * base + 0.15 * secondary


def editorial_quality(topic: dict[str, Any]) -> dict[str, Any]:
    prediction = topic.get("prediction") or {}
    signals = prediction.get("signals") or {}
    assessment = calculate_editorial_quality(
        audience_model_score(topic),
        prediction.get("priority_score"),
        signals.get("event_impact"),
    )
    recent = recent_source_count(topic)
    impact = float(signals.get("event_impact") or 0.0)
    editorial = float(prediction.get("priority_score") or 0.0)
    early_signal_override = (
        recent >= RAPID_SPREAD_MIN_SOURCES
        and impact >= 45.0
        and editorial >= 60.0
    )
    assessment["recent_source_count"] = recent
    assessment["early_signal_override"] = early_signal_override
    assessment["eligible"] = (
        assessment["score"] >= MIN_EDITORIAL_QUALITY_SCORE
        or early_signal_override
    )
    if early_signal_override:
        assessment["reason"] = "сильный сюжет быстро появился в нескольких источниках"
    elif assessment["eligible"]:
        assessment["reason"] = "достаточный прогноз аудитории и значимость события"
    else:
        assessment["reason"] = "слабый прогноз реакции и нет сильного раннего сигнала"
    return assessment


_QUALITY_AUDIT_KEYS: set[str] | None = None


def audit_editorial_quality(topic: dict[str, Any], assessment: dict[str, Any]) -> None:
    """Record one compact decision per source and outcome for later review."""
    global _QUALITY_AUDIT_KEYS
    title = topic_title(topic)
    _, _, url = source_for(topic)
    identity = url or title.casefold()
    if not identity:
        return
    decision = "selected" if assessment["eligible"] else "below_cutoff"
    key = hashlib.sha256(f"{identity}:{decision}".encode("utf-8")).hexdigest()
    if _QUALITY_AUDIT_KEYS is None:
        keys: set[str] = set()
        if QUALITY_AUDIT_FILE.exists():
            try:
                with QUALITY_AUDIT_FILE.open(encoding="utf-8") as handle:
                    for line in handle:
                        try:
                            saved_key = json.loads(line).get("key")
                            if saved_key:
                                keys.add(saved_key)
                        except json.JSONDecodeError:
                            continue
            except OSError:
                pass
        _QUALITY_AUDIT_KEYS = keys
    if key in _QUALITY_AUDIT_KEYS:
        return
    _QUALITY_AUDIT_KEYS.add(key)
    prediction = topic.get("prediction") or {}
    entry = {
        "key": key,
        "recorded_at": datetime.now(OMSK_TZ).isoformat(timespec="seconds"),
        "decision": decision,
        "reason": assessment["reason"],
        "title": title[:240],
        "source_url": url,
        "quality_score": assessment["score"],
        "components": assessment["components"],
        "early_signal_override": assessment["early_signal_override"],
        "recent_source_count": assessment["recent_source_count"],
        "priority_score": prediction.get("priority_score"),
        "event_class": prediction.get("event_class"),
    }
    try:
        RUNTIME.mkdir(parents=True, exist_ok=True)
        with QUALITY_AUDIT_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def get_ranked_topics(queue: dict[str, Any]) -> list[dict[str, Any]]:
    topics = []
    for topic in queue.get("topics", []):
        if not is_actionable(topic):
            continue
        assessment = editorial_quality(topic)
        audit_editorial_quality(topic, assessment)
        if assessment["eligible"]:
            topics.append(topic)
    topics.sort(
        key=lambda item: (
            candidate_rank_score(item),
            audience_model_score(item) or 0.0,
            float(((item.get("prediction") or {}).get("signals") or {}).get("event_impact") or 0),
            float((item.get("prediction") or {}).get("priority_score") or 0),
            recent_source_count(item),
        ),
        reverse=True,
    )
    unique_topics: list[dict[str, Any]] = []
    unique_stories: list[dict[str, str]] = []
    for topic in topics:
        story = story_record_for_topic(topic)
        if any(is_duplicate_story(story, prior) for prior in unique_stories):
            continue
        unique_topics.append(topic)
        unique_stories.append(story)
        if len(unique_topics) >= MAX_RANKED_CANDIDATES:
            break
    return unique_topics


def clean_editorial_text(value: str) -> str:
    # Remove common Unicode emoji ranges while keeping ordinary punctuation and letters.
    value = re.sub(
        "["
        "\\U0001F000-\\U0001FAFF"
        "\\U00002600-\\U000027BF"
        "\\U00002300-\\U000023FF"
        "\\U0001F1E6-\\U0001F1FF"
        "\\U0001F3FB-\\U0001F3FF"
        "\\uFE0E\\uFE0F\\u200D\\u20E3"
        "]+",
        "",
        value,
    )
    return " ".join(value.split())


def display_source_name(value: str) -> str:
    name = " ".join(str(value or "Источник").split())
    if name and name.isupper():
        # Turn all-caps source labels into readable names, retaining short acronyms.
        name = " ".join(
            word if len(word) <= 3 else word.capitalize()
            for word in name.split()
        )
    return name or "Источник"


def story_record_for_topic(topic: dict[str, Any]) -> dict[str, str]:
    source_text, _, source_url = source_for(topic)
    return {
        "title": clean_editorial_text(topic_title(topic)),
        "story_text": clean_editorial_text(source_text)[:900],
        "source_url": source_url,
    }


def is_duplicate_story(
    left: dict[str, Any], right: dict[str, Any]
) -> str:
    """Explain why two offline event records describe the same story."""
    left_text = " ".join(
        f"{left.get('title') or ''} {left.get('story_text') or ''}".split()
    )
    right_text = " ".join(
        f"{right.get('title') or ''} {right.get('story_text') or ''}".split()
    )
    if not left_text or not right_text:
        return ""

    sports_relation = sports_match_relation(left.get("title"), right.get("title"))
    if sports_relation is False:
        return ""
    if sports_relation is True:
        return "Совпали команды и счёт матча."

    # Allow a materially new stage of the same story through. For example,
    # an initial incident report and a later court sentence are separate news.
    left_updates = follow_up_markers(left_text)
    right_updates = follow_up_markers(right_text)
    left_stage = max((FOLLOW_UP_ORDER[stage] for stage in left_updates), default=0)
    right_stage = max((FOLLOW_UP_ORDER[stage] for stage in right_updates), default=0)
    if left_stage > right_stage:
        return ""

    # Use the same conservative local content matcher as the collector. A
    # looser title-to-body word overlap caused unrelated stories to disappear.
    if content_similar(left_text, right_text):
        return "Совпали ключевые признаки события в локальном анализе."
    return ""


FOLLOW_UP_MARKERS = {
    "расследование": (
        "возбудили уголовное дело", "начали расследован", "задерж",
        "предъявили обвинен", "объявили в розыск", "арестова",
    ),
    "развязка": (
        "нашли пропав", "спасли", "ликвидировали пожар",
        "восстановили подачу", "возобновили движение",
    ),
    "суд": (
        "приговор", "назначили наказан", "осужден",
    ),
}
FOLLOW_UP_ORDER = {"расследование": 1, "развязка": 2, "суд": 3}


def follow_up_markers(value: str) -> set[str]:
    text = " ".join(str(value or "").casefold().replace("ё", "е").split())
    return {
        stage
        for stage, phrases in FOLLOW_UP_MARKERS.items()
        if any(phrase in text for phrase in phrases)
    }


def record_duplicate_skip(
    state: dict[str, Any],
    candidate: dict[str, Any],
    matched: dict[str, Any],
    reason: str,
) -> None:
    """Keep a small local audit trail so false matches can be reviewed later."""
    _, _, url = source_for(candidate)
    source_text, source_name, _ = source_for(candidate)
    title = topic_title(candidate) or source_text[:160]
    key_source = url or f"{title.casefold()}|{source_text.casefold()}"
    key = hashlib.sha256(key_source.encode("utf-8")).hexdigest()
    seen = state.setdefault("logged_duplicate_keys", [])
    if key in seen:
        return

    entry = {
        "recorded_at": datetime.now(OMSK_TZ).isoformat(),
        "title": clean_editorial_text(title),
        "source": source_name,
        "source_url": url,
        "matched_title": clean_editorial_text(str(matched.get("title") or "")),
        "matched_url": str(matched.get("source_url") or ""),
        "reason": reason,
    }
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with DUPLICATE_AUDIT_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    seen.append(key)
    state["logged_duplicate_keys"] = seen[-3000:]
    save_state(state)


def first_sentence(value: str) -> str:
    text = clean_editorial_text(value)
    if not text:
        return ""
    match = re.search(r"^(.+?[.!?…])(?:\s|$)", text)
    if match:
        return match.group(1).strip()
    shortened = truncate_telegram_text(text, 320).rstrip()
    return shortened if shortened == text else shortened + "…"


def build_message(topic: dict[str, Any], rank: int) -> tuple[str, dict[str, Any]]:
    source_text, _, source_url = source_for(topic)
    title = clean_editorial_text(topic_title(topic)) or first_sentence(source_text)
    category_label = audience_label(topic)
    audience_tag = {
        "Голос Омска": "Г:",
        "Жесть Омска": "Ж:",
        "Подходит обоим пабликам": "Г/Ж:",
    }.get(category_label, "")
    display_title = f"{audience_tag} {title}".strip()

    message = f"{display_title}\n\nИсточник: {source_url}" if display_title else f"Источник: {source_url}"

    keys, members = topic_keys(topic)
    metadata = {
        "topic_key": keys,
        "member_keys": sorted(members),
        "title": title,
        "category": "ГОЛОС" if category_label == "Голос Омска" else "ЖЕСТЬ" if category_label == "Жесть Омска" else "ОБА" if category_label == "Подходит обоим пабликам" else "",
        "source_url": source_url,
        "story_text": clean_editorial_text(source_text)[:900],
    }
    return message, metadata

def initial_state() -> dict[str, Any]:
    return {
        "date": current_date(),
        "initialized": False,
        "offset": None,
        "sent_topic_keys": [],
        "sent_member_keys": [],
        "sent_story_texts": [],
        "logged_duplicate_keys": [],
        "message_topics": {},
    }


def migrate_state(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict):
        state = initial_state()
    state.setdefault("date", current_date())
    state.setdefault("initialized", False)
    state.setdefault("offset", None)
    state.setdefault("sent_topic_keys", [])
    state.setdefault("sent_member_keys", [])
    if not isinstance(state.get("logged_duplicate_keys"), list):
        state["logged_duplicate_keys"] = []
    state["logged_duplicate_keys"] = state["logged_duplicate_keys"][-3000:]
    if not isinstance(state.get("message_topics"), dict):
        state["message_topics"] = {}
    if not isinstance(state.get("sent_story_texts"), list):
        state["sent_story_texts"] = [
            {"title": str(item.get("title") or ""), "story_text": str(item.get("story_text") or "")}
            for item in state["message_topics"].values()
            if isinstance(item, dict) and item.get("title")
        ]
    else:
        state["sent_story_texts"] = [
            item for item in state["sent_story_texts"] if isinstance(item, dict)
        ]
    for item in state["sent_story_texts"]:
        item.setdefault("recorded_at", state.get("date") or current_date())
    state["sent_story_texts"] = state["sent_story_texts"][-MAX_SENT_STORY_HISTORY:]
    if state["date"] != current_date():
        state["date"] = current_date()
        state["initialized"] = False
        state["sent_topic_keys"] = []
        state["sent_member_keys"] = []
    return state


def send_candidate(token: str, chat_id: str, topic: dict[str, Any], rank: int, state: dict[str, Any]) -> bool:
    source_text, _, source_url = source_for(topic)
    if not source_text or not source_url:
        return False
    message, metadata = build_message(topic, rank)
    try:
        sent = send_message(token, chat_id, message)
    except Exception as exc:
        print(f"[Telegram bot] Не удалось отправить кандидата: {exc}", flush=True)
        return False
    state["message_topics"][f"{chat_id}:{sent['message_id']}"] = metadata
    state["sent_topic_keys"].append(metadata["topic_key"])
    state["sent_member_keys"].extend(metadata["member_keys"])
    state["sent_story_texts"].append(
        {
            "title": metadata["title"],
            "story_text": metadata["story_text"],
            "source_url": metadata["source_url"],
            "recorded_at": datetime.now(OMSK_TZ).isoformat(),
        }
    )
    state["sent_story_texts"] = state["sent_story_texts"][-MAX_SENT_STORY_HISTORY:]
    save_state(state)
    return True


def load_published_records() -> list[dict[str, Any]]:
    """Read published and rejected story history from the main-branch registry."""
    try:
        token = get_github_token()
        _, remote = github_request(
            "GET", f"/contents/{PUBLISHED_PATH}?ref={GITHUB_BRANCH}", token
        )
        raw = base64.b64decode(remote.get("content", "")).decode("utf-8")
        registry = json.loads(raw)
        return [
            item for item in registry.get("topics", [])
            if isinstance(item, dict) and item.get("status") in {"published", "rejected"}
        ]
    except Exception as exc:
        print(f"[Telegram bot] Не удалось прочитать реестр тем: {exc}", flush=True)
        return []


def find_duplicate_in_registry(
    topic: dict[str, Any],
    records: list[dict[str, Any]],
) -> tuple[dict[str, Any], str] | None:
    story = story_record_for_topic(topic)
    _, _, source_url = source_for(topic)
    topic_urls = {source_url} if source_url else set()
    topic_urls.update(
        str(member.get("url") or "").strip()
        for member in topic.get("members", [])
        if isinstance(member, dict) and member.get("url")
    )
    for record in records:
        record_url = str(record.get("source_url") or "").strip()
        if record_url and record_url in topic_urls:
            return record, "Совпала ссылка на исходную публикацию."
        recorded_story = {
            "title": str(record.get("title") or ""),
            "story_text": str(record.get("story_text") or ""),
        }
        reason = is_duplicate_story(story, recorded_story)
        if reason:
            return record, reason
    return None


def _deliver_candidates_unlocked(token: str, chat_id: str, state: dict[str, Any]) -> None:
    queue = load_json(QUEUE_FILE, {})
    if not isinstance(queue, dict) or str(queue.get("generated_at") or "")[:10] != current_date():
        return

    published_records = load_published_records()
    topics = get_ranked_topics(queue)
    seen_topics = set(state["sent_topic_keys"])
    seen_members = set(state["sent_member_keys"])
    seen_stories = list(state["sent_story_texts"])
    fresh = []
    for topic in topics:
        registry_match = find_duplicate_in_registry(topic, published_records)
        if registry_match:
            record_duplicate_skip(state, topic, registry_match[0], registry_match[1])
            continue
        key, members = topic_keys(topic)
        if not key or key in seen_topics or members.intersection(seen_members):
            continue
        if not source_for(topic)[2]:
            continue
        story = story_record_for_topic(topic)
        previous_match = next(
            (
                (previous, reason)
                for previous in seen_stories
                if (reason := is_duplicate_story(story, previous))
            ),
            None,
        )
        if previous_match:
            record_duplicate_skip(
                state, topic, previous_match[0], previous_match[1]
            )
            continue
        fresh.append(topic)
        seen_stories.append(story)
        seen_topics.add(key)
        seen_members.update(members)

    if not state["initialized"]:
        # Send only the top three already collected candidates on first start.
        selected = fresh[:MAX_INITIAL_TOPICS]
        for rank, topic in enumerate(selected, 1):
            if not send_candidate(token, chat_id, topic, rank, state):
                return
            sent_topics = set(state["sent_topic_keys"])
            sent_members = set(state["sent_member_keys"])
        # Keep the rest of the pre-existing queue from arriving as a backlog.
        for topic in fresh[MAX_INITIAL_TOPICS:]:
            key, members = topic_keys(topic)
            if key:
                state["sent_topic_keys"].append(key)
            state["sent_member_keys"].extend(members)
            deferred_story = story_record_for_topic(topic)
            deferred_story["recorded_at"] = datetime.now(OMSK_TZ).isoformat()
            state["sent_story_texts"].append(deferred_story)
        state["sent_story_texts"] = state["sent_story_texts"][-MAX_SENT_STORY_HISTORY:]
        state["initialized"] = True
        save_state(state)
        return

    for topic in fresh[:MAX_NEW_TOPICS_PER_CYCLE]:
        key, _ = topic_keys(topic)
        rank = next((i for i, item in enumerate(topics, 1) if topic_keys(item)[0] == key), 0)
        if not send_candidate(token, chat_id, topic, rank or 1, state):
            return
        sent_topics = set(state["sent_topic_keys"])
        sent_members = set(state["sent_member_keys"])



def deliver_candidates(token: str, chat_id: str, state: dict[str, Any]) -> None:
    with _BOT_STATE_LOCK:
        _deliver_candidates_unlocked(token, chat_id, state)



def normalize_title(value: str) -> str:
    return " ".join(value.casefold().split())


def rejection_reply_title(metadata: dict[str, Any]) -> str:
    title = clean_editorial_text(str(metadata.get("title") or ""))
    if not title:
        return "Без заголовка"
    match = re.search(r"[.!?…](?=\s|$)", title)
    if match and match.end() < len(title):
        return title[:match.end()].strip()
    return title[:240].rstrip()


def append_topic_status(
    metadata: dict[str, Any],
    status: str,
    symbol: str,
    *,
    ad_label: bool | None = None,
) -> bool:
    title = str(metadata.get("title") or "").strip()
    if not title:
        raise RuntimeError("У темы отсутствует заголовок.")
    token = get_github_token()
    date = datetime.now(OMSK_TZ).strftime("%Y-%m-%d")
    note = f"Пользователь ответил «{symbol}» на сообщение бота; {date}."
    for attempt in range(2):
        _, remote = github_request(
            "GET", f"/contents/{PUBLISHED_PATH}?ref={GITHUB_BRANCH}", token
        )
        raw = base64.b64decode(remote.get("content", "")).decode("utf-8")
        registry = json.loads(raw)
        topics = registry.setdefault("topics", [])
        url = str(metadata.get("source_url") or "").strip()
        existing = next(
            (
                item for item in topics
                if (url and item.get("source_url") == url)
                or normalize_title(str(item.get("title") or "")) == normalize_title(title)
            ),
            None,
        )
        if existing:
            if status == "rejected" and existing.get("status") == "published":
                raise RuntimeError("Эта тема уже отмечена опубликованной.")
            existing["status"] = status
            if metadata.get("category"):
                existing["category"] = metadata["category"]
            existing["source_url"] = url or existing.get("source_url", "")
            story_text = clean_editorial_text(str(metadata.get("story_text") or ""))[:900]
            if story_text:
                existing["story_text"] = story_text
            existing["note"] = note
            if ad_label is not None:
                existing["ad_label"] = ad_label
        else:
            new_record = {
                "title": title,
                "status": status,
                "category": str(metadata.get("category") or ""),
                "source_url": url,
                "story_text": clean_editorial_text(str(metadata.get("story_text") or ""))[:900],
                "note": note,
            }
            if ad_label is not None:
                new_record["ad_label"] = ad_label
            topics.append(new_record)
        payload = {
            "message": f"Record {status} topic: {title[:60]}",
            "content": base64.b64encode(
                (json.dumps(registry, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            ).decode("ascii"),
            "sha": remote["sha"],
            "branch": GITHUB_BRANCH,
        }
        try:
            github_request("PUT", f"/contents/{PUBLISHED_PATH}", token, payload)
            if ad_label is not None:
                try:
                    record_ad_feedback(
                        f"{title} {metadata.get('story_text') or ''}",
                        int(ad_label),
                        source_url=url,
                        title=title,
                    )
                except OSError as exc:
                    print(f"[Telegram bot] Не удалось сохранить метку рекламы локально: {exc}", flush=True)
            return not bool(existing)
        except RuntimeError as exc:
            if attempt == 0 and "GitHub API 409" in str(exc):
                continue
            raise
    raise RuntimeError("Не удалось обновить реестр тем.")


def append_published_topic(metadata: dict[str, Any]) -> bool:
    return append_topic_status(metadata, "published", "+", ad_label=False)


def append_rejected_topic(metadata: dict[str, Any], *, is_ad: bool = False) -> bool:
    return append_topic_status(
        metadata, "rejected", "-реклама" if is_ad else "-",
        ad_label=True if is_ad else None,
    )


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


def answer_callback_query(token: str, callback_id: Any, text: str, *, show_alert: bool = False) -> None:
    try:
        telegram_call(
            "answerCallbackQuery",
            token,
            data={
                "callback_query_id": callback_id,
                "text": text,
                "show_alert": show_alert,
            },
        )
    except Exception as exc:
        # A queued callback can already be expired. The update must still be
        # consumed and its requested action must still run.
        print(f"[Telegram bot] Не удалось подтвердить нажатие кнопки: {exc}", flush=True)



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

def _handle_update_unlocked(
    update: dict[str, Any],
    token: str,
    chat_id: str,
    state: dict[str, Any],
    community_inbox_chat_id: str | None = None,
) -> bool:
    community_inbox_chat_id = str(community_inbox_chat_id or chat_id)
    callback = update.get("callback_query") or {}
    if callback:
        callback_message = callback.get("message") or {}
        callback_chat = callback_message.get("chat") or {}
        if str(callback_chat.get("id") or "") not in {str(chat_id), community_inbox_chat_id}:
            return True
        try:
            allowed_promo_chats = {chat_id, community_inbox_chat_id}
            if handle_member_cleanup_callback(update, token, allowed_promo_chats, chat_id):
                return True
            if handle_promo_selection_callback(update, token, allowed_promo_chats, chat_id):
                return True
            if handle_promo_callback(update, token, allowed_promo_chats, chat_id):
                return True
            if handle_inbox_callback(update, token):
                return True
        except Exception as exc:
            print(f"[Telegram bot] Не удалось обработать кнопку: {exc}", flush=True)
            return False
        return True
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    incoming_chat_id = str(chat.get("id") or "")
    text = str(message.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
    if command == "/start":
        if incoming_chat_id == chat_id:
            reply = "✅ Бот подключён к этому чату. Новые редакционные темы будут приходить сюда."
        elif incoming_chat_id == community_inbox_chat_id:
            reply = "✅ Бот подключён к редакторской группе. Входящие из ВК и ОК будут приходить сюда."
        elif str(chat.get("type") or "") in {"group", "supergroup"}:
            reply = (
                "✅ Бот получил команду. Числовой ID этой группы:\n"
                f"{incoming_chat_id}\n\n"
                "Для входящих из ВК и ОК сохраните этот ID в "
                ".secrets/community_inbox_chat_id.txt."
            )
        else:
            reply = (
                "✅ Бот получил команду. Числовой ID этого чата:\n"
                f"{incoming_chat_id}\n\n"
                "Для редакционных тем сохраните его в .secrets/telegram_chat_id.txt."
            )
        send_message(token, incoming_chat_id, reply)
        return True
    if command == "/clean":
        if incoming_chat_id not in {chat_id, community_inbox_chat_id}:
            return True
        sender_id = str((message.get("from") or {}).get("id") or "")
        if sender_id != chat_id:
            send_message(token, incoming_chat_id, "Команду проверки участников может запускать владелец бота.")
            return True
        menu = member_cleanup_menu()
        telegram_call(
            "sendMessage",
            token,
            data={
                "chat_id": incoming_chat_id,
                "text": menu["text"],
                "reply_markup": json.dumps(menu["reply_markup"], ensure_ascii=False),
                "disable_web_page_preview": "true",
            },
        )
        return True
    direct_selection = parse_direct_command(command)
    if command in {"/gift", "/ad"}:
        if incoming_chat_id not in {chat_id, community_inbox_chat_id}:
            return True
        sender_id = str((message.get("from") or {}).get("id") or "")
        if sender_id != chat_id:
            send_message(token, incoming_chat_id, "Команды проверки доступны владельцу бота.")
            return True
        category = "gift" if command == "/gift" else "ad"
        menu = promo_selection_menu(category)
        result = telegram_call(
            "sendMessage",
            token,
            data={
                "chat_id": incoming_chat_id,
                "text": menu["text"],
                "reply_markup": json.dumps(menu["reply_markup"], ensure_ascii=False),
                "disable_web_page_preview": "true",
            },
        )
        return True
    if direct_selection:
        if incoming_chat_id not in {chat_id, community_inbox_chat_id}:
            return True
        sender_id = str((message.get("from") or {}).get("id") or "")
        if sender_id != chat_id:
            send_message(token, incoming_chat_id, "Команды проверки доступны владельцу бота.")
            return True
        category, platform, group_key = direct_selection
        start_promo_audit_results(token, incoming_chat_id, category, platform, group_key)
        return True
    if command.startswith("/gift_") or command.startswith("/ad_"):
        if incoming_chat_id in {chat_id, community_inbox_chat_id}:
            send_message(token, incoming_chat_id, "Не распознал площадку или группу. Выбери сообщество в меню.")
        return True
    if incoming_chat_id != chat_id:
        return True
    ad_rejection = text.casefold() in {"-реклама", "- реклама"}
    if text not in {"+", "-"} and not ad_rejection:
        return True
    reply = message.get("reply_to_message") or {}
    message_key = f"{incoming_chat_id}:{reply.get('message_id') or ''}"
    metadata = state["message_topics"].get(message_key)
    if not metadata:
        send_message(
            token,
            chat_id,
            "Ответь реплаем на тему: «+» — опубликовано, «-» — rejected, "
            "«-реклама» — отметить как рекламу и помочь фильтру обучаться.",
        )
        return True

    if text == "+":
        if metadata.get("published"):
            send_message(token, chat_id, "✅ Эта тема уже отмечена опубликованной.")
            return True
        try:
            created = append_published_topic(metadata)
        except Exception as exc:
            send_message(token, chat_id, f"Не удалось обновить реестр: {str(exc)[:300]}")
            return False
        metadata["published"] = True
        metadata.pop("rejected", None)
        save_state(state)
        status = "добавил" if created else "обновил"
        send_message(
            token,
            chat_id,
            f"✅ Отметил опубликованной и {status} в реестр:\n{metadata['title']}",
        )
        return True

    if metadata.get("published"):
        send_message(token, chat_id, "Эта тема уже отмечена опубликованной.")
        return True
    if metadata.get("rejected") and not (ad_rejection and metadata.get("ad_label") is not True):
        send_message(token, chat_id, "✅ Эта тема уже отмечена как rejected.")
        return True
    try:
        created = append_rejected_topic(metadata, is_ad=ad_rejection)
    except Exception as exc:
        send_message(token, chat_id, f"Не удалось обновить реестр: {str(exc)[:300]}")
        return False
    metadata["rejected"] = True
    if ad_rejection:
        metadata["ad_label"] = True
    save_state(state)
    status = "добавил" if created else "обновил"
    send_message(
        token,
        chat_id,
        (
            f"🚫 Отметил как рекламу, сохранил метку для обучения фильтра и {status} в реестр:\n"
            f"{rejection_reply_title(metadata)}"
            if ad_rejection
            else f"🚫 Отметил как rejected и {status} в реестр:\n{rejection_reply_title(metadata)}"
        ),
    )
    return True



def handle_update(
    update: dict[str, Any],
    token: str,
    chat_id: str,
    state: dict[str, Any],
    community_inbox_chat_id: str | None = None,
) -> bool:
    if update.get("callback_query"):
        return _handle_update_unlocked(
            update, token, chat_id, state, community_inbox_chat_id
        )
    with _BOT_STATE_LOCK:
        return _handle_update_unlocked(
            update, token, chat_id, state, community_inbox_chat_id
        )



def poll_updates(
    token: str,
    chat_id: str,
    state: dict[str, Any],
    community_inbox_chat_id: str | None = None,
) -> None:
    params = {"timeout": POLL_TIMEOUT, "allowed_updates": json.dumps(["message", "callback_query"])}
    if state.get("offset") is not None:
        params["offset"] = int(state["offset"])
    result = telegram_call("getUpdates", token, params=params)
    updates = result.get("result", [])
    # Dispatch button callbacks ahead of ordinary messages; message handling
    # can wait on editor state writes but callback queries expire quickly.
    ordered = [u for u in updates if u.get("callback_query")]
    ordered.extend(u for u in updates if not u.get("callback_query"))
    max_handled_id: int | None = None
    failed_id: int | None = None
    for update in ordered:
        if not handle_update(update, token, chat_id, state, community_inbox_chat_id):
            failed_id = int(update.get("update_id") or 0)
            break
        update_id = int(update.get("update_id") or 0)
        max_handled_id = update_id if max_handled_id is None else max(max_handled_id, update_id)
    if failed_id is not None:
        # Keep the failed update available for a retry, even if a newer
        # callback from this batch was handled first.
        offset = max(int(state.get("offset") or 0), failed_id)
    elif max_handled_id is not None:
        offset = max(int(state.get("offset") or 0), max_handled_id + 1)
    else:
        return
    state["offset"] = offset
    # Store polling progress separately so callbacks never wait for the
    # delivery worker's shared editorial-state file lock.
    save_update_offset(offset)



def start_maintenance_cycle(
    token: str,
    chat_id: str,
    community_inbox_chat_id: str,
    state: dict[str, Any],
) -> bool:
    if not _MAINTENANCE_LOCK.acquire(blocking=False):
        return False

    def worker() -> None:
        try:
            poll_inbox(token, community_inbox_chat_id)
            deliver_candidates(token, chat_id, state)
        except Exception as exc:
            print(f"[Telegram bot] Ошибка фонового цикла: {exc}", flush=True)
        finally:
            _MAINTENANCE_LOCK.release()

    try:
        threading.Thread(
            target=worker,
            name="telegram-maintenance",
            daemon=True,
        ).start()
    except Exception as exc:
        _MAINTENANCE_LOCK.release()
        print(f"[Telegram bot] Не удалось запустить фоновый цикл: {exc}", flush=True)
        return False
    return True


def main() -> int:
    token = read_secret("telegram_bot_token.txt", "TELEGRAM_BOT_TOKEN")
    chat_id = read_secret("telegram_chat_id.txt", "TELEGRAM_CHAT_ID")
    community_inbox_chat_id = (
        read_secret("community_inbox_chat_id.txt", "COMMUNITY_INBOX_CHAT_ID") or chat_id
    )
    if not token or not chat_id:
        print(
            "Telegram-бот не запущен: настройте telegram_bot_token.txt и telegram_chat_id.txt.",
            flush=True,
        )
        return 1
    RUNTIME.mkdir(parents=True, exist_ok=True)
    state = migrate_state(load_json(STATE_FILE, initial_state()))
    state["offset"] = load_update_offset(state.get("offset"))
    save_state(state)
    print("Telegram-бот редакционных тем запущен.", flush=True)
    if community_inbox_chat_id != chat_id:
        print("[Telegram bot] Входящие ВК/ОК направляются в редакторскую группу.", flush=True)
    print("Проверка повторов работает локально, без внешнего API.", flush=True)
    start_maintenance_cycle(token, chat_id, community_inbox_chat_id, state)
    while True:
        try:
            poll_updates(token, chat_id, state, community_inbox_chat_id)
            start_maintenance_cycle(token, chat_id, community_inbox_chat_id, state)
        except KeyboardInterrupt:
            print("Telegram-бот остановлен.", flush=True)
            return 0
        except Exception as exc:
            print(f"[Telegram bot] Ошибка цикла: {exc}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())

