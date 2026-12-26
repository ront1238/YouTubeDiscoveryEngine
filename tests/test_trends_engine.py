from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from discovery.database import (
    AnalyticsRun,
    Channel,
    Trend,
    TrendGroupVideo,
    TrendRun,
    TrendScoreHistory,
    Video,
    VideoData,
    VideoMetadataSnapshot,
    VideoSnapshot,
    VideoStats,
)
from discovery.trends import TrendConfig, TrendEngine

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def add_seeded_video(
    repository,
    clock,
    video_id: str,
    channel_id: str,
    *,
    title: str,
    tags=(),
    published_at: datetime,
    capture_at: datetime,
    latest_views: int = 1000,
    previous_views: int | None = None,
    video_format: str = "long_form",
    language: str | None = "en",
    audio_language: str | None = None,
    category_id: str | None = "27",
) -> None:
    clock.set(capture_at)
    run_id = repository.start_run("seed")
    repository.upsert_video(
        VideoData(
            video_id=video_id,
            channel_id=channel_id,
            channel_title=f"Channel {channel_id}",
            title=title,
            description="",
            published_at=published_at,
            duration="PT10M",
            duration_seconds=600,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            stats=VideoStats(latest_views, 10, 1),
            default_language=language,
            default_audio_language=audio_language,
            category_id=category_id,
            tags=tuple(tags) if tags is not None else None,
            format=video_format,
            format_is_estimate=True,
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)
    if previous_views is not None:
        with repository.db.session() as session:
            session.add(
                VideoSnapshot(
                    video_id=video_id,
                    captured_at=capture_at - timedelta(hours=1),
                    view_count=previous_views,
                )
            )


def seed_ai_group(
    repository,
    clock,
    as_of: datetime,
    *,
    capture_at: datetime,
    prefix: str = "",
    channels=("c1", "c2", "c3"),
    latest_views=(2000, 1500, 1200),
    previous_delta: int = 300,
    published_days=(2, 3, 4),
) -> list[str]:
    titles = (
        "AI Tools for Teachers",
        "AI Tools for Students",
        "AI Tools for Schools",
    )
    formats = ("short_candidate", "long_form", "long_form")
    languages = ("en", "de", "en")
    video_ids = []
    for index in range(3):
        video_id = f"{prefix}v{index + 1}"
        video_ids.append(video_id)
        add_seeded_video(
            repository,
            clock,
            video_id,
            channels[index],
            title=titles[index],
            tags=("ai", "education"),
            published_at=as_of - timedelta(days=published_days[index]),
            capture_at=capture_at,
            latest_views=latest_views[index],
            previous_views=latest_views[index] - previous_delta,
            video_format=formats[index],
            language=languages[index],
        )
    return video_ids


def test_engine_detects_persists_and_exposes_trend_details(repository, clock):
    as_of = AS_OF
    capture_at = as_of - timedelta(hours=1)
    video_ids = seed_ai_group(
        repository, clock, as_of, capture_at=capture_at
    )
    add_seeded_video(
        repository,
        clock,
        "space1",
        "c9",
        title="Space Telescope Discovery",
        tags=("space", "science"),
        published_at=as_of - timedelta(days=2),
        capture_at=capture_at,
        latest_views=500,
        previous_views=490,
        category_id="28",
    )
    with repository.db.session() as session:
        raw_snapshots_before = session.query(VideoSnapshot).count()

    clock.set(as_of)
    engine = TrendEngine(repository)
    config = TrendConfig()
    result = engine.calculate(as_of=as_of, config=config)

    assert result.reused_existing is False
    assert result.as_of == as_of
    assert result.calculated_at == as_of
    assert result.analytics_run_id is not None
    assert result.trends_count == 1
    assert result.videos_in_scope == 4
    assert result.videos_with_historical_metadata == 4
    assert result.videos_grouped == 3
    assert result.videos_used == sorted(video_ids)
    assert len(result.metadata_snapshot_ids) == 3
    assert result.limitations["excluded_missing_metadata"] == 0
    assert result.limitations["ungrouped_videos"] == 1

    row = result.rows[0]
    assert row["status"] == "emerging"
    assert isinstance(row["trend_score"], float)
    assert 0.0 <= row["trend_score"] <= 100.0
    assert "ai" in row["label"] and ("tools" in row["label"] or "teachers" in row["label"])
    assert row["video_ids"] == sorted(video_ids)
    assert row["channels"] == ["c1", "c2", "c3"]
    assert row["videos_count"] == 3
    assert row["total_videos"] == 3
    assert row["channels_count"] == 3
    assert row["total_channels"] == 3
    assert row["new_channels_count"] == 3
    assert row["publication_growth"] == 3
    assert row["publication_growth_ratio"] is None
    assert row["high_velocity_count"] == 3  # each latest interval = +300/h and confidence sufficient
    assert row["high_acceleration_count"] == 0  # only two snapshots per video
    assert row["outlier_density"] is None
    assert row["format_distribution"] == {"short_candidate": 1, "long_form": 2}
    assert row["language_distribution"] == {"de": 1, "en": 2}
    assert row["median_views_per_day"] == pytest.approx(500.0)  # 2000/2, 1500/3, 1200/4 -> median 500
    assert row["view_growth_score"] is None
    assert row["outlier_density_score"] is None
    assert row["content_growth_score"] == pytest.approx(37.5)
    assert set(row["windows"]) == {"24h", "7d", "30d"}
    assert row["windows"]["7d"]["current"]["videos"] == 3
    assert row["explanation"]["primary_window"] == "7d"
    assert "view_growth" in row["explanation"]["missing_components"]
    assert "outlier_density" in row["explanation"]["missing_components"]
    assert "no_previous_primary_window" in row["limitations"]
    assert "insufficient_view_growth_history" in row["limitations"]
    assert "outlier_baselines_unavailable" in row["limitations"]

    with repository.db.session() as session:
        run = session.scalars(select(TrendRun)).one()
        assert run.run_key == result.run_key
        assert len(run.run_key) == 64
        assert run.as_of == as_of
        assert run.algorithm_version == "stage4-trends-v1"
        assert run.analytics_run_id == result.analytics_run_id
        assert run.status == "completed"
        assert run.trends_count == 1
        assert run.videos_in_scope == 4
        assert run.videos_with_historical_metadata == 4
        assert run.videos_grouped == 3
        assert run.videos_used == sorted(video_ids)
        assert run.parameters["primary_window"] == "7d"
        assert run.parameters["min_videos_per_trend"] == 3
        assert run.parameters["min_channels_per_trend"] == 2
        assert set(run.snapshot_ids)  # source + peer snapshot IDs
        assert len(run.metadata_snapshot_ids) == 3
        assert session.query(AnalyticsRun).count() == 1

        trend = session.scalars(select(Trend)).one()
        assert trend.trend_key == row["trend_key"]
        assert trend.status == "emerging"
        assert trend.trend_score == row["trend_score"]
        assert trend.explanation == row["explanation"]
        assert trend.windows == row["windows"]
        assert trend.components == row["components"]

        members = session.scalars(
            select(TrendGroupVideo).where(TrendGroupVideo.trend_id == trend.id)
        ).all()
        assert {member.video_id for member in members} == set(video_ids)
        for member in members:
            assert member.channel_id in {"c1", "c2", "c3"}
            assert member.metadata_snapshot_id is not None
            assert member.video_snapshot_ids
            assert "ai" in (member.matched_keywords or [])
            assert "ai" in (member.matched_tags or [])
            assert "title_keywords" in (member.matched_signals or [])
            assert "tags" in (member.matched_signals or [])
            assert member.title in {
                "AI Tools for Teachers",
                "AI Tools for Students",
                "AI Tools for Schools",
            }
            assert member.views_per_day is not None
            assert member.data_confidence is not None

        history = session.scalars(select(TrendScoreHistory)).one()
        assert history.trend_id == trend.id
        assert history.trend_run_id == run.id
        assert history.trend_key == trend.trend_key
        assert history.as_of == as_of
        assert history.calculated_at == as_of
        assert history.algorithm_version == "stage4-trends-v1"
        assert history.trend_score == trend.trend_score
        assert history.status == trend.status
        assert history.components == trend.components
        assert history.weights == trend.weights
        assert history.explanation == trend.explanation
        assert history.limitations == trend.limitations

        # Raw statistics snapshots are untouched by trend detection.
        assert session.query(VideoSnapshot).count() == raw_snapshots_before
        assert session.query(Video).count() == 4
        metadata_v1 = session.scalars(
            select(VideoMetadataSnapshot).where(VideoMetadataSnapshot.video_id == "v1")
        ).all()
        assert len(metadata_v1) == 1
        assert metadata_v1[0].tags == ["ai", "education"]
        member_snapshot_ids = {
            snapshot_id for member in members for snapshot_id in (member.video_snapshot_ids or [])
        }
        assert member_snapshot_ids <= set(run.snapshot_ids)

    detail = engine.get_trend_detail(int(trend.id))
    assert detail is not None
    assert detail["trend_id"] == trend.id
    assert detail["label"] == trend.label
    assert detail["as_of"] == as_of
    assert detail["algorithm_version"] == "stage4-trends-v1"
    assert len(detail["videos"]) == 3
    assert len(detail["channel_list"]) == 3
    assert {item["channel_id"] for item in detail["channel_list"]} == {"c1", "c2", "c3"}
    assert all(item["current_window_videos"] == 1 for item in detail["channel_list"])
    assert len(detail["score_history"]) == 1
    assert detail["score_history"][0]["trend_score"] == trend.trend_score
    assert "components" in detail["explanation"]
    assert set(detail["windows"]) == {"24h", "7d", "30d"}
    assert all(video["matched_keywords"] for video in detail["videos"])
    assert engine.get_trend_detail(999999) is None


def test_repeated_calculation_with_same_as_of_and_inputs_is_idempotent(repository, clock):
    as_of = AS_OF
    capture_at = as_of - timedelta(hours=1)
    seed_ai_group(repository, clock, as_of, capture_at=capture_at)
    clock.set(as_of)
    engine = TrendEngine(repository)
    config = TrendConfig()

    first = engine.calculate(as_of=as_of, config=config)
    clock.advance(minutes=5)
    second = engine.calculate(as_of=as_of, config=config)

    assert first.reused_existing is False
    assert second.reused_existing is True
    assert second.run_id == first.run_id
    assert second.run_key == first.run_key
    assert second.calculated_at == first.calculated_at
    assert second.trends_count == first.trends_count == 1
    assert second.rows[0]["trend_score"] == first.rows[0]["trend_score"]
    assert second.rows[0]["trend_key"] == first.rows[0]["trend_key"]
    assert second.rows[0]["id"] == first.rows[0]["id"]

    with repository.db.session() as session:
        assert session.query(TrendRun).count() == 1
        assert session.query(AnalyticsRun).count() == 1
        assert session.query(Trend).count() == 1
        assert session.query(TrendGroupVideo).count() == 3
        assert session.query(TrendScoreHistory).count() == 1

    # Different parameters change the run key and are stored as a separate run.
    stricter = engine.calculate(
        as_of=as_of, config=TrendConfig(min_channels_per_trend=4)
    )
    assert stricter.reused_existing is False
    assert stricter.run_id != first.run_id
    assert stricter.trends_count == 0  # only 3 independent channels
    with repository.db.session() as session:
        assert session.query(TrendRun).count() == 2
        assert session.query(AnalyticsRun).count() == 2
        assert session.query(Trend).count() == 1
        assert session.query(TrendScoreHistory).count() == 1
        runs = session.scalars(select(TrendRun).order_by(TrendRun.id)).all()
        assert [run.trends_count for run in runs] == [1, 0]


def test_historical_as_of_excludes_future_videos_snapshots_and_metadata(repository, clock):
    t1 = AS_OF
    capture_at = t1 - timedelta(hours=1)
    t2 = t1 + timedelta(hours=2)
    seed_ai_group(repository, clock, t1, capture_at=capture_at)

    with repository.db.session() as session:
        v1_old_metadata = session.scalars(
            select(VideoMetadataSnapshot).where(VideoMetadataSnapshot.video_id == "v1")
        ).one()
        old_metadata_id = int(v1_old_metadata.id)
        old_v1_latest_views = session.scalars(
            select(VideoSnapshot)
            .where(VideoSnapshot.video_id == "v1")
            .order_by(VideoSnapshot.captured_at.desc(), VideoSnapshot.id.desc())
        ).first().view_count
        assert old_v1_latest_views == 2000
        old_snapshot_ids = set(session.scalars(select(VideoSnapshot.id)).all())
        old_metadata_ids = set(session.scalars(select(VideoMetadataSnapshot.id)).all())

    # Future change: v1 becomes a cooking video (new metadata version + new snapshot).
    add_seeded_video(
        repository,
        clock,
        "v1",
        "c1",
        title="Cooking Pasta Dinner",
        tags=("pasta", "cooking"),
        published_at=t1 - timedelta(days=2),
        capture_at=t2,
        latest_views=999999,
        video_format="long_form",
        language="it",
        category_id="26",
    )
    # Future video published after t1 with AI-tools metadata at t2.
    add_seeded_video(
        repository,
        clock,
        "v4",
        "c4",
        title="AI Tools for Creators",
        tags=("ai", "education"),
        published_at=t1 + timedelta(hours=1),
        capture_at=t2,
        latest_views=1800,
        previous_views=1500,
        video_format="short_candidate",
        language="en",
    )

    with repository.db.session() as session:
        future_metadata_id = session.scalars(
            select(VideoMetadataSnapshot.id)
            .where(VideoMetadataSnapshot.video_id == "v1")
            .order_by(VideoMetadataSnapshot.id.desc())
        ).first()
        assert future_metadata_id != old_metadata_id
        future_snapshot_id = session.scalars(
            select(VideoSnapshot.id).order_by(VideoSnapshot.id.desc())
        ).first()
        assert future_snapshot_id not in old_snapshot_ids
        raw_count = session.query(VideoSnapshot).count()

    clock.set(t2 + timedelta(hours=1))
    engine = TrendEngine(repository)
    config = TrendConfig()

    historical = engine.calculate(as_of=t1, config=config)
    assert historical.reused_existing is False
    assert historical.run_id == 1
    assert historical.as_of == t1
    assert historical.calculated_at == t2 + timedelta(hours=1)
    assert historical.trends_count == 1
    row = historical.rows[0]
    assert row["video_ids"] == ["v1", "v2", "v3"]
    assert "v4" not in historical.videos_used
    assert historical.limitations["excluded_future_videos"] >= 1
    assert set(historical.snapshot_ids) <= old_snapshot_ids
    assert future_snapshot_id not in historical.snapshot_ids
    assert set(historical.metadata_snapshot_ids) <= old_metadata_ids
    assert future_metadata_id not in historical.metadata_snapshot_ids

    old_detail = engine.get_trend_detail(int(row["id"]))
    assert old_detail is not None
    v1_detail = [video for video in old_detail["videos"] if video["video_id"] == "v1"][0]
    assert v1_detail["title"] == "AI Tools for Teachers"
    assert v1_detail["latest_views"] == 2000
    assert v1_detail["metadata_snapshot_id"] == old_metadata_id
    assert v1_detail["default_language"] == "en"
    assert v1_detail["format"] == "short_candidate"
    assert "pasta" not in (v1_detail["matched_tags"] or [])
    assert v1_detail["video_snapshot_ids"]
    assert future_snapshot_id not in v1_detail["video_snapshot_ids"]
    assert {video["video_id"] for video in old_detail["videos"]} == {"v1", "v2", "v3"}

    # Recalculating the same past as_of reuses the old run even after future data arrived:
    # future video/snapshots/metadata are outside the as_of fingerprint.
    repeated = engine.calculate(as_of=t1, config=config)
    assert repeated.reused_existing is True
    assert repeated.run_id == historical.run_id
    assert repeated.rows[0]["trend_score"] == row["trend_score"]
    with repository.db.session() as session:
        assert session.query(TrendRun).count() == 1
        assert session.query(VideoSnapshot).count() == raw_count

    # A current calculation sees the new metadata and the new video, forming a new run.
    current = engine.calculate(as_of=clock.current, config=config)
    assert current.run_id != historical.run_id
    assert current.reused_existing is False
    assert current.trends_count == 1
    current_row = current.rows[0]
    assert current_row["video_ids"] == ["v2", "v3", "v4"]
    assert "v1" not in current_row["video_ids"]
    detail_current = engine.get_trend_detail(int(current_row["id"]))
    assert detail_current is not None
    assert {video["video_id"] for video in detail_current["videos"]} == {"v2", "v3", "v4"}

    # The old trend and its score history were not rewritten.
    old_detail_after = engine.get_trend_detail(int(row["id"]))
    assert old_detail_after is not None
    assert old_detail_after["trend_score"] == row["trend_score"]
    assert {video["video_id"] for video in old_detail_after["videos"]} == {"v1", "v2", "v3"}
    with repository.db.session() as session:
        old_history = session.scalars(
            select(TrendScoreHistory).where(TrendScoreHistory.trend_id == row["id"])
        ).one()
        assert old_history.trend_score == row["trend_score"]
        assert old_history.as_of == t1
        assert session.query(TrendRun).count() == 2


def test_missing_historical_metadata_excludes_legacy_video_from_grouping(repository, clock):
    as_of = AS_OF
    capture_at = as_of - timedelta(hours=1)
    # Two videos have proper metadata history at as_of.
    add_seeded_video(
        repository,
        clock,
        "m1",
        "c1",
        title="AI Tools for Teachers",
        tags=("ai", "education"),
        published_at=as_of - timedelta(days=2),
        capture_at=capture_at,
        latest_views=2000,
        previous_views=1700,
        video_format="short_candidate",
    )
    add_seeded_video(
        repository,
        clock,
        "m2",
        "c2",
        title="AI Tools for Students",
        tags=("ai", "education"),
        published_at=as_of - timedelta(days=3),
        capture_at=capture_at,
        latest_views=1500,
        previous_views=1200,
    )

    # Legacy video: current videos row is very similar, but there is no metadata
    # snapshot at as_of, so it must not be used for grouping.
    with repository.db.session() as session:
        if session.get(Channel, "c3") is None:
            session.add(
                Channel(
                    channel_id="c3",
                    title="Channel c3",
                    tracked=True,
                    created_at=as_of - timedelta(days=5),
                    updated_at=as_of - timedelta(days=5),
                )
            )
        session.add(
            Video(
                video_id="legacy",
                channel_id="c3",
                channel_title="Channel c3",
                title="AI Tools for Schools",
                description="",
                published_at=as_of - timedelta(days=4),
                duration="PT10M",
                duration_seconds=600,
                video_url="https://www.youtube.com/watch?v=legacy",
                default_language="en",
                category_id="27",
                tags=["ai", "education"],
                format="long_form",
                format_is_estimate=True,
                created_at=as_of - timedelta(days=5),
                updated_at=as_of - timedelta(days=5),
            )
        )
        session.flush()
        session.add_all(
            [
                VideoSnapshot(video_id="legacy", captured_at=capture_at - timedelta(hours=1), view_count=700),
                VideoSnapshot(video_id="legacy", captured_at=capture_at, view_count=1000),
            ]
        )

    clock.set(as_of)
    result = TrendEngine(repository).calculate(as_of=as_of, config=TrendConfig())
    assert result.trends_count == 0
    assert result.videos_in_scope == 3
    assert result.videos_with_historical_metadata == 2
    assert result.videos_grouped == 0
    assert result.limitations["excluded_missing_metadata"] == 1
    assert result.videos_used == []
    with repository.db.session() as session:
        assert session.query(Trend).count() == 0
        assert session.query(TrendGroupVideo).count() == 0
        assert session.query(TrendScoreHistory).count() == 0
        assert session.query(VideoMetadataSnapshot).filter_by(video_id="legacy").count() == 0


def test_one_channel_group_is_rejected_and_settings_are_honoured(repository, clock):
    as_of = AS_OF
    capture_at = as_of - timedelta(hours=1)
    # Three very similar videos, all from the same channel.
    for index, title in enumerate(
        ("AI Tools for Teachers", "AI Tools for Students", "AI Tools for Schools")
    ):
        add_seeded_video(
            repository,
            clock,
            f"solo{index + 1}",
            "solo_channel",
            title=title,
            tags=("ai", "education"),
            published_at=as_of - timedelta(days=2 + index),
            capture_at=capture_at,
            latest_views=1000,
            previous_views=800,
        )
    clock.set(as_of)
    result = TrendEngine(repository).calculate(as_of=as_of, config=TrendConfig())
    assert result.trends_count == 0
    assert result.videos_grouped == 0
    assert result.limitations["eligible_videos_for_grouping"] == 3
    with repository.db.session() as session:
        assert session.query(Trend).count() == 0
