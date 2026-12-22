"""Shared, explainable candidate quality score for the editorial bot."""
from __future__ import annotations

from typing import Any


def _bounded_number(value: Any) -> float:
    try:
        return max(0.0, min(100.0, float(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def calculate_editorial_quality(
    audience_score: Any,
    editorial_priority: Any,
    event_impact: Any,
) -> dict[str, Any]:
    """Blend predicted audience response with local editorial importance.

    The audience model leads the score. Event impact protects urgent public
    interest stories when the small text model has little confidence in them.
    """
    audience = _bounded_number(audience_score)
    editorial = _bounded_number(editorial_priority)
    impact = _bounded_number(event_impact)
    score = 0.50 * audience + 0.25 * impact + 0.25 * editorial
    return {
        "score": round(score, 1),
        "components": {
            "audience_model": round(audience, 1),
            "event_impact": round(impact, 1),
            "editorial_priority": round(editorial, 1),
        },
    }
