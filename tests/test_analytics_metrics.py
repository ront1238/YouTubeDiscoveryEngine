from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from discovery.analytics import (
    SnapshotPoint,
    calculate_acceleration,
    calculate_data_confidence,
    calculate_velocity,
    classify_viral,
)

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def point(hours_before: float, views: int | None, *, snapshot_id: int = 1) -> SnapshotPoint:
    return SnapshotPoint(
        snapshot_id=snapshot_id,
        captured_at=AS_OF - timedelta(hours=hours_before),
        view_count=views,
    )


def at(minutes_before: float, views: int | None, *, snapshot_id: int = 1) -> SnapshotPoint:
    return point(minutes_before / 60.0, views, snapshot_id=snapshot_id)


# ------------------------------------------------------------------ velocity


def test_velocity_two_snapshots_and_windows():
    points = [at(90, 1000, snapshot_id=1), at(0, 1600, snapshot_id=2)]
    result = calculate_velocity(points, as_of=AS_OF)

    assert result.views_delta == 600
    assert result.elapsed_hours == pytest.approx(1.5)
    assert result.velocity_per_hour == pytest.approx(400.0)
    assert result.velocity_per_day == pytest.approx(9600.0)
    assert result.average_velocity_per_hour == pytest.approx(400.0)
    assert result.average_velocity_per_day == pytest.approx(9600.0)
    assert result.latest_interval_hours == pytest.approx(1.5)
    assert result.latest_interval_views_delta == 600

    w1 = result.windows["1h"]
    assert w1.velocity_per_hour is None
    assert w1.views_delta is None
    assert w1.reasons == ("insufficient_snapshots",)
    assert w1.snapshot_ids == (2,)
    for label in ("6h", "24h", "7d"):
        window = result.windows[label]
        assert window.velocity_per_hour == pytest.approx(400.0)
        assert window.velocity_per_day == pytest.approx(9600.0)
        assert window.views_delta == 600
        assert window.elapsed_hours == pytest.approx(1.5)
        assert window.reasons == ()
        assert window.snapshot_ids == (1, 2)


def test_velocity_multiple_snapshots_latest_average_and_six_hour_window():
    points = [
        point(6, 1000, snapshot_id=10),
        point(3, 1300, snapshot_id=11),
        point(0, 1900, snapshot_id=12),
    ]
    result = calculate_velocity(points, as_of=AS_OF)

    assert result.latest_interval_views_delta == 600
    assert result.latest_interval_hours == pytest.approx(3.0)
    assert result.latest_two_intervals_views_delta == 900
    assert result.velocity_per_hour == pytest.approx(200.0)
    assert result.velocity_per_day == pytest.approx(4800.0)
    assert result.views_delta == 900
    assert result.elapsed_hours == pytest.approx(6.0)
    assert result.average_velocity_per_hour == pytest.approx(150.0)
    assert result.average_velocity_per_day == pytest.approx(3600.0)

    assert result.windows["1h"].velocity_per_hour is None
    assert result.windows["1h"].reasons == ("insufficient_snapshots",)
    for label in ("6h", "24h", "7d"):
        assert result.windows[label].velocity_per_hour == pytest.approx(150.0)
        assert result.windows[label].views_delta == 900
        assert result.windows[label].snapshot_ids == (10, 11, 12)


def test_velocity_different_interval_lengths_use_elapsed_hours_not_snapshot_counts():
    points = [at(30, 100, snapshot_id=1), at(0, 200, snapshot_id=2)]
    result = calculate_velocity(points, as_of=AS_OF)
    assert result.elapsed_hours == pytest.approx(0.5)
    assert result.velocity_per_hour == pytest.approx(200.0)  # not delta / 2 snapshots
    assert result.velocity_per_day == pytest.approx(4800.0)
    assert result.windows["1h"].velocity_per_hour == pytest.approx(200.0)
    assert result.windows["1h"].elapsed_hours == pytest.approx(0.5)

    slow = [point(6, 100, snapshot_id=3), point(0, 112, snapshot_id=4)]
    slow_result = calculate_velocity(slow, as_of=AS_OF)
    assert slow_result.velocity_per_hour == pytest.approx(2.0)
    assert slow_result.windows["6h"].velocity_per_hour == pytest.approx(2.0)


def test_velocity_insufficient_history_and_empty_data():
    for points in ([], [at(10, 100, snapshot_id=1)]):
        result = calculate_velocity(points, as_of=AS_OF)
        assert result.velocity_per_hour is None
        assert result.velocity_per_day is None
        assert result.average_velocity_per_hour is None
        assert result.views_delta is None
        assert result.elapsed_hours is None
        assert all(window.velocity_per_hour is None for window in result.windows.values())
        assert all(window.reasons == ("insufficient_snapshots",) for window in result.windows.values())


def test_velocity_identical_timestamps_never_divide_by_zero():
    points = [
        SnapshotPoint(1, AS_OF, 100),
        SnapshotPoint(2, AS_OF, 200),
    ]
    result = calculate_velocity(points, as_of=AS_OF)

    assert result.views_delta == 100
    assert result.elapsed_hours is None
    assert result.latest_interval_hours is None
    assert result.velocity_per_hour is None
    assert result.average_velocity_per_hour is None
    for window in result.windows.values():
        assert window.velocity_per_hour is None
        assert window.reasons == ("insufficient_time_span",)
        assert window.elapsed_hours is None


def test_velocity_counter_decrease_is_anomaly_not_negative_growth():
    points = [point(1, 1000, snapshot_id=1), point(0, 900, snapshot_id=2)]
    result = calculate_velocity(points, as_of=AS_OF)

    assert result.views_delta == -100
    assert result.velocity_per_hour is None
    assert result.velocity_per_day is None
    assert result.average_velocity_per_hour is None
    assert result.latest_interval_hours is None
    for window in result.windows.values():
        assert window.velocity_per_hour is None
        assert window.views_delta == -100
        assert window.reasons == ("anomalous_counter_change",)

    # Recovery after a dip: the latest valid interval may be measured, but the
    # period average is withheld and windows containing the dip are anomalies.
    points = [
        point(2, 1000, snapshot_id=1),
        point(1, 900, snapshot_id=2),
        point(0, 1200, snapshot_id=3),
    ]
    result = calculate_velocity(points, as_of=AS_OF)
    assert result.velocity_per_hour == pytest.approx(300.0)
    assert result.latest_interval_views_delta == 300
    assert result.average_velocity_per_hour is None
    assert result.views_delta == 200
    assert result.windows["1h"].velocity_per_hour == pytest.approx(300.0)
    assert result.windows["6h"].velocity_per_hour is None
    assert result.windows["6h"].reasons == ("anomalous_counter_change",)


def test_velocity_ignores_future_and_out_of_period_snapshots():
    points = [
        point(30, 100, snapshot_id=1),  # outside 1-day period
        point(2, 1000, snapshot_id=2),
        point(0, 1600, snapshot_id=3),
        point(-1, 999999, snapshot_id=4),  # future relative to as_of
    ]
    result = calculate_velocity(points, as_of=AS_OF, period_days=1)
    assert result.velocity_per_hour == pytest.approx(300.0)
    assert result.views_delta == 600
    assert result.elapsed_hours == pytest.approx(2.0)
    assert result.windows["7d"].snapshot_ids == (2, 3)
    assert result.windows["7d"].velocity_per_hour == pytest.approx(300.0)


def test_velocity_windows_with_missing_view_metric_use_only_known_points():
    points = [point(5, 1000, snapshot_id=1), point(3, None, snapshot_id=2), point(0, 1600, snapshot_id=3)]
    result = calculate_velocity(points, as_of=AS_OF)
    assert result.velocity_per_hour == pytest.approx(120.0)  # 600 / 5h
    assert result.windows["24h"].velocity_per_hour == pytest.approx(120.0)
    assert result.average_velocity_per_hour == pytest.approx(120.0)


# -------------------------------------------------------------- acceleration


def test_acceleration_when_velocity_increases():
    points = [
        point(2, 0, snapshot_id=1),
        point(1, 100, snapshot_id=2),
        point(0, 600, snapshot_id=3),
    ]
    result = calculate_acceleration(points, as_of=AS_OF)
    assert result.velocity_change == pytest.approx(400.0)
    assert result.relative_velocity_change == pytest.approx(4.0)
    assert result.interval_hours == pytest.approx(1.0)
    assert result.acceleration_per_hour2 == pytest.approx(400.0)
    assert result.direction == "accelerating"
    assert result.reason is None


def test_acceleration_when_velocity_decreases():
    points = [
        point(2, 0, snapshot_id=1),
        point(1, 500, snapshot_id=2),
        point(0, 600, snapshot_id=3),
    ]
    result = calculate_acceleration(points, as_of=AS_OF)
    assert result.velocity_change == pytest.approx(-400.0)
    assert result.relative_velocity_change == pytest.approx(-0.8)
    assert result.acceleration_per_hour2 == pytest.approx(-400.0)
    assert result.direction == "decelerating"
    assert result.reason is None


def test_acceleration_stable_band_and_zero_base_velocity():
    stable = calculate_acceleration(
        [point(2, 0), point(1, 100), point(0, 210)],
        as_of=AS_OF,
    )
    assert stable.velocity_change == pytest.approx(10.0)
    assert stable.relative_velocity_change == pytest.approx(0.10)
    assert stable.direction == "stable"  # exactly 10% is inside the stable band
    assert stable.acceleration_per_hour2 == pytest.approx(10.0)

    no_relative = calculate_acceleration(
        [point(2, 0), point(1, 0), point(0, 100)],
        as_of=AS_OF,
    )
    assert no_relative.velocity_change == pytest.approx(100.0)
    assert no_relative.relative_velocity_change is None  # zero denominator is not divided by zero
    assert no_relative.acceleration_per_hour2 == pytest.approx(100.0)
    assert no_relative.direction == "accelerating"

    zero = calculate_acceleration(
        [point(2, 100), point(1, 100), point(0, 100)],
        as_of=AS_OF,
    )
    assert zero.acceleration_per_hour2 == pytest.approx(0.0)
    assert zero.relative_velocity_change is None  # v1 == 0: relative change is undefined
    assert zero.direction == "stable"


def test_acceleration_insufficient_history_and_data_anomalies():
    for points, reason in (
        ([], "insufficient_snapshots"),
        ([point(1, 100)], "insufficient_snapshots"),
        ([point(2, 100), point(1, 200)], "insufficient_snapshots"),
        ([point(2, 0), point(0, 600), point(0, 900)], "insufficient_time_span"),
        ([point(2, 500), point(1, 400), point(0, 900)], "anomalous_counter_change"),
    ):
        # For the duplicate timestamp case we need two snapshots at point(0).
        if reason == "insufficient_time_span":
            points = [
                point(2, 0, snapshot_id=1),
                SnapshotPoint(2, AS_OF, 600),
                SnapshotPoint(3, AS_OF, 900),
            ]
        result = calculate_acceleration(points, as_of=AS_OF)
        assert result.acceleration_per_hour2 is None
        assert result.velocity_change is None
        assert result.relative_velocity_change is None
        assert result.direction == "unknown"
        assert result.reason == reason


def test_acceleration_ignores_future_and_out_of_period_snapshots():
    points = [
        point(50, 0, snapshot_id=1),
        point(2, 0, snapshot_id=2),
        point(1, 100, snapshot_id=3),
        point(0, 600, snapshot_id=4),
        point(-1, 999999, snapshot_id=5),
    ]
    result = calculate_acceleration(points, as_of=AS_OF, period_days=1)
    assert result.acceleration_per_hour2 == pytest.approx(400.0)
    assert result.direction == "accelerating"


# ---------------------------------------------------------------- confidence


def _good_points(step_hours: float = 6.0, count: int = 5) -> list[SnapshotPoint]:
    start = step_hours * (count - 1)
    return [
        point(start - index * step_hours, 1000 + index * 100, snapshot_id=index + 1)
        for index in range(count)
    ]


def test_confidence_for_complete_fresh_history():
    result = calculate_data_confidence(_good_points(), as_of=AS_OF)
    assert result.score == pytest.approx(1.0)
    assert result.reasons == ()
    assert result.snapshot_count == 5
    assert result.view_snapshot_count == 5
    assert result.latest_snapshot_at == AS_OF
    assert result.latest_views == 1400
    assert result.components["cap"] == 1.0


def test_confidence_stale_data_is_flagged_and_capped():
    # Same five observations, but the calculation is 48 hours later.
    later = AS_OF + timedelta(hours=48)
    points = _good_points()  # latest captured_at is AS_OF
    result = calculate_data_confidence(points, as_of=later)
    assert "stale_data" in result.reasons
    assert result.score == pytest.approx(0.45)
    assert result.components["latest_age_hours"] == pytest.approx(48.0)
    assert result.latest_snapshot_at == AS_OF


def test_confidence_missing_metrics_are_flagged_and_reduce_score():
    points = _good_points()
    points[2] = SnapshotPoint(points[2].snapshot_id, points[2].captured_at, None)
    result = calculate_data_confidence(points, as_of=AS_OF)
    assert "missing_metrics" in result.reasons
    assert result.snapshot_count == 5
    assert result.view_snapshot_count == 4
    assert result.score <= 0.75
    assert result.score == pytest.approx(0.75)

    latest_missing = [*_good_points()[:-1], SnapshotPoint(99, AS_OF, None)]
    missing_latest = calculate_data_confidence(latest_missing, as_of=AS_OF)
    assert "missing_metrics" in missing_latest.reasons
    assert missing_latest.latest_views is None
    assert missing_latest.score <= 0.75


def test_confidence_missing_metadata_is_flagged_and_capped_without_touching_quality_rules():
    result = calculate_data_confidence(_good_points(), as_of=AS_OF, metadata_known=False)
    assert "missing_metadata" in result.reasons
    assert result.score == pytest.approx(0.40)
    assert result.components["cap"] == 0.40
    assert result.components["metadata_known"] is False
    # Existing quality components are still reported; metadata is an additional gate.
    assert result.components["snapshot_component"] == 1.0


def test_confidence_counter_decrease_is_flagged_and_capped():
    points = _good_points()
    # 1400 -> 900: counter decrease at the latest observation.
    result = calculate_data_confidence(points[:4] + [SnapshotPoint(99, AS_OF, 900)], as_of=AS_OF)
    assert "anomalous_counter_change" in result.reasons
    assert result.score == pytest.approx(0.60)
    assert result.components["decrease_intervals"] == 1
    assert result.components["zero_time_intervals"] == 0


def test_confidence_insufficient_snapshots():
    empty = calculate_data_confidence([], as_of=AS_OF)
    assert empty.score == 0.0
    assert empty.reasons == ("insufficient_snapshots",)
    assert empty.snapshot_count == 0
    assert empty.latest_snapshot_at is None

    one = calculate_data_confidence([at(0, 100)], as_of=AS_OF)
    assert one.score == pytest.approx(0.25)
    assert one.reasons == ("insufficient_snapshots",)
    assert one.latest_views == 100


def test_confidence_insufficient_time_span_and_identical_timestamps():
    short = calculate_data_confidence([at(10, 100, snapshot_id=1), at(0, 200, snapshot_id=2)], as_of=AS_OF)
    assert short.reasons == ("insufficient_time_span",)
    assert short.score == pytest.approx(0.40)

    same = calculate_data_confidence(
        [SnapshotPoint(1, AS_OF, 100), SnapshotPoint(2, AS_OF, 200)],
        as_of=AS_OF,
    )
    assert same.reasons == ("insufficient_time_span",)
    assert same.score == pytest.approx(0.40)
    assert same.components["zero_time_intervals"] == 1
    assert same.components["span_hours"] == 0.0


def test_confidence_out_of_period_latest_snapshot_can_be_stale():
    points = [point(24 * 40, 100), point(24 * 39, 200)]  # 39-40 days old, outside 30-day period
    result = calculate_data_confidence(points, as_of=AS_OF, period_days=30)
    assert result.snapshot_count == 0
    assert "insufficient_snapshots" in result.reasons
    assert "stale_data" in result.reasons
    assert result.score == 0.0
    assert result.latest_snapshot_at == AS_OF - timedelta(days=39)


# ------------------------------------------------------------- viral signals


def test_viral_classification_requires_multiple_signals_and_enough_confidence():
    result = classify_viral(
        data_confidence=0.8,
        velocity_per_hour=100.0,
        acceleration_direction="accelerating",
        outlier_score=3.5,
        min_confidence=0.5,
        rapid_velocity_per_hour=100.0,
        outlier_threshold=3.5,
    )
    assert result.rapid_growth is True
    assert result.accelerating is True
    assert result.outlier is True
    assert result.insufficient_data is False
    assert result.labels == ("rapid_growth", "accelerating", "outlier")

    below = classify_viral(
        data_confidence=0.8,
        velocity_per_hour=99.99,
        acceleration_direction="stable",
        outlier_score=3.49,
        min_confidence=0.5,
        rapid_velocity_per_hour=100.0,
        outlier_threshold=3.5,
    )
    assert (below.rapid_growth, below.accelerating, below.outlier) == (False, False, False)
    assert below.insufficient_data is False
    assert below.labels == ()


def test_viral_classification_with_low_confidence_withholds_all_flags():
    result = classify_viral(
        data_confidence=0.49,
        velocity_per_hour=1000.0,
        acceleration_direction="accelerating",
        outlier_score=12.0,
        min_confidence=0.5,
        rapid_velocity_per_hour=100.0,
        outlier_threshold=3.5,
    )
    assert result.rapid_growth is None
    assert result.accelerating is None
    assert result.outlier is None
    assert result.insufficient_data is True
    assert result.labels == ("insufficient_data",)


def test_viral_classification_handles_missing_individual_metrics():
    no_signals = classify_viral(
        data_confidence=0.8,
        velocity_per_hour=None,
        acceleration_direction="unknown",
        outlier_score=None,
        min_confidence=0.5,
        rapid_velocity_per_hour=100.0,
        outlier_threshold=3.5,
    )
    assert no_signals.insufficient_data is True
    assert no_signals.labels == ("insufficient_data",)

    outlier_only = classify_viral(
        data_confidence=0.8,
        velocity_per_hour=None,
        acceleration_direction="unknown",
        outlier_score=5.0,
        min_confidence=0.5,
        rapid_velocity_per_hour=100.0,
        outlier_threshold=3.5,
    )
    assert outlier_only.insufficient_data is False
    assert outlier_only.rapid_growth is None
    assert outlier_only.accelerating is None
    assert outlier_only.outlier is True
    assert outlier_only.labels == ("outlier",)


def test_viral_classification_validates_arguments():
    with pytest.raises(ValueError):
        classify_viral(
            data_confidence=1.1,
            velocity_per_hour=100.0,
            acceleration_direction="stable",
            outlier_score=1.0,
            min_confidence=0.5,
            rapid_velocity_per_hour=100.0,
            outlier_threshold=3.5,
        )
    with pytest.raises(ValueError):
        calculate_velocity([], as_of=AS_OF, period_days=0)
    with pytest.raises(ValueError):
        calculate_acceleration([], as_of=AS_OF, stable_relative_threshold=1.5)
    with pytest.raises(ValueError):
        calculate_data_confidence([], as_of=AS_OF, stale_after_hours=0)
