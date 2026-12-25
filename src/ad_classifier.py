"""Local, explainable advertising assessment and feedback-trained text model."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
FEEDBACK_FILE = RUNTIME / "ad_filter_feedback.jsonl"
AUDIT_FILE = RUNTIME / "ad_filter_audit.jsonl"
PUBLISHED_FILE = ROOT / "PUBLISHED_TOPICS.json"

# These user-confirmed examples initialize the model. New examples come from
# explicit Telegram feedback; ordinary '-' rejections are not treated as ads.
SEED_AD_TEXTS = (
    "Клиника диагностика зрения акция 2 по цене 1 стоимость вместо 5600 "
    "пишите в чат звоните акция действует до консультация специалиста",
    "Мегафон улучшить качество связи сохранить привычные условия перейти "
    "от любого оператора предложение связь тариф",
    "Наша Гордость 0+ пятый сезон 6 игра 1/4 финала новый выпуск "
    "смотрите в выпуске команды школа",
    "Пригласил(-а) вас в группу Отдам даром детское Омск подписано "
    "12 ваших контактов max.ru/join",
    "Бизнес Баттл первый сезон победители призы от правительства "
    "при поддержке губернатор отметил высокий интерес предпринимателей "
    "развитие бизнеса",
    "Дарим сертификат Ozon номиналом 2000 рублей успей принять участие",
)

EXPLICIT_AD = re.compile(
    r"(?:#\s*реклам\w*|\b(?:на правах рекламы|рекламный материал|"
    r"партнёрский материал|партнерский материал|спонсорский материал|"
    r"о рекламодателе|об рекламодателе|маркировка рекламы)\b|\berid\s*:)",
    re.IGNORECASE,
)
OFFER = re.compile(
    r"\b(?:распродаж\w*|скидк\w*|промокод\w*|спецпредложен\w*|"
    r"специальн\w+ предложен\w*|\d+\s+по\s+цене\s+\d+|"
    r"вместо\s+\d[\d\s.,]*)\b",
    re.IGNORECASE,
)
PRICE_COMPARISON = re.compile(
    r"\b\d[\d\s.,]*\s*(?:₽|руб\w*)\b.{0,50}\bвместо\b|"
    r"\bвместо\s+\d[\d\s.,]*\s*(?:₽|руб\w*)",
    re.IGNORECASE,
)
SALES_CTA = re.compile(
    r"\b(?:купить|покупайте|закажите|оформите заказ|запишитесь|"
    r"записывайтесь|оставьте заявку|пишите в чат|звоните|позвоните|"
    r"напишите нам|приходите с другом|успейте принять участие)\b",
    re.IGNORECASE,
)
COMMERCIAL_COPY = re.compile(
    r"\b(?:при\s+покупк\w*|в\s+наших\s+салон\w*|в\s+коллекци\w*|"
    r"выбирайте|ассортимент\w*|больше\s+скидок|представлен\w*\s+на\s+сайт\w*|"
    r"в\s+наличи\w*|оформите\s+покупк\w*)\b",
    re.IGNORECASE,
)
REPORTING_CONTEXT = re.compile(
    r"\b(?:полици\w*|мвд|следовател\w*|прокуратур\w*|мошенник\w*|"
    r"предупредил\w*|возбудил\w*\s+дело|по\s+данным\s+следств\w*)\b",
    re.IGNORECASE,
)
GIVEAWAY = re.compile(
    r"\bрозыгрыш\w*\b|"
    r"\b(?:разыгрыва(?:ем|ет|ют|ется|ются|ть)|разыгра(?:ем|ет|ют|ть)|дарим|подарим|подарю|раздаем|раздадим)\b"
    r"[\s\S]{0,180}\b(?:сертификат\w*|приз\w*|подар\w*|билет\w*|абонемент\w*|"
    r"приглашен\w*|подписк\w*|мерч\w*|ozon|руб\w*)\b|"
    r"\b(?:сертификат\w*|приз\w*|подар\w*|билет\w*|абонемент\w*|приглашен\w*|"
    r"подписк\w*|мерч\w*|ozon|руб\w*)\b"
    r"[\s\S]{0,180}\b(?:розыгрыш\w*|разыгрыва(?:ем|ет|ют|ется|ются|ть)|дарим|подарим|участвуй\w*|участвовать)\b|"
    r"\bпобедител\w*\b[\s\S]{0,100}\b(?:получит\w*|выигра\w*|заберет)\b"
    r"[\s\S]{0,140}\b(?:сертификат\w*|приз\w*|подар\w*|билет\w*|абонемент\w*|"
    r"приглашен\w*|подписк\w*|мерч\w*|ozon)\b|"
    r"\b(?:участвуй\w*|участвовать|участие|подписывайтесь|сделайте\s+репост)\b"
    r"[\s\S]{0,120}\b(?:сертификат\w*|приз\w*|подар\w*|билет\w*|абонемент\w*|"
    r"приглашен\w*|подписк\w*|мерч\w*|ozon)\b",
    re.IGNORECASE,
)
COMPLETED_CONTEST = re.compile(
    r"\b(?:итог\w*|результат\w*|завершил\w*|завершен\w*|вручил\w*|наградил\w*)\b"
    r".{0,120}\b(?:конкурс\w*|розыгрыш\w*|победител\w*|призер\w*|подарк\w*)\b|"
    r"\b(?:конкурс\w*|розыгрыш\w*)\b.{0,100}\b(?:завершен\w*|завершил\w*|итог\w*|результат\w*)\b",
    re.IGNORECASE,
)
ACTIVE_GIVEAWAY = re.compile(
    r"\b(?:разыгрыва(?:ем|ет|ют|ется|ются|ть)|разыграем|дарим|подарим|раздаем|раздадим|"
    r"участвуйте|участвуй\w*|сделайте\s+репост|условия\s+участия)\b|"
    r"\b(?:нов\w*|очередн\w*|старт\w*|начал\w*|проводим)\s+(?:в\s+)?розыгрыш\w*\b|"
    r"\bрозыгрыш\w*\s+(?:старт\w*|начал\w*|подар\w*)\b",
    re.IGNORECASE,
)
GIVEAWAY_SUBSCRIBE = re.compile(r"\b(?:подпишись|подпишитесь|подписаться|подписывайтесь)\b", re.I)
GIVEAWAY_ENTER = re.compile(r"\b(?:участвуй(?:те)?|участвовать|участник\w*|кнопк\w*\s+участвовать)\b", re.I)
GIVEAWAY_DRAW = re.compile(r"\b(?:разыгрыва(?:ем|ет|ют)|разыгра(?:ем|ет|ют)|дарим|дарят|подарим)\b", re.I)
GIVEAWAY_RESULTS = re.compile(r"\b(?:итог\w*|победител\w*|результат\w*)\b", re.I)
PROVIDER = re.compile(
    r"\b(?:клиник\w*|медицинск\w+ центр\w*|стоматолог\w*|"
    r"салон\w*|магазин\w*|компани\w*|сервис\w*|оператор\w* связ\w*|"
    r"интернет[- ]магазин\w*|образовательн\w+ центр\w*)\b",
    re.IGNORECASE,
)
CONTACT = re.compile(
    r"(?:\+?\d(?:[ ()-]*\d){9,14}(?!\d)|\b(?:vk\.me|wa\.me|t\.me)/\S+|"
    r"\bпишите\s+в\s+(?:личные\s+)?сообщени\w*)",
    re.IGNORECASE,
)
DEADLINE = re.compile(
    r"\b(?:скидк\w*|предложени\w*|распродаж\w*)\b.{0,60}\b(?:до\s+\d|только\s+до|успей\w*)\b|"
    r"\bдейству\w*\s+до\s+\d",
    re.IGNORECASE,
)
GROUP_INVITE = re.compile(
    r"\bпригласил\s*\(\s*-?а\s*\)\s*вас\s+в\b|"
    r"\b(?:вступайте\s+в|присоединяйтесь\s+к)\s+(?:групп\w*|сообществ\w*|канал\w*)\b",
    re.IGNORECASE,
)
CONTACT_SOCIAL_PROOF = re.compile(r"\bподписано\s+\d+\s+ваших\s+контакт\w*\b", re.I)
PROGRAM_EPISODE = re.compile(
    r"\b(?:\d+\s*[-–—]?\s*(?:й|я|е)?\s+сезон\w*|"
    r"\d+\s*[-–—]?\s*(?:я|й|е)?\s+серия\w*|"
    r"\d+\s*[-–—]?\s*(?:я|й|е)?\s+игра\w*|"
    r"\d+\s*[/\\]\s*\d+\s+финал\w*|(?:новом|новый|новая)\s+выпуск\w*)\b",
    re.I,
)
PROGRAM_CTA = re.compile(r"\b(?:смотрите|посмотрите|смотреть)\b.{0,50}\b(?:выпуск\w*|эфир\w*|программ\w*)\b", re.I)
CORPORATE_SUPPORT = re.compile(
    r"\b(?:при|благодаря)\s+поддержк\w*\b.{0,100}\b"
    r"(?:предприяти\w*|компани\w*|корпораци\w*|бренд\w*|завод\w*|холдинг\w*|банк\w*)\b",
    re.I,
)
BRANDED_MEDIA = re.compile(r"\b(?:видеопроект\w*|спецпроект\w*|брендированн\w+\s+проект\w*|имиджев\w+\s+проект\w*)\b", re.I)
MEDIA_CROSS_PROMO = re.compile(
    r"\b(?:наши\s+)?коллег\w*\s+(?:с|из)\s+[^.!?]{0,80}\b"
    r"(?:запуска\w*|запуст\w*|анонсир\w*|представля\w*|приглаша\w*|премьера|старту\w*)\b"
    r"[^.!?]{0,120}\b(?:спецвыпуск\w*|спецпроект\w*|проект\w*|программ\w*|передач\w*)\b",
    re.I,
)
POSITIVE_PR = re.compile(r"\b(?:меня\w*|преображ\w*|обновлени\w*|развити\w*|возможност\w*\s+для\s+развити\w*|культурн\w+\s+облик\w*)\b", re.I)
GOVERNMENT = re.compile(r"\b(?:губернатор\w*|мэр\w*|правительств\w*|администраци\w*)\b", re.I)
OFFICIAL_PRAISE = re.compile(r"\b(?:отметил\w*|подчеркнул\w*|высоко оценил\w*|похвалил\w*)\b", re.I)
GOVERNMENT_SUPPORT = re.compile(r"\bпри поддержк\w*\b.{0,100}\b(?:правительств\w*|администраци\w*|мэри\w*)\b", re.I)
BUSINESS = re.compile(r"\b(?:бизнес\w*|предпринимател\w*|стартап\w*|инвестиц\w*|финансов\w+ модел\w*)\b", re.I)
AWARD = re.compile(r"\b(?:конкурс\w*|баттл\w*|победител\w*|финалист\w*|наград\w*|перв\w+ сезон\w*)\b", re.I)
TELCO_PITCH = re.compile(
    r"\b(?:мобильн\w* связ\w*|качеств\w+ связ\w*|оператор\w* связ\w*|тариф\w*)\b.{0,140}"
    r"\b(?:сохранить|перейти|перевести)\b.{0,70}\b(?:номер|услови\w*|тариф\w*)\b",
    re.I,
)
TOKEN_RE = re.compile(r"[a-zа-яё]{3,}|\d+\s+по\s+цене\s+\d+", re.I)
PHONE_RE = re.compile(r"(?<!\d)\+?\d(?:[ ()-]*\d){9,14}(?!\d)")
STOPWORDS = frozenset("и в во не на я мы вы он она они оно это как что по для от до за с к у из о об или но же бы ли же весь все их его ее при над под если уже еще".split())
MIN_AD_EXAMPLES = 5
MIN_NON_AD_EXAMPLES = 20
MODEL_THRESHOLD = 0.98
RULE_THRESHOLD = 0.70


def _features(text: str) -> set[str]:
    words = [w.casefold().replace("ё", "е") for w in TOKEN_RE.findall(text)]
    words = [w for w in words if w not in STOPWORDS]
    result = set(words)
    result.update(f"{a}_{b}" for a, b in zip(words, words[1:]))
    return result


def _clean_training_text(value: str) -> str:
    value = PHONE_RE.sub(" PHONE ", str(value or ""))
    value = re.sub(r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b", " EMAIL ", value, flags=re.I)
    return " ".join(value.split())[:4000]


def _seed_examples() -> list[tuple[str, int, str]]:
    return [(text, 1, "seed-ad-" + str(i)) for i, text in enumerate(SEED_AD_TEXTS)]


def _load_examples() -> tuple[list[tuple[str, int, str]], tuple[int, int]]:
    feedback_stat = FEEDBACK_FILE.stat().st_mtime_ns if FEEDBACK_FILE.exists() else 0
    registry_stat = PUBLISHED_FILE.stat().st_mtime_ns if PUBLISHED_FILE.exists() else 0
    key = (feedback_stat, registry_stat)
    global _EXAMPLES_CACHE_KEY, _EXAMPLES_CACHE
    if _EXAMPLES_CACHE_KEY == key:
        return _EXAMPLES_CACHE, key

    examples = _seed_examples()
    seen = {key for _, _, key in examples}
    if PUBLISHED_FILE.exists():
        try:
            registry = json.loads(PUBLISHED_FILE.read_text(encoding="utf-8"))
            for item in registry.get("topics", []):
                status = item.get("status")
                label = item.get("ad_label")
                if label is True:
                    label = 1
                elif label is False or status == "published":
                    label = 0
                else:
                    continue
                text = _clean_training_text(f"{item.get('title', '')} {item.get('story_text', '')}")
                source_url = str(item.get("source_url") or "")
                identity = source_url or hashlib.sha256(text.encode("utf-8")).hexdigest()
                example_key = f"registry:{identity}:{label}"
                if text and example_key not in seen:
                    examples.append((text, int(label), example_key))
                    seen.add(example_key)
        except (OSError, ValueError, TypeError):
            pass
    if FEEDBACK_FILE.exists():
        try:
            with FEEDBACK_FILE.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    label = item.get("label")
                    text = _clean_training_text(item.get("text", ""))
                    identity = str(item.get("source_url") or item.get("key") or "")
                    example_key = f"feedback:{identity}:{label}"
                    if label in (0, 1) and text and example_key not in seen:
                        examples.append((text, int(label), example_key))
                        seen.add(example_key)
        except OSError:
            pass
    _EXAMPLES_CACHE_KEY = key
    _EXAMPLES_CACHE = examples
    return examples, key


_EXAMPLES_CACHE_KEY: tuple[int, int] | None = None
_EXAMPLES_CACHE: list[tuple[str, int, str]] = []
_MODEL_CACHE_KEY: tuple[int, int] | None = None
_MODEL_CACHE: dict[str, Any] | None = None


def _trained_model() -> dict[str, Any] | None:
    global _MODEL_CACHE_KEY, _MODEL_CACHE
    examples, key = _load_examples()
    if _MODEL_CACHE_KEY == key:
        return _MODEL_CACHE
    positive = [text for text, label, _ in examples if label == 1]
    negative = [text for text, label, _ in examples if label == 0]
    if len(positive) < MIN_AD_EXAMPLES or len(negative) < MIN_NON_AD_EXAMPLES:
        _MODEL_CACHE_KEY, _MODEL_CACHE = key, None
        return None

    positive_df: Counter[str] = Counter()
    negative_df: Counter[str] = Counter()
    for text in positive:
        positive_df.update(_features(text))
    for text in negative:
        negative_df.update(_features(text))
    vocabulary = {
        token for token in positive_df.keys() | negative_df.keys()
        if positive_df[token] + negative_df[token] >= 2
    }
    if not vocabulary:
        _MODEL_CACHE_KEY, _MODEL_CACHE = key, None
        return None
    _MODEL_CACHE = {
        "positive_df": positive_df,
        "negative_df": negative_df,
        "positive_n": len(positive),
        "negative_n": len(negative),
        "vocabulary": vocabulary,
    }
    _MODEL_CACHE_KEY = key
    return _MODEL_CACHE


def _model_probability(text: str) -> float | None:
    model = _trained_model()
    if not model:
        return None
    present = _features(text) & model["vocabulary"]
    if not present:
        return 0.5
    pos_n, neg_n = model["positive_n"], model["negative_n"]
    log_odds = 0.0
    for token in present:
        p_ad = (model["positive_df"][token] + 1) / (pos_n + 2)
        p_news = (model["negative_df"][token] + 1) / (neg_n + 2)
        log_odds += max(-1.5, min(1.5, math.log(p_ad / p_news)))
    log_odds = max(-20.0, min(20.0, log_odds / math.sqrt(len(present)) * 2.0))
    return 1.0 / (1.0 + math.exp(-log_odds))


def _assessment(text: str) -> dict[str, Any]:
    text = " ".join(str(text or "").casefold().replace("ё", "е").split())
    reasons: list[str] = []
    score = 0.0
    explicit = bool(EXPLICIT_AD.search(text))
    offer = bool(OFFER.search(text) or PRICE_COMPARISON.search(text))
    cta = bool(SALES_CTA.search(text))
    provider = bool(PROVIDER.search(text))
    contact = bool(CONTACT.search(text))
    deadline = bool(DEADLINE.search(text))
    commercial_copy = bool(COMMERCIAL_COPY.search(text))
    reporting_context = bool(REPORTING_CONTEXT.search(text))
    giveaway_mechanics = bool(
        GIVEAWAY_ENTER.search(text) and (
            GIVEAWAY_SUBSCRIBE.search(text) and (GIVEAWAY_DRAW.search(text) or GIVEAWAY_RESULTS.search(text))
            or GIVEAWAY_DRAW.search(text) and GIVEAWAY_RESULTS.search(text)
        )
    )
    giveaway = (bool(GIVEAWAY.search(text)) or giveaway_mechanics) and (
        not COMPLETED_CONTEST.search(text) or bool(ACTIVE_GIVEAWAY.search(text)) or giveaway_mechanics
    )
    social_invite = bool(GROUP_INVITE.search(text) and CONTACT_SOCIAL_PROOF.search(text))
    program_promo = bool(
        re.search(r"\(\s*0\s*\+\s*\)", text)
        and PROGRAM_EPISODE.search(text)
        and PROGRAM_CTA.search(text)
    )
    corporate_advertorial = bool(
        CORPORATE_SUPPORT.search(text)
        and BRANDED_MEDIA.search(text)
        and POSITIVE_PR.search(text)
    )
    official_business_promo = bool(
        BUSINESS.search(text) and AWARD.search(text) and GOVERNMENT.search(text)
        and OFFICIAL_PRAISE.search(text) and GOVERNMENT_SUPPORT.search(text)
    )
    telco_pitch = bool(TELCO_PITCH.search(text))
    media_cross_promo = bool(MEDIA_CROSS_PROMO.search(text))

    for matched, points, reason in (
        (explicit, 1.0, "есть прямая маркировка рекламы или спонсорства"),
        (offer, 0.34, "есть коммерческая акция, скидка или цена до/после"),
        (cta, 0.24, "есть призыв купить, записаться или связаться"),
        (provider, 0.14, "назван поставщик услуги или товара"),
        (contact, 0.08, "указан прямой контакт для обращения"),
        (deadline, 0.08, "у предложения есть срок действия"),
    ):
        if matched:
            score += points
            reasons.append(reason)
    if (
        offer and provider and (cta or commercial_copy or deadline)
        and not reporting_context
    ):
        score = max(score, 0.78)
        reasons.append("скидка связана с продавцом и условиями покупки")
    if giveaway and not reporting_context:
        score = max(score, 0.96)
        reasons.append("анонс или продвижение розыгрыша")
    if social_invite:
        score = max(score, 0.98)
        reasons.append("приглашение в группу подкреплено числом подписанных контактов")
    if program_promo:
        score = max(score, 0.95)
        reasons.append("возрастная маркировка, выпуск/сезон и приглашение посмотреть")
    if corporate_advertorial:
        score = max(score, 0.92)
        reasons.append("корпоративная поддержка сочетается с позитивным имиджевым видеопроектом")
    if official_business_promo:
        score = max(score, 0.92)
        reasons.append("бизнес-конкурс продвигается через поддержку и похвалу властей")
    if telco_pitch:
        score = max(score, 0.86)
        reasons.append("предложение оператора связи с обещанием сохранить условия/номер")
    if media_cross_promo:
        score = max(score, 0.96)
        reasons.append("перекрёстное продвижение медиапроекта или спецвыпуска")
    score = min(1.0, score)
    model_probability = _model_probability(text)
    strong_signal_count = sum((explicit, offer, cta, provider, contact, commercial_copy, social_invite, program_promo, corporate_advertorial, official_business_promo, telco_pitch, media_cross_promo))
    model_confirms = bool(
        model_probability is not None
        and model_probability >= MODEL_THRESHOLD
        and strong_signal_count >= 3
        and score >= 0.55
    )
    excluded = explicit or score >= RULE_THRESHOLD or model_confirms
    return {
        "excluded": excluded,
        "score": round(max(score, model_probability or 0.0) if model_confirms else score, 3),
        "rule_score": round(score, 3),
        "model_probability": round(model_probability, 3) if model_probability is not None else None,
        "risk": "high" if excluded else (
            "review" if score >= 0.30 or (model_probability or 0.0) >= 0.90 else "low"
        ),
        "signals": reasons,
        "training_positive": sum(label == 1 for _, label, _ in _load_examples()[0]),
        "training_negative": sum(label == 0 for _, label, _ in _load_examples()[0]),
    }


_AUDIT_KEYS: set[str] | None = None


def _audit_decision(text: str, assessment: dict[str, Any], source_url: str, title: str) -> None:
    global _AUDIT_KEYS
    if (
        assessment["rule_score"] < 0.30
        and (assessment["model_probability"] or 0.0) < 0.90
        and not assessment["excluded"]
    ):
        return
    RUNTIME.mkdir(parents=True, exist_ok=True)
    if _AUDIT_KEYS is None:
        keys: set[str] = set()
        if AUDIT_FILE.exists():
            try:
                with AUDIT_FILE.open(encoding="utf-8") as handle:
                    for line in deque(handle, maxlen=10000):
                        try:
                            key = json.loads(line).get("key")
                            if key:
                                keys.add(key)
                        except json.JSONDecodeError:
                            pass
            except OSError:
                pass
        _AUDIT_KEYS = keys
    identity = source_url or hashlib.sha256(text.casefold().encode("utf-8")).hexdigest()
    key = hashlib.sha256(f"{identity}:{title}".encode("utf-8")).hexdigest()
    if key in _AUDIT_KEYS:
        return
    _AUDIT_KEYS.add(key)
    entry = {
        "key": key,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_url": source_url,
        "title": title[:240],
        "decision": "excluded" if assessment["excluded"] else "review",
        "score": assessment["score"],
        "rule_score": assessment["rule_score"],
        "model_probability": assessment["model_probability"],
        "signals": assessment["signals"],
    }
    try:
        with AUDIT_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def assess_advertising(value: str, *, source_url: str = "", title: str = "") -> dict[str, Any]:
    assessment = _assessment(value)
    _audit_decision(value, assessment, source_url, title)
    return assessment


def record_feedback(value: str, label: int, *, source_url: str = "", title: str = "") -> None:
    if label not in (0, 1):
        return
    text = _clean_training_text(value)
    if not text:
        return
    RUNTIME.mkdir(parents=True, exist_ok=True)
    identity = source_url or hashlib.sha256(text.casefold().encode("utf-8")).hexdigest()
    key = hashlib.sha256(f"{identity}:{label}".encode("utf-8")).hexdigest()
    if FEEDBACK_FILE.exists():
        try:
            with FEEDBACK_FILE.open(encoding="utf-8") as handle:
                for line in deque(handle, maxlen=20000):
                    try:
                        if json.loads(line).get("key") == key:
                            return
                    except json.JSONDecodeError:
                        pass
        except OSError:
            pass
    entry = {
        "key": key,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "label": label,
        "source_url": source_url,
        "title": str(title or "")[:240],
        "text": text,
    }
    with FEEDBACK_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
