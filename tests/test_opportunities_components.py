from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from discovery.opportunities import (
    NEWCOMER_CATEGORIES,
    ChannelObservation,
    CompetitionAnalyzer,
    ComponentResult,
    NewcomerAnalyzer,
    OpportunityConfig,
    OpportunityVideo,
    VideoSnapshotObservation,
    classify_channel,
    compute_data_confidence,
    compute_entry_accessibility,
    compute_market_stability,
    compute_newcomer_success,
    compute_opportunity_score,
    compute_trend_momentum,
    hhi_metrics,
    select_opportunities,
)

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def make_video(
    video_id: str,
    channel_id: str | None,
    *,
    published_at: datetime | None = None,
    days_ago: float = 2.0,
    fmt: str = "long_form",
    duration_seconds: int | None = 600,
    latest_views: int | None = 1000,
    views_per_day: float | None = None,
    velocity_per_hour: float | None = None,
    acceleration_direction: str = "unknown",
    outlier: bool | None = None,
    rapid_growth: bool | None = None,
    accelerating: bool | None = None,
    data_confidence: float | None = 0.8,
    metadata_snapshot_id: int | None = 1,
    title: str | None = "Title",
    language: str | None = "en",
    category_id: str | None = "27",
    channel_override: str | None = None,
) -> OpportunityVideo:
    if published_at is None:
        published_at = AS_OF - timedelta(days=days_ago)
    if views_per_day is None and latest_views is not None:
        age_days = max((AS_OF - published_at).total_seconds() / 86400.0, 0.1)
        views_per_day = latest_views / age_days
    return OpportunityVideo(
        video_id=video_id,
        channel_id=channel_override if channel_override is not None else channel_id,
        published_at=published_at,
        format=fmt,
        duration_seconds=duration_seconds,
        title=title,
        default_language=language,
        default_audio_language=None,
        category_id=category_id,
        metadata_snapshot_id=metadata_snapshot_id,
        latest_views=latest_views,
        views_per_day=views_per_day,
        velocity_per_hour=velocity_per_hour,
        acceleration_direction=acceleration_direction,
        rapid_growth=rapid_growth,
        accelerating=accelerating,
        outlier=outlier,
        outlier_score=4.0 if outlier else (0.5 if outlier is False else None),
        data_confidence=data_confidence,
    )


def make_window(
    current_videos: int,
    previous_videos: int,
    *,
    current_views: float | None = None,
    previous_views: float | None = None,
    current_velocity: float | None = None,
    previous_velocity: float | None = None,
    current_channels: int = 3,
    previous_channels: int = 2,
    new_channels_current: int = 0,
    new_channels_previous: int = 0,
    publication_rate_change_ratio: float | None = None,
    views_change_ratio: float | None = None,
    velocity_change_ratio: float | None = None,
    window_hours: float = 168.0,
) -> dict[str, object]:
    current_count = current_videos
    previous_count = previous_videos
    pub_growth_ratio = (
        (current_count - previous_count) / previous_count if previous_count > 0 else None
    )
    return {
        "window_hours": window_hours,
        "current": {
            "videos": current_videos,
            "channels": current_channels,
            "new_channels": new_channels_current,
            "median_views_per_day": current_views,
            "median_velocity_per_hour": current_velocity,
        },
        "previous": {
            "videos": previous_videos,
            "channels": previous_channels,
            "new_channels": new_channels_previous,
            "median_views_per_day": previous_views,
            "median_velocity_per_hour": previous_velocity,
        },
        "publication_growth": current_count - previous_count,
        "publication_growth_ratio": pub_growth_ratio,
        "publication_rate_per_day": current_count / (window_hours / 24.0)
        if window_hours
        else None,
        "publication_rate_change_ratio": publication_rate_change_ratio,
        "channel_growth_ratio": (
            (current_channels - previous_channels) / previous_channels
            if previous_channels
            else None
        ),
        "views_per_day_change_ratio": views_change_ratio,
        "velocity_change_ratio": velocity_change_ratio,
    }


def full_windows(**overrides) -> dict[str, object]:
    values = {
        "24h": make_window(
            3, 2, current_views=300.0, previous_views=250.0, current_velocity=40.0,
            previous_velocity=35.0, window_hours=24.0,
            publication_rate_change_ratio=0.5, views_change_ratio=0.2,
            velocity_change_ratio=0.14,
        ),
        "7d": make_window(
            12, 8, current_views=400.0, previous_views=300.0, current_velocity=50.0,
            previous_velocity=35.0, window_hours=168.0,
            publication_rate_change_ratio=0.5, views_change_ratio=0.33,
            velocity_change_ratio=0.43, new_channels_current=2, new_channels_previous=1,
        ),
        "30d": make_window(
            20, 16, current_views=350.0, previous_views=300.0, current_velocity=45.0,
            previous_velocity=38.0, window_hours=720.0,
            publication_rate_change_ratio=0.25, views_change_ratio=0.17,
            velocity_change_ratio=0.18,
        ),
    }
    values.update(overrides)
    return values


def snapshots_for_videos(
    videos: list[OpportunityVideo],
    *,
    as_of: datetime = AS_OF,
    previous_ratio: float = 0.9,
    span_hours: float = 2.0,
) -> dict[str, list[VideoSnapshotObservation]]:
    """Two view snapshots inside the competition window for every video with views."""

    result: dict[str, list[VideoSnapshotObservation]] = {}
    for index, video in enumerate(videos):
        if video.latest_views is None:
            continue
        result[video.video_id] = [
            VideoSnapshotObservation(
                snapshot_id=1000 + index * 2,
                captured_at=as_of - timedelta(hours=span_hours),
                view_count=int(video.latest_views * previous_ratio),
            ),
            VideoSnapshotObservation(
                snapshot_id=1001 + index * 2,
                captured_at=as_of,
                view_count=int(video.latest_views),
            ),
        ]
    return result


def newcomer_stats_stub(**category_overrides) -> dict[str, object]:
    categories = {}
    for category in NEWCOMER_CATEGORIES:
        categories[category] = {
            "channels": 0,
            "videos": 0,
            "outlier_videos": 0,
            "outlier_evaluable_videos": 0,
            "channels_with_evaluable_videos": 0,
            "successful_channels": 0,
            "repeat_success_channels": 0,
        }
    for category, values in category_overrides.items():
        categories[category].update(values)
    return {
        "categories": categories,
        "classifications": {},
        "category_counts": {category: 0 for category in NEWCOMER_CATEGORIES},
        "limitations": [],
    }


# ---------------------------------------------------------------- Competition


def test_hhi_and_view_concentration_metrics():
    result = hhi_metrics({"c1": 10000, "c2": 5000, "c3": 2000, "c4": 1000})
    assert result["total_known_views"] == 18000
    assert result["channels_with_known_views"] == 4
    expected_hhi = (10 / 18) ** 2 + (5 / 18) ** 2 + (2 / 18) ** 2 + (1 / 18) ** 2
    assert result["hhi_views"] == pytest.approx(expected_hhi)
    assert result["hhi_views_normalized"] == pytest.approx(
        (expected_hhi - 0.25) / 0.75
    )
    assert result["effective_channels"] == pytest.approx(1 / expected_hhi)
    assert result["shares"]["c1"] == pytest.approx(10 / 18)

    # Unknown views are not replaced with zero: only positive known totals count.
    partial = hhi_metrics({"c1": 100, "c2": 100, "c3": 0})
    assert partial["channels_with_known_views"] == 2
    assert partial["hhi_views"] == pytest.approx(0.5)
    assert partial["hhi_views_normalized"] == pytest.approx(0.0)
    assert hhi_metrics({"c1": 100})["hhi_views_normalized"] == pytest.approx(1.0)
    assert hhi_metrics({})["hhi_views"] is None
    assert hhi_metrics({"c1": 0})["hhi_views_normalized"] is None


def test_competition_level_top3_shares_and_component():
    config = OpportunityConfig()
    videos = (
        [make_video(f"a{i}", "c1", latest_views=1000) for i in range(10)]
        + [make_video(f"b{i}", "c2", latest_views=1000) for i in range(5)]
        + [make_video(f"c{i}", "c3", latest_views=1000) for i in range(2)]
        + [make_video("d0", "c4", latest_views=1000)]
    )
    channels = {
        "c1": ChannelObservation(channel_id="c1"),
        "c2": ChannelObservation(channel_id="c2"),
        "c3": ChannelObservation(channel_id="c3"),
        "c4": ChannelObservation(channel_id="c4"),
    }
    newcomer = NewcomerAnalyzer(config).analyze(
        videos, channels, as_of=AS_OF, window_hours=168.0
    )
    primary = make_window(
        18, 8, current_views=1000.0, previous_views=900.0, window_hours=168.0,
        publication_rate_change_ratio=1.25,
    )
    component = CompetitionAnalyzer(config).analyze(
        videos,
        channels,
        newcomer,
        as_of=AS_OF,
        primary_window=primary,
        publication_rate_per_day=18 / 7.0,
        publication_rate_change_ratio=1.25,
        snapshots_by_video=snapshots_for_videos(videos),
    )
    details = component.details
    assert component.name == "competition_level"
    assert details["channel_count"] == 4
    assert details["independent_authors"] == 4
    assert details["video_count"] == 18
    assert details["top3_publication_share"] == pytest.approx(17 / 18, abs=1e-4)
    assert details["top3_views_share"] == pytest.approx(17 / 18, abs=1e-4)
    assert details["hhi_views"] == pytest.approx(130 / 324, abs=1e-5)
    assert details["hhi_views_normalized"] == pytest.approx(
        (130 / 324 - 0.25) / 0.75, abs=1e-5
    )
    assert details["median_views_per_video"] == pytest.approx(1000.0)
    assert len(details["views_distribution"]["channels"]) == 4
    assert details["small_channels_count"] == 0
    assert 0.0 <= component.score <= 100.0
    assert component.score == pytest.approx(
        100.0 - details["competition_pressure"], abs=1e-4
    )
    # High concentration produces high pressure and low favorability.
    assert details["competition_pressure"] > 60.0
    assert component.score < 40.0


def test_many_balanced_channels_are_less_competitive_than_few_dominant_ones():
    config = OpportunityConfig()
    balanced_videos = [
        make_video(f"v{i}", f"c{i}", latest_views=1000) for i in range(10)
    ]
    balanced_channels = {
        f"c{i}": ChannelObservation(channel_id=f"c{i}") for i in range(10)
    }
    concentrated_videos = [
        make_video("dom1", "big", latest_views=100_000),
        make_video("dom2", "big", latest_views=100_000),
        make_video("s1", "small1", latest_views=100),
        make_video("s2", "small2", latest_views=100),
    ]
    concentrated_channels = {
        "big": ChannelObservation(channel_id="big"),
        "small1": ChannelObservation(channel_id="small1"),
        "small2": ChannelObservation(channel_id="small2"),
    }
    primary_balanced = make_window(10, 5, window_hours=168.0)
    primary_concentrated = make_window(4, 2, window_hours=168.0)

    balanced = CompetitionAnalyzer(config).analyze(
        balanced_videos,
        balanced_channels,
        NewcomerAnalyzer(config).analyze(
            balanced_videos, balanced_channels, as_of=AS_OF
        ),
        as_of=AS_OF,
        primary_window=primary_balanced,
        publication_rate_per_day=10 / 7.0,
        publication_rate_change_ratio=1.0,
        snapshots_by_video=snapshots_for_videos(balanced_videos),
    )
    concentrated = CompetitionAnalyzer(config).analyze(
        concentrated_videos,
        concentrated_channels,
        NewcomerAnalyzer(config).analyze(
            concentrated_videos, concentrated_channels, as_of=AS_OF
        ),
        as_of=AS_OF,
        primary_window=primary_concentrated,
        publication_rate_per_day=4 / 7.0,
        publication_rate_change_ratio=1.0,
        snapshots_by_video=snapshots_for_videos(concentrated_videos),
    )
    assert balanced.details["channel_count"] == 10
    assert balanced.details["top3_views_share"] == pytest.approx(0.3)
    assert balanced.details["hhi_views_normalized"] == pytest.approx(0.0)
    assert concentrated.details["top3_views_share"] == pytest.approx(1.0)
    assert concentrated.details["hhi_views_normalized"] > 0.99
    assert balanced.details["hhi_views_normalized"] < 0.05
    assert balanced.score > concentrated.score


def test_competition_with_missing_channel_snapshots_does_not_substitute_zero():
    config = OpportunityConfig()
    videos = [make_video(f"v{i}", f"c{i}", latest_views=1000) for i in range(3)]
    channels = {f"c{i}": ChannelObservation(channel_id=f"c{i}") for i in range(3)}
    newcomer = NewcomerAnalyzer(config).analyze(
        videos, channels, as_of=AS_OF, window_hours=168.0
    )
    assert newcomer["category_counts"]["small_channel"] == 0
    assert newcomer["category_counts"]["verified_new"] == 0
    assert any(
        "channel_snapshots_missing_at_as_of" in item
        for item in newcomer["limitations"]
    )
    component = CompetitionAnalyzer(config).analyze(
        videos,
        channels,
        newcomer,
        as_of=AS_OF,
        primary_window=make_window(3, 0, window_hours=168.0),
        publication_rate_per_day=3 / 7.0,
        snapshots_by_video=snapshots_for_videos(videos),
    )
    assert component.score is not None
    assert component.details["channel_count"] == 3
    assert component.details["small_channels_count"] == 0
    for row in component.details["channels"]:
        assert row["subscriber_count"] is None
        assert row["subscriber_growth_abs"] is None
        assert row["channel_snapshot_id"] is None
    assert any(
        "channel_snapshots_missing_small_channel_count_not_substituted"
        in item
        for item in component.details["limitations"]
    )


# ------------------------------------------------------------------ Newcomers


def test_channel_classification_separates_all_four_categories_and_priorities():
    config = OpportunityConfig()
    verified = ChannelObservation(
        channel_id="verified",
        published_at=AS_OF - timedelta(days=30),
        row_created_at=AS_OF - timedelta(days=10),
        first_observed_at=AS_OF - timedelta(days=10),
        subscriber_count=500,
        latest_snapshot_at=AS_OF - timedelta(days=1),
    )
    small = ChannelObservation(
        channel_id="small",
        published_at=AS_OF - timedelta(days=900),
        row_created_at=AS_OF - timedelta(days=500),
        first_observed_at=AS_OF - timedelta(days=500),
        subscriber_count=50_000,
        latest_snapshot_at=AS_OF - timedelta(days=1),
    )
    recent = ChannelObservation(
        channel_id="recent",
        published_at=None,
        row_created_at=AS_OF - timedelta(days=5),
        first_observed_at=AS_OF - timedelta(days=5),
        subscriber_count=None,
    )
    unknown = ChannelObservation(channel_id="unknown")
    big_old = ChannelObservation(
        channel_id="big_old",
        published_at=AS_OF - timedelta(days=1500),
        row_created_at=AS_OF - timedelta(days=400),
        first_observed_at=AS_OF - timedelta(days=400),
        subscriber_count=500_000,
        latest_snapshot_at=AS_OF - timedelta(days=1),
    )
    recent_subscriber_only = ChannelObservation(
        channel_id="future_snapshot",
        published_at=AS_OF - timedelta(days=1500),
        row_created_at=AS_OF - timedelta(days=400),
        first_observed_at=AS_OF - timedelta(days=400),
        subscriber_count=100,
        latest_snapshot_at=AS_OF + timedelta(days=1),
    )

    verified_cls = classify_channel(verified, as_of=AS_OF, config=config)
    small_cls = classify_channel(small, as_of=AS_OF, config=config)
    recent_cls = classify_channel(recent, as_of=AS_OF, config=config)
    assert verified_cls.category == "verified_new"
    assert small_cls.category == "small_channel"
    assert recent_cls.category == "recently_observed"
    assert classify_channel(unknown, as_of=AS_OF, config=config).category == "unknown"
    assert classify_channel(big_old, as_of=AS_OF, config=config).category == "unknown"
    # Future channel snapshot is ignored; cannot make a channel small.
    future = classify_channel(recent_subscriber_only, as_of=AS_OF, config=config)
    assert future.category == "unknown"
    assert future.subscriber_count is None

    # Priority: verified_new wins over small_channel but is never inferred from
    # first observation when creation date is missing.
    assert verified_cls.category == "verified_new"
    assert "also_below_subscriber_threshold" in verified_cls.reasons
    assert recent_cls.category == "recently_observed"
    assert "not_verified_new" in recent_cls.reasons
    assert "channel_creation_date_missing" in recent_cls.reasons
    # Authoritative creation date is not fabricated when first seen recently.
    no_creation = ChannelObservation(
        channel_id="no_creation",
        published_at=None,
        row_created_at=AS_OF - timedelta(days=2),
        first_observed_at=AS_OF - timedelta(days=2),
        subscriber_count=100,
        latest_snapshot_at=AS_OF - timedelta(hours=1),
    )
    assert classify_channel(no_creation, as_of=AS_OF, config=config).category == "small_channel"


def test_newcomer_analyzer_stats_are_separate_per_category():
    config = OpportunityConfig()
    channels = {
        "c_new": ChannelObservation(
            channel_id="c_new",
            published_at=AS_OF - timedelta(days=40),
            row_created_at=AS_OF - timedelta(days=20),
            first_observed_at=AS_OF - timedelta(days=20),
            subscriber_count=20_000,
            latest_snapshot_at=AS_OF - timedelta(hours=2),
            latest_snapshot_id=1,
            snapshot_ids=(1,),
        ),
        "c_small": ChannelObservation(
            channel_id="c_small",
            published_at=AS_OF - timedelta(days=2000),
            row_created_at=AS_OF - timedelta(days=800),
            first_observed_at=AS_OF - timedelta(days=800),
            subscriber_count=10_000,
            latest_snapshot_at=AS_OF - timedelta(hours=2),
            latest_snapshot_id=2,
            snapshot_ids=(2,),
        ),
        "c_recent": ChannelObservation(
            channel_id="c_recent",
            published_at=None,
            row_created_at=AS_OF - timedelta(days=3),
            first_observed_at=AS_OF - timedelta(days=3),
            subscriber_count=None,
        ),
        "c_unknown": ChannelObservation(channel_id="c_unknown"),
    }
    videos = [
        make_video("n1", "c_new", latest_views=10_000, outlier=True),
        make_video("n2", "c_new", latest_views=2_000, outlier=True),
        make_video("n3", "c_new", latest_views=1_000, outlier=False),
        make_video("s1", "c_small", latest_views=5_000, outlier=True),
        make_video("s2", "c_small", latest_views=500, outlier=None),
        make_video("r1", "c_recent", latest_views=50_000, outlier=True),
        make_video("u1", "c_unknown", latest_views=100, outlier=None),
    ]
    stats = NewcomerAnalyzer(config).analyze(
        videos, channels, as_of=AS_OF, window_hours=168.0
    )
    assert stats["category_counts"] == {
        "verified_new": 1,
        "small_channel": 1,
        "recently_observed": 1,
        "unknown": 1,
    }
    assert set(stats["categories"]) == set(NEWCOMER_CATEGORIES)
    verified = stats["categories"]["verified_new"]
    assert verified["channels"] == 1
    assert verified["videos"] == 3
    assert verified["outlier_videos"] == 2
    assert verified["outlier_evaluable_videos"] == 3
    assert verified["outlier_rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert verified["repeat_success_channels"] == 1
    assert verified["median_views"] == pytest.approx(2000.0)

    small = stats["categories"]["small_channel"]
    assert small["channels"] == 1 and small["videos"] == 2
    assert small["outlier_videos"] == 1
    assert small["outlier_evaluable_videos"] == 1
    assert small["repeat_success_channels"] == 0

    recent = stats["categories"]["recently_observed"]
    assert recent["channels"] == 1 and recent["outlier_videos"] == 1
    unknown = stats["categories"]["unknown"]
    assert unknown["channels"] == 1 and unknown["outlier_evaluable_videos"] == 0
    assert unknown["outlier_rate"] is None
    # Classifications are stored separately with human-readable reasons.
    assert stats["classifications"]["c_recent"]["category"] == "recently_observed"
    assert "not_verified_new" in stats["classifications"]["c_recent"]["reasons"]


def test_newcomer_success_component_excludes_recently_observed_and_missing_performance():
    config = OpportunityConfig()
    videos = [
        make_video("n1", "c_new", outlier=True),
        make_video("n2", "c_new", outlier=False),
        make_video("n3", "c_new", outlier=True),
        make_video("s1", "c_small", outlier=True),
        make_video("s2", "c_small", outlier=False),
    ]
    channels = {
        "c_new": ChannelObservation(
            channel_id="c_new",
            published_at=AS_OF - timedelta(days=30),
            row_created_at=AS_OF - timedelta(days=10),
            first_observed_at=AS_OF - timedelta(days=10),
            subscriber_count=20_000,
            latest_snapshot_at=AS_OF - timedelta(hours=1),
            latest_snapshot_id=1,
            snapshot_ids=(1,),
        ),
        "c_small": ChannelObservation(
            channel_id="c_small",
            published_at=AS_OF - timedelta(days=1000),
            row_created_at=AS_OF - timedelta(days=100),
            first_observed_at=AS_OF - timedelta(days=100),
            subscriber_count=5_000,
            latest_snapshot_at=AS_OF - timedelta(hours=1),
            latest_snapshot_id=2,
            snapshot_ids=(2,),
        ),
    }
    stats = NewcomerAnalyzer(config).analyze(
        videos, channels, as_of=AS_OF, window_hours=168.0
    )
    component = compute_newcomer_success(
        videos, stats, as_of=AS_OF, window_hours=168.0, config=config
    )
    assert component.score is not None
    assert 0.0 <= component.score <= 100.0
    assert component.details["eligible_channels"] == 2
    assert component.details["evaluable_videos"] == 5
    assert component.details["outlier_videos"] == 3
    assert component.details["repeat_success_channels"] == 1
    assert component.details["outlier_rate"] == pytest.approx(0.6)
    assert component.details["successful_channel_share"] == pytest.approx(1.0)

    # A successful "recently observed" channel must not be counted as a verified newcomer.
    recent_only = [
        make_video("r1", "c_recent", outlier=True),
        make_video("r2", "c_recent", outlier=True),
    ]
    recent_channels = {
        "c_recent": ChannelObservation(
            channel_id="c_recent",
            published_at=None,
            row_created_at=AS_OF - timedelta(days=2),
            first_observed_at=AS_OF - timedelta(days=2),
            subscriber_count=None,
        )
    }
    recent_stats = NewcomerAnalyzer(config).analyze(
        recent_only, recent_channels, as_of=AS_OF, window_hours=168.0
    )
    recent_component = compute_newcomer_success(
        recent_only, recent_stats, as_of=AS_OF, window_hours=168.0, config=config
    )
    assert recent_component.score is None
    assert recent_component.missing_reason == "no_verified_new_or_small_channels"
    assert recent_stats["categories"]["recently_observed"]["outlier_videos"] == 2

    # Presence without evaluable performance is not success.
    no_perf_videos = [make_video("p1", "c_new", outlier=None)]
    no_perf_stats = NewcomerAnalyzer(config).analyze(
        no_perf_videos, channels, as_of=AS_OF, window_hours=168.0
    )
    no_perf = compute_newcomer_success(
        no_perf_videos, no_perf_stats, as_of=AS_OF, window_hours=168.0, config=config
    )
    assert no_perf.score is None
    assert no_perf.missing_reason == "newcomer_performance_unavailable"


# --------------------------------------------------------- Entry Accessibility


def test_entry_accessibility_uses_observable_metadata_and_marks_production_unknown():
    config = OpportunityConfig()
    videos = (
        [make_video(f"s{i}", f"c{i%2}", fmt="short_candidate", duration_seconds=120) for i in range(4)]
        + [make_video(f"l{i}", f"c{(i+2)%3}", fmt="long_form", duration_seconds=480) for i in range(2)]
    )
    channels = {
        "c0": ChannelObservation(channel_id="c0", published_at=AS_OF - timedelta(days=20), row_created_at=AS_OF - timedelta(days=10), first_observed_at=AS_OF - timedelta(days=10)),
        "c1": ChannelObservation(channel_id="c1", published_at=AS_OF - timedelta(days=20), row_created_at=AS_OF - timedelta(days=10), first_observed_at=AS_OF - timedelta(days=10)),
        "c2": ChannelObservation(channel_id="c2", published_at=AS_OF - timedelta(days=1000), row_created_at=AS_OF - timedelta(days=100), first_observed_at=AS_OF - timedelta(days=100), subscriber_count=10_000, latest_snapshot_at=AS_OF - timedelta(hours=1), latest_snapshot_id=5, snapshot_ids=(5,)),
    }
    stats = NewcomerAnalyzer(config).analyze(videos, channels, as_of=AS_OF)
    entry = compute_entry_accessibility(
        videos,
        stats,
        windows=full_windows(),
        primary_window_label="7d",
        config=config,
    )
    assert entry.score is not None
    assert 0.0 <= entry.score <= 100.0
    assert entry.details["production_complexity"] == "unknown"
    assert "production_complexity_unknown" in entry.details["limitations"]
    assert "production_cost_not_inferred_from_title_or_tags" in entry.details["limitations"]
    assert entry.details["format_distribution"] == {
        "short_candidate": 4,
        "long_form": 2,
        "unknown": 0,
    }
    assert entry.details["shorts_share"] == pytest.approx(4 / 6, abs=1e-4)
    assert entry.details["median_duration_seconds"] == pytest.approx(120.0)
    assert entry.details["publication_rate_per_day"] == pytest.approx(12 / 7.0, abs=1e-3)
    assert entry.details["subscores"]["duration"] == 100.0
    assert entry.details["subscores"]["format_diversity"] > 0

    # Short, low-cadence, clear-format niche is more accessible than long, high-cadence,
    # fragmented metadata.
    hard_videos = [
        make_video(f"h{i}", f"c{i%2}", fmt="long_form" if i % 2 else "short_candidate", duration_seconds=5400)
        for i in range(12)
    ]
    hard_entry = compute_entry_accessibility(
        hard_videos,
        stats,
        windows=full_windows(),
        primary_window_label="7d",
        config=config,
    )
    assert hard_entry.score is not None
    assert hard_entry.details["subscores"]["duration"] == 0.0
    assert hard_entry.score < entry.score

    # Without any observable metadata/history the component is NULL, not zero.
    empty_videos = [
        make_video("u1", "c0", fmt="unknown", duration_seconds=None, language=None, category_id=None)
    ]
    empty_entry = compute_entry_accessibility(
        empty_videos, stats, windows={}, primary_window_label="7d", config=config
    )
    assert empty_entry.score is None
    assert empty_entry.missing_reason == "no_entry_accessibility_signals"
    assert empty_entry.details["production_complexity"] == "unknown"


# ----------------------------------------------------------- Market Stability


def test_market_stability_sustained_vs_spike_vs_fade():
    config = OpportunityConfig()
    videos = [
        make_video("v1", "c1", acceleration_direction="accelerating"),
    ]
    sustained = compute_market_stability(
        videos,
        windows=full_windows(),
        as_of=AS_OF,
        primary_window_label="7d",
        primary_window_hours=168.0,
        config=config,
    )
    assert sustained.score is not None
    assert sustained.score >= 60.0
    assert sustained.details["no_history_cap"] is None
    assert sustained.details["fade_risk"] < 0.3
    assert "no_previous_window_activity" not in sustained.details["limitations"]

    # Short spike: all activity in current windows, no previous activity at all.
    spike_windows = {
        "24h": make_window(5, 0, current_views=1000.0, previous_views=None, window_hours=24.0, current_channels=3, previous_channels=0),
        "7d": make_window(5, 0, current_views=1000.0, previous_views=None, window_hours=168.0, current_channels=3, previous_channels=0),
        "30d": make_window(5, 0, current_views=1000.0, previous_views=None, window_hours=720.0, current_channels=3, previous_channels=0),
    }
    spike = compute_market_stability(
        videos,
        windows=spike_windows,
        as_of=AS_OF,
        primary_window_label="7d",
        primary_window_hours=168.0,
        config=config,
    )
    assert spike.score is not None
    assert spike.score <= config.stability_no_history_cap
    assert spike.details["emerging_without_history"] is True
    assert "no_previous_window_activity" in spike.details["limitations"]
    assert "history_limited_to_current_activity" in spike.details["limitations"]

    # Rapid fade: recent 24h output collapses, publication rate and velocity decline,
    # 7d rate is below the 30d average.
    fade_windows = {
        "24h": make_window(0, 8, current_views=None, previous_views=500.0, window_hours=24.0, current_channels=0, previous_channels=4, publication_rate_change_ratio=-1.0, velocity_change_ratio=-0.8),
        "7d": make_window(4, 10, current_views=120.0, previous_views=400.0, window_hours=168.0, current_channels=2, previous_channels=5, publication_rate_change_ratio=-0.6, views_change_ratio=-0.7, velocity_change_ratio=-0.7),
        "30d": make_window(40, 30, current_views=250.0, previous_views=300.0, window_hours=720.0, current_channels=6, previous_channels=5, publication_rate_change_ratio=-0.1, views_change_ratio=-0.17, velocity_change_ratio=-0.2),
    }
    fade_videos = [make_video("f1", "c1", acceleration_direction="decelerating")]
    fade = compute_market_stability(
        fade_videos,
        windows=fade_windows,
        as_of=AS_OF,
        primary_window_label="7d",
        primary_window_hours=168.0,
        config=config,
    )
    assert fade.score is not None
    assert fade.score < 45.0
    assert fade.details["fade_risk"] >= 0.5
    assert fade.details["window_directions"]["negative"] >= 2


# ------------------------------------------------------------- Data Confidence


def full_confidence_fixture():
    videos = [make_video(f"v{i}", f"c{i}", latest_views=1000, outlier=True if i == 0 else False) for i in range(3)]
    channels = {
        f"c{i}": ChannelObservation(
            channel_id=f"c{i}",
            published_at=AS_OF - timedelta(days=800),
            row_created_at=AS_OF - timedelta(days=500),
            first_observed_at=AS_OF - timedelta(days=500),
            subscriber_count=100_000,
            latest_snapshot_id=10 + i,
            latest_snapshot_at=AS_OF - timedelta(hours=2),
            earliest_snapshot_id=10 + i,
            earliest_snapshot_at=AS_OF - timedelta(hours=2),
            snapshot_ids=(10 + i,),
        )
        for i in range(3)
    }
    snapshots = {
        video.video_id: [
            VideoSnapshotObservation(
                snapshot_id=100 + index * 2,
                captured_at=AS_OF - timedelta(hours=30),
                view_count=800,
            ),
            VideoSnapshotObservation(
                snapshot_id=101 + index * 2,
                captured_at=AS_OF - timedelta(hours=1),
                view_count=1000,
            ),
        ]
        for index, video in enumerate(videos)
    }
    return videos, channels, snapshots


def test_data_confidence_rewards_complete_fresh_multi_channel_data():
    config = OpportunityConfig()
    videos, channels, snapshots = full_confidence_fixture()
    component = compute_data_confidence(
        videos,
        snapshots,
        channels,
        windows=full_windows(),
        as_of=AS_OF,
        config=config,
    )
    details = component.details
    assert component.score is not None
    assert details["confidence_score"] > 0.8
    assert details["reasons"] == []
    assert details["caps"] == []
    assert details["components"]["metadata"] == 1.0
    assert details["components"]["channels"] == 1.0
    assert details["components"]["channel_data"] == 1.0
    assert details["components"]["evaluability"] == 1.0
    assert details["components"]["freshness"] > 0.9
    assert details["inputs"]["total_view_observations"] == 6


def test_data_confidence_caps_for_missing_snapshots_metadata_and_history():
    config = OpportunityConfig()
    videos, channels, snapshots = full_confidence_fixture()

    # Missing channel snapshots (and no channel creation date) caps confidence at 0.75.
    no_channel_data = {
        f"c{i}": ChannelObservation(channel_id=f"c{i}") for i in range(3)
    }
    missing_channels = compute_data_confidence(
        videos, snapshots, no_channel_data, windows=full_windows(), as_of=AS_OF, config=config
    )
    assert missing_channels.details["confidence_score"] <= 0.75
    assert "missing_channel_snapshots" in missing_channels.details["reasons"]
    assert "missing_channel_creation_dates" in missing_channels.details["reasons"]

    # Stale observations cap at 0.45.
    stale_snapshots = {
        vid: [
            VideoSnapshotObservation(1, AS_OF - timedelta(hours=60), 500),
            VideoSnapshotObservation(2, AS_OF - timedelta(hours=48), 600),
        ]
        for vid in (video.video_id for video in videos)
    }
    stale = compute_data_confidence(
        videos, stale_snapshots, channels, windows=full_windows(), as_of=AS_OF, config=config
    )
    assert stale.details["confidence_score"] <= 0.45
    assert "stale_snapshots" in stale.details["reasons"]

    # One observation per video is insufficient depth.
    shallow = compute_data_confidence(
        videos,
        {video.video_id: [VideoSnapshotObservation(1, AS_OF - timedelta(hours=2), 500)] for video in videos},
        channels,
        windows=full_windows(),
        as_of=AS_OF,
        config=config,
    )
    assert shallow.details["confidence_score"] <= 0.50
    assert "partial_observation_depth" in shallow.details["reasons"]

    # No observations at all: no fabricated zeros beyond explicit zero-confidence cap.
    none = compute_data_confidence(
        videos, {}, channels, windows=full_windows(), as_of=AS_OF, config=config
    )
    assert none.details["confidence_score"] <= 0.10
    assert "no_view_observations" in none.details["reasons"]

    # Missing metadata caps at 0.40.
    unknown_videos = [
        make_video(
            f"v{i}", f"c{i}", fmt="unknown", duration_seconds=None, title=None,
            language=None, category_id=None, metadata_snapshot_id=None,
            latest_views=1000, outlier=False,
        )
        for i in range(3)
    ]
    missing_metadata = compute_data_confidence(
        unknown_videos, snapshots, channels, windows=full_windows(), as_of=AS_OF, config=config
    )
    assert missing_metadata.details["confidence_score"] <= 0.40
    assert "missing_metadata" in missing_metadata.details["reasons"]

    # Few independent channels and no window history cap confidence.
    two_videos = videos[:1]
    few = compute_data_confidence(
        two_videos,
        {two_videos[0].video_id: snapshots[two_videos[0].video_id]},
        {"c0": channels["c0"]},
        windows=full_windows(),
        as_of=AS_OF,
        config=config,
    )
    assert few.details["confidence_score"] <= 0.35
    assert "few_independent_channels" in few.details["reasons"]

    no_history_windows = full_windows(
        **{
            "24h": make_window(3, 0, window_hours=24.0),
            "7d": make_window(3, 0, window_hours=168.0),
            "30d": make_window(3, 0, window_hours=720.0),
        }
    )
    limited = compute_data_confidence(
        videos, snapshots, channels, windows=no_history_windows, as_of=AS_OF, config=config
    )
    assert limited.details["confidence_score"] <= 0.50
    assert "limited_history" in limited.details["reasons"]


# --------------------------------------------------------------- Trend Momentum


def test_trend_momentum_uses_additional_signals_and_handles_missing_data():
    config = OpportunityConfig()
    recent = [
        make_video(f"r{i}", f"c{i}", days_ago=0.5, acceleration_direction="accelerating" if i < 2 else "stable")
        for i in range(3)
    ]
    trend_row = {"trend_score": 70.0, "recency_score": 80.0}
    momentum = compute_trend_momentum(
        trend_row,
        videos=recent,
        windows=full_windows(),
        as_of=AS_OF,
        primary_window_label="7d",
        primary_window_hours=168.0,
        config=config,
    )
    assert momentum.score is not None
    assert momentum.score > 60.0
    subscores = momentum.details["subscores"]
    assert set(subscores) == {
        "trend_score",
        "publication_change",
        "view_change",
        "velocity",
        "acceleration",
        "recency",
    }
    assert subscores["trend_score"] == 70.0
    assert subscores["publication_change"] > 50.0
    assert subscores["view_change"] > 50.0
    assert subscores["velocity"] == pytest.approx(100 * 50 / 150, abs=1e-4)
    assert subscores["acceleration"] > 50.0
    assert sum(momentum.details["weights_used"].values()) == pytest.approx(1.0)

    declining_windows = {
        "24h": make_window(1, 4, current_views=50.0, previous_views=200.0, window_hours=24.0, publication_rate_change_ratio=-0.75, views_change_ratio=-0.75, velocity_change_ratio=-0.8),
        "7d": make_window(1, 5, current_views=50.0, previous_views=200.0, current_velocity=5.0, previous_velocity=100.0, window_hours=168.0, publication_rate_change_ratio=-0.8, views_change_ratio=-0.75, velocity_change_ratio=-0.8),
        "30d": make_window(5, 5, current_views=100.0, previous_views=100.0, window_hours=720.0, publication_rate_change_ratio=0.0, views_change_ratio=0.0, velocity_change_ratio=0.0),
    }
    declining = compute_trend_momentum(
        {"trend_score": 25.0, "recency_score": 20.0},
        videos=[make_video("d1", "c1", days_ago=0.5, acceleration_direction="decelerating")],
        windows=declining_windows,
        as_of=AS_OF,
        primary_window_label="7d",
        primary_window_hours=168.0,
        config=config,
    )
    assert declining.score is not None
    assert declining.score < 45.0

    empty = compute_trend_momentum(
        {},
        videos=[],
        windows={},
        as_of=AS_OF,
        primary_window_label="7d",
        primary_window_hours=168.0,
        config=config,
    )
    assert empty.score is None
    assert empty.missing_reason == "no_current_publications"


# -------------------------------------------------------------------- Scoring


def make_component(name: str, score: float | None, *, confidence: float | None = None) -> ComponentResult:
    details = {}
    if name == "data_confidence" and confidence is not None:
        details["confidence_score"] = confidence
        details["components"] = {}
        details["caps"] = []
        details["reasons"] = []
    return ComponentResult(
        name=name,
        score=score,
        basis="test_component",
        details=details,
        missing_reason=None if score is not None else "test_missing",
    )


def all_components(scores: dict[str, float | None], confidence: float = 0.75) -> dict[str, ComponentResult]:
    result = {}
    for name, score in scores.items():
        result[name] = make_component(
            name, score, confidence=confidence if name == "data_confidence" else None
        )
    return result


def test_potential_score_and_blended_opportunity_score_formula():
    config = OpportunityConfig()
    components = all_components(
        {
            "trend_momentum": 80.0,
            "competition_level": 70.0,
            "newcomer_success": 60.0,
            "entry_accessibility": 50.0,
            "market_stability": 40.0,
            "data_confidence": 75.0,
        },
        confidence=0.75,
    )
    result = compute_opportunity_score(components, config=config)
    expected_potential = (80 * 0.20 + 70 * 0.20 + 60 * 0.20 + 50 * 0.15 + 40 * 0.10) / 0.85
    expected_blended = (
        80 * 0.20 + 70 * 0.20 + 60 * 0.20 + 50 * 0.15 + 40 * 0.10 + 75 * 0.15
    )
    assert result["potential_score"] == pytest.approx(expected_potential, abs=0.01)
    assert result["opportunity_score"] == pytest.approx(expected_blended, abs=0.01)
    assert result["evidence_confidence"] == 75.0
    assert result["category"] == "moderate"
    assert result["explanation"]["weights_declared"]["trend_momentum"] == pytest.approx(0.20)
    assert sum(result["weights"]["used"].values()) == pytest.approx(1.0)
    assert sum(result["weights"]["potential_used"].values()) == pytest.approx(1.0)
    assert result["missing_components"] == []
    assert result["positive_signals"]


def test_weights_are_renormalized_when_optional_components_are_missing():
    config = OpportunityConfig()
    components = all_components(
        {
            "trend_momentum": 80.0,
            "competition_level": 70.0,
            "newcomer_success": None,
            "entry_accessibility": None,
            "market_stability": None,
            "data_confidence": 75.0,
        },
        confidence=0.75,
    )
    result = compute_opportunity_score(components, config=config)
    assert result["potential_score"] == pytest.approx(75.0)
    used = result["weights"]["used"]
    assert set(used) == {"trend_momentum", "competition_level", "data_confidence"}
    assert used["trend_momentum"] == pytest.approx(0.20 / 0.55, abs=1e-6)
    assert used["competition_level"] == pytest.approx(0.20 / 0.55, abs=1e-6)
    assert used["data_confidence"] == pytest.approx(0.15 / 0.55, abs=1e-6)
    assert result["weights"]["potential_used"]["trend_momentum"] == pytest.approx(0.5)
    raw_expected = (80 * 0.20 + 70 * 0.20 + 75 * 0.15) / 0.55
    assert result["component_coverage"] == pytest.approx(0.55)
    assert result["coverage_cap"] == pytest.approx(55.0)
    assert result["coverage_cap_applied"] is True
    # Renormalized raw blend is ~75, but missing 45% declared weight caps it at 55.
    assert result["opportunity_score"] == pytest.approx(
        min(raw_expected, 55.0), abs=0.01
    )
    assert result["opportunity_score"] == pytest.approx(55.0)
    assert result["category"] == "moderate"
    assert result["explanation"]["component_weight_coverage"] == pytest.approx(0.55)
    assert result["explanation"]["coverage_cap"] == pytest.approx(55.0)
    assert result["explanation"]["coverage_cap_applied"] is True
    assert "opportunity_score_capped_by_component_coverage" in result["unavailable_signals"]
    assert "component_coverage_score_cap_applied" in result["limitations"]
    assert result["category"] != "insufficient_data"
    assert result["potential_score"] is not None
    assert result["potential_score_is_confirmed"] is True
    assert set(result["missing_components"]) == {
        "newcomer_success",
        "entry_accessibility",
        "market_stability",
    }
    assert result["missing_reasons"]["newcomer_success"] == "test_missing"
    # NULL components are not weighted as zero and have no used weight.
    for name in ("newcomer_success", "entry_accessibility", "market_stability"):
        assert result["explanation"]["components"][name]["weight_used"] == 0.0
        assert result["explanation"]["components"][name]["weighted_points"] is None


def test_missing_required_component_gives_insufficient_data():
    config = OpportunityConfig()
    components = all_components(
        {
            "trend_momentum": None,
            "competition_level": 70.0,
            "newcomer_success": 80.0,
            "entry_accessibility": 70.0,
            "market_stability": 60.0,
            "data_confidence": 80.0,
        },
        confidence=0.80,
    )
    result = compute_opportunity_score(components, config=config)
    assert result["opportunity_score"] is None
    assert result["category"] == "insufficient_data"
    assert "trend_momentum" in result["missing_components"]
    assert any(
        "missing_required_components:trend_momentum" in reason
        for reason in result["explanation"]["insufficient_reasons"]
    )
    # Potential Score is still shown from the remaining potential components.
    assert result["potential_score"] is not None


def test_low_evidence_confidence_caps_or_invalidates_high_potential():
    config = OpportunityConfig()
    high = {
        "trend_momentum": 95.0,
        "competition_level": 95.0,
        "newcomer_success": 95.0,
        "entry_accessibility": 95.0,
        "market_stability": 95.0,
        "data_confidence": 40.0,
    }
    moderate_low = compute_opportunity_score(
        all_components(high, confidence=0.40), config=config
    )
    assert moderate_low["potential_score"] == pytest.approx(95.0)
    assert moderate_low["opportunity_score"] == pytest.approx(config.low_confidence_score_cap)
    assert moderate_low["evidence_confidence"] == 40.0
    assert moderate_low["explanation"]["confidence_cap_applied"] is True
    assert moderate_low["category"] == "moderate"
    assert any(
        "capped_by_evidence_confidence" in signal
        for signal in moderate_low["negative_signals"]
    )

    # Between caps: confidence 0.55 uses the moderate cap 70.
    capped_moderate = compute_opportunity_score(
        all_components(high, confidence=0.55), config=config
    )
    assert capped_moderate["opportunity_score"] == pytest.approx(
        config.moderate_confidence_score_cap
    )
    # Very low confidence invalidates the final score but keeps Potential visible.
    invalid = compute_opportunity_score(
        all_components(high, confidence=0.20), config=config
    )
    assert invalid["potential_score"] == pytest.approx(95.0)
    assert invalid["opportunity_score"] is None
    assert invalid["category"] == "insufficient_data"
    assert invalid["evidence_confidence"] == 20.0
    assert "high_potential_not_confirmed_due_to_low_confidence" in invalid["negative_signals"]


def test_competition_uses_period_views_not_lifetime_views():
    config = OpportunityConfig()
    videos = [
        make_video("old_video", "old_channel", latest_views=1_000_000),
        make_video("young_video", "young_channel", latest_views=50_000),
    ]
    channels = {
        "old_channel": ChannelObservation(channel_id="old_channel"),
        "young_channel": ChannelObservation(channel_id="young_channel"),
    }
    as_of = AS_OF
    # Old channel has huge lifetime views but almost no views gained in the window.
    snapshots = {
        "old_video": [
            VideoSnapshotObservation(1, as_of - timedelta(days=30), 999_000),
            VideoSnapshotObservation(2, as_of - timedelta(hours=1), 1_000_000),
        ],
        "young_video": [
            VideoSnapshotObservation(3, as_of - timedelta(days=40), 40_000),
            VideoSnapshotObservation(4, as_of - timedelta(hours=1), 50_000),
        ],
    }
    newcomer = NewcomerAnalyzer(config).analyze(videos, channels, as_of=as_of)
    component = CompetitionAnalyzer(config).analyze(
        videos,
        channels,
        newcomer,
        as_of=as_of,
        primary_window=make_window(2, 1, window_hours=168.0),
        publication_rate_per_day=2 / 7.0,
        snapshots_by_video=snapshots,
    )
    details = component.details
    assert details["views_window_days"] == 30
    assert details["period_views_method_counts"] == {"full_window": 2}
    assert details["period_views_known_videos"] == 2
    assert details["total_period_views"] == pytest.approx(11_000.0)
    # Lifetime totals would give old channel ~95% share; period views give ~9%.
    young_row = [row for row in details["channels"] if row["channel_id"] == "young_channel"][0]
    old_row = [row for row in details["channels"] if row["channel_id"] == "old_channel"][0]
    assert young_row["period_views"] == pytest.approx(10_000.0)
    assert old_row["period_views"] == pytest.approx(1_000.0)
    assert old_row["lifetime_known_views"] == 1_000_000
    assert young_row["view_share"] == pytest.approx(10 / 11, abs=1e-4)
    assert old_row["view_share"] == pytest.approx(1 / 11, abs=1e-4)
    expected_hhi = (10 / 11) ** 2 + (1 / 11) ** 2
    assert details["hhi_views"] == pytest.approx(expected_hhi, abs=1e-5)
    assert details["hhi_views_normalized"] == pytest.approx(2 * expected_hhi - 1, abs=1e-5)
    assert details["median_views_per_video"] == pytest.approx((1_000_000 + 50_000) / 2)
    assert details["median_period_views_per_video"] == pytest.approx(5_500.0)


def test_competition_without_period_view_history_does_not_fall_back_to_lifetime():
    config = OpportunityConfig()
    videos = [
        make_video("v1", "old_big", latest_views=1_000_000),
        make_video("v2", "new_small", latest_views=500),
    ]
    channels = {
        "old_big": ChannelObservation(channel_id="old_big"),
        "new_small": ChannelObservation(channel_id="new_small"),
    }
    newcomer = NewcomerAnalyzer(config).analyze(videos, channels, as_of=AS_OF)
    # No snapshots at all: view concentration must be unknown, not computed from lifetime views.
    component = CompetitionAnalyzer(config).analyze(
        videos,
        channels,
        newcomer,
        as_of=AS_OF,
        primary_window=make_window(2, 1, window_hours=168.0),
        publication_rate_per_day=2 / 7.0,
        snapshots_by_video={},
    )
    details = component.details
    assert component.score is not None
    assert details["top3_views_share"] is None
    assert details["hhi_views"] is None
    assert details["hhi_views_normalized"] is None
    assert details["total_period_views"] == 0.0
    assert details["period_views_known_videos"] == 0
    assert "view_concentration_unavailable_no_period_view_history" in details["limitations"]
    assert "period_views_missing_for_some_videos" in details["limitations"]
    assert "hhi" not in details["competition_pressure_weights_used"]
    assert "top3_views" not in details["competition_pressure_weights_used"]
    for row in details["channels"]:
        assert row["period_views"] is None
        assert row["view_share"] is None
        assert row["lifetime_known_views"] is not None
    # One single snapshot is also insufficient for period growth.
    single = CompetitionAnalyzer(config).analyze(
        videos,
        channels,
        newcomer,
        as_of=AS_OF,
        primary_window=make_window(2, 1, window_hours=168.0),
        publication_rate_per_day=2 / 7.0,
        snapshots_by_video={
            "v1": [VideoSnapshotObservation(1, AS_OF - timedelta(hours=1), 1_000_000)],
            "v2": [VideoSnapshotObservation(2, AS_OF - timedelta(hours=1), 500)],
        },
    )
    assert single.details["hhi_views"] is None
    assert single.details["top3_views_share"] is None


def test_partial_span_period_views_are_normalized_to_comparable_window():
    config = OpportunityConfig()
    videos = [
        make_video("a", "ca", latest_views=100_000),
        make_video("b", "cb", latest_views=100_000),
    ]
    channels = {
        "ca": ChannelObservation(channel_id="ca"),
        "cb": ChannelObservation(channel_id="cb"),
    }
    newcomer = NewcomerAnalyzer(config).analyze(videos, channels, as_of=AS_OF)
    snapshots = {
        # Delta 100 over 1h -> normalized to the same 30d window.
        "a": [
            VideoSnapshotObservation(1, AS_OF - timedelta(hours=1), 99_900),
            VideoSnapshotObservation(2, AS_OF, 100_000),
        ],
        # Delta 200 over 2h -> same gain rate per hour.
        "b": [
            VideoSnapshotObservation(3, AS_OF - timedelta(hours=2), 99_800),
            VideoSnapshotObservation(4, AS_OF, 100_000),
        ],
    }
    component = CompetitionAnalyzer(config).analyze(
        videos,
        channels,
        newcomer,
        as_of=AS_OF,
        primary_window=make_window(2, 1, window_hours=168.0),
        publication_rate_per_day=2 / 7.0,
        snapshots_by_video=snapshots,
    )
    details = component.details
    assert details["period_views_method_counts"] == {"normalized_partial_span": 2}
    assert details["top3_views_share"] == pytest.approx(1.0)
    assert details["hhi_views"] == pytest.approx(0.5, abs=1e-4)
    assert details["hhi_views_normalized"] == pytest.approx(0.0, abs=1e-4)
    assert details["channels"][0]["view_share"] == pytest.approx(0.5, abs=1e-4)
    assert details["channels"][1]["view_share"] == pytest.approx(0.5, abs=1e-4)
    assert "period_views_normalized_from_partial_span" in details["limitations"]
    for row in details["channels"]:
        assert row["period_views"] == pytest.approx(72_000.0, abs=1.0)

    # A tiny span below the configured minimum is ignored (never extrapolated).
    too_short = {
        "a": [
            VideoSnapshotObservation(1, AS_OF - timedelta(minutes=10), 99_900),
            VideoSnapshotObservation(2, AS_OF, 100_000),
        ],
        "b": snapshots["b"],
    }
    short_component = CompetitionAnalyzer(config).analyze(
        videos,
        channels,
        newcomer,
        as_of=AS_OF,
        primary_window=make_window(2, 1, window_hours=168.0),
        publication_rate_per_day=2 / 7.0,
        snapshots_by_video=too_short,
    )
    assert short_component.details["period_views_known_videos"] == 1


def test_newcomer_unmeasurable_is_null_and_distinct_from_measured_zero_failure():
    config = OpportunityConfig()
    channels = {
        "new_channel": ChannelObservation(
            channel_id="new_channel",
            published_at=AS_OF - timedelta(days=20),
            row_created_at=AS_OF - timedelta(days=15),
            first_observed_at=AS_OF - timedelta(days=15),
            subscriber_count=5_000,
            latest_snapshot_at=AS_OF - timedelta(days=1),
            latest_snapshot_id=1,
            snapshot_ids=(1,),
        )
    }
    # Outlier is unknown (None) because the channel has too few peer videos.
    unmeasured_videos = [
        make_video("u1", "new_channel", outlier=None),
        make_video("u2", "new_channel", outlier=None),
    ]
    unmeasured_stats = NewcomerAnalyzer(config).analyze(
        unmeasured_videos, channels, as_of=AS_OF
    )
    unmeasured_category = unmeasured_stats["categories"]["verified_new"]
    assert unmeasured_category["outlier_evaluable_videos"] == 0
    assert unmeasured_category["outlier_rate"] is None
    assert unmeasured_category["successful_channel_share"] is None
    unmeasured = compute_newcomer_success(
        unmeasured_videos,
        unmeasured_stats,
        as_of=AS_OF,
        window_hours=168.0,
        config=config,
    )
    assert unmeasured.score is None
    assert unmeasured.missing_reason == "newcomer_performance_unavailable"
    assert unmeasured.details["per_category"]["verified_new"]["outlier_rate"] is None

    # Same channel with evaluable peer baselines and zero outliers is measured failure.
    measured_videos = [
        make_video("m1", "new_channel", outlier=False),
        make_video("m2", "new_channel", outlier=False),
    ]
    measured_stats = NewcomerAnalyzer(config).analyze(
        measured_videos, channels, as_of=AS_OF
    )
    measured_category = measured_stats["categories"]["verified_new"]
    assert measured_category["outlier_evaluable_videos"] == 2
    assert measured_category["outlier_rate"] == 0.0
    assert measured_category["successful_channel_share"] == 0.0
    measured = compute_newcomer_success(
        measured_videos,
        measured_stats,
        as_of=AS_OF,
        window_hours=168.0,
        config=config,
    )
    assert measured.score is not None
    assert 0.0 <= measured.score < 20.0
    assert measured.details["per_category"]["verified_new"]["outlier_rate"] == 0.0


def test_missing_component_is_unavailable_not_negative_failure_signal():
    config = OpportunityConfig()
    components = all_components(
        {
            "trend_momentum": 80.0,
            "competition_level": 75.0,
            "newcomer_success": None,
            "entry_accessibility": 70.0,
            "market_stability": None,
            "data_confidence": 80.0,
        },
        confidence=0.80,
    )
    components["newcomer_success"].missing_reason = "newcomer_performance_unavailable"
    components["market_stability"].missing_reason = "no_stability_signals"
    result = compute_opportunity_score(components, config=config)
    assert result["opportunity_score"] is not None
    assert not any(
        signal.startswith("newcomer_success_unavailable")
        or signal.startswith("missing_component:newcomer_success")
        for signal in result["negative_signals"]
    )
    assert "newcomer_success_unavailable:newcomer_performance_unavailable" in result["unavailable_signals"]
    assert "missing_component:newcomer_success:newcomer_performance_unavailable" in result["unavailable_signals"]
    assert "missing_component:market_stability:no_stability_signals" in result["unavailable_signals"]
    # Missing components are omitted and weights renormalized, not counted as zero.
    assert "newcomer_success" not in result["weights"]["used"]
    assert "market_stability" not in result["weights"]["used"]
    assert result["component_coverage"] == pytest.approx(0.70)
    assert result["coverage_cap"] == pytest.approx(70.0)


def test_component_coverage_cap_and_exceptional_requires_full_coverage():
    config = OpportunityConfig()
    full = compute_opportunity_score(
        all_components(
            {
                "trend_momentum": 95.0,
                "competition_level": 95.0,
                "newcomer_success": 95.0,
                "entry_accessibility": 95.0,
                "market_stability": 50.0,
                "data_confidence": 80.0,
            },
            confidence=0.80,
        ),
        config=config,
    )
    assert full["component_coverage"] == pytest.approx(1.0)
    assert full["coverage_cap"] == pytest.approx(100.0)
    assert full["coverage_cap_applied"] is False
    assert full["opportunity_score"] == pytest.approx(
        (95 * 0.75 + 50 * 0.10 + 80 * 0.15), abs=0.01
    )
    assert full["category"] == "exceptional"

    # Missing the low-scoring 10% stability component renormalizes raw blend
    # upward, but the coverage cap (90) and full-coverage rule for exceptional
    # keep the result comparable and below the exceptional category.
    missing_stability = compute_opportunity_score(
        all_components(
            {
                "trend_momentum": 95.0,
                "competition_level": 95.0,
                "newcomer_success": 95.0,
                "entry_accessibility": 95.0,
                "market_stability": None,
                "data_confidence": 80.0,
            },
            confidence=0.80,
        ),
        config=config,
    )
    assert missing_stability["component_weight_coverage"] == pytest.approx(0.90)
    assert missing_stability["coverage_cap"] == pytest.approx(90.0)
    assert (
        missing_stability["explanation"]["raw_blended_score"]
        > full["opportunity_score"]
    )
    assert missing_stability["opportunity_score"] == pytest.approx(90.0)
    assert missing_stability["coverage_cap_applied"] is True
    assert missing_stability["category"] == "high"
    assert missing_stability["category"] != "exceptional"


def test_potential_score_is_not_confirmed_when_evidence_confidence_is_insufficient():
    config = OpportunityConfig()
    components = all_components(
        {
            "trend_momentum": 95.0,
            "competition_level": 95.0,
            "newcomer_success": 95.0,
            "entry_accessibility": 95.0,
            "market_stability": 95.0,
            "data_confidence": 20.0,
        },
        confidence=0.20,
    )
    result = compute_opportunity_score(components, config=config)
    assert result["opportunity_score"] is None
    assert result["potential_score"] == pytest.approx(95.0)
    assert result["potential_score_is_confirmed"] is False
    assert result["potential_score_status"] == "indicative_only_insufficient_evidence"
    assert result["category"] == "insufficient_data"
    assert "unconfirmed and shown for diagnostics only" in result["explanation"]["summary"]
    assert result["explanation"]["potential_score_is_confirmed"] is False
    assert result["explanation"]["potential_score_status"] == "indicative_only_insufficient_evidence"

    confirmed = compute_opportunity_score(
        all_components(
            {
                "trend_momentum": 95.0,
                "competition_level": 95.0,
                "newcomer_success": 95.0,
                "entry_accessibility": 95.0,
                "market_stability": 95.0,
                "data_confidence": 80.0,
            },
            confidence=0.80,
        ),
        config=config,
    )
    assert confirmed["potential_score_is_confirmed"] is True
    assert confirmed["potential_score_status"] == "confirmed_by_evidence"


def test_select_opportunities_filters_and_sorts_with_null_last():
    rows = [
        {
            "trend_key": "b",
            "opportunity_score": 50.0,
            "potential_score": 60.0,
            "evidence_confidence": 70.0,
            "category": "moderate",
            "components": {"trend_momentum": 80.0, "competition_level": 40.0},
        },
        {
            "trend_key": "a",
            "opportunity_score": 80.0,
            "potential_score": 85.0,
            "evidence_confidence": 75.0,
            "category": "high",
            "components": {"trend_momentum": 60.0, "competition_level": 90.0},
        },
        {
            "trend_key": "c",
            "opportunity_score": None,
            "potential_score": 90.0,
            "evidence_confidence": 20.0,
            "category": "insufficient_data",
            "components": {"trend_momentum": None, "competition_level": 70.0},
        },
    ]
    ordered = select_opportunities(rows, limit=10)
    assert [row["trend_key"] for row in ordered] == ["a", "b", "c"]
    filtered = select_opportunities(rows, category="insufficient_data", limit=10)
    assert [row["trend_key"] for row in filtered] == ["c"]
    by_momentum = select_opportunities(rows, sort_by="trend_momentum", limit=10)
    assert [row["trend_key"] for row in by_momentum] == ["b", "a", "c"]
    by_competition = select_opportunities(rows, sort_by="competition_level", limit=2)
    assert [row["trend_key"] for row in by_competition] == ["a", "c"]
    assert len(select_opportunities(rows, limit=1)) == 1
    with pytest.raises(ValueError):
        select_opportunities(rows, category="unknown_category")
    with pytest.raises(ValueError):
        select_opportunities(rows, sort_by="unknown_field")
    with pytest.raises(ValueError):
        select_opportunities(rows, limit=0)
