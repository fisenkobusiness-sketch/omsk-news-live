# -*- coding: utf-8 -*-
"""
Первичный редакционный анализ.
Классификация контента:
- news / incident / social_story / help_request / opinion / advertising / nonlocal
- просьбы найти дом, сборы, помощь животным и людям не попадают
  в "ВИРУСНЫЙ СИГНАЛ" новостной очереди
"""

import json, re, sys
from functools import lru_cache
from pathlib import Path

# Prefer UTF-8; if the host console is legacy, console_print below falls back safely.
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    except Exception:
        pass


def console_print(message):
    """Print without allowing a legacy Windows console to crash the process."""
    text = str(message)
    try:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        text.encode(encoding)
        print(text, flush=True)
    except (UnicodeEncodeError, LookupError):
        print(text.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
from datetime import datetime, timedelta, timezone

from metrics import aggregate_topic_stats, topic_age_hours
from media_review import has_event_detail

INPUT=Path("runtime/vk_today.json")
OUTPUT=Path("runtime/editor_queue.json")
OMSK_TZ = timezone(timedelta(hours=6), name="Asia/Omsk")

OFFICIAL_POS=[
 r"\bпрокуратур\w*\s+(?:сообщил|заявил|выявил|проверил|установил|внёс|вынес|потребовал)",
 r"\bпо данным прокуратур\w*", r"\bследственн\w+\s+комитет\w*\s+(?:сообщил|начал|возбудил|проводит|расследует)",
 r"\bск\s+(?:сообщил|начал|возбудил|проводит|расследует)", r"\bмчс\s+(?:сообщил|предупредил|рассказал)",
 r"\bгибдд\s+(?:сообщил|предупредил|рассказал)", r"\bсуд\s+(?:вынес|назначил|арестовал|приговорил|рассмотрел)",
 r"\bадминистраци\w*\s+(?:сообщил|рассказал|объявил|предупредил)",
 r"\bправительств\w+\s+омск\w*\s+(?:сообщил|объявил|утвердил|принял)",
 r"\bофициально\s+(?:сообщил|подтвердил|заявил)",
 r"\b(?:приказ|распоряжени\w*)\s+(?:подписал|подписано|утвержд\w*)",
 r"\b(?:мэрия|администраци\w*|департамент\w*)\s+(?:сообщил|заявил|подтвердил|объявил|сообщает)",
 r"\b(?:директор|руководител\w*)\s+(?:департамент\w*|администраци\w*)\s+(?:подписал|утвердил)",
 r"\bсоответствующ\w+\s+(?:приказ|распоряжени\w*)",
 r"\bпо данным следств\w*",
 r"\bпо данным ск\b",
 r"\bпо данным полиции\b",
 r"\bпо данным мвд\b",
 r"\bпо данным угмс\b",
 r"\bпо данным ведомств\w*",
 r"\bследств\w*\s+(?:установил|сообщил|выясняет|расследует)",
 r"\bобь-иртышск\w+\s+угмс",
 r"\bугмс\b"
]
OFFICIAL_NEG=[r"официальн\w*\s+информаци\w*\s+(?:пока\s+)?(?:нет|не\s+поступ)",
              r"официальн\w*\s+информаци\w*\s+не\s+(?:подтвержден|поступил)",
              r"официальн\w*\s+подтверждени\w*\s+нет",
              r"официальн\w*\s+информаци\w*.*?пока\s+не\s+поступ"]
REGIONAL=["om1","om1.ru","ngs55","superomsk","kvnews","омскинформ","omskinform",
 "lenta novostey","лента новостей омск","gtrk irtysh","гтрк иртыш","novy omsk",
 "новый омск","aif omsk","аиф омск","omskregion.info","sibir041","omsk55","омсми"]
NONLOCAL=["иркутской области","иркутск","краснодарского края","краснодар","бурятии","бурятия",
 "москва","москве","санкт-петербург","екатеринбург","тюмени","тюменской области",
 "новосибирске","новосибирской области","красноярске","красноярского края"]
OMSK=["омск","омской области","омская область","омском","омские","омский","тара","калачинск","исилькуль"]

OPINION=["наш любимый омск","бравурных репортажей","можете задонатить","по большому секрету",
 "прорывная команда","клоунада","позор","авангардный рывок","только вот незадача",
 "пропиаренных","какие плюшки","омичей травят","а где эти","ну и да, если кто",
 "давайте подумаем","разве можно так относиться","куда смотрят инспекторы"]
HELP=["просьба о помощи","к кому обращаться","что нам делать","может кто видел","может кто-нибудь видел",
 "хотел бы найти владельца","хотел найти владельца","нужны записи","есть записи с видео регистратора",
 "есть записи с видеорегистратора","записи с видео регистратора","опубликуйте, пожалуйста", "опубликуйте пожалуйста", "уважаемые автолюбители", "огромная просьба", "пожалуйста, напишите", "пожалуйста напишите", "прошу найти", "просим найти", "нужны записи", "записи видеорегистратора", "если у кого-то есть запись", "если у кого есть запись", "ищем очевидцев", "найти очевидцев", "поиск очевидцев", "просьба откликнуться", "опубликуйте, пожалуйста", "ищет дом","ищет хозяина","ищет хозяев","нужен дом","нужен хозяин","нужны хозяева",
 "заберите домой","готовы забрать","опубликуйте, пожалуйста","огромная просьба","нужны записи",
 "записи видеорегистратора","если у кого-то есть запись","ищем очевидцев","просьба откликнуться","возьмите домой","приют","передержк","нужна помощь",
 "нужна финансовая помощь","сбор средств","собрать деньги","помочь животн","помочь собак",
 "помочь кошк","сделайте репост","репост — шанс","репост это шанс"]
COMPLAINT=["жители жалуются","жители пожаловались","омичи жалуются","омичи пожаловались",
 "жалоба жителей","сообщают жители","по словам жителей","очевидцы сообщают",
 "вопрос к гаи","куда смотрят инспекторы","сколько это будет продолжаться",
 "почему нет","почему отключили","не работает","не убирают","не убрали",
 "льётся вода","течёт вода","нет отопления","нет горячей воды","нет газа",
 "дети мёрзнут","всё перекопали","разве можно так относиться"]

NEWS=["произош","произошла","произошло","сообщил","сообщили","задержан","задержали",
 "возбуждено уголовное дело","уголовное дело","погиб","погибла","погибли","умер","умерла",
 "пожар","загорелся","авари","дтп","столкнул","суд","приговор","арестовал","взрыв",
 "выброс","превысил норм","тариф","отключ","закрыли","открыли","введут","изменят",
 "проверка","прокуратура","следственный комитет","мчс","гибдд","администрация"]

@lru_cache(maxsize=4096)
def norm(x): return re.sub(r"\s+"," ",str(x).lower()).strip()

@lru_cache(maxsize=4096)
def text_signature(text):
    n=norm(text)
    words=frozenset(re.findall(r"[а-яёa-z0-9]{4,}",n))
    nums=frozenset(re.findall(r"\b\d+(?:[.,]\d+)?\b",n))
    anchors=frozenset(x for x in
      ["прокуратур","мчс","гибдд","суд","погиб","умер","пожар","авари","выброс","тариф","мошен",
       "школ","столов","возгора","теплотрас","кипят"] if x in n)
    return n,words,nums,anchors
def text_of(p):
    for k in ("text","description","content","post_text","message"):
        if p.get(k): return str(p[k])
    return ""
def source_of(p):
    for k in ("source","group","group_name","community","author","from"):
        if p.get(k): return str(p[k])
    return ""
def has(t,a): return any(x in norm(t) for x in a)
def rx(t,a): return any(re.search(x,t,re.I) for x in a)

from editorial_rules import clean_legacy_metadata, is_excluded_topic, is_promotional

def excluded_topic(t):
    return is_excluded_topic(t)

def promotional_ad(t):
    return is_promotional(t)


def classify(p):
    t=norm(text_of(p)); s=norm(source_of(p))
    # Official attribution is a source note, not a ranking bonus.
    # A mere mention of a department/police does not make the story official:
    # require an explicit reporting/attribution phrase from OFFICIAL_POS.
    official = not rx(t, OFFICIAL_NEG) and rx(t, OFFICIAL_POS)
    media=p.get("source_type") in ("regional_media","telegram") or any(x in s or x in t for x in REGIONAL)

    nonlocal_hit=has(t,NONLOCAL); omsk_hit=has(t,OMSK)
    explicit_omsk=omsk_hit and nonlocal_hit
    excluded=excluded_topic(t)
    ad=promotional_ad(p); opinion=has(t,OPINION)
    # Pet adoption classifieds with a contact phone are not news.
    phone_contact = bool(re.search(r"(?:\+?7|8)?\s*\(?\d{3}\)?[\s-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}", t))
    animal_listing = bool(re.search(r"(?:пристро\w*|отда\w*\s+(?:в\s+добрые\s+руки|кот\w*|кош\w*|животн\w*)|ищ\w*\s+дом|забрать\s+домой|кот\w*\s+барсик)", t, re.I))
    personal_listing = phone_contact and animal_listing
    help_req_raw=personal_listing or has(t,HELP) or bool(re.search(r"(?:опубликуйте|огромная просьба|просьба о помощи|к кому обращаться|что нам делать|может кто(?:-нибудь)? видел|пожалуйста.{0,25}(?:запис|напиш|отклик)|просим|прошу|хотел(?: бы)? найти).{0,160}(?:очевидц|видеорегистратор|запис|помощь|владельц)", t, re.I))
    # Просьба о помощи внутри уже состоявшегося события не превращает
    # саму новость в "не новость". Например: "пропал человек, нужны записи".
    event_in_help = has(t, ["пропал","пропала","пропали","разыскива","погиб","погибла","погибли","умер","пожар","дтп","авари","столкнул","задержан","возбуждено уголовное дело"])
    help_req = help_req_raw and not event_in_help
    # Просьба о помощи/поиске свидетелей не становится официальной новостью
    # только из-за упоминания ГИБДД, полиции, МЧС и т.п.
    if help_req:
        official = False
    # Риторические/оценочные публикации: не считаем их новостями только из-за цифр или названий ведомств.
    opinion = opinion or bool(re.search(r"(?:\?|!!!).*(?:где|почему|зачем|какие|сколько|разве|куда)", t, re.I))
    complaint=has(t,COMPLAINT)
    news_signal=has(t,NEWS)

    if excluded: typ="excluded_topic"
    elif ad: typ="advertising"
    elif opinion: typ="opinion"
    elif help_req: typ="help_request"
    elif nonlocal_hit and not explicit_omsk: typ="nonlocal"
    elif official: typ="news"
    elif media and news_signal: typ="news"
    elif complaint and not official: typ="complaint"
    elif news_signal: typ="news"
    else: typ="social_story"

    if excluded or ad or opinion or help_req: conf=0
    elif official: conf=90
    elif media: conf=65
    elif complaint: conf=10
    else: conf=25
    if nonlocal_hit and not explicit_omsk: conf=min(conf,10)

    return {
      "content_type":typ,"source_type":("official_attribution" if official else
        "regional_media" if media else "complaint" if complaint else "social"),
      "official_attribution":official,"complaint_signal":complaint,
      "help_request":help_req,"opinion_signal":opinion,"advertising_signal":ad,"excluded_topic":excluded,
      "nonlocal_detected":nonlocal_hit and not explicit_omsk,
      "explicit_omsk_relevance":explicit_omsk,"confidence":conf
    }

def prefer_news_source(members, infos):
    """Use a news source for the link when a cluster also contains promotion."""
    members, infos = list(members), list(infos)
    if infos and infos[0]["advertising_signal"]:
        clean_index = next((i for i, info in enumerate(infos) if not info["advertising_signal"]), None)
        if clean_index is not None:
            members.insert(0, members.pop(clean_index))
            infos.insert(0, infos.pop(clean_index))
    return members, infos


def words(s): return text_signature(s)[1]

def similar(a,b):
    if not has_event_detail(a) or not has_event_detail(b):
        return False
    na,A,nums_a,anchors_a=text_signature(a)
    nb,B,nums_b,anchors_b=text_signature(b)
    if not A or not B:return False
    j=len(A&B)/len(A|B)
    nums=nums_a&nums_b
    anchors=len(anchors_a&anchors_b)
    same_event=(
        ("школ" in na and "школ" in nb) and
        any(x in na for x in ["пожар","горел","возгора"]) and
        any(x in nb for x in ["пожар","горел","возгора"]) and
        bool(set(re.findall(r"\b(?:№\s*)?\d+\b",na)) &
             set(re.findall(r"\b(?:№\s*)?\d+\b",nb)))
    )
    strong_event=any(
        sum(x in na and x in nb for x in sig)>=3
        for sig in [["рабоч","теплов","кипят","ожог","уголовн","гибел","гагарин"]]
    )
    return j>=.23 or (anchors>=2 and j>=.12) or (len(nums)>=2 and j>=.12) or same_event or strong_event


def similar_same_source(a,b):
    """Require stronger evidence before merging two posts from the same account."""
    if not has_event_detail(a) or not has_event_detail(b):
        return False
    na,A,nums_a,anchors_a=text_signature(a)
    nb,B,nums_b,anchors_b=text_signature(b)
    if not A or not B:return False
    j=len(A&B)/len(A|B)
    nums=nums_a&nums_b
    anchors=len(anchors_a&anchors_b)
    return j>=.55 or (anchors>=2 and j>=.30) or (len(nums)>=2 and j>=.30)

def classify_editorial_status(*, excluded_only=False, ad_only=False, help_only=False,
                             complaint_viral_signal=False, complaint_only=False,
                             opinion_only=False, nonlocal_only=False,
                             confidence=100, viral=0, score=0):
    """Return one of the only two editorial statuses: take_now or reject."""
    if excluded_only:
        return "reject", "ИСКЛЮЧИТЬ: ЗАПРЕЩЁННАЯ ТЕМА"
    if ad_only:
        return "reject", "ИСКЛЮЧИТЬ: РЕКЛАМА"
    if help_only:
        return "reject", "ИСКЛЮЧИТЬ: ПРОСЬБА О ПОМОЩИ"
    if complaint_viral_signal:
        return "take_now", "БРАТЬ В РАБОТУ: ЖАЛОБА-СИГНАЛ"
    if complaint_only:
        return "reject", "ИСКЛЮЧИТЬ: НЕВИРУСНАЯ ЖАЛОБА"
    if opinion_only:
        return "reject", "ИСКЛЮЧИТЬ: МНЕНИЕ"
    if nonlocal_only:
        return "reject", "ИСКЛЮЧИТЬ: НЕ ОМСК"
    if confidence <= 25 and viral >= 60:
        return "take_now", "БРАТЬ В РАБОТУ: СИГНАЛ"
    if score >= 45:
        return "take_now", "БРАТЬ В РАБОТУ"
    return "reject", "ИСКЛЮЧИТЬ: НИЗКИЙ ПРИОРИТЕТ"


def main():
    with INPUT.open(encoding="utf-8") as f:d=json.load(f)
    posts=d if isinstance(d,list) else next((d[k] for k in ("posts","items","data") if isinstance(d.get(k),list)),[])
    posts = [clean_legacy_metadata(post) for post in posts if isinstance(post, dict)]
    # These posts are discovery candidates from third-party sources. Their
    # current counters describe somebody else's audience and must not influence
    # either editorial scoring or the ML model. Clear them here as a second
    # guard for old queues and imported files that still contain counters.
    for post in posts:
        for key in ("views", "likes", "comments", "reposts"):
            post[key] = None
    # Hard guard: only source posts published on the current Omsk calendar day.
    today = datetime.now(OMSK_TZ).date()
    before_today_filter = len(posts)
    def is_today_post(post):
        try:
            ts = float(post.get("timestamp", 0) or 0)
            return ts > 0 and datetime.fromtimestamp(ts, OMSK_TZ).date() == today
        except (TypeError, ValueError, OSError, OverflowError):
            return False
    posts = [post for post in posts if isinstance(post, dict) and is_today_post(post)]
    dropped_old = before_today_filter - len(posts)
    if dropped_old:
        console_print(f"Фильтр даты Омска: исключено старых/без даты постов: {dropped_old}")
    topics=[]
    # Inverted token index cuts the clustering search space while preserving
    # the original first-match topic order.
    token_index={}
    for p in posts:
        t=text_of(p)
        _,post_words,_,_=text_signature(t)
        candidate_ids=set()
        for word in post_words:
            candidate_ids.update(token_index.get(word, ()))
        matched=False
        for idx in sorted(candidate_ids):
            q=topics[idx]
            if any(
                (
                    similar_same_source(t,m["text"])
                    if source_of(p) and source_of(p).casefold()==source_of(m["post"]).casefold()
                    else similar(t,m["text"])
                )
                for m in q["members"]
            ):
                q["members"].append({"text":t,"post":p})
                for word in post_words:
                    token_index.setdefault(word,set()).add(idx)
                matched=True
                break
        if not matched:
            idx=len(topics)
            topics.append({"members":[{"text":t,"post":p}]})
            for word in post_words:
                token_index.setdefault(word,set()).add(idx)

    out=[]
    for q in topics:
        ms, infos = prefer_news_source(q["members"], [classify(m["post"]) for m in q["members"]])
        texts=[m["text"] for m in ms]; sources={source_of(m["post"]) for m in ms if source_of(m["post"])}
        conf=round(sum(i["confidence"] for i in infos)/len(infos),1)
        official=any(i["official_attribution"] for i in infos)
        nonlocal_only=all(i["nonlocal_detected"] for i in infos)
        help_only=all(i["help_request"] for i in infos)
        opinion_only=all(i["opinion_signal"] for i in infos)
        ad_only=all(i["advertising_signal"] for i in infos)
        excluded_only=all(i.get("excluded_topic",False) for i in infos)
        complaint_only=all(i["complaint_signal"] and not i["official_attribution"] for i in infos)

        # Приоритет типа: помощь -> жалоба -> мнение.
        # Жалоба может содержать эмоциональные/оценочные фразы, но это
        # не превращает её автоматически в "мнение".
        content=infos[0]["content_type"]
        if help_only: content="help_request"
        elif complaint_only: content="complaint"
        elif opinion_only: content="opinion"
        elif ad_only: content="advertising"
        elif nonlocal_only: content="nonlocal"

        # Shared aggregation keeps analysis and predictor statistically consistent.
        views, reposts, likes, comments = aggregate_topic_stats(ms)
        hours_old = topic_age_hours(ms, datetime.now().timestamp())

        engagement = min(100, ((likes + comments * 2 + reposts * 4) / max(views, 1)) * 1000)
        velocity = min(100, (views / hours_old) / 250 * 100)
        discussion = min(100, (comments / max(views, 1)) * 2500)
        spread = min(100, (reposts / max(views, 1)) * 5000)

        joined_text=norm(" ".join(texts))
        hook = 0
        hook += 18 if any(x in joined_text for x in ["снесут","запрет","пропал","погиб","задержали","авар","пожар","дтп"]) else 0
        hook += 12 if any(x in joined_text for x in ["почему","как так","куда смотр","что будет","впервые","необыч"]) else 0
        hook += 10 if any(x in joined_text for x in ["омск","омской","омич","омичи"]) else 0

        # Малый охват не обнуляет ранний сигнал.
        early_signal = min(100, velocity * 0.45 + engagement * 0.25 + discussion * 0.15 + spread * 0.15)
        viral = round(min(100, early_signal * 0.65 + hook * 0.35), 1)
        locality=0 if nonlocal_only else 100 if any("омск" in norm(t) for t in texts) else 30
        # Rank early local signals by locality and audience-interest hook.
        # Verification confidence is diagnostic only: official confirmation must
        # neither boost nor suppress a story's editorial/viral priority.
        editorial=locality*.60+viral*.40
        base_score=round(viral*.5+editorial*.5,1)
        # Exact age uses the newest source post; unlike topic_age_hours, it does not
        # apply a 15-minute floor, so a 5-minute-old post outranks a 20-minute-old one.
        valid_timestamps = []
        for member in ms:
            try:
                member_ts = float((member.get("post") or {}).get("timestamp", 0) or 0)
                if member_ts > 0:
                    valid_timestamps.append(member_ts)
            except (TypeError, ValueError):
                continue
        newest_ts = max(valid_timestamps) if valid_timestamps else 0
        age_minutes = max(0.0, (datetime.now().timestamp() - newest_ts) / 60.0) if newest_ts else None
        recency_score = round(max(0.0, 100.0 * (1.0 - age_minutes / 180.0)), 1) if age_minutes is not None else 0.0
        # Recency has a material (28%) influence on ranking, while the base score
        # preserves relevance and reliability. Freshness decays to zero after 3h.
        score = round(base_score * 0.72 + recency_score * 0.28, 1)

        complaint_viral_signal = (
            complaint_only and
            (viral >= 60 or views >= 5000 or reposts >= 10 or len(ms) >= 3)
        )

        status, action = classify_editorial_status(
            excluded_only=excluded_only,
            ad_only=ad_only,
            help_only=help_only,
            complaint_viral_signal=complaint_viral_signal,
            complaint_only=complaint_only,
            opinion_only=opinion_only,
            nonlocal_only=nonlocal_only,
            confidence=conf,
            viral=viral,
            score=score,
        )

        primary_post = ms[0]["post"] if ms else {}
        primary_url = primary_post.get("url") or primary_post.get("post_url") or primary_post.get("source_url")
        out.append({"score":score,"base_score":base_score,"recency_score":recency_score,
          "age_minutes":round(age_minutes,1) if age_minutes is not None else None,
          "newest_source_timestamp":newest_ts or None,
          "viral_score":round(viral,1),"editorial_score":round(editorial,1),
          "confidence":conf,"posts":len(ms),"social_sources":len(sources),"views":views,"reposts":reposts,"likes":likes,"comments":comments,
          "content_type":content,"official_attribution":official,"source_type":infos[0]["source_type"],
          "nonlocal_detected":nonlocal_only,"help_request":help_only,"opinion_detected":opinion_only,
          "advertising_detected":ad_only,"excluded_topic":excluded_only,"status":status,"action":action,
          "members":[m["post"] for m in ms],"text":texts[0] if texts else "",
          "primary_source": source_of(primary_post),"primary_url": primary_url,
          "source_urls": [m["post"].get("url") for m in ms if m["post"].get("url")]})

    out.sort(key=lambda x:x["score"],reverse=True)
    result={"generated_at":datetime.now(OMSK_TZ).isoformat(timespec="seconds"),"timezone":"Asia/Omsk",
      "date_filter":"current Omsk calendar day only","clustering_version":"v10.15-freshness",
      "posts_analyzed":len(posts),"topic_count":len(out),
      "rules":{"help_requests_are_not_news":True,"social_reposts_are_not_independent_confirmation":True,
               "official_attribution_is_source_note_only":True,"official_source_name_alone_is_not_confirmation":True,"verification_confidence_does_not_affect_ranking":True,
               "help_requests_override_official_attribution":True,
               "same_event_dedup_before_status":True,
               "complaints_are_separate_from_news":True,
               "viral_complaint_can_be_signal":True,
               "viral_complaint_threshold":"viral>=60 OR views>=5000 OR reposts>=10 OR posts>=3",
               "help_request_patterns_extended":True,"opinion_patterns_extended":True,"official_signed_orders_detected":True,
               "editorial_statuses":["take_now","reject"],"nonlocal_cap":"reject"},
      "take_now":[x for x in out if x["status"]=="take_now"],
      "reject":[x for x in out if x["status"]=="reject"],"topics":out}
    OUTPUT.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    console_print(f"Готово: {len(posts)} постов -> {len(out)} тем")
    console_print(f"В РАБОТУ {len(result['take_now'])} | ИСКЛЮЧИТЬ {len(result['reject'])}")

if __name__=="__main__":main()
