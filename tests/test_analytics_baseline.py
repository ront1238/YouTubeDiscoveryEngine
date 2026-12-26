from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from discovery.analytics import (
    PublicationValue,
    compute_baseline,
    compute_outlier,
    median,
    median_absolute_deviation,
)

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def pub(
    video_id: str,
    views_per_day: float,
    *,
    views: int | None = None,
    channel_id: str = "c1",
    format: str = "long_form",
    age_days: float = 10.0,
    snapshot_id: int | None = None,
) -> PublicationValue:
    if views is None:
        views = int(round(views_per_day * age_days))
    return PublicationValue(
        video_id=video_id,
        channel_id=channel_id,
        format=format,
        published_at=AS_OF - timedelta(days=age_days),
        age_days=age_days,
        views=views,
        views_per_day=views_per_day,
        snapshot_id=snapshot_id or (abs(hash(video_id)) % 100000 + 1),
        snapshot_at=AS_OF,
    )


def test_median_and_mad_helpers():
    assert median([1, 3, 2, 100]) == pytest.approx(2.5)
    assert median_absolute_deviation([1, 2, 3, 4, 100]) == pytest.approx(1.0)
    assert median_absolute_deviation([5, 5, 5]) == 0.0
    with pytest.raises(ValueError):
        median_absolute_deviation([])
    with pytest.raises(ValueError):
        compute_baseline([])


def test_channel_baseline_statistics_include_medians_mad_ages_and_samples():
    publications = [
        pub("v1", 10, views=100, age_days=5, snapshot_id=101),
        pub("v2", 20, views=200, age_days=10, snapshot_id=102),
        pub("v3", 30, views=300, age_days=20, snapshot_id=103),
        pub("v4", 40, views=400, age_days=15, snapshot_id=104),
        pub("v5", 100, views=1000, age_days=25, snapshot_id=105),
    ]
    baseline = compute_baseline(publications)

    assert baseline.sample_size == 5
    assert baseline.median_views == pytest.approx(300.0)
    assert baseline.median_views_per_day == pytest.approx(30.0)
    assert baseline.mad_views == pytest.approx(100.0)
    assert baseline.mad_views_per_day == pytest.approx(10.0)

    logs = [math.log10(v + 1.0) for v in (10, 20, 30, 40, 100)]
    median_log = median(logs)
    mad_log = median([abs(value - median_log) for value in logs])
    assert baseline.median_log10_views_per_day == pytest.approx(median_log)
    assert baseline.mad_log10_views_per_day == pytest.approx(mad_log)
    assert baseline.mad_log10_views_per_day > 0

    assert baseline.median_age_days == pytest.approx(15.0)
    assert baseline.min_age_days == 5.0
    assert baseline.max_age_days == 25.0
    assert baseline.sample_video_ids == ("v1", "v2", "v3", "v4", "v5")
    assert baseline.sample_snapshot_ids == (101, 102, 103, 104, 105)


def test_outlier_score_for_successful_video_against_same_channel_peers():
    peers = [
        pub("p1", 100, snapshot_id=1),
        pub("p2", 110, snapshot_id=2),
        pub("p3", 90, snapshot_id=3),
        pub("p4", 105, snapshot_id=4),
        pub("p5", 95, snapshot_id=5),
    ]
    target = pub("target", 2000, snapshot_id=6, age_days=2)
    result = compute_outlier(target, [*peers, target], threshold=3.5, min_peers=5)

    expected_baseline = compute_baseline(peers)
    expected_log = math.log10(2000 + 1.0)
    expected_score = (
        0.6745
        * (expected_log - expected_baseline.median_log10_views_per_day)
        / expected_baseline.mad_log10_views_per_day
    )

    assert result.score == pytest.approx(expected_score)
    assert result.score > 3.5
    assert result.above_threshold is True
    assert result.reason is None
    assert result.sample_size == 5
    # Target is never part of its own peer baseline.
    assert "target" not in result.baseline.sample_video_ids
    assert result.peer_snapshot_ids == (1, 2, 3, 4, 5)
    assert result.baseline.sample_size == 5


def test_outlier_excludes_target_and_other_formats_and_channels():
    short_peers = [
        pub(f"s{i}", 100 + i, format="short_candidate", snapshot_id=10 + i)
        for i in range(5)
    ]
    long_peers = [pub(f"l{i}", 100000 + i, format="long_form", snapshot_id=20 + i) for i in range(5)]
    other_channel = [pub(f"o{i}", 1 + i, channel_id="c2", snapshot_id=30 + i) for i in range(5)]
    target = pub("target", 400, format="short_candidate", snapshot_id=40)

    result = compute_outlier(
        target,
        [*short_peers, *long_peers, *other_channel, target],
        threshold=3.5,
        min_peers=5,
    )

    assert result.score is not None
    assert result.sample_size == 5
    assert result.baseline.sample_video_ids == tuple(f"s{i}" for i in range(5))
    assert result.peer_snapshot_ids == (10, 11, 12, 13, 14)
    assert all(video_id.startswith("s") for video_id in result.baseline.sample_video_ids)


def test_outlier_format_separation_returns_null_without_same_format_peers():
    long_peers = [pub(f"l{i}", 100 + i, format="long_form") for i in range(5)]
    target_short = pub("short", 5000, format="short_candidate", snapshot_id=99)
    result = compute_outlier(target_short, long_peers, threshold=3.5, min_peers=5)
    assert result.score is None
    assert result.above_threshold is None
    assert result.reason == "insufficient_baseline_sample"
    assert result.sample_size == 0
    assert result.baseline is None
    assert result.peer_snapshot_ids == ()


def test_outlier_insufficient_sample_returns_null_not_artificial_score():
    peers = [pub(f"p{i}", 100 + i, snapshot_id=i + 1) for i in range(4)]
    target = pub("target", 5000, snapshot_id=99)
    result = compute_outlier(target, [*peers, target], threshold=3.5, min_peers=5)
    assert result.score is None
    assert result.above_threshold is None
    assert result.reason == "insufficient_baseline_sample"
    assert result.sample_size == 4
    assert result.baseline is None
    assert result.peer_snapshot_ids == (1, 2, 3, 4)


def test_outlier_zero_mad_is_null_not_infinite_or_artificially_high():
    peers = [pub(f"p{i}", 100, snapshot_id=i + 1) for i in range(5)]
    target = pub("target", 1000, snapshot_id=99)
    result = compute_outlier(target, [*peers, target], threshold=3.5, min_peers=5)
    assert result.score is None
    assert result.above_threshold is None
    assert result.reason == "zero_mad"
    assert result.sample_size == 5
    assert result.baseline is not None
    assert result.baseline.mad_log10_views_per_day == 0.0


def test_outlier_below_baseline_is_negative_and_not_flagged():
    peers = [pub(f"p{i}", 1000 + i * 10, snapshot_id=i + 1) for i in range(5)]
    target = pub("target", 10, snapshot_id=99)
    result = compute_outlier(target, [*peers, target], threshold=3.5, min_peers=5)
    assert result.score is not None and result.score < 0
    assert result.above_threshold is False
    assert result.reason is None


def test_outlier_validates_threshold_and_min_peers():
    target = pub("target", 100)
    with pytest.raises(ValueError):
        compute_outlier(target, [], threshold=0)
    with pytest.raises(ValueError):
        compute_outlier(target, [], min_peers=0)
