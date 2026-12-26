from __future__ import annotations

from datetime import datetime, timedelta, timezone

from discovery.monitoring import AlertEngine
from tests.monitor_helpers import make_monitor_settings

UTC = timezone.utc
NOW = datetime(2026, 1, 10, 12, 0, 0, tzinfo=UTC)


def viral_row(**overrides):
    row = {
        "video_id": "vid1",
        "title": "Fast growing video",
        "channel_id": "ch1",
        "channel_title": "Channel One",
        "video_url": "https://www.youtube.com/watch?v=vid1",
        "published_at": NOW - timedelta(days=2),
        "format": "long_form",
        "format_is_estimate": False,
        "latest_views": 50_000,
        "velocity_per_hour": 500.0,
        "acceleration_per_hour2": 12.5,
        "acceleration_direction": "accelerating",
        "outlier_score": 4.2,
        "outlier": True,
        "rapid_growth": True,
        "accelerating": True,
        "insufficient_data": False,
        "data_confidence": 0.85,
        "latest_snapshot_at": NOW - timedelta(minutes=5),
    }
    row.update(overrides)
    return row


def trend_row(**overrides):
    row = {
        "id": 11,
        "trend_key": "trend-key-ai",
        "label": "AI Tools for Teachers",
        "status": "emerging",
        "trend_score": 68.5,
        "data_confidence_score": 75.0,
        "videos_count": 5,
        "total_videos": 8,
        "channels_count": 4,
        "total_channels": 5,
        "publication_growth": 3,
        "publication_growth_ratio": 0.6,
        "publication_rate_per_day": 2.0,
        "publication_rate_change_ratio": 0.5,
        "median_views_per_day": 1200.0,
        "median_views_per_day_change_ratio": 0.4,
        "median_velocity_per_hour": 80.0,
        "median_velocity_change_ratio": 0.3,
        "high_velocity_count": 2,
        "high_acceleration_count": 1,
        "outlier_count": 1,
        "video_ids": ["v1", "v2", "v3"],
    }
    row.update(overrides)
    return row


def opportunity_row(**overrides):
    row = {
        "opportunity_id": 5,
        "id": 5,
        "trend_id": 11,
        "trend_key": "trend-key-ai",
        "label": "AI Tools for Teachers",
        "category": "high",
        "opportunity_score": 72.4,
        "potential_score": 78.1,
        "evidence_confidence": 68.0,
        "trend_score": 68.5,
        "explanation": {
            "positive_signals": [
                "positive_trend_momentum",
                "growing_publication_output",
                "several_independent_authors",
            ],
            "negative_signals": ["production_complexity_unknown"],
            "unavailable_signals": ["newcomer_success_unavailable:old"],
        },
    }
    row.update(overrides)
    return row


def detail_lookup(trend_id: int):
    if trend_id not in {11, 5}:
        return None
    return {
        "trend_id": trend_id,
        "videos": [
            {
                "video_id": "v1",
                "title": "Example Video One",
                "channel_id": "c1",
                "latest_views": 1000,
                "velocity_per_hour": 100.0,
            },
            {
                "video_id": "v2",
                "title": "Example Video Two",
                "channel_id": "c2",
                "latest_views": 2000,
                "velocity_per_hour": 200.0,
            },
        ],
        "_comment": "ignored",
    }


def test_viral_alert_requires_confirmed_growth_not_just_popularity():
    engine = AlertEngine(make_monitor_settings())

    # High views alone are not a viral alert.
    no_growth = engine.evaluate(
        analytics_rows=[
            viral_row(
                latest_views=50_000_000,
                velocity_per_hour=10.0,
                rapid_growth=False,
                accelerating=False,
                outlier=False,
            )
        ],
        trend_rows=[],
        opportunity_rows=[],
    )
    assert no_growth == []

    # Confirmed fast growth but confidence below the configurable threshold.
    low_confidence = engine.evaluate(
        analytics_rows=[viral_row(data_confidence=0.55)],
        trend_rows=[],
        opportunity_rows=[],
    )
    assert low_confidence == []

    # Insufficient data can never be sent as a high-confidence finding.
    insufficient = engine.evaluate(
        analytics_rows=[viral_row(insufficient_data=True, data_confidence=0.95)],
        trend_rows=[],
        opportunity_rows=[],
    )
    assert insufficient == []

    candidates = engine.evaluate(
        analytics_rows=[viral_row()],
        trend_rows=[],
        opportunity_rows=[],
        channel_subscriber_lookup=lambda ids: {"ch1": 5000},
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.alert_type == "viral_video"
    assert candidate.alert_key == "viral_video:vid1"
    text = candidate.message
    for expected in (
        "VIRAL VIDEO ALERT",
        "Fast growing video",
        "https://www.youtube.com/watch?v=vid1",
        "Channel One",
        "50 000",
        "5 000",
        "long_form",
        "500.00",
        "12.50",
        "4.20",
        "0.85",
        "2026-01-08",
        "rapid_growth=да",
    ):
        assert expected in text
    assert candidate.metrics["subscribers"] == 5000


def test_viral_alert_keeps_missing_subscriber_data_unknown():
    engine = AlertEngine(make_monitor_settings())
    candidates = engine.evaluate(
        analytics_rows=[viral_row(outlier=None, outlier_score=None)],
        trend_rows=[],
        opportunity_rows=[],
        channel_subscriber_lookup=lambda ids: {},
    )
    assert len(candidates) == 1
    text = candidates[0].message
    assert "Подписчики канала: н/д (нет данных)" in text
    assert candidate_missing_zero(candidates) is None
    assert "Outlier Score: н/д" in text


def candidate_missing_zero(candidates):
    # Explicit helper makes the intent clear: unknown subscriber remains None.
    for candidate in candidates:
        assert candidate.metrics["subscribers"] is None
    return None


def test_trend_alert_uses_existing_trend_score_and_confidence_with_examples():
    engine = AlertEngine(make_monitor_settings())
    assert engine.evaluate(
        analytics_rows=[],
        trend_rows=[trend_row(status="declining")],
        opportunity_rows=[],
    ) == []
    assert engine.evaluate(
        analytics_rows=[],
        trend_rows=[trend_row(data_confidence_score=40.0)],
        opportunity_rows=[],
    ) == []
    assert engine.evaluate(
        analytics_rows=[],
        trend_rows=[trend_row(trend_score=40.0)],
        opportunity_rows=[],
    ) == []
    assert engine.evaluate(
        analytics_rows=[],
        trend_rows=[trend_row(trend_score=None)],
        opportunity_rows=[],
    ) == []

    candidates = engine.evaluate(
        analytics_rows=[],
        trend_rows=[trend_row()],
        opportunity_rows=[],
        trend_detail_lookup=detail_lookup,
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.alert_key == "emerging_trend:trend-key-ai"
    text = candidate.message
    for expected in (
        "EMERGING TREND ALERT",
        "AI Tools for Teachers",
        "всего 8",
        "в текущем окне 5",
        "Независимых каналов: 5",
        "Динамика публикаций: 3 (+60.0%)",
        "Trend Score: 68.50/100",
        "Confidence: 0.75 (75.00/100)",
        "Example Video One — https://www.youtube.com/watch?v=v1",
        "Example Video Two — https://www.youtube.com/watch?v=v2",
    ):
        assert expected in text
    assert candidate.metrics["example_links"] == [
        "https://www.youtube.com/watch?v=v1",
        "https://www.youtube.com/watch?v=v2",
    ]


def test_trend_alert_falls_back_to_video_ids_when_detail_lookup_missing():
    engine = AlertEngine(make_monitor_settings())
    candidates = engine.evaluate(
        analytics_rows=[],
        trend_rows=[trend_row()],
        opportunity_rows=[],
        trend_detail_lookup=None,
    )
    assert len(candidates) == 1
    assert "https://www.youtube.com/watch?v=v1" in candidates[0].message
    assert "https://www.youtube.com/watch?v=v3" in candidates[0].message


def test_opportunity_alert_requires_category_score_confidence_and_lists_signals():
    engine = AlertEngine(make_monitor_settings())
    assert engine.evaluate(
        analytics_rows=[],
        trend_rows=[],
        opportunity_rows=[opportunity_row(category="insufficient_data")],
    ) == []
    assert engine.evaluate(
        analytics_rows=[],
        trend_rows=[],
        opportunity_rows=[opportunity_row(category="moderate")],
    ) == []
    assert engine.evaluate(
        analytics_rows=[],
        trend_rows=[],
        opportunity_rows=[opportunity_row(evidence_confidence=50.0)],
    ) == []
    assert engine.evaluate(
        analytics_rows=[],
        trend_rows=[],
        opportunity_rows=[opportunity_row(opportunity_score=None)],
    ) == []

    candidates = engine.evaluate(
        analytics_rows=[],
        trend_rows=[],
        opportunity_rows=[opportunity_row()],
        trend_detail_lookup=detail_lookup,
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.alert_key == "opportunity:trend-key-ai"
    text = candidate.message
    for expected in (
        "OPPORTUNITY ALERT",
        "Opportunity Score: 72.40/100",
        "Potential Score: 78.10/100",
        "Evidence Confidence: 68.00/100 (0.68)",
        "растущий momentum тренда",
        "растёт частота публикаций",
        "несколько независимых авторов",
        "сложность производства не определена по метаданным",
        "успех новичков недоступен: old",
        "Example Video One — https://www.youtube.com/watch?v=v1",
    ):
        assert expected in text


def test_alert_repeat_cooldown_and_significant_change():
    engine = AlertEngine(
        make_monitor_settings(
            alert_repeat_cooldown_minutes=60,
            alert_repeat_min_views_growth_pct=50,
            alert_repeat_min_velocity_change_pct=50,
            alert_trend_repeat_score_delta=10,
            alert_opportunity_repeat_score_delta=10,
        )
    )
    viral = engine.evaluate(
        analytics_rows=[viral_row()],
        trend_rows=[],
        opportunity_rows=[],
    )[0]
    assert engine.should_create_event(viral, None, now=NOW) is True
    assert engine.should_create_event(
        viral,
        {"last_sent_at": NOW - timedelta(minutes=30), "last_metrics": viral.metrics},
        now=NOW,
    ) is False
    # Cooldown elapsed but no significant change -> still deduplicated.
    assert engine.should_create_event(
        viral,
        {"last_sent_at": NOW - timedelta(minutes=90), "last_metrics": viral.metrics},
        now=NOW,
    ) is False
    # New view count substantially higher -> repeat allowed.
    changed = engine.evaluate(
        analytics_rows=[viral_row(latest_views=90_000)],
        trend_rows=[],
        opportunity_rows=[],
    )[0]
    assert engine.should_create_event(
        changed,
        {"last_sent_at": NOW - timedelta(minutes=90), "last_metrics": viral.metrics},
        now=NOW,
    ) is True

    trend = engine.evaluate(
        analytics_rows=[], trend_rows=[trend_row()], opportunity_rows=[]
    )[0]
    unchanged_trend = engine.evaluate(
        analytics_rows=[], trend_rows=[trend_row()], opportunity_rows=[]
    )[0]
    changed_trend = engine.evaluate(
        analytics_rows=[],
        trend_rows=[trend_row(trend_score=85.0)],
        opportunity_rows=[],
    )[0]
    old_state = {"last_sent_at": NOW - timedelta(minutes=90), "last_metrics": trend.metrics}
    assert engine.should_create_event(unchanged_trend, old_state, now=NOW) is False
    assert engine.should_create_event(changed_trend, old_state, now=NOW) is True

    opportunity = engine.evaluate(
        analytics_rows=[], trend_rows=[], opportunity_rows=[opportunity_row()]
    )[0]
    unchanged_opportunity = engine.evaluate(
        analytics_rows=[], trend_rows=[], opportunity_rows=[opportunity_row()]
    )[0]
    changed_opportunity = engine.evaluate(
        analytics_rows=[],
        trend_rows=[],
        opportunity_rows=[opportunity_row(opportunity_score=88.0)],
    )[0]
    old_opportunity_state = {
        "last_sent_at": NOW - timedelta(minutes=90),
        "last_metrics": opportunity.metrics,
    }
    assert (
        engine.should_create_event(unchanged_opportunity, old_opportunity_state, now=NOW)
        is False
    )
    assert (
        engine.should_create_event(changed_opportunity, old_opportunity_state, now=NOW)
        is True
    )


def test_alerts_respect_disabled_flags_and_message_limit():
    config = make_monitor_settings(
        alert_viral_enabled=False,
        alert_trend_enabled=False,
        alert_opportunity_enabled=False,
    )
    assert AlertEngine(config).evaluate(
        analytics_rows=[viral_row()],
        trend_rows=[trend_row()],
        opportunity_rows=[opportunity_row()],
    ) == []

    limited = AlertEngine(make_monitor_settings(monitor_message_max_chars=500))
    candidate = limited.evaluate(
        analytics_rows=[],
        trend_rows=[trend_row()],
        opportunity_rows=[],
        trend_detail_lookup=detail_lookup,
    )[0]
    assert len(candidate.message) <= 500
    assert candidate.message.endswith("…")
