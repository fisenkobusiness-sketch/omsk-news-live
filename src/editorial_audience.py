"""Editorial fit for the two local audiences. Scores are explainable heuristics."""
from __future__ import annotations

import re
from typing import Any
from vk_history_rank import historical_hints
from media_review import city_photo_topic

AUDIENCE_POLICY_VERSION = "shared_v4"
_TRAFFIC_LEAD = re.compile(
    r"\b(?:пробк\w*|затор\w*|перекры(?:ли|т\w*|вают)\s+(?:движени\w*|мост\w*|дорог\w*|улиц\w*)|"
    r"(?:движени\w*|мост\w*|дорог\w*)\s+(?:перекры\w*|огранич\w*))\b", re.I
)
_INCIDENT_LEAD = re.compile(
    r"\b(?:дтп|авари(?:я|и|ю|ей|й)|столкнул\w*|наехал\w*|пожар\w*|взрыв\w*)\b", re.I
)
_SERIOUS_HARM = re.compile(r"\b(?:погиб\w*|пострадал\w*|погибш\w*|госпитализ\w*)\b", re.I)


def _primary_event_audience(title: str) -> tuple[str, str] | None:
    """Route by the lead event when traffic impact and an incident overlap."""
    lead = re.sub(r"^\s*(?:г/ж|г|ж)\s*:\s*", "", title, flags=re.I)[:180]
    traffic, incident = _TRAFFIC_LEAD.search(lead), _INCIDENT_LEAD.search(lead)
    if incident and _SERIOUS_HARM.search(lead):
        return "zhest", "Главное событие — происшествие с пострадавшими."
    if not traffic:
        return None
    if incident and incident.start() < traffic.start():
        return "zhest", "Главное событие — происшествие, дорожные последствия вторичны."
    return "golos", "Главное для читателя — пробки или ограничения движения."

# Local life stories need a concrete detail that makes the activity notable.
_LOCAL_LIFE_PLACE = re.compile(r"\b(?:омск\w*|омич\w*|калачинск\w*|черлак\w*|исилькуль\w*)\b", re.I)
_LOCAL_LIFE_ACTIVITY = re.compile(
    r"\b(?:рыбалк\w*|рыбак\w*|рыбач\w*|улов\w*|путешеств\w*|"
    r"мастер\w*|рукодели\w*|волонт[её]р\w*|любител\w*|"
    r"птиц\w*|животн\w*|природ\w*|озер\w*|озёр\w*|"
    r"садовод\w*|вырастил\w*|турист\w*|бегун\w*)\b", re.I
)
_LOCAL_LIFE_DETAIL = re.compile(
    r"\b(?:\d+\s*(?:кг|килограмм\w*|час\w*|суток|дней|метр\w*|см|градус\w*)|"
    r"\d+[- ]градусн\w*|сутки|суток|рекорд\w*|установил\w* рекорд\w*|"
    r"редк\w*|впервые|необычн\w*|сильн\w* мороз\w*)\b", re.I
)


def local_life_evidence(topic: dict[str, Any]) -> bool:
    """Require a local activity and a specific unusual detail together."""
    title, body = _text_parts(topic)
    text = title + " " + body
    return bool(_LOCAL_LIFE_PLACE.search(text) and _LOCAL_LIFE_ACTIVITY.search(text)
                and _LOCAL_LIFE_DETAIL.search(text))


_ANIMAL = re.compile(
    r"\b(?:птиц\w*|животн\w*|ястреб\w*|сокол\w*|сов[аыуеой]\w*|совят\w*|"
    r"лебед\w*|утк\w*|аист\w*|стриж\w*|зайц\w*|зайч\w*|лис[аыуеой]\w*|"
    r"лис[её]нок\w*|ёж\w*|ежа\w*|ежик\w*|кот[аыуеой]\w*|кошк\w*|кот[её]н\w*|"
    r"собак\w*|щен\w*|косул\w*|лос[ьяею]\w*|лось|бобр\w*|нерп\w*)\b", re.I
)
_ANIMAL_RESCUE = re.compile(
    r"\b(?:спасли|спасал\w*|спасти|спасен\w*|спасён\w*|спасли\w*|"
    r"вызволил\w*|вызволить|освободил\w*|освободить|выпустил\w*|"
    r"вытащил\w*|вытащить|вылечил\w*|выпущен\w*)\b", re.I
)
_PET_ADOPTION = re.compile(r"\b(?:пристро\w*|отдам\w*|ищет дом|ищут дом|в добрые руки)\b", re.I)
_HUMAN_RESCUE = re.compile(r"\b(?:от|из-за|от нападения|человек\w*|ребенк\w*|людей|мальчик\w*|девочк\w*)\b", re.I)
_FAILED_RESCUE = re.compile(r"\b(?:не удалось|не смогли|не смог|не смогла)\s+(?:спасти|освободить|вытащить)\b", re.I)


def animal_rescue_evidence(topic: dict[str, Any]) -> bool:
    """Local rescue with visual evidence, suitable for manual editorial review."""
    title, body = _text_parts(topic)
    text = title + " " + body
    if not _LOCAL_LIFE_PLACE.search(text) or _PET_ADOPTION.search(text) or _FAILED_RESCUE.search(text):
        return False
    animals, rescues = list(_ANIMAL.finditer(text)), list(_ANIMAL_RESCUE.finditer(text))
    def related(animal: re.Match[str], rescue: re.Match[str]) -> bool:
        if abs(animal.start() - rescue.start()) > 100:
            return False
        if re.search(r"\bот\s+$", text[max(0, animal.start() - 12):animal.start()]):
            return False
        between = text[min(animal.end(), rescue.end()):max(animal.start(), rescue.start())]
        return not _HUMAN_RESCUE.search(between)
    if not any(related(a, r) for a in animals for r in rescues):
        return False
    for member in topic.get("members") or []:
        if not isinstance(member, dict):
            continue
        post = member.get("post") if isinstance(member.get("post"), dict) else member
        if str(post.get("media_type") or "").casefold() in ("photo", "image", "video"):
            return True
    return str(topic.get("media_type") or "").casefold() in ("photo", "image", "video")


_LOCAL_INCIDENT = re.compile(
    r"\b(?:пожар(?:а|е|ом|ы|ов|у)?|загорел\w*|сгорел\w*|горел\w*|горит|"
    r"возгор\w*|дтп|столкнул\w*|авари(?:я|и|ю|ей|й)|наехал\w*|"
    r"взорвал\w*|взрыв(?:а|е|ом|ы|ов)?|обрушил\w*|обрушени\w*|затопил\w*)\b", re.I
)
_INCIDENT_DETAIL = re.compile(
    r"\b(?:улиц\w*|проспект\w*|трасс\w*|дорог\w*|перекр[её]ст\w*|"
    r"дом(?:а|е|ов|ом)?|здани\w*|кафе|магазин\w*|склад\w*|цех\w*|"
    r"автомобил\w*|машин\w*|автобус\w*|пострад\w*|погиб\w*|эвакуир\w*|"
    r"квартир\w*|подъезд\w*|лес\w*|водител\w*|пассажир\w*)\b", re.I
)
_NON_EVENT = re.compile(
    r"\b(?:учени[ея]\w*|тренировочн\w*|съ[её]мк\w*|в фильме|в сериале|в игре|"
    r"пожар скидок|не было пожара|не произошло дтп|пожарные учения)\b", re.I
)
_EYEWITNESS = re.compile(
    r"\b(?:очевидц\w*|свидетел\w*|читател\w*|подписчик\w*|"
    r"местн\w* жител\w*|жител\w* (?:снял\w*|прислал\w*|поделил\w*)|"
    r"сняли на видео|снял\w* на видео)\b", re.I
)
_CIVIC_SCENE = re.compile(
    r"\b(?:очеред\w*|толп\w*|скоплени\w*|наводнен\w*|затоп\w*|"
    r"сугроб\w*|голол[её]д\w*|пробк\w*|затор\w*|отключ\w*|"
    r"бросились в магазины|размыло|провалил\w*|не убира\w*)\b", re.I
)


def _has_visual_media(topic: dict[str, Any]) -> bool:
    if str(topic.get("media_type") or "").casefold() in ("photo", "image", "video"):
        return True
    for member in topic.get("members") or []:
        if isinstance(member, dict):
            post = member.get("post") if isinstance(member.get("post"), dict) else member
            if str(post.get("media_type") or "").casefold() in ("photo", "image", "video"):
                return True
    return False


def local_incident_evidence(topic: dict[str, Any]) -> bool:
    """A concrete local incident merits review even with a weak forecast."""
    title, body = _text_parts(topic)
    text = title + " " + body
    return bool(_LOCAL_LIFE_PLACE.search(text) and _LOCAL_INCIDENT.search(text)
                and _INCIDENT_DETAIL.search(text) and not _NON_EVENT.search(text))


def eyewitness_media_evidence(topic: dict[str, Any]) -> bool:
    """Local visual reporting of a concrete public scene from eyewitnesses."""
    title, body = _text_parts(topic)
    text = title + " " + body
    return bool(_has_visual_media(topic) and _LOCAL_LIFE_PLACE.search(text)
                and _EYEWITNESS.search(text) and (_CIVIC_SCENE.search(text) or local_incident_evidence(topic))
                and not _NON_EVENT.search(text))


# Each expression describes a kind of story. Repeated words do not add points.
GOLOS_SIGNALS = {
    "transport_service": r"\b(?:маршрут\w*|расписани\w*|проезд\w*|остановк\w*|автобус\w*|трамва\w*|троллейбус\w*)\b",
    "service_change": r"\b(?:подорожа\w*|повыс\w*|повышени\w*|изменят\w*|изменени\w*|отменят\w*|запустят\w*|запустил\w*|открыли|откроют|выйдут|добавят\w*|закроют\w*|отключ\w*|восстанов\w*)\b",
    "utilities": r"\b(?:водоснабж\w*|теплоснабж\w*|отоплен\w*|электроснабж\w*|коммунал\w*|жкх|горяч\w* вод\w*|холодн\w* вод\w*)\b",
    "costs": r"\b(?:тариф\w*|цен[аыуеой]\w*|стоимост\w*|плат[аыуеой]\w*|зарплат\w*|пенси(?:я|и|ю|ей|ям|ях|ями)|пенсионн\w*|пособи\w*|выплат\w*)\b",
    "public_services": r"\b(?:поликлиник\w*|больниц\w*|детсад\w*|школ\w*|мфц|медицин\w*|соцподдерж\w*)\b",
    "policy_effect": r"\b(?:вступит в силу|приняли закон|нов\w* правил\w*|ограничени\w*|запрет\w*|льгот\w*|решени\w* суд\w*)\b",
    "city_infrastructure": r"\b(?:ремонт\w*|строительств\w*|благоустройств\w*|освещени\w*|дорог\w*|мост\w*|двор\w*|пробк\w*|перекрыт\w*)\b",
}
ZHEST_SIGNALS = {
    "incident": r"\b(?:дтп|авари\w*|столкновен\w*|наезд\w*|сбил\w*|переехал\w*|пожар\w*|возгор\w*|загорел\w*|взрыв\w*|обруш\w*)\b",
    "crime": r"\b(?:нападен\w*|избил\w*|драк\w*|краж\w*|украл\w*|уголовн\w*|задержал\w*|обвиня\w*|ограб\w*)\b",
    "harm": r"\b(?:погиб\w*|пострадал\w*|травм\w*|госпитализ\w*|спасли|спасател\w*)\b",
    "eyewitness": r"\b(?:очевидц\w*|свидетел\w*|сняли на видео|снял\w* на видео|по словам местн\w*|омичк\w* рассказа\w*)\b",
    "unusual_story": r"\b(?:необычн\w*|курь[её]з\w*|скандал\w*|конфликт\w*|поссорил\w*|возмущ\w*|не уступил\w*|села на колени|спор из-за)\b",
    "street_problem": r"\b(?:жалуют\w*|пожаловал\w*|без воды|без света|затопил\w*|затоплен\w*|провалил\w*)\b",
}


def _text_parts(topic: dict[str, Any]) -> tuple[str, str]:
    title = str(topic.get("title") or topic.get("headline") or "").casefold().replace("ё", "е")
    body = str(topic.get("text") or topic.get("summary") or topic.get("description") or "")
    if not body:
        members = topic.get("members") or []
        if isinstance(members, list):
            for member in members:
                if isinstance(member, dict):
                    post = member.get("post")
                    record = post if isinstance(post, dict) else member
                    body = str(record.get("text") or record.get("summary") or "")
                    if body:
                        break
    body = body.casefold().replace("ё", "е").strip()
    if not title:
        # The analyzer usually supplies the source post in text without a title.
        first_line = body.split("\n", 1)[0].strip()
        title = re.split(r"(?<=[.!?…])\s+", first_line, maxsplit=1)[0][:220]
    return title[:400], body[:900]


def _fit(title: str, body: str, signals: dict[str, str]) -> tuple[float, list[str]]:
    title_hits = [key for key, pattern in signals.items() if re.search(pattern, title, re.I)]
    body_hits = [key for key, pattern in signals.items() if re.search(pattern, body, re.I)]
    extra = [key for key in body_hits if key not in title_hits]
    score = min(95.0, 20.0 + 20.0 * len(title_hits) + 8.0 * len(extra))
    return score, title_hits + extra


def classify_editorial_audience(
    topic: dict[str, Any], models: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Combine topical fit with a bounded ML preference. Preserve both when appropriate."""
    title, body = _text_parts(topic)
    golos, golos_signals = _fit(title, body, GOLOS_SIGNALS)
    zhest, zhest_signals = _fit(title, body, ZHEST_SIGNALS)
    if local_life_evidence(topic):
        golos_signals.append("local_life")
        golos = max(golos, 60.0)
    # A traffic accident alone should not look like a public transit service update.
    if "transport_service" in golos_signals and "service_change" not in golos_signals:
        golos -= 12
    # Public complaints about daily services can interest both audiences.
    if "street_problem" in zhest_signals and not any(
        key in zhest_signals for key in ("incident", "crime", "harm", "eyewitness", "unusual_story")
    ):
        zhest -= 8

    history = historical_hints(title + " " + body)
    golos += float((history.get("golos") or {}).get("adjustment") or 0)
    zhest += float((history.get("zhest") or {}).get("adjustment") or 0)

    models = models or {}

    def model_score(name: str) -> float | None:
        model = models.get(name)
        if not isinstance(model, dict):
            return None
        score, samples = model.get("priority_score"), model.get("training_samples_3h")
        if isinstance(score, (int, float)) and isinstance(samples, int) and samples >= 30:
            return max(0.0, min(100.0, float(score)))
        return None

    g_model, z_model = model_score("golos"), model_score("zhest")
    adjustment = 0.0
    if g_model is not None and z_model is not None:
        adjustment = max(-8.0, min(8.0, (g_model - z_model) * 0.2))
    g_rank, z_rank = golos + adjustment, zhest - adjustment
    difference = g_rank - z_rank
    if golos >= 52 and zhest >= 52 and abs(difference) < 16:
        audience = "both"
    elif max(golos, zhest) >= 40 and abs(difference) >= 12:
        audience = "golos" if difference > 0 else "zhest"
    elif max(golos, zhest) >= 40 and abs(difference) < 12:
        audience = "both" if min(golos, zhest) >= 36 else (
            "golos" if golos > zhest else "zhest"
        )
    elif g_model is not None and z_model is not None and abs(g_model - z_model) >= 5:
        audience = "golos" if g_model > z_model else "zhest"
    elif g_model is not None and z_model is not None and min(g_model, z_model) >= 60:
        audience = "both"
    elif g_model is not None and g_model >= 60 and z_model is None:
        audience = "golos"
    elif z_model is not None and z_model >= 60 and g_model is None:
        audience = "zhest"
    else:
        audience = "unknown"
    primary = _primary_event_audience(title)
    if local_incident_evidence(topic) and not primary:
        audience, reason = "zhest", "Конкретное местное происшествие."
    elif animal_rescue_evidence(topic):
        audience, reason = "golos", "Местная история о спасении животного с фото или видео."
        golos = max(golos, 65.0)
    elif eyewitness_media_evidence(topic) and not primary:
        audience, reason = "golos", "Местная история с фото или видео очевидцев."
    elif city_photo_topic(topic):
        audience, reason = "golos", "Фотографии Омска для ручного отбора в «Голос Омска»."
        golos = max(golos, 65.0)
    elif primary:
        audience, reason = primary
    else:
        reason = "По совокупности тематических признаков и прогноза аудитории."
    return {
        "audience": audience,
        "reason": reason,
        "policy_version": AUDIENCE_POLICY_VERSION,
        "fit_scores": {"golos": round(golos, 1), "zhest": round(zhest, 1)},
        "signals": {"golos": golos_signals, "zhest": zhest_signals},
        "ml_adjustment": round(adjustment, 1),
        "historical_hints": history,
    }


def editorial_audience_for(topic: dict[str, Any]) -> dict[str, Any]:
    """Reuse the predictor's decision for every consumer of the published queue."""
    prediction = topic.get("prediction") or {}
    cached = prediction.get("editorial_audience")
    if isinstance(cached, dict) and cached.get("policy_version") == AUDIENCE_POLICY_VERSION:
        return cached
    return classify_editorial_audience(topic, prediction.get("audience_model_predictions") or {})
