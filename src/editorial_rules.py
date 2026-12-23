"""Shared editorial hard filters and legacy-data cleanup.

This module intentionally contains only deterministic rules shared by both
pipeline stages. Ranking and source attribution remain in their own modules.
"""
from __future__ import annotations

import re
from typing import Any

from ad_classifier import assess_advertising

EXCLUDED_TOPIC_PATTERNS = (
    "бпла", "беспилот", "дрон", "дроны", "дрона", "дронами",
    "воздушн", "тревог", "ракетн", "опасност", "пво",
)
DIGEST_FORMAT_PATTERNS = (
    r"\bдайджест\b",
    r"\bсводк\w*\s+(?:новост\w*|событи\w*)\b",
    r"\b(?:главные|коротко о)\s+новост\w*\b.{0,100}\b(?:за\s+)?(?:день|сутки|недел\w*)\b",
    r"\b(?:главное|итоги|итог)\s+(?:за\s+)?(?:день|сутки|недел\w*)\b",
)
PROGRAM_ANNOUNCEMENT_PATTERNS = (
    r"\b(?:тема|гость|герой|вопросы?)\s+(?:(?:сегодняшн\w*|нов\w*|очередн\w*)\s+)?(?:выпуск\w*\s+)?(?:программ\w*|передач\w*|шоу)\b",
    r"\b(?:в\s+)?(?:новом|сегодняшнем|очередном)\s+выпуске\s+(?:программ\w*|передач\w*|шоу|подкаст\w*)\b",
    r"\b(?:новый|сегодняшний|очередной)\s+выпуск\s+(?:программ\w*|передач\w*|шоу|подкаст\w*)\b",
    r"\b(?:анонс|премьера)\s+(?:нов\w*\s+)?(?:программ\w*|передач\w*|шоу|подкаст\w*)\b",
    r"\bсегодня\s+в\s+(?:программ\w*|передач\w*|эфир\w*)\b",
    r"\b(?:смотрите|слушайте)\s+(?:сегодня\s+)?(?:в\s+)?(?:нов\w*\s+)?(?:выпуск\w*|программ\w*|передач\w*|шоу|эфир\w*)\b",
    r"\b(?:сегодня|завтра)\s+в\s+эфире\b",
)
PET_SPECIES_PATTERN = re.compile(
    r"\b(?:кот\w*|кошк\w*|щен\w*|собак\w*|п[её]с\w*|животн\w*)\b",
    re.IGNORECASE,
)
PET_ADOPTION_PATTERNS = (
    r"\b(?:нужен|нужна|нужно|ищет|ищем|ищут|поиск)\b.{0,70}\b(?:дом|хозя\w*|сем\w*)\b",
    r"\bдом\w*\b.{0,60}\bдля\b.{0,40}\b(?:кот\w*|кошк\w*|щен\w*|собак\w*|п[её]с\w*|животн\w*)\b",
    r"\bпристро\w*\b|\bв\s+добрые\s+руки\b",
    r"\bищет\s+(?:новых\s+)?(?:хозя\w*|сем\w*)\b",
    r"\b(?:заберите|возьмите|подарите)\b.{0,60}\b(?:дом|чудо|сем\w*|тепл\w*|себе|ему|ей)\b",
    r"\bприют\b.{0,60}\bне\s+(?:его|е[ёе])\s+место\b",
)

_QUOTED_NAME_RE = re.compile(r"[«\"]([^»\"]{2,60})[»\"]")
_SCORE_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[:–—-]\s*(\d{1,2})(?!\d)")
_SPORT_TITLE_RE = re.compile(
    r"\b(?:хокке\w*|футбол\w*|баскетбол\w*|волейбол\w*|матч\w*|"
    r"шайб\w*|гол\w*|кхл|плей-?офф)\b",
    re.IGNORECASE,
)
_NAME_ENDINGS = ("иями", "ями", "ами", "ого", "его", "ому", "ему", "ом", "ем", "у", "а", "я", "е", "ы", "и")

LEGACY_FIELDS = frozenset({
    "verification_required",
    "publish_disclaimer_required",
    "disclaimer_required",
    "verification_note",
    "verification_status",
})


def topic_text(value: Any) -> str:
    """Collect editorially relevant text from a post or clustered topic."""
    if not isinstance(value, dict):
        return str(value or "").lower()
    parts = [value.get(key) for key in ("text", "title", "headline", "summary", "description")]
    members = value.get("members", [])
    if isinstance(members, list):
        for member in members:
            if isinstance(member, dict):
                parts.extend(member.get(key) for key in ("text", "title", "headline", "summary"))
                post = member.get("post")
                if isinstance(post, dict):
                    parts.extend(post.get(key) for key in ("text", "title", "headline", "summary"))
    return " ".join(str(part or "").lower() for part in parts)


def is_pet_adoption_request(value: Any) -> bool:
    """Exclude animal rehoming appeals while keeping ordinary animal news."""
    text = topic_text(value).casefold().replace("ё", "е")
    return bool(
        PET_SPECIES_PATTERN.search(text)
        and any(re.search(pattern, text, re.IGNORECASE) for pattern in PET_ADOPTION_PATTERNS)
    )


def is_excluded_topic(value: Any) -> bool:
    text = topic_text(value)
    return (
        any(pattern in text for pattern in EXCLUDED_TOPIC_PATTERNS)
        or any(re.search(pattern, text, re.IGNORECASE) for pattern in DIGEST_FORMAT_PATTERNS)
        or any(re.search(pattern, text, re.IGNORECASE) for pattern in PROGRAM_ANNOUNCEMENT_PATTERNS)
        or is_pet_adoption_request(value)
    )


def sports_match_relation(left_title: Any, right_title: Any) -> bool | None:
    """Return True for the same named teams and score, False for a different opponent.

    None means there is not enough structured match information to decide.
    """
    def signature(value: Any) -> tuple[set[str], set[tuple[int, int]]] | None:
        text = str(value or "").casefold().replace("ё", "е")
        scores = {
            tuple(sorted((int(home), int(away))))
            for home, away in _SCORE_RE.findall(text)
        }
        if not scores or not (_SPORT_TITLE_RE.search(text) or _QUOTED_NAME_RE.search(text)):
            return None

        names = set()
        for quoted in _QUOTED_NAME_RE.findall(text):
            words = re.findall(r"[a-zа-я0-9]+", quoted)
            normalized = []
            for word in words:
                for ending in _NAME_ENDINGS:
                    if word.endswith(ending) and len(word) - len(ending) >= 4:
                        word = word[:-len(ending)]
                        break
                if len(word) >= 4:
                    normalized.append(word)
            if normalized:
                names.add(" ".join(normalized))
        if len(names) < 2:
            return None
        return names, scores

    left = signature(left_title)
    right = signature(right_title)
    if not left or not right:
        return None

    left_names, left_scores = left
    right_names, right_scores = right
    if left_names == right_names:
        return bool(left_scores & right_scores)
    if len(left_names & right_names) == 1:
        # Same club, different opponent: these are separate games, even if
        # the wording and generic match vocabulary are very similar.
        return False
    return None


def is_promotional(value: Any) -> bool:
    text = topic_text(value)
    source_url = ""
    title = ""
    if isinstance(value, dict):
        title = str(value.get("title") or value.get("headline") or value.get("text") or "")
        source_url = str(value.get("source_url") or value.get("primary_url") or value.get("url") or "")
        if not source_url:
            members = value.get("members", [])
            if isinstance(members, list):
                source_url = next(
                    (str(member.get("url") or member.get("source_url")) for member in members
                     if isinstance(member, dict) and (member.get("url") or member.get("source_url"))),
                    "",
                )
    return bool(assess_advertising(text, source_url=source_url, title=title)["excluded"])


def is_low_priority_lifestyle(value: Any) -> bool:
    """Identify generic lifestyle/gossip pieces for a soft score cap, not hard rejection."""
    text = topic_text(value)
    patterns = (
        r"\bинтерес к моде падает\b",
        r"\bшопинг перестал быть событием\b",
        r"\bушедш\w+ бренд\w+ забрал\w+ с собой трафик\b",
        r"\bсыночк\w*[-‑– ]корзиночк\w*\b",
        r"\bзавидн\w+ жених\w*\b",
        r"\bобвенчал\w*\b.{0,100}\bпосле нескольких лет брака\b",
        r"\bпсихолог\w*\b.{0,140}\b(?:жених\w*|муж\w*|мам\w*)\b",
    )
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def clean_legacy_metadata(value: Any) -> Any:
    """Remove obsolete verification gates inherited from old runtime JSON.

    The function is recursive because stale records may be nested in topic
    members. It preserves source facts, metrics, links and current editorial
    status fields.
    """
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if key in LEGACY_FIELDS:
                continue
            if key == "publication_mode" and item == "verification_required":
                continue
            cleaned[key] = clean_legacy_metadata(item)
        return cleaned
    if isinstance(value, list):
        return [clean_legacy_metadata(item) for item in value]
    return value
