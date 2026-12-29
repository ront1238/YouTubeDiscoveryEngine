"""Transparent 1–5 star relative prospect rating for viral-alert videos.

The rating is a deterministic weighted blend of independent, already-available
Stage 3 signals. It is NOT a probability of virality or future success and it
never uses raw view count as a standalone score.

Factors and weights:
* format-normalized velocity: 0.22
* channel-size-normalized velocity: 0.18
* acceleration/deceleration direction and magnitude: 0.15
* result relative to the channel's own baseline / outlier score: 0.20
* age-adjusted efficiency (current velocity vs lifetime average): 0.10
* data reliability (confidence, snapshots, observation span): 0.15

Missing factors are excluded and the remaining weights are renormalized. Two
or fewer available factors or low data reliability cap the score conservatively.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

_FORMAT_PROFILES: dict[str, dict[str, float | str]] = {
    "short_candidate": {
        "label": "Shorts",
        "velocity_anchor": 250.0,
        "velocity_ceiling": 25_000.0,
    },
    "long_form": {
        "label": "длинного формата",
        "velocity_anchor": 100.0,
        "velocity_ceiling": 5_000.0,
    },
    "unknown": {
        "label": "формата",
        "velocity_anchor": 150.0,
        "velocity_ceiling": 10_000.0,
    },
}

_FACTOR_WEIGHTS = {
    "velocity": 0.22,
    "channel_scale": 0.18,
    "acceleration": 0.15,
    "relative_result": 0.20,
    "age_efficiency": 0.10,
    "reliability": 0.15,
}

_RELIABILITY_PENALTY_REASONS = frozenset(
    {
        "anomalous_counter_change",
        "stale_data",
        "insufficient_snapshots",
        "insufficient_time_span",
        "missing_metrics",
    }
)


@dataclass(frozen=True, slots=True)
class RatingFactor:
    name: str
    weight: float
    score: float | None
    explanation: str | None = None


@dataclass(frozen=True, slots=True)
class ViralRating:
    stars: int
    score: float
    reliability: str
    reliability_score: float
    factors: tuple[RatingFactor, ...]
    explanation: tuple[str, ...]
    low_reliability_note: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "stars": self.stars,
            "score": self.score,
            "reliability": self.reliability,
            "reliability_score": self.reliability_score,
            "factors": {
                item.name: {
                    "weight": item.weight,
                    "score": None if item.score is None else round(item.score, 4),
                }
                for item in self.factors
            },
            "explanation": list(self.explanation),
            "low_reliability_note": self.low_reliability_note,
        }


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


def _log_score(value: float | None, anchor: float, ceiling: float) -> float | None:
    if value is None or value <= 0:
        return None if value is None else 0.0
    anchor = max(1e-9, float(anchor))
    ceiling = max(anchor * 2.0, float(ceiling))
    return _clamp01(math.log1p(value / anchor) / math.log1p(ceiling / anchor))


def _format_profile(row: Mapping[str, object]) -> tuple[str, float, float]:
    raw = str(row.get("format") or "unknown").strip().lower()
    profile = _FORMAT_PROFILES.get(raw, _FORMAT_PROFILES["unknown"])
    return (
        str(profile["label"]),
        float(profile["velocity_anchor"]),
        float(profile["velocity_ceiling"]),
    )


def _finite_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def _acceleration_factor(row: Mapping[str, object]) -> RatingFactor:
    direction = str(row.get("acceleration_direction") or "").strip().lower()
    if direction not in {"accelerating", "decelerating", "stable"}:
        if row.get("accelerating") is True:
            direction = "accelerating"
        else:
            direction = "unknown"
    if direction == "unknown":
        return RatingFactor("acceleration", _FACTOR_WEIGHTS["acceleration"], None, None)
    relative = _num(row.get("relative_velocity_change"))
    if direction == "accelerating":
        magnitude = _clamp01(relative / 0.60) if relative is not None and relative > 0 else 0.45
        score = 0.62 + 0.38 * magnitude
        return RatingFactor(
            "acceleration",
            _FACTOR_WEIGHTS["acceleration"],
            score,
            "рост ускоряется",
        )
    if direction == "decelerating":
        magnitude = (
            _clamp01(abs(relative) / 0.60)
            if relative is not None and relative < 0
            else 0.60
        )
        score = max(0.05, 0.35 - 0.30 * magnitude)
        return RatingFactor(
            "acceleration",
            _FACTOR_WEIGHTS["acceleration"],
            score,
            "рост замедляется",
        )
    return RatingFactor(
        "acceleration",
        _FACTOR_WEIGHTS["acceleration"],
        0.50,
        "рост стабилен",
    )


def _relative_result_factor(row: Mapping[str, object], age_days: float | None) -> RatingFactor:
    outlier_score = _num(row.get("outlier_score"))
    if outlier_score is not None:
        score = _clamp01(max(0.0, outlier_score) / 5.0)
        if outlier_score >= 3.5:
            explanation = "результат заметно выше обычного для канала"
        elif outlier_score >= 1.5:
            explanation = "результат выше обычного для канала"
        else:
            explanation = "результат около обычного уровня канала"
        return RatingFactor(
            "relative_result",
            _FACTOR_WEIGHTS["relative_result"],
            score,
            explanation,
        )
    if row.get("outlier") is True:
        return RatingFactor(
            "relative_result",
            _FACTOR_WEIGHTS["relative_result"],
            0.75,
            "результат выше обычного для канала",
        )
    baseline = _num(row.get("baseline_median_views_per_day"))
    views = _num(row.get("latest_views"))
    if (
        baseline is not None
        and baseline > 0
        and views is not None
        and views >= 0
        and age_days is not None
        and age_days > 0
    ):
        current_views_per_day = views / age_days
        ratio = current_views_per_day / baseline
        score = _clamp01(0.5 + math.log2(max(ratio, 1e-6)) / 4.0)
        if ratio >= 1.5:
            explanation = "результат выше обычного для канала"
        elif ratio >= 0.75:
            explanation = "результат около обычного уровня канала"
        else:
            explanation = "результат ниже обычного для канала"
        return RatingFactor(
            "relative_result",
            _FACTOR_WEIGHTS["relative_result"],
            score,
            explanation,
        )
    return RatingFactor("relative_result", _FACTOR_WEIGHTS["relative_result"], None, None)


def _reliability(
    row: Mapping[str, object],
) -> tuple[float, str, str | None]:
    confidence = _clamp01(_num(row.get("data_confidence")) or 0.0)
    snapshots_raw = row.get("view_snapshot_count")
    if _finite_int(snapshots_raw) is None:
        snapshots_raw = row.get("snapshot_count")
    snapshots = _finite_int(snapshots_raw) or 0
    if snapshots >= 4:
        history_component = 1.0
    elif snapshots == 3:
        history_component = 0.85
    elif snapshots == 2:
        history_component = 0.60
    elif snapshots == 1:
        history_component = 0.15
    else:
        history_component = 0.0
    span_values = [
        value
        for value in (
            _num(row.get("latest_interval_hours")),
            _num(row.get("elapsed_hours")),
        )
        if value is not None and value > 0
    ]
    span = max(span_values) if span_values else 0.0
    if span >= 24.0:
        span_component = 1.0
    elif span >= 6.0:
        span_component = 0.85
    elif span >= 1.0:
        span_component = 0.70
    elif span > 0:
        span_component = 0.40
    else:
        span_component = 0.0
    score = _clamp01(
        0.55 * confidence + 0.25 * history_component + 0.20 * span_component
    )
    reasons = row.get("confidence_reasons")
    if isinstance(reasons, str):
        reason_set = {reasons}
    elif isinstance(reasons, (list, tuple, set, frozenset)):
        reason_set = {str(item) for item in reasons}
    else:
        reason_set = set()
    if reason_set & _RELIABILITY_PENALTY_REASONS:
        score = min(score, 0.50)
    if score >= 0.78 and snapshots >= 3:
        label = "высокая"
    elif score >= 0.55 and snapshots >= 2:
        label = "средняя"
    else:
        label = "низкая"
    note: str | None = None
    if label == "низкая":
        parts: list[str] = []
        if snapshots < 2:
            parts.append("мало наблюдений")
        elif snapshots == 2:
            parts.append("только 2 наблюдения")
        if _num(row.get("data_confidence")) is not None:
            parts.append(f"уверенность данных {confidence:.2f}")
        if span_values and span < 1.0:
            parts.append("короткий интервал наблюдения")
        if reason_set & {"stale_data", "anomalous_counter_change"}:
            parts.append("есть ограничения качества данных")
        note = "Низкая надёжность рейтинга" + (
            ": " + ", ".join(parts) if parts else ""
        ) + "."
    return score, label, note


def rate_viral_video(
    row: Mapping[str, object],
    *,
    subscribers: int | None,
    age_days: float | None,
) -> ViralRating:
    """Return a deterministic 1–5 star relative prospect rating."""

    format_label, velocity_anchor, velocity_ceiling = _format_profile(row)
    velocity = _num(row.get("velocity_per_hour"))
    if velocity is not None and velocity > 0:
        velocity_score = _log_score(velocity, velocity_anchor, velocity_ceiling)
        if velocity_score >= 0.66:
            velocity_explanation = f"высокая скорость для {format_label}"
        elif velocity_score >= 0.33:
            velocity_explanation = f"умеренная скорость для {format_label}"
        else:
            velocity_explanation = f"невысокая скорость для {format_label}"
    else:
        velocity_score = None
        velocity_explanation = None

    subscribers_value = _finite_int(subscribers)
    channel_score: float | None = None
    channel_explanation: str | None = None
    if subscribers_value is not None and subscribers_value > 0 and velocity is not None and velocity > 0:
        velocity_per_1000 = velocity / subscribers_value * 1000.0
        raw_channel_score = _log_score(velocity_per_1000, 0.5, 100.0)
        # Soften the log scale with a concave transform: large channels are
        # still normalized by audience size, but the factor no longer dominates
        # the blended rating (calibrated on real Stage 3 alerts).
        channel_score = (
            math.sqrt(max(0.0, raw_channel_score))
            if raw_channel_score is not None
            else None
        )
        if channel_score >= 0.66:
            channel_explanation = "сильный темп относительно размера канала"
        elif channel_score >= 0.33:
            channel_explanation = "умеренный темп относительно размера канала"
        else:
            channel_explanation = "скромный темп для размера канала"

    age_score: float | None = None
    age_explanation: str | None = None
    latest_views = _num(row.get("latest_views"))
    if (
        velocity is not None
        and velocity > 0
        and latest_views is not None
        and latest_views >= 0
        and age_days is not None
        and age_days > 0
    ):
        lifetime_velocity = latest_views / max(age_days * 24.0, 1e-6)
        ratio = velocity / max(lifetime_velocity, 1e-6)
        age_score = _clamp01(0.5 + math.log2(max(ratio, 1e-6)) / 4.0)
        if ratio >= 1.5:
            age_explanation = "быстро достигает результата для своего возраста"
        elif ratio >= 0.75:
            age_explanation = "темп близок к среднему за время жизни видео"
        else:
            age_explanation = "текущая скорость ниже средней за время жизни видео"

    reliability_score, reliability_label, low_note = _reliability(row)
    factors = (
        RatingFactor(
            "velocity",
            _FACTOR_WEIGHTS["velocity"],
            velocity_score,
            velocity_explanation,
        ),
        RatingFactor(
            "channel_scale",
            _FACTOR_WEIGHTS["channel_scale"],
            channel_score,
            channel_explanation,
        ),
        _acceleration_factor(row),
        _relative_result_factor(row, age_days),
        RatingFactor(
            "age_efficiency",
            _FACTOR_WEIGHTS["age_efficiency"],
            age_score,
            age_explanation,
        ),
        RatingFactor(
            "reliability",
            _FACTOR_WEIGHTS["reliability"],
            reliability_score,
            None,
        ),
    )
    effective_weights = {item.name: item.weight for item in factors}
    relative_missing = any(
        item.name == "relative_result" and item.score is None for item in factors
    )
    if relative_missing:
        # Without a channel baseline, do not silently inflate channel_scale by
        # proportional renormalization. Redistribute the missing relative weight
        # equally to velocity and reliability (the independent growth/evidence
        # factors). If velocity is unavailable, reliability takes its share.
        missing_weight = effective_weights.pop("relative_result", 0.0)
        targets = [
            name
            for name in ("velocity", "reliability")
            if any(item.name == name and item.score is not None for item in factors)
        ]
        if targets:
            share = missing_weight / len(targets)
            for name in targets:
                effective_weights[name] = effective_weights.get(name, 0.0) + share
        else:
            effective_weights["relative_result"] = missing_weight
    factors = tuple(
        RatingFactor(
            item.name,
            (
                effective_weights.get(item.name, 0.0)
                if item.name != "relative_result" or not relative_missing
                else 0.0
            ),
            item.score,
            item.explanation,
        )
        for item in factors
    )
    available = [item for item in factors if item.score is not None]
    total_weight = sum(item.weight for item in available)
    if total_weight > 0:
        composite = sum(
            item.weight * float(item.score) for item in available if item.score is not None
        ) / total_weight
    else:
        composite = 0.0
    composite = _clamp01(composite)

    if composite >= 0.80:
        stars = 5
    elif composite >= 0.65:
        stars = 4
    elif composite >= 0.48:
        stars = 3
    elif composite >= 0.30:
        stars = 2
    else:
        stars = 1

    # Conservative caps: a rating built from too few factors or weak data must
    # not look fully confirmed, and one factor alone cannot buy five stars.
    if len(available) <= 2:
        stars = min(stars, 2)
        reliability_label = "низкая"
        if low_note is None:
            low_note = "Низкая надёжность рейтинга: недостаточно независимых факторов."
    elif reliability_label == "низкая":
        stars = min(stars, 3)
    strongest_weight = max((item.weight for item in available), default=1.0)
    if total_weight > 0 and strongest_weight / total_weight >= 0.60:
        stars = min(stars, 3)

    positive = sorted(
        (
            item
            for item in available
            if item.explanation and float(item.score or 0.0) >= 0.55
        ),
        key=lambda item: (-(item.weight * float(item.score or 0.0)), item.name),
    )
    negative = sorted(
        (
            item
            for item in available
            if item.explanation and float(item.score or 0.0) <= 0.35
        ),
        key=lambda item: (-(item.weight * (1.0 - float(item.score or 0.0))), item.name),
    )
    explanation: list[str] = []
    for item in positive[:2]:
        if item.explanation and item.explanation not in explanation:
            explanation.append(item.explanation)
    for item in negative[:1]:
        if item.explanation and item.explanation not in explanation:
            explanation.append(item.explanation)
    if not explanation:
        fallback = next(
            (item.explanation for item in factors if item.explanation), None
        )
        if fallback:
            explanation.append(fallback)

    return ViralRating(
        stars=int(stars),
        score=round(composite, 4),
        reliability=reliability_label,
        reliability_score=round(reliability_score, 4),
        factors=factors,
        explanation=tuple(explanation),
        low_reliability_note=low_note,
    )


__all__ = ["RatingFactor", "ViralRating", "rate_viral_video"]
