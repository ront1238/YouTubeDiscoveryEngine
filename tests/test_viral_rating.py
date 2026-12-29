from __future__ import annotations

import math
from datetime import timedelta

import pytest

from discovery.monitoring import AlertEngine, rate_viral_video
from tests.monitor_helpers import make_monitor_settings
from tests.test_monitor_alerts import NOW, viral_row


def _rating(row, subscribers=5000, age_days=2.0):
    return rate_viral_video(row, subscribers=subscribers, age_days=age_days)


def _factor(rating, name):
    return next(item for item in rating.factors if item.name == name)


def _weights(rating):
    return {item.name: round(item.weight, 4) for item in rating.factors}


def test_rating_is_reproducible_bounded_and_included_in_alert():
    row = viral_row()
    first = _rating(row)
    second = _rating(row)
    assert first == second
    assert 1 <= first.stars <= 5
    assert 0.0 <= first.score <= 1.0
    assert first.reliability in {"высокая", "средняя", "низкая"}
    assert first.explanation

    engine = AlertEngine(make_monitor_settings())
    candidate = engine.evaluate(
        analytics_rows=[row],
        trend_rows=[],
        opportunity_rows=[],
        channel_subscriber_lookup=lambda ids: {"ch1": 5000},
    )[0]
    assert candidate.alert_key == "viral_video:vid1"
    assert candidate.metrics["rating_stars"] == first.stars
    assert candidate.metrics["prospect_rating"]["stars"] == first.stars
    assert "Перспективность:" in candidate.message
    assert "★" in candidate.message
    assert "надёжность:" in candidate.message
    assert "не вероятность успеха" in candidate.message
    assert f"{first.stars}/5" in candidate.message


def test_one_factor_or_huge_views_alone_cannot_get_five_stars():
    huge_views_only = viral_row(
        latest_views=500_000_000,
        views_delta=1_000,
        velocity_per_hour=120.0,
        acceleration_per_hour2=-20.0,
        acceleration_direction="decelerating",
        accelerating=False,
        outlier=None,
        outlier_score=None,
        age_days=10.0,
    )
    rating = _rating(huge_views_only, subscribers=1_000_000, age_days=10.0)
    assert rating.stars <= 3
    assert _factor(rating, "acceleration").score < 0.2

    strong = viral_row(
        latest_views=5_000,
        views_delta=2_500,
        elapsed_hours=0.5,
        velocity_per_hour=5_000.0,
        acceleration_per_hour2=400.0,
        acceleration_direction="accelerating",
        relative_velocity_change=1.0,
        accelerating=True,
        outlier=True,
        outlier_score=8.0,
        age_days=0.5,
        data_confidence=0.95,
        snapshot_count=5,
        view_snapshot_count=5,
        latest_interval_hours=24.0,
    )
    strong_rating = _rating(strong, subscribers=5_000, age_days=0.5)
    assert strong_rating.stars == 5
    assert strong_rating.reliability == "высокая"


def test_channel_size_normalization_compares_relative_not_absolute_audience():
    row = viral_row(velocity_per_hour=500.0, latest_views=50_000)
    small = _rating(row, subscribers=5_000, age_days=2.0)
    large = _rating(row, subscribers=1_000_000, age_days=2.0)
    assert small.score > large.score
    assert small.stars >= large.stars
    assert _factor(small, "channel_scale").score > _factor(large, "channel_scale").score
    assert large.stars < 5


def test_shorts_and_long_form_use_different_velocity_scales():
    short_row = viral_row(format="short_candidate", velocity_per_hour=500.0)
    long_row = viral_row(format="long_form", velocity_per_hour=500.0)
    short = _rating(short_row)
    long = _rating(long_row)
    assert _factor(long, "velocity").score > _factor(short, "velocity").score
    assert long.score >= short.score
    assert long.stars >= short.stars


def test_low_reliability_is_marked_and_capped_without_fake_values():
    row = viral_row(
        data_confidence=0.42,
        snapshot_count=2,
        view_snapshot_count=2,
        latest_interval_hours=0.2,
        elapsed_hours=0.3,
        confidence_reasons=["insufficient_time_span"],
    )
    rating = _rating(row, subscribers=None, age_days=1.0)
    assert rating.reliability == "низкая"
    assert rating.stars <= 3
    assert rating.low_reliability_note is not None
    assert "наблюдени" in rating.low_reliability_note
    assert "н/д" not in rating.low_reliability_note
    assert "unknown" not in rating.low_reliability_note.lower()

    engine = AlertEngine(make_monitor_settings(alert_viral_min_confidence=0.4))
    candidate = engine.evaluate(
        analytics_rows=[row],
        trend_rows=[],
        opportunity_rows=[],
        channel_subscriber_lookup=lambda ids: {},
    )[0]
    assert "Низкая надёжность рейтинга" in candidate.message
    assert "н/д" not in candidate.message
    assert "unknown" not in candidate.message.lower()


def test_deceleration_and_missing_relative_data_lower_rating():
    accelerating = viral_row(
        acceleration_per_hour2=50.0,
        acceleration_direction="accelerating",
        relative_velocity_change=0.8,
        accelerating=True,
        outlier=True,
        outlier_score=4.5,
    )
    decelerating = viral_row(
        acceleration_per_hour2=-50.0,
        acceleration_direction="decelerating",
        relative_velocity_change=-0.8,
        accelerating=False,
        outlier=None,
        outlier_score=None,
    )
    high = _rating(accelerating)
    low = _rating(decelerating)
    assert high.stars > low.stars
    assert _factor(high, "acceleration").score > _factor(low, "acceleration").score
    assert _factor(low, "relative_result").score is None


def test_softened_channel_scale_keeps_large_channel_competitive():
    common = dict(
        format="short_candidate",
        outlier=None,
        outlier_score=None,
        acceleration_direction="accelerating",
        accelerating=True,
        relative_velocity_change=0.8,
        data_confidence=0.85,
        snapshot_count=4,
        view_snapshot_count=4,
        latest_interval_hours=6.0,
        age_days=0.5,
    )
    big = rate_viral_video(
        viral_row(
            **common,
            video_id="big",
            velocity_per_hour=12_000.0,
            latest_views=300_000,
        ),
        subscribers=3_140_000,
        age_days=0.5,
    )
    small = rate_viral_video(
        viral_row(
            **common,
            video_id="small",
            velocity_per_hour=7_700.0,
            latest_views=50_000,
        ),
        subscribers=1_260,
        age_days=0.5,
    )
    # The large channel is still normalized (the small channel keeps its
    # advantage), but high velocity is no longer buried by channel_scale.
    assert small.stars == 5
    assert big.stars == 4
    assert small.score > big.score
    assert _factor(big, "channel_scale").score >= 0.60

    intensity = 12_000.0 / 3_140_000 * 1000.0
    raw_log_score = math.log1p(intensity / 0.5) / math.log1p(100.0 / 0.5)
    assert _factor(big, "channel_scale").score == pytest.approx(
        math.sqrt(raw_log_score), rel=1e-6
    )
    # Channel normalization is still present and still penalizes huge audience.
    assert _factor(big, "channel_scale").score < _factor(small, "channel_scale").score == 1.0


def test_missing_baseline_redistributes_weight_to_velocity_and_reliability():
    missing_baseline = rate_viral_video(
        viral_row(
            outlier=None,
            outlier_score=None,
            baseline_median_views_per_day=None,
            acceleration_direction="accelerating",
            accelerating=True,
            relative_velocity_change=0.8,
        ),
        subscribers=5_000,
        age_days=2.0,
    )
    assert missing_baseline.factors[-1].score is not None
    weights = _weights(missing_baseline)
    assert weights["relative_result"] == 0.0
    assert weights["velocity"] == pytest.approx(0.32)
    assert weights["reliability"] == pytest.approx(0.25)
    assert weights["channel_scale"] == pytest.approx(0.18)
    assert sum(weights.values()) == pytest.approx(1.0)
    assert weights["velocity"] > 0.22
    assert weights["channel_scale"] < weights["velocity"]

    with_baseline = rate_viral_video(
        viral_row(
            outlier=True,
            outlier_score=4.2,
            acceleration_direction="accelerating",
            accelerating=True,
            relative_velocity_change=0.8,
        ),
        subscribers=5_000,
        age_days=2.0,
    )
    baseline_weights = _weights(with_baseline)
    assert baseline_weights["relative_result"] == pytest.approx(0.20)
    assert baseline_weights["velocity"] == pytest.approx(0.22)
    assert baseline_weights["reliability"] == pytest.approx(0.15)
    assert with_baseline == rate_viral_video(
        viral_row(
            outlier=True,
            outlier_score=4.2,
            acceleration_direction="accelerating",
            accelerating=True,
            relative_velocity_change=0.8,
        ),
        subscribers=5_000,
        age_days=2.0,
    )


def test_rating_does_not_change_existing_filter_or_cooldown_behavior():
    engine = AlertEngine(make_monitor_settings(alert_repeat_cooldown_minutes=60))
    # rapid_growth alone is still not sent, exactly as before rating integration.
    assert engine.evaluate(
        analytics_rows=[
            viral_row(outlier=False, accelerating=False, outlier_score=None)
        ],
        trend_rows=[],
        opportunity_rows=[],
    ) == []

    candidate = engine.evaluate(
        analytics_rows=[viral_row()],
        trend_rows=[],
        opportunity_rows=[],
        channel_subscriber_lookup=lambda ids: {"ch1": 5000},
    )[0]
    assert engine.should_create_event(candidate, None, now=NOW) is True
    assert engine.should_create_event(
        candidate,
        {
            "last_sent_at": NOW - timedelta(minutes=30),
            "last_metrics": candidate.metrics,
        },
        now=NOW,
    ) is False
    assert engine.should_create_event(
        candidate,
        {
            "last_sent_at": NOW - timedelta(minutes=90),
            "last_metrics": candidate.metrics,
        },
        now=NOW,
    ) is False
