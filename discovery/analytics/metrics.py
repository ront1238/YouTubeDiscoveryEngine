from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from discovery.timeutils import to_utc

VELOCITY_WINDOWS: tuple[tuple[str, float], ...] = (
    ("1h", 1.0),
    ("6h", 6.0),
    ("24h", 24.0),
    ("7d", 168.0),
)
CONFIDENCE_REASON_ORDER = (
    "insufficient_snapshots",
    "insufficient_time_span",
    "stale_data",
    "missing_metrics",
    "anomalous_counter_change",
    "missing_metadata",
)
SNAPSHOT_SCORES = (0.0, 0.25, 0.5, 0.7, 0.85, 1.0)
CONFIDENCE_WEIGHTS = {
    "snapshot": 0.30,
    "span": 0.20,
    "freshness": 0.25,
    "completeness": 0.10,
    "anomaly": 0.15,
}
CONFIDENCE_SPAN_TARGET_HOURS = 24.0


@dataclass(frozen=True, slots=True)
class SnapshotPoint:
    """A single raw video snapshot loaded no later than the calculation as_of."""

    snapshot_id: int
    captured_at: datetime
    view_count: int | None


@dataclass(frozen=True, slots=True)
class WindowVelocity:
    window: str
    window_hours: float
    velocity_per_hour: float | None
    velocity_per_day: float | None
    views_delta: int | None
    elapsed_hours: float | None
    snapshot_ids: tuple[int, ...]
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VelocityResult:
    velocity_per_hour: float | None
    velocity_per_day: float | None
    average_velocity_per_hour: float | None
    average_velocity_per_day: float | None
    views_delta: int | None
    elapsed_hours: float | None
    latest_interval_hours: float | None
    latest_interval_views_delta: int | None
    windows: dict[str, WindowVelocity]
    latest_two_intervals_views_delta: int | None = None


@dataclass(frozen=True, slots=True)
class AccelerationResult:
    acceleration_per_hour2: float | None
    velocity_change: float | None
    relative_velocity_change: float | None
    direction: str
    interval_hours: float | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class ConfidenceResult:
    score: float
    reasons: tuple[str, ...]
    components: dict[str, object]
    snapshot_count: int
    view_snapshot_count: int
    latest_snapshot_at: datetime | None
    latest_views: int | None


@dataclass(frozen=True, slots=True)
class ViralAssessment:
    rapid_growth: bool | None
    accelerating: bool | None
    outlier: bool | None
    insufficient_data: bool
    labels: tuple[str, ...]


def _validate_period_days(period_days: int) -> None:
    if isinstance(period_days, bool) or not isinstance(period_days, int) or not 1 <= period_days <= 3650:
        raise ValueError("period_days must be between 1 and 3650")


def _normalized_points(points, as_of: datetime) -> list[SnapshotPoint]:
    normalized: list[SnapshotPoint] = []
    for point in points:
        captured = to_utc(point.captured_at)
        if captured <= as_of:
            normalized.append(
                SnapshotPoint(
                    snapshot_id=int(point.snapshot_id),
                    captured_at=captured,
                    view_count=point.view_count,
                )
            )
    normalized.sort(key=lambda p: (p.captured_at, p.snapshot_id))
    return normalized


def _hours_between(earlier: datetime, later: datetime) -> float:
    return (later - earlier).total_seconds() / 3600.0


def _dedupe_reasons(reasons) -> tuple[str, ...]:
    return tuple(dict.fromkeys(reasons))


def _window_velocity(
    view_points: list[SnapshotPoint],
    as_of: datetime,
    label: str,
    window_hours: float,
) -> WindowVelocity:
    cutoff = as_of - timedelta(hours=window_hours)
    points = [p for p in view_points if cutoff <= p.captured_at <= as_of]
    snapshot_ids = tuple(p.snapshot_id for p in points)
    if len(points) < 2:
        return WindowVelocity(
            window=label,
            window_hours=window_hours,
            velocity_per_hour=None,
            velocity_per_day=None,
            views_delta=None,
            elapsed_hours=None,
            snapshot_ids=snapshot_ids,
            reasons=("insufficient_snapshots",),
        )

    reasons: list[str] = []
    for first, second in zip(points, points[1:]):
        elapsed = _hours_between(first.captured_at, second.captured_at)
        if elapsed <= 0:
            reasons.append("insufficient_time_span")
        elif second.view_count < first.view_count:  # type: ignore[operator]
            reasons.append("anomalous_counter_change")

    first, last = points[0], points[-1]
    elapsed = _hours_between(first.captured_at, last.captured_at)
    delta = int(last.view_count) - int(first.view_count)  # type: ignore[arg-type]
    if reasons:
        return WindowVelocity(
            window=label,
            window_hours=window_hours,
            velocity_per_hour=None,
            velocity_per_day=None,
            views_delta=delta,
            elapsed_hours=elapsed if elapsed > 0 else None,
            snapshot_ids=snapshot_ids,
            reasons=_dedupe_reasons(reasons),
        )
    if elapsed <= 0:
        return WindowVelocity(
            window=label,
            window_hours=window_hours,
            velocity_per_hour=None,
            velocity_per_day=None,
            views_delta=delta,
            elapsed_hours=None,
            snapshot_ids=snapshot_ids,
            reasons=("insufficient_time_span",),
        )
    velocity = delta / elapsed
    return WindowVelocity(
        window=label,
        window_hours=window_hours,
        velocity_per_hour=velocity,
        velocity_per_day=velocity * 24.0,
        views_delta=delta,
        elapsed_hours=elapsed,
        snapshot_ids=snapshot_ids,
        reasons=(),
    )


def calculate_velocity(
    points,
    *,
    as_of: datetime,
    period_days: int = 30,
    windows: tuple[tuple[str, float], ...] = VELOCITY_WINDOWS,
) -> VelocityResult:
    """Calculate view velocity strictly from snapshots with captured_at <= as_of.

    - ``velocity_per_hour`` is the velocity of the latest adjacent valid interval.
    - ``average_velocity_per_hour`` is the average across the analysis period and
      is only available when every adjacent interval in the period is valid.
    - Adjacent intervals with zero/negative elapsed time or decreasing view
      counters are excluded and reported as reasons; negative organic growth is
      never inferred from a counter decrease.
    - Window velocities use all view-known snapshots inside ``[as_of - window, as_of]``.
    """

    _validate_period_days(period_days)
    as_of_utc = to_utc(as_of)
    period_start = as_of_utc - timedelta(days=period_days)
    all_points = _normalized_points(points, as_of_utc)
    period_points = [p for p in all_points if p.captured_at >= period_start]
    view_points = [p for p in period_points if p.view_count is not None]

    window_results = {
        label: _window_velocity(view_points, as_of_utc, label, hours)
        for label, hours in windows
    }

    if len(view_points) < 2:
        return VelocityResult(
            velocity_per_hour=None,
            velocity_per_day=None,
            average_velocity_per_hour=None,
            average_velocity_per_day=None,
            views_delta=None,
            elapsed_hours=None,
            latest_interval_hours=None,
            latest_interval_views_delta=None,
            windows=window_results,
        )

    first, last = view_points[0], view_points[-1]
    views_delta = int(last.view_count) - int(first.view_count)  # type: ignore[arg-type]
    elapsed = _hours_between(first.captured_at, last.captured_at)
    elapsed_out = elapsed if elapsed > 0 else None

    all_intervals_valid = True
    for earlier, later in zip(view_points, view_points[1:]):
        interval_hours = _hours_between(earlier.captured_at, later.captured_at)
        if interval_hours <= 0 or int(later.view_count) < int(earlier.view_count):  # type: ignore[arg-type]
            all_intervals_valid = False
            break

    velocity_per_hour: float | None = None
    velocity_per_day: float | None = None
    latest_interval_hours: float | None = None
    latest_interval_delta: int | None = None
    earlier, later = view_points[-2], view_points[-1]
    latest_hours = _hours_between(earlier.captured_at, later.captured_at)
    if latest_hours > 0 and int(later.view_count) >= int(earlier.view_count):  # type: ignore[arg-type]
        latest_interval_delta = int(later.view_count) - int(earlier.view_count)  # type: ignore[arg-type]
        latest_interval_hours = latest_hours
        velocity_per_hour = latest_interval_delta / latest_hours
        velocity_per_day = velocity_per_hour * 24.0

    average_per_hour: float | None = None
    average_per_day: float | None = None
    if all_intervals_valid and elapsed > 0 and views_delta >= 0:
        average_per_hour = views_delta / elapsed
        average_per_day = average_per_hour * 24.0

    latest_two_intervals_views_delta: int | None = None
    if len(view_points) >= 3 and latest_interval_delta is not None:
        previous_earlier, previous_later = view_points[-3], view_points[-2]
        previous_hours = _hours_between(
            previous_earlier.captured_at, previous_later.captured_at
        )
        if previous_hours > 0 and int(previous_later.view_count) >= int(previous_earlier.view_count):  # type: ignore[arg-type]
            previous_delta = int(previous_later.view_count) - int(previous_earlier.view_count)  # type: ignore[arg-type]
            latest_two_intervals_views_delta = (
                previous_delta + latest_interval_delta
            )

    return VelocityResult(
        velocity_per_hour=velocity_per_hour,
        velocity_per_day=velocity_per_day,
        average_velocity_per_hour=average_per_hour,
        average_velocity_per_day=average_per_day,
        views_delta=views_delta,
        elapsed_hours=elapsed_out,
        latest_interval_hours=latest_interval_hours,
        latest_interval_views_delta=latest_interval_delta,
        windows=window_results,
        latest_two_intervals_views_delta=latest_two_intervals_views_delta,
    )


def calculate_acceleration(
    points,
    *,
    as_of: datetime,
    period_days: int = 30,
    stable_relative_threshold: float = 0.10,
) -> AccelerationResult:
    """Estimate velocity change from the three most recent view-known observations.

    Acceleration = (v2 - v1) / hours_between_interval_midpoints.
    Relative change is (v2 - v1) / v1 and is NULL when v1 == 0.
    """

    _validate_period_days(period_days)
    if not 0.0 <= stable_relative_threshold <= 1.0:
        raise ValueError("stable_relative_threshold must be between 0 and 1")
    as_of_utc = to_utc(as_of)
    period_start = as_of_utc - timedelta(days=period_days)
    view_points = [
        p
        for p in _normalized_points(points, as_of_utc)
        if p.captured_at >= period_start and p.view_count is not None
    ]

    def unknown(reason: str) -> AccelerationResult:
        return AccelerationResult(
            acceleration_per_hour2=None,
            velocity_change=None,
            relative_velocity_change=None,
            direction="unknown",
            interval_hours=None,
            reason=reason,
        )

    if len(view_points) < 3:
        return unknown("insufficient_snapshots")

    p0, p1, p2 = view_points[-3], view_points[-2], view_points[-1]
    dt1 = _hours_between(p0.captured_at, p1.captured_at)
    dt2 = _hours_between(p1.captured_at, p2.captured_at)
    if dt1 <= 0 or dt2 <= 0:
        return unknown("insufficient_time_span")
    if int(p1.view_count) < int(p0.view_count) or int(p2.view_count) < int(p1.view_count):  # type: ignore[arg-type]
        return unknown("anomalous_counter_change")

    v1 = (int(p1.view_count) - int(p0.view_count)) / dt1  # type: ignore[arg-type]
    v2 = (int(p2.view_count) - int(p1.view_count)) / dt2  # type: ignore[arg-type]
    midpoint_elapsed = _hours_between(p0.captured_at, p2.captured_at) / 2.0
    if midpoint_elapsed <= 0:
        return unknown("insufficient_time_span")

    velocity_change = v2 - v1
    acceleration = velocity_change / midpoint_elapsed
    relative: float | None = None
    if v1 > 0:
        relative = velocity_change / abs(v1)
        if relative > stable_relative_threshold:
            direction = "accelerating"
        elif relative < -stable_relative_threshold:
            direction = "decelerating"
        else:
            direction = "stable"
    else:
        if v2 > 0:
            direction = "accelerating"
        elif v2 == 0:
            direction = "stable"
        else:
            direction = "decelerating"

    return AccelerationResult(
        acceleration_per_hour2=acceleration,
        velocity_change=velocity_change,
        relative_velocity_change=relative,
        direction=direction,
        interval_hours=midpoint_elapsed,
        reason=None,
    )


def calculate_data_confidence(
    points,
    *,
    as_of: datetime,
    period_days: int = 30,
    stale_after_hours: float = 24.0,
    min_observation_span_hours: float = 1.0,
    metadata_known: bool = True,
) -> ConfidenceResult:
    """Assess source data quality (0..1), never probability of virality.

    ``metadata_known=False`` is used for historical calculations where no
    metadata version existed at ``as_of``; it adds the ``missing_metadata``
    reason and caps confidence at 0.40.
    """

    _validate_period_days(period_days)
    if stale_after_hours <= 0:
        raise ValueError("stale_after_hours must be positive")
    if min_observation_span_hours <= 0:
        raise ValueError("min_observation_span_hours must be positive")
    as_of_utc = to_utc(as_of)
    period_start = as_of_utc - timedelta(days=period_days)
    all_points = _normalized_points(points, as_of_utc)
    period_points = [p for p in all_points if p.captured_at >= period_start]
    view_points = [p for p in period_points if p.view_count is not None]
    latest = all_points[-1] if all_points else None

    snapshot_count = len(period_points)
    view_count = len(view_points)

    decrease_intervals = 0
    zero_time_intervals = 0
    for earlier, later in zip(view_points, view_points[1:]):
        elapsed = _hours_between(earlier.captured_at, later.captured_at)
        if elapsed <= 0:
            zero_time_intervals += 1
        elif int(later.view_count) < int(earlier.view_count):  # type: ignore[arg-type]
            decrease_intervals += 1

    span_hours = (
        _hours_between(view_points[0].captured_at, view_points[-1].captured_at)
        if view_count >= 2
        else 0.0
    )
    latest_age_hours: float | None = None
    if latest is not None:
        latest_age_hours = max(0.0, _hours_between(latest.captured_at, as_of_utc))

    has_insufficient_snapshots = view_count < 2
    has_insufficient_span = (
        not has_insufficient_snapshots
        and (span_hours < min_observation_span_hours or zero_time_intervals > 0)
    )
    has_stale_data = latest_age_hours is not None and latest_age_hours > stale_after_hours
    has_missing_metrics = any(p.view_count is None for p in period_points) or (
        latest is not None and latest.view_count is None
    )
    has_anomaly = decrease_intervals > 0
    has_missing_metadata = not bool(metadata_known)

    flags = {
        "insufficient_snapshots": has_insufficient_snapshots,
        "insufficient_time_span": has_insufficient_span,
        "stale_data": has_stale_data,
        "missing_metrics": has_missing_metrics,
        "anomalous_counter_change": has_anomaly,
        "missing_metadata": has_missing_metadata,
    }
    reasons = tuple(code for code in CONFIDENCE_REASON_ORDER if flags[code])

    snapshot_component = SNAPSHOT_SCORES[min(view_count, len(SNAPSHOT_SCORES) - 1)]
    span_component = min(1.0, max(0.0, span_hours) / CONFIDENCE_SPAN_TARGET_HOURS)
    if latest_age_hours is None:
        freshness_component = 0.0
    else:
        freshness_component = max(0.0, min(1.0, 1.0 - latest_age_hours / stale_after_hours))
    completeness_component = view_count / snapshot_count if snapshot_count else 0.0
    # Absence of counter anomalies cannot be credited without at least two observations.
    anomaly_component = (
        0.0 if view_count < 2 else max(0.0, 1.0 - 0.5 * decrease_intervals)
    )

    raw_score = (
        CONFIDENCE_WEIGHTS["snapshot"] * snapshot_component
        + CONFIDENCE_WEIGHTS["span"] * span_component
        + CONFIDENCE_WEIGHTS["freshness"] * freshness_component
        + CONFIDENCE_WEIGHTS["completeness"] * completeness_component
        + CONFIDENCE_WEIGHTS["anomaly"] * anomaly_component
    )
    cap = 1.0
    if has_insufficient_snapshots:
        cap = min(cap, 0.25)
    elif has_insufficient_span:
        cap = min(cap, 0.40)
    if has_stale_data:
        cap = min(cap, 0.45)
    if has_anomaly:
        cap = min(cap, 0.60)
    if has_missing_metrics:
        cap = min(cap, 0.75)
    if has_missing_metadata:
        cap = min(cap, 0.40)
    score = round(max(0.0, min(raw_score, cap, 1.0)), 4)

    components: dict[str, object] = {
        "snapshot_component": round(snapshot_component, 4),
        "span_component": round(span_component, 4),
        "freshness_component": round(freshness_component, 4),
        "completeness_component": round(completeness_component, 4),
        "anomaly_component": round(anomaly_component, 4),
        "raw_score": round(raw_score, 4),
        "cap": round(cap, 4),
        "span_hours": round(span_hours, 4),
        "latest_age_hours": None if latest_age_hours is None else round(latest_age_hours, 4),
        "decrease_intervals": decrease_intervals,
        "zero_time_intervals": zero_time_intervals,
        "period_snapshot_count": snapshot_count,
        "period_snapshot_ids": [p.snapshot_id for p in period_points],
        "metadata_known": bool(metadata_known),
    }

    return ConfidenceResult(
        score=score,
        reasons=reasons,
        components=components,
        snapshot_count=snapshot_count,
        view_snapshot_count=view_count,
        latest_snapshot_at=latest.captured_at if latest is not None else None,
        latest_views=latest.view_count if latest is not None else None,
    )


def classify_viral(
    *,
    data_confidence: float,
    velocity_per_hour: float | None,
    acceleration_direction: str,
    outlier_score: float | None,
    min_confidence: float,
    rapid_velocity_per_hour: float,
    outlier_threshold: float,
) -> ViralAssessment:
    """Preliminary multi-signal viral classification; not an Opportunity Score."""

    if not 0.0 <= data_confidence <= 1.0:
        raise ValueError("data_confidence must be between 0 and 1")
    if not 0.0 <= min_confidence <= 1.0:
        raise ValueError("min_confidence must be between 0 and 1")
    if rapid_velocity_per_hour < 0:
        raise ValueError("rapid_velocity_per_hour must not be negative")
    if outlier_threshold <= 0:
        raise ValueError("outlier_threshold must be positive")

    insufficient = data_confidence < min_confidence or (
        velocity_per_hour is None and outlier_score is None
    )
    if insufficient:
        return ViralAssessment(
            rapid_growth=None,
            accelerating=None,
            outlier=None,
            insufficient_data=True,
            labels=("insufficient_data",),
        )

    rapid_growth = (
        None if velocity_per_hour is None else velocity_per_hour >= rapid_velocity_per_hour
    )
    accelerating = (
        None if acceleration_direction == "unknown" else acceleration_direction == "accelerating"
    )
    outlier = None if outlier_score is None else outlier_score >= outlier_threshold
    labels = []
    if rapid_growth is True:
        labels.append("rapid_growth")
    if accelerating is True:
        labels.append("accelerating")
    if outlier is True:
        labels.append("outlier")
    return ViralAssessment(
        rapid_growth=rapid_growth,
        accelerating=accelerating,
        outlier=outlier,
        insufficient_data=False,
        labels=tuple(labels),
    )
