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
        "views_delta": 10_000,
        "elapsed_hours": 6.0,
        "age_days": 2.0,
        "velocity_per_hour": 500.0,
        "acceleration_per_hour2": 12.5,
        "acceleration_direction": "accelerating",
        "outlier_score": 4.2,
        "outlier": True,
        "rapid_growth": True,
        "accelerating": True,
        "insufficient_data": False,
        "data_confidence": 0.85,
        "snapshot_count": 2,
        "view_snapshot_count": 2,
        "latest_interval_hours": 1.0,
        "latest_interval_views_delta": 300,
        "latest_two_intervals_views_delta": 600,
        "velocity_6h": 450.0,
        "velocity_24h": 200.0,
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
        "<b>VIRAL VIDEO ALERT</b>",
        "<b>Fast growing video</b>",
        "Channel One",
        "5 000 подписчиков",
        "50 000",
        "+10 000",
        "500/ч",
        "12.5/ч²",
        "Возраст: 2 дн",
        "Формат: длинное",
        "скорость 500/ч выше порога 100/ч",
        "темп выше обычных видео канала",
        "рост ускоряется",
        'href="https://www.youtube.com/watch?v=vid1"',
        "небольшой базе подписчиков",
    ):
        assert expected in text
    assert "Общий знаменатель" not in text
    for forbidden in (
        "rapid_growth",
        "accelerating",
        "outlier",
        "н/д",
        "unknown",
        "4.20",
        "0.85",
        "не является прогнозом",
    ):
        assert forbidden not in text
    assert candidate.metrics["subscribers"] == 5000


def test_viral_alert_keeps_missing_subscriber_data_unknown():
    engine = AlertEngine(make_monitor_settings())
    candidates = engine.evaluate(
        analytics_rows=[
            viral_row(
                outlier=None,
                outlier_score=None,
                format="unknown",
                acceleration_per_hour2=None,
                acceleration_direction="unknown",
            )
        ],
        trend_rows=[],
        opportunity_rows=[],
        channel_subscriber_lookup=lambda ids: {},
    )
    assert len(candidates) == 1
    text = candidates[0].message
    assert candidate_missing_zero(candidates) is None
    assert "н/д" not in text
    assert "unknown" not in text
    assert "Формат:" not in text
    assert "Ускорение:" not in text
    assert "Channel One</b>\n" in text


def candidate_missing_zero(candidates):
    # Explicit helper makes the intent clear: unknown subscriber remains None.
    for candidate in candidates:
        assert candidate.metrics["subscribers"] is None
    return None


def test_viral_alert_requires_second_confirmation_age_and_history():
    engine = AlertEngine(make_monitor_settings())

    # rapid_growth alone (no independent Stage 3 confirmation) is not sent.
    assert engine.evaluate(
        analytics_rows=[viral_row(outlier=False, accelerating=False, outlier_score=None)],
        trend_rows=[],
        opportunity_rows=[],
    ) == []

    # Accelerating without baseline outlier is enough for small/new channels.
    assert len(
        engine.evaluate(
            analytics_rows=[viral_row(outlier=None, accelerating=True)],
            trend_rows=[],
            opportunity_rows=[],
        )
    ) == 1
    assert len(
        engine.evaluate(
            analytics_rows=[viral_row(outlier=True, accelerating=False)],
            trend_rows=[],
            opportunity_rows=[],
        )
    ) == 1

    # Too old or unknown age is ignored; age is evaluated against the supplied now.
    assert engine.evaluate(
        analytics_rows=[viral_row(age_days=30.0)],
        trend_rows=[],
        opportunity_rows=[],
        now=NOW,
    ) == []
    assert engine.evaluate(
        analytics_rows=[viral_row(age_days=None, published_at=NOW - timedelta(days=30))],
        trend_rows=[],
        opportunity_rows=[],
        now=NOW,
    ) == []
    assert engine.evaluate(
        analytics_rows=[viral_row(age_days=0.0)],
        trend_rows=[],
        opportunity_rows=[],
        now=NOW,
    ) == []

    # Missing historical observations are rejected even with high confidence.
    assert engine.evaluate(
        analytics_rows=[viral_row(view_snapshot_count=1)],
        trend_rows=[],
        opportunity_rows=[],
    ) == []
    assert engine.evaluate(
        analytics_rows=[viral_row(view_snapshot_count=None, snapshot_count=1)],
        trend_rows=[],
        opportunity_rows=[],
    ) == []


def test_viral_alert_small_channel_low_views_and_html_escaping():
    engine = AlertEngine(make_monitor_settings())
    candidates = engine.evaluate(
        analytics_rows=[
            viral_row(
                title='<Fast & "Growing">',
                channel_title="Small <Channel>",
                latest_views=800,
                views_delta=400,
                velocity_per_hour=120.0,
                outlier=None,
                outlier_score=None,
                accelerating=True,
                video_url="https://www.youtube.com/watch?v=vid1&t=10",
            )
        ],
        trend_rows=[],
        opportunity_rows=[],
        channel_subscriber_lookup=lambda ids: {"ch1": 700},
        now=NOW,
    )
    assert len(candidates) == 1
    text = candidates[0].message
    assert "&lt;Fast &amp; \"Growing\"&gt;" in text
    assert "Small &lt;Channel&gt;" in text
    assert "700 подписчиков" in text
    assert "800" in text
    assert "небольшой базе подписчиков" in text
    assert 'href="https://www.youtube.com/watch?v=vid1&amp;t=10"' in text
    assert "<Fast" not in text
    assert 'href="https://www.youtube.com/watch?v=vid1&t=10"' not in text


def test_viral_alert_common_denominator_block_is_honest_and_capped():
    engine = AlertEngine(make_monitor_settings())
    no_data = engine.evaluate(
        analytics_rows=[viral_row()],
        trend_rows=[],
        opportunity_rows=[],
    )[0].message
    # Unconfirmed data must not be presented as a common denominator.
    assert "Общий знаменатель" not in no_data
    assert "Пока не выявлен" not in no_data

    with_data = engine.evaluate(
        analytics_rows=[viral_row()],
        trend_rows=[],
        opportunity_rows=[],
        common_denominator={
            "patterns": [
                {
                    "feature_name": "bright_thumbnail",
                    "direction": "positive",
                    "supporting_videos": 12,
                    "supporting_channels": 5,
                },
                {
                    "feature_name": "title_has_question",
                    "direction": "negative",
                    "supporting_videos": 2,
                    "supporting_channels": 2,
                },
                {
                    "feature_name": "dark_thumbnail",
                    "direction": "positive",
                    "supporting_videos": 9,
                    "supporting_channels": 4,
                },
            ]
        },
    )[0].message
    assert "светлое превью" in with_data
    assert "вопрос в заголовке" in with_data
    assert "12 видео, 5 каналов" in with_data
    assert "2 видео, 2 канала" in with_data
    assert "тёмное превью" not in with_data
    assert "не доказанная причина" in with_data
    assert "Пока не выявлен" not in with_data


def test_viral_alert_html_message_respects_limit():
    limited = AlertEngine(make_monitor_settings(monitor_message_max_chars=500))
    candidate = limited.evaluate(
        analytics_rows=[viral_row(title="Очень длинный заголовок " * 40)],
        trend_rows=[],
        opportunity_rows=[],
    )[0]
    assert len(candidate.message) <= 500
    assert "…" in candidate.message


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
    # Accumulated view growth alone is not a new event.
    accumulated = engine.evaluate(
        analytics_rows=[viral_row(latest_views=90_000)],
        trend_rows=[],
        opportunity_rows=[],
    )[0]
    assert engine.should_create_event(
        accumulated,
        {"last_sent_at": NOW - timedelta(minutes=90), "last_metrics": viral.metrics},
        now=NOW,
    ) is False
    # A fresh velocity surge (>=1.5x previous and not below velocity_24h) repeats.
    changed = engine.evaluate(
        analytics_rows=[
            viral_row(
                latest_views=90_000,
                velocity_per_hour=750.0,
                velocity_24h=400.0,
            )
        ],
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


def _accelerating_fallback_row(**overrides):
    values = {
        "outlier": None,
        "outlier_score": None,
        "accelerating": True,
        "data_confidence": 0.95,
        "age_days": 2.0,
    }
    values.update(overrides)
    return viral_row(**values)


def test_viral_f1_excludes_valentina_and_smita():
    engine = AlertEngine(make_monitor_settings())

    valentina = _accelerating_fallback_row(
        video_id="HSKThN8sv5g",
        latest_views=56_458,
        age_days=2.1745,
        data_confidence=0.9946,
        velocity_per_hour=180.9623,
        velocity_24h=96.9336,
        latest_interval_views_delta=134,
        latest_two_intervals_views_delta=206,
    )
    smita = _accelerating_fallback_row(
        video_id="UTh4RQAsOTE",
        latest_views=2_234_338,
        age_days=2.2622,
        data_confidence=0.98,
        velocity_per_hour=388.9327,
        velocity_24h=2746.22,
        latest_interval_views_delta=288,
        latest_two_intervals_views_delta=464,
    )
    assert engine.evaluate(
        analytics_rows=[valentina], trend_rows=[], opportunity_rows=[]
    ) == []
    assert engine.evaluate(
        analytics_rows=[smita], trend_rows=[], opportunity_rows=[]
    ) == []


def test_viral_f1_keeps_strong_large_and_small_channel_examples():
    engine = AlertEngine(make_monitor_settings())
    examples = [
        ("Sv7JveKMNaw", 11_771.2501, 6_914.2959, 2_738, 45_362),
        ("Uo8abi6K2bA", 12_366.4291, 11_293.6023, 12_865, 13_681),
        ("FtVm8xLieow", 12_114.3645, 10_165.0268, 8_974, 13_880),
        ("DOHXE82HRJ0", 3_087.5285, 2_329.9724, 3_207, 3_596),
        ("j_2bf9wXVBY", 7_737.5776, 6_367.9236, 5_731, 8_175),
        ("fwbaeBFYBWE", 5_108.6863, 3_497.0164, 5_315, 5_795),
        ("VfI_aWIhAGE", 4_482.9647, 2_219.1471, 4_664, 4_942),
        ("SLwjqK7GqrA", 1_247.5413, 988.3966, 942, 6_484),
    ]
    for video_id, velocity, velocity_24h, latest_delta, two_delta in examples:
        row = _accelerating_fallback_row(
            video_id=video_id,
            velocity_per_hour=velocity,
            velocity_24h=velocity_24h,
            latest_interval_views_delta=latest_delta,
            latest_two_intervals_views_delta=two_delta,
        )
        candidates = engine.evaluate(
            analytics_rows=[row], trend_rows=[], opportunity_rows=[]
        )
        assert len(candidates) == 1, video_id


def test_viral_f1_does_not_block_outlier_confirmation():
    engine = AlertEngine(make_monitor_settings())
    row = viral_row(
        video_id="outlier-only",
        outlier=True,
        outlier_score=4.2,
        accelerating=True,
        velocity_per_hour=150.0,
        velocity_24h=10_000.0,
        latest_interval_views_delta=0,
        latest_two_intervals_views_delta=0,
    )
    candidates = engine.evaluate(
        analytics_rows=[row], trend_rows=[], opportunity_rows=[]
    )
    assert len(candidates) == 1


def test_viral_f1_derives_recent_two_interval_delta_for_old_rows():
    engine = AlertEngine(make_monitor_settings())
    row = _accelerating_fallback_row(
        video_id="derived",
        velocity_per_hour=500.0,
        velocity_24h=400.0,
        latest_interval_views_delta=200,
        latest_interval_hours=1.0,
        velocity_change=100.0,
        acceleration_interval_hours=1.0,
    )
    row.pop("latest_two_intervals_views_delta")
    candidates = engine.evaluate(
        analytics_rows=[row], trend_rows=[], opportunity_rows=[]
    )
    assert len(candidates) == 1


def test_viral_fallback_message_marks_unconfirmed_channel_unusualness():
    engine = AlertEngine(make_monitor_settings())
    row = _accelerating_fallback_row(
        video_id="fallback-message",
        latest_views=10_000,
        velocity_per_hour=500.0,
        velocity_24h=400.0,
        latest_interval_views_delta=300,
        latest_two_intervals_views_delta=600,
    )
    candidate = engine.evaluate(
        analytics_rows=[row], trend_rows=[], opportunity_rows=[]
    )[0]
    assert "необычность относительно канала не подтверждена" in candidate.message
    assert "нет baseline канала" in candidate.message


def test_repeat_alert_rejects_cumulative_growth_without_new_spike():
    engine = AlertEngine(make_monitor_settings(alert_repeat_cooldown_minutes=60))
    previous = _accelerating_fallback_row(
        video_id="valentina-like",
        latest_views=8_791,
        velocity_per_hour=4_392.7542,
        velocity_24h=96.9336,
        latest_interval_views_delta=300,
        latest_two_intervals_views_delta=600,
    )
    current = _accelerating_fallback_row(
        video_id="valentina-like",
        latest_views=56_458,
        velocity_per_hour=180.9623,
        velocity_24h=96.9336,
        latest_interval_views_delta=134,
        latest_two_intervals_views_delta=206,
    )
    current_candidate = engine.evaluate(
        analytics_rows=[current], trend_rows=[], opportunity_rows=[]
    )
    # F1 filters this video out already; even a synthetic passing candidate
    # with the same history must not repeat on cumulative views alone.
    assert current_candidate == []
    passing_current = _accelerating_fallback_row(
        video_id="valentina-like",
        latest_views=56_458,
        velocity_per_hour=180.9623,
        velocity_24h=96.9336,
        latest_interval_views_delta=300,
        latest_two_intervals_views_delta=600,
    )
    candidate = engine.evaluate(
        analytics_rows=[passing_current], trend_rows=[], opportunity_rows=[]
    )[0]
    previous_metrics = {
        "views": 8_791,
        "velocity_per_hour": 4_392.7542,
        "outlier": None,
        "accelerating": True,
    }
    assert engine.should_create_event(
        candidate,
        {
            "last_sent_at": NOW - timedelta(hours=2),
            "last_metrics": previous_metrics,
        },
        now=NOW,
    ) is False


def test_repeat_alert_allows_new_jason_roblox_spike():
    engine = AlertEngine(make_monitor_settings(alert_repeat_cooldown_minutes=60))
    current = _accelerating_fallback_row(
        video_id="rOFYmCXBBIk",
        latest_views=198_230,
        latest_interval_views_delta=1_367,
        latest_two_intervals_views_delta=2_057,
        velocity_per_hour=1_846.0854,
        velocity_24h=1_517.5879,
        latest_interval_hours=0.7405,
    )
    candidate = engine.evaluate(
        analytics_rows=[current], trend_rows=[], opportunity_rows=[]
    )[0]
    previous_metrics = {
        "views": 3_210,
        "velocity_per_hour": 664.8269,
        "outlier": None,
        "accelerating": False,
    }
    assert engine.should_create_event(
        candidate,
        {
            "last_sent_at": NOW - timedelta(hours=2),
            "last_metrics": previous_metrics,
        },
        now=NOW,
    ) is True


def test_repeat_alert_does_not_treat_velocity_drop_as_new_event():
    engine = AlertEngine(make_monitor_settings(alert_repeat_cooldown_minutes=60))
    current = viral_row(
        video_id="drop",
        outlier=True,
        outlier_score=4.5,
        accelerating=True,
        latest_views=90_000,
        velocity_per_hour=250.0,
        velocity_24h=200.0,
    )
    candidate = engine.evaluate(
        analytics_rows=[current], trend_rows=[], opportunity_rows=[]
    )[0]
    previous_metrics = {
        "views": 10_000,
        "velocity_per_hour": 1_000.0,
        "outlier": None,
        "accelerating": False,
    }
    assert engine.should_create_event(
        candidate,
        {
            "last_sent_at": NOW - timedelta(hours=2),
            "last_metrics": previous_metrics,
        },
        now=NOW,
    ) is False


def test_repeat_alert_handles_old_alert_records_safely():
    engine = AlertEngine(make_monitor_settings(alert_repeat_cooldown_minutes=60))
    current = viral_row(
        video_id="legacy",
        outlier=True,
        outlier_score=4.5,
        accelerating=True,
        latest_views=90_000,
        velocity_per_hour=900.0,
        velocity_24h=400.0,
    )
    candidate = engine.evaluate(
        analytics_rows=[current], trend_rows=[], opportunity_rows=[]
    )[0]
    old_timestamp = NOW - timedelta(hours=2)

    # Missing reference velocity: fail closed, no exception.
    for legacy_metrics in (
        None,
        {},
        {"views": 10_000},
        {"views": 10_000, "outlier": None, "accelerating": True},
    ):
        assert engine.should_create_event(
            candidate,
            {"last_sent_at": old_timestamp, "last_metrics": legacy_metrics},
            now=NOW,
        ) is False

    # Older records without a saved outlier flag cannot prove a new outlier
    # transition even when the current alert has outlier=True.
    current_below_v24 = viral_row(
        video_id="legacy-outlier",
        outlier=True,
        outlier_score=4.5,
        accelerating=True,
        latest_views=90_000,
        velocity_per_hour=900.0,
        velocity_24h=1_000.0,
    )
    outlier_candidate = engine.evaluate(
        analytics_rows=[current_below_v24], trend_rows=[], opportunity_rows=[]
    )[0]
    assert engine.should_create_event(
        outlier_candidate,
        {
            "last_sent_at": old_timestamp,
            "last_metrics": {"views": 10_000, "velocity_per_hour": 500.0},
        },
        now=NOW,
    ) is False
    assert engine.should_create_event(
        outlier_candidate,
        {
            "last_sent_at": old_timestamp,
            "last_metrics": {
                "views": 10_000,
                "velocity_per_hour": 500.0,
                "outlier": None,
            },
        },
        now=NOW,
    ) is False

    # A saved previous outlier=False does establish a new transition.
    assert engine.should_create_event(
        outlier_candidate,
        {
            "last_sent_at": old_timestamp,
            "last_metrics": {
                "views": 10_000,
                "velocity_per_hour": 500.0,
                "outlier": False,
            },
        },
        now=NOW,
    ) is True

    # outlier=True was already present on the previous alert -> not new.
    assert engine.should_create_event(
        outlier_candidate,
        {
            "last_sent_at": old_timestamp,
            "last_metrics": {
                "views": 10_000,
                "velocity_per_hour": 500.0,
                "outlier": True,
            },
        },
        now=NOW,
    ) is False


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
