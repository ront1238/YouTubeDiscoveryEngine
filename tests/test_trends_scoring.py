from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from discovery.trends import TitleFeatures, TrendConfig
from discovery.trends.scoring import (
    channel_spread_component,
    compute_group_metrics,
    compute_trend_score,
    compute_windows,
    content_growth_component,
    outlier_density_component,
    recency_component,
    view_growth_component,
)
from discovery.trends.types import TrendVideo

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
EMPTY_TITLE = TitleFeatures("", (), frozenset(), frozenset())


def make_video(
    video_id: str,
    channel_id: str,
    *,
    days_ago: float = 0.0,
    hours_ago: float | None = None,
    views_per_day: float | None = 100.0,
    latest_views: int | None = 1000,
    velocity_per_hour: float | None = 10.0,
    acceleration_per_hour2: float | None = None,
    acceleration_direction: str = "unknown",
    rapid_growth: bool | None = False,
    accelerating: bool | None = False,
    outlier: bool | None = False,
    outlier_score: float | None = 0.0,
    data_confidence: float = 0.8,
    video_format: str = "long_form",
    language: str = "en",
) -> TrendVideo:
    age_hours = hours_ago if hours_ago is not None else days_ago * 24.0
    return TrendVideo(
        video_id=video_id,
        title=f"Video {video_id}",
        channel_id=channel_id,
        published_at=AS_OF - timedelta(hours=age_hours),
        format=video_format,
        default_language=language,
        default_audio_language=None,
        language=language,
        category_id="27",
        duration_seconds=600,
        tags=frozenset(),
        title_features=EMPTY_TITLE,
        metadata_snapshot_id=1,
        video_snapshot_ids=(1,),
        latest_views=latest_views,
        age_days=age_hours / 24.0 if age_hours > 0 else None,
        views_per_day=views_per_day,
        velocity_per_hour=velocity_per_hour,
        acceleration_per_hour2=acceleration_per_hour2,
        acceleration_direction=acceleration_direction,
        rapid_growth=rapid_growth,
        accelerating=accelerating,
        outlier=outlier,
        outlier_score=outlier_score,
        data_confidence=data_confidence,
    )


def test_windows_compute_current_previous_growth_channels_and_distributions():
    videos = [
        # Current 7d window: 4 videos, channels c1..c4 (c1/c2 existed before, c3/c4 are new).
        make_video("cur1", "c1", days_ago=2, views_per_day=100, rapid_growth=True, accelerating=True, outlier=True),
        make_video("cur2", "c2", days_ago=3, views_per_day=200, rapid_growth=True, outlier=False),
        make_video("cur3", "c3", days_ago=4, views_per_day=300, outlier=False),
        make_video("cur4", "c4", days_ago=0.5, views_per_day=400, outlier=None, video_format="short_candidate", language="de"),
        # Previous 7d window: 2 videos, c1 and c2 already existed then.
        make_video("prev1", "c1", days_ago=9, views_per_day=50, outlier=False),
        make_video("prev2", "c2", days_ago=10, views_per_day=150, outlier=None),
        # Outside 7d/previous 7d but inside 30d lookback.
        make_video("old1", "c5", days_ago=20, views_per_day=30, outlier=False),
    ]
    config = TrendConfig()
    windows = compute_windows(videos, as_of=AS_OF, config=config)
    week = windows["7d"]

    current = week["current"]
    previous = week["previous"]
    assert current["videos"] == 4
    assert previous["videos"] == 2
    assert current["channels"] == 4
    assert current["new_channels"] == 2  # c3, c4
    assert previous["channels"] == 2
    assert current["max_channel_share"] == pytest.approx(0.25)
    assert current["channel_hhi"] == pytest.approx(0.25)
    assert current["high_velocity_videos"] == 2
    assert current["high_acceleration_videos"] == 1
    assert current["outlier_videos"] == 1
    assert current["outlier_evaluable_videos"] == 3
    assert current["outlier_density"] == pytest.approx(1 / 3, abs=0.0001)
    assert current["median_views_per_day"] == pytest.approx(250.0)
    assert previous["median_views_per_day"] == pytest.approx(100.0)
    assert current["median_velocity_per_hour"] == pytest.approx(10.0)
    assert current["format_distribution"] == {"long_form": 3, "short_candidate": 1}
    assert current["language_distribution"] == {"de": 1, "en": 3}
    assert week["publication_growth"] == 2
    assert week["publication_growth_ratio"] == pytest.approx(1.0)
    assert week["publication_rate_per_day"] == pytest.approx(4 / 7, abs=0.001)
    assert week["publication_rate_change"] == pytest.approx(2 / 7, abs=0.001)
    assert week["publication_rate_change_ratio"] == pytest.approx(1.0)
    assert week["channel_growth"] == 2
    assert week["channel_growth_ratio"] == pytest.approx(1.0)
    assert week["views_per_day_change"] == pytest.approx(150.0)
    assert week["views_per_day_change_ratio"] == pytest.approx(1.5)
    assert week["velocity_change"] == pytest.approx(0.0)
    assert week["velocity_change_ratio"] == pytest.approx(0.0)

    day = windows["24h"]
    assert day["current"]["videos"] == 1  # cur4 is 12h old
    assert day["previous"]["videos"] == 0
    assert day["publication_growth"] == 1
    assert day["publication_growth_ratio"] is None
    assert day["views_per_day_change"] is None

    month = windows["30d"]
    assert month["current"]["videos"] == 7
    assert month["previous"]["videos"] == 0
    assert month["publication_growth_ratio"] is None


def test_channel_spread_prefers_independent_channels_over_one_channel_volume():
    config = TrendConfig()
    one_channel = [make_video(f"solo{i}", "one", days_ago=1 + i * 0.05) for i in range(20)]
    spread = [make_video(f"multi{i}", f"ch{i % 10}", days_ago=1 + i * 0.05) for i in range(15)]

    solo_windows = compute_windows(one_channel, as_of=AS_OF, config=config)
    spread_windows = compute_windows(spread, as_of=AS_OF, config=config)
    solo_component = channel_spread_component(solo_windows["7d"]["current"], config)
    spread_component = channel_spread_component(spread_windows["7d"]["current"], config)

    assert solo_windows["7d"]["current"]["videos"] == 20
    assert spread_windows["7d"]["current"]["videos"] == 15
    assert solo_component.score is not None and spread_component.score is not None
    assert spread_component.score > solo_component.score + 30
    assert solo_component.detail["current_channels"] == 1
    assert solo_component.detail["channel_hhi"] == pytest.approx(1.0)
    assert spread_component.detail["current_channels"] == 10
    assert spread_component.detail["new_channels"] == 10
    # Even though the single-channel group has more videos, its spread is much lower.
    assert solo_component.score < 40
    assert spread_component.score > 80


def test_content_growth_component_normalization_and_emergence():
    config = TrendConfig(emergence_scale_publications=5.0)
    cases = [
        (4, 2, 100.0),
        (1, 2, 25.0),
        (2, 2, 50.0),
        (0, 2, 0.0),
        (5, 0, 50.0),
        (15, 0, 75.0),
        (0, 0, None),
    ]
    for current_count, previous_count, expected in cases:
        result = content_growth_component(
            {"videos": current_count},
            {"videos": previous_count},
            config,
        )
        assert result.score == expected, (current_count, previous_count)
    no_previous = content_growth_component({"videos": 5}, {"videos": 0}, config)
    assert no_previous.detail["basis"] == "emergence_without_previous_publications"
    assert no_previous.detail["growth_ratio"] is None


def test_view_growth_component_uses_median_views_and_handles_missing_history():
    config = TrendConfig(view_growth_scale_views_per_day=100.0)
    assert view_growth_component({"median_views_per_day": 250.0}, {"median_views_per_day": 100.0}, config).score == 100.0
    assert view_growth_component({"median_views_per_day": 50.0}, {"median_views_per_day": 100.0}, config).score == 25.0
    assert view_growth_component({"median_views_per_day": 100.0}, {"median_views_per_day": 100.0}, config).score == 50.0
    assert view_growth_component({"median_views_per_day": 100.0}, {"median_views_per_day": 0.0}, config).score == 50.0
    assert view_growth_component({"median_views_per_day": 0.0}, {"median_views_per_day": 0.0}, config).score == 50.0
    missing_previous = view_growth_component({"median_views_per_day": 100.0}, {"median_views_per_day": None}, config)
    assert missing_previous.score is None
    assert missing_previous.detail["basis"] == "insufficient_median_views_per_day_history"
    missing_current = view_growth_component({"median_views_per_day": None}, {"median_views_per_day": 100.0}, config)
    assert missing_current.score is None


def test_outlier_density_and_recency_components():
    config = TrendConfig(outlier_density_full=0.5, recency_24h_weight=0.4)
    unknown = outlier_density_component({"outlier_evaluable_videos": 0, "outlier_videos": 0, "outlier_density": None}, config)
    assert unknown.score is None
    half = outlier_density_component({"outlier_evaluable_videos": 4, "outlier_videos": 1, "outlier_density": 0.25}, config)
    assert half.score == 50.0
    saturated = outlier_density_component({"outlier_evaluable_videos": 4, "outlier_videos": 3, "outlier_density": 0.75}, config)
    assert saturated.score == 100.0

    fresh = recency_component({"videos": 2, "median_age_hours": 0.0, "last_24h_share": 1.0}, config)
    assert fresh.score == 100.0
    old = recency_component({"videos": 2, "median_age_hours": 168.0, "last_24h_share": 0.0}, config)
    assert old.score == 0.0
    mixed = recency_component({"videos": 2, "median_age_hours": 84.0, "last_24h_share": 0.0}, config)
    assert mixed.score == pytest.approx(30.0)  # 0.6 * (1 - 0.5) * 100
    none_current = recency_component({"videos": 0, "median_age_hours": None, "last_24h_share": None}, config)
    assert none_current.score == 0.0


def _emerging_videos():
    return [
        make_video("e1", "c1", days_ago=2, outlier=None, outlier_score=None, data_confidence=0.8),
        make_video("e2", "c2", days_ago=2.5, outlier=None, outlier_score=None, data_confidence=0.8),
        make_video("e3", "c3", days_ago=1.5, outlier=None, outlier_score=None, data_confidence=0.8),
        make_video("e4", "c4", days_ago=1, outlier=None, outlier_score=None, data_confidence=0.8),
    ]


def _established_videos():
    videos = []
    # current 7d: 4 videos / 4 channels
    for index in range(4):
        videos.append(make_video(f"ec{index}", f"c{index}", days_ago=1 + index * 0.3))
    # previous 7d: 3 videos / 3 channels (also inside current 30d)
    for index in range(3):
        videos.append(make_video(f"ep{index}", f"p{index}", days_ago=9 + index * 0.2))
    # 20 days ago: 2 more publications inside current 30d but outside primary/previous 7d
    for index in range(2):
        videos.append(make_video(f"e30{index}", f"q{index}", days_ago=20 + index * 0.2))
    # previous 30d (30-60 days ago): 6 videos; retention of current 30d (9) vs prev (6) = 1.5
    for index in range(6):
        videos.append(make_video(f"ep30{index}", f"r{index}", days_ago=38 + index * 0.2))
    return videos


def _growing_videos():
    videos = []
    # current 7d: 6 videos / 3 channels
    for index in range(6):
        videos.append(make_video(f"gc{index}", f"c{index % 3}", days_ago=1 + index * 0.5))
    # previous 7d: 3 videos / 2 channels; no previous 30d videos -> not yet established
    for index in range(3):
        videos.append(make_video(f"gp{index}", f"c{index % 2}", days_ago=8 + index * 0.5))
    return videos


def _declining_videos():
    videos = []
    for index in range(2):
        videos.append(make_video(f"dc{index}", f"c{index}", days_ago=1 + index * 0.5))
    for index in range(4):
        videos.append(make_video(f"dp{index}", f"c{index % 4}", days_ago=8 + index * 0.5))
    return videos


def test_trend_score_weights_components_and_explanation_are_reconstructible():
    config = TrendConfig()
    windows = compute_windows(_emerging_videos(), as_of=AS_OF, config=config)
    score = compute_trend_score(windows, config)

    assert score.trend_score is not None
    assert 0.0 <= score.trend_score <= 100.0
    explanation = score.explanation
    declared = explanation["weights_declared"]
    used = explanation["weights_used"]
    assert sum(declared.values()) == pytest.approx(1.0)
    assert sum(used.values()) == pytest.approx(1.0)
    # View Growth and Outlier Density have no history here and are omitted, not zeroed.
    assert score.component_scores["view_growth"] is None
    assert score.component_scores["outlier_density"] is None
    assert "view_growth" in explanation["missing_components"]
    assert "outlier_density" in explanation["missing_components"]
    assert "view_growth" not in used
    assert "outlier_density" not in used
    assert set(used) == {"content_growth", "channel_spread", "recency", "data_confidence"}

    reconstructed = 0.0
    for name, weight in used.items():
        component = explanation["components"][name]
        assert component["score"] == pytest.approx(score.component_scores[name], abs=0.01)
        assert component["weight_used"] == pytest.approx(weight, abs=1e-6)
        assert component["weighted_points"] == pytest.approx(
            score.component_scores[name] * weight, abs=0.02
        )
        reconstructed += score.component_scores[name] * weight
    assert score.trend_score == pytest.approx(reconstructed, abs=0.01)
    assert all(
        value is None or 0.0 <= value <= 100.0
        for value in score.component_scores.values()
    )
    assert "insufficient_view_growth_history" in score.limitations
    assert "outlier_baselines_unavailable" in score.limitations
    assert "no_previous_primary_window" in score.limitations


def test_trend_score_optional_component_weights_are_renormalized_without_zero_filling():
    videos = _emerging_videos()
    videos[0] = make_video("e1", "c1", days_ago=2, outlier=True, outlier_score=5.0)
    videos[1] = make_video("e2", "c2", days_ago=2.5, outlier=False)
    videos[2] = make_video("e3", "c3", days_ago=1.5, outlier=False)
    videos[3] = make_video("e4", "c4", days_ago=1, outlier=None)
    config = TrendConfig()
    score = compute_trend_score(compute_windows(videos, as_of=AS_OF, config=config), config)
    assert score.component_scores["outlier_density"] == pytest.approx(66.66, abs=0.01)
    assert "outlier_density" in score.weights_used
    assert "view_growth" not in score.weights_used
    assert sum(score.weights_used.values()) == pytest.approx(1.0)


def test_all_five_trend_states_are_reachable_with_configured_thresholds():
    config = TrendConfig()

    emerging = compute_trend_score(
        compute_windows(_emerging_videos(), as_of=AS_OF, config=config), config
    )
    growing = compute_trend_score(
        compute_windows(_growing_videos(), as_of=AS_OF, config=config), config
    )
    established = compute_trend_score(
        compute_windows(_established_videos(), as_of=AS_OF, config=config), config
    )
    declining = compute_trend_score(
        compute_windows(_declining_videos(), as_of=AS_OF, config=config), config
    )

    assert emerging.status == "emerging"
    assert growing.status == "growing"
    assert established.status == "established"
    assert declining.status == "declining"
    assert all(
        result.trend_score is not None
        for result in (emerging, growing, established, declining)
    )
    assert 0.0 <= declining.trend_score < emerging.trend_score <= 100.0
    assert growing.trend_score >= config.growing_min_score
    assert established.trend_score >= config.established_min_score

    # Insufficient data: no publications in the primary current window.
    stale = [make_video(f"old{i}", f"c{i}", days_ago=10, hours_ago=None) for i in range(4)]
    insufficient = compute_trend_score(
        compute_windows(stale, as_of=AS_OF, config=config), config
    )
    assert insufficient.status == "insufficient_data"
    assert insufficient.trend_score is None
    assert "no_current_publications" in insufficient.limitations
    assert set(
        [emerging.status, growing.status, established.status, declining.status, insufficient.status]
    ) == {"emerging", "growing", "established", "declining", "insufficient_data"}


def test_low_data_confidence_marks_insufficient_data_and_score_is_null():
    videos = [make_video(f"v{i}", f"c{i}", days_ago=1 + i * 0.1, data_confidence=0.1) for i in range(4)]
    config = TrendConfig(min_data_confidence=0.35)
    score = compute_trend_score(compute_windows(videos, as_of=AS_OF, config=config), config)
    assert score.trend_score is None
    assert score.status == "insufficient_data"
    assert "low_data_confidence" in score.limitations
    assert score.component_scores["data_confidence"] == pytest.approx(10.0)
    # Component values remain visible for diagnostics even though the total is NULL.
    assert score.component_scores["content_growth"] is not None


def test_compute_group_metrics_returns_flat_persistable_fields():
    config = TrendConfig()
    result = compute_group_metrics(_growing_videos(), as_of=AS_OF, config=config)
    assert result["status"] == "growing"
    assert result["videos_count"] == 6
    assert result["total_videos"] == 9
    assert result["channels_count"] == 3
    assert result["total_channels"] == 3
    assert result["publication_growth"] == 3
    assert result["publication_growth_ratio"] == pytest.approx(1.0)
    assert result["publication_rate_per_day"] == pytest.approx(6 / 7, abs=0.001)
    assert result["publication_rate_change"] == pytest.approx(3 / 7, abs=0.001)
    assert result["publication_rate_change_ratio"] == pytest.approx(1.0)
    assert result["channel_growth"] == 1  # current 3 channels, previous 2
    assert result["channel_growth_ratio"] == pytest.approx(0.5)
    assert result["median_velocity_per_hour"] == pytest.approx(10.0)
    assert result["median_velocity_change"] == pytest.approx(0.0)
    assert result["high_velocity_count"] == 0  # helper default rapid_growth=False; no fake flags
    assert set(result["windows"]) == {"24h", "7d", "30d"}
    assert result["components"]["content_growth"] == pytest.approx(100.0)
    assert result["explanation"]["primary_window"] == "7d"
    assert isinstance(result["format_distribution"], dict)
    assert isinstance(result["language_distribution"], dict)


def test_trend_config_validation_and_custom_weights():
    config = TrendConfig(weight_content_growth=2, weight_view_growth=0, weight_channel_spread=1, weight_outlier_density=1, weight_recency=0, weight_data_confidence=1)
    assert sum(config.weight_map().values()) == pytest.approx(1.0)
    assert config.weight_map()["content_growth"] == pytest.approx(0.4)
    for kwargs in (
        {"lookback_days": 30},
        {"min_videos_per_trend": 0},
        {"min_channels_per_trend": 0},
        {"weight_content_growth": -1},
        {"weight_content_growth": 0, "weight_view_growth": 0, "weight_channel_spread": 0, "weight_outlier_density": 0, "weight_recency": 0, "weight_data_confidence": 0},
        {"primary_window": "1h"},
        {"outlier_density_full": 0},
        {"min_data_confidence": 1.5},
        {"emerging_min_score": 101},
        {"spread_channel_target": 0},
    ):
        with pytest.raises(ValueError):
            TrendConfig(**kwargs)
