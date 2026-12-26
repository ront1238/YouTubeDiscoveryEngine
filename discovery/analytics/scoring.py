from __future__ import annotations

from dataclasses import dataclass
from math import log10

RATIO_WEIGHT = 40.0
VELOCITY_WEIGHT = 60.0


@dataclass(frozen=True, slots=True)
class PreliminaryScore:
    """Stage 1 research-lead heuristic.

    This is NOT the final Opportunity Score from the specification. It only uses
    known values: unknown components contribute no points and lower confidence.
    """

    score: float | None
    confidence: float
    views_per_day: float | None
    ratio_component: float | None
    velocity_component: float | None
    notes: tuple[str, ...] = ()


def preliminary_score(
    *,
    view_count: int | None,
    subscriber_count: int | None,
    age_days: float | None,
) -> PreliminaryScore:
    """Calculate an explainable preliminary lead score from known values only.

    Unknown values (None) are never replaced with zero. Zero or negative video
    age makes average views/day undefined, so that component is not scored.
    """

    if view_count is not None and view_count < 0:
        raise ValueError("view_count must not be negative")
    if subscriber_count is not None and subscriber_count < 0:
        raise ValueError("subscriber_count must not be negative")

    notes: list[str] = []
    ratio_component: float | None = None
    velocity_component: float | None = None
    views_per_day: float | None = None

    if view_count is None:
        notes.append("view_count is unknown")
    else:
        if subscriber_count is None:
            notes.append("subscriber_count is unknown; subscriber-ratio component not scored")
        elif subscriber_count == 0:
            notes.append("subscriber_count is 0; subscriber-ratio component not scored")
        else:
            ratio = view_count / subscriber_count
            ratio_component = min(RATIO_WEIGHT, 20.0 * log10(1.0 + ratio))

        if age_days is None:
            notes.append("published_at is unknown; velocity component not scored")
        elif age_days <= 0:
            notes.append("video age is zero or negative; velocity component not scored")
        else:
            views_per_day = view_count / age_days
            velocity_component = min(
                VELOCITY_WEIGHT, 12.0 * log10(1.0 + views_per_day)
            )

    known_weight = 0.0
    if ratio_component is not None:
        known_weight += RATIO_WEIGHT
    if velocity_component is not None:
        known_weight += VELOCITY_WEIGHT

    confidence = known_weight / (RATIO_WEIGHT + VELOCITY_WEIGHT)
    score: float | None = None
    if known_weight > 0.0:
        score = (ratio_component or 0.0) + (velocity_component or 0.0)

    return PreliminaryScore(
        score=None if score is None else round(score, 2),
        confidence=round(confidence, 2),
        views_per_day=None if views_per_day is None else round(views_per_day, 2),
        ratio_component=None if ratio_component is None else round(ratio_component, 2),
        velocity_component=(
            None if velocity_component is None else round(velocity_component, 2)
        ),
        notes=tuple(notes),
    )
