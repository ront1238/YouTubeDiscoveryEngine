from __future__ import annotations

from datetime import datetime

from discovery.timeutils import to_utc


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def r(value: float | None, digits: int = 4) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), digits)


def as_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def as_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def median_optional(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def mean_optional(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(float(value) for value in values) / len(values)


def iso(value: datetime | None) -> str | None:
    return to_utc(value).isoformat() if value is not None else None


def normalized_weights(raw: dict[str, float], available: set[str]) -> dict[str, float]:
    """Renormalize declared weights over available (non-NULL) components."""

    usable = {name: float(weight) for name, weight in raw.items() if name in available}
    total = sum(usable.values())
    if total <= 0:
        return {}
    return {name: weight / total for name, weight in usable.items()}


def saturating_score(value: float, target: float) -> float:
    if value <= 0:
        return 0.0
    if target <= 0:
        return 100.0
    return 100.0 * value / (value + target)


def growth_ratio_score(
    current: float | None,
    previous: float | None,
    *,
    emergence_scale: float,
    zero_previous_score: float | None = None,
) -> tuple[float | None, float | None]:
    """Map current/previous level to a 0-100 momentum sub-score.

    Returns ``(ratio, score)``. A missing current or previous value yields
    ``(None, None)``; both sides present with a zero baseline uses a saturating
    emergence score instead of division by zero.
    """

    if current is None or previous is None:
        return None, None
    if previous > 0:
        ratio = (current - previous) / previous
        return ratio, 50.0 + 50.0 * clamp(ratio, -1.0, 1.0)
    if current > 0:
        if zero_previous_score is not None:
            return None, zero_previous_score
        return None, saturating_score(current, emergence_scale)
    return None, 50.0
