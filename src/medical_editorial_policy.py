"""Editorial routing for local health-care stories.

Uncertain and critical stories are retained for human review. This is a
conservative text heuristic, not a medical assessment.
"""
from __future__ import annotations

import re
from typing import Any

_LOCAL = re.compile(r"\b(?:омск\w*|омич\w*|калачинск\w*|черлак\w*|исилькуль\w*)\b", re.I)
_HEALTH = re.compile(
    r"\b(?:больниц\w*|поликлиник\w*|врач\w*|фельдшер\w*|пациент\w*|"
    r"медицин\w*|здравоохран\w*|минздрав\w*|диспансер\w*|"
    r"скорая помощь|скорой помощи|терапевт\w*|хирург\w*)\b", re.I
)
_CRITICAL = re.compile(
    r"\b(?:жалоб\w*|жалует\w*|пожаловал\w*|возмущ\w*|скандал\w*|"
    r"не хватает|не хватило|нехватк\w*|дефицит\w*|"
    r"отсутств\w*|сократил\w*|закрыл\w*|закрыва\w*|уволил\w*|"
    r"отказал\w*|отказыва\w*|не работает|не работал\w*|сломал\w*|"
    r"не открыли|не открыл\w*|не заработал\w*|не запустил\w*|"
    r"очеред\w*|погиб\w*|умер\w*|пострадал\w*|угроз\w*|"
    r"ошибк\w*|нарушени\w*|проверя\w*|расследовани\w*)\b", re.I
)
_POSITIVE = re.compile(
    r"\b(?:спасли|спасен\w*|спасён\w*|успешно|успешн\w*|"
    r"открыли|открыл\w*|заработал\w*|запустил\w*|ввели в эксплуатацию|"
    r"получил\w* (?:нов\w*|современн\w*)|нов\w* оборудовани\w*|"
    r"вылечил\w*|выздоровел\w*|наградил\w*|удостоен\w*)\b", re.I
)


def medical_editorial_decision(topic: Any) -> str:
    """Return outside, positive, or review for local medical coverage."""
    if isinstance(topic, dict):
        if topic.get("nonlocal_detected"):
            return "outside"
        title = str(topic.get("title") or topic.get("headline") or "")
        body = str(topic.get("text") or topic.get("summary") or "")
        local = bool(topic.get("explicit_omsk_relevance"))
    else:
        title, body, local = "", str(topic or ""), False
    if not title:
        title = body.split("\n", 1)[0][:240]
    focus = (title + " " + body[:300]).replace("ё", "е")
    full = (title + " " + body).replace("ё", "е")
    if not (local or _LOCAL.search(full)) or not _HEALTH.search(focus):
        return "outside"
    if _CRITICAL.search(full):
        return "review"
    if _POSITIVE.search(focus):
        return "positive"
    return "review"
