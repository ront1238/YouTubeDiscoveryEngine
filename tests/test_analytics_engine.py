from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from discovery.analytics import (
    ALGORITHM_VERSION,
    AnalyticsConfig,
    AnalyticsEngine,
    build_report,
)
from discovery.database import (
    AnalyticsRun,
    Channel,
    ChannelBaseline,
    Video,
    VideoMetric,
    VideoSnapshot,
)

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def add_video(
    session,
    video_id: str,
    snapshots: list[tuple[datetime, int | None]],
    *,
    channel_id: str = "c1",
    published_at: datetime | None = None,
    video_format: str = "long_form",
    language: str | None = "en",
    audio_language: str | None = None,
    title: str | None = None,
) -> list[int]:
    if session.get(Channel, channel_id) is None:
        session.add(
            Channel(
                channel_id=channel_id,
                title=f"Channel {channel_id}",
                tracked=True,
                created_at=AS_OF,
                updated_at=AS_OF,
            )
        )
        session.flush()
    if published_at is None:
        published_at = AS_OF - timedelta(days=1)
    session.add(
        Video(
            video_id=video_id,
            channel_id=channel_id,
            channel_title=f"Channel {channel_id}",
            title=title or f"Video {video_id}",
            description="",
            published_at=published_at,
            duration="PT10M",
            duration_seconds=600,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            default_language=language,
            default_audio_language=audio_language,
            format=video_format,
            format_is_estimate=True,
            created_at=AS_OF,
            updated_at=AS_OF,
        )
    )
    session.flush()
    snapshot_ids: list[int] = []
    for captured_at, views in snapshots:
        snapshot = VideoSnapshot(
            video_id=video_id,
            captured_at=captured_at,
            view_count=views,
            like_count=None,
            comment_count=None,
        )
        session.add(snapshot)
        session.flush()
        snapshot_ids.append(int(snapshot.id))
    return snapshot_ids


def seed_peer_group(
    session,
    prefix: str,
    *,
    count: int,
    channel_id: str = "c1",
    video_format: str = "long_form",
    latest_views: list[int] | None = None,
    age_days: float = 1.0,
    end_at: datetime = AS_OF,
) -> dict[str, list[int]]:
    result: dict[str, list[int]] = {}
    for index in range(count):
        video_id = f"{prefix}{index + 1}"
        latest = latest_views[index] if latest_views is not None else 100
        result[video_id] = add_video(
            session,
            video_id,
            [
                (end_at - timedelta(hours=1), max(0, latest - 10)),
                (end_at, latest),
            ],
            channel_id=channel_id,
            published_at=AS_OF - timedelta(days=age_days),
            video_format=video_format,
        )
    return result


def test_engine_calculates_persists_and_keeps_raw_snapshots_separate(repository, clock):
    clock.set(AS_OF)
    with repository.db.session() as session:
        target_ids = add_video(
            session,
            "target",
            [
                (AS_OF - timedelta(hours=2), 100),
                (AS_OF - timedelta(hours=1), 200),
                (AS_OF, 800),
            ],
            published_at=AS_OF - timedelta(days=1),
        )
        peer_ids = seed_peer_group(
            session,
            "peer",
            count=5,
            latest_views=[20, 22, 18, 25, 21],
            age_days=1.0,
        )

    with repository.db.session() as session:
        raw_count_before = session.query(VideoSnapshot).count()

    result = AnalyticsEngine(repository).calculate(
        config=AnalyticsConfig(
            period_days=30,
            min_confidence=0.5,
            min_baseline_publications=5,
            outlier_threshold=3.5,
            rapid_velocity_per_hour=100.0,
        )
    )

    assert result.run_id == 1
    assert result.as_of == AS_OF
    assert result.calculated_at == AS_OF
    assert result.algorithm_version == ALGORITHM_VERSION
    assert result.videos_analyzed == 6
    assert result.baseline_count == 1
    by_id = {row["video_id"]: row for row in result.rows}
    assert set(by_id) == {"target", "peer1", "peer2", "peer3", "peer4", "peer5"}

    target = by_id["target"]
    expected_peer_latest_ids = sorted(ids[-1] for ids in peer_ids.values())
    assert target["latest_views"] == 800
    assert target["latest_snapshot_at"] == AS_OF
    assert target["views_delta"] == 700
    assert target["latest_interval_views_delta"] == 600
    assert target["latest_two_intervals_views_delta"] == 700
    assert target["elapsed_hours"] == pytest.approx(2.0)
    assert target["velocity_per_hour"] == pytest.approx(600.0)
    assert target["velocity_per_day"] == pytest.approx(14400.0)
    assert target["average_velocity_per_hour"] == pytest.approx(350.0)
    assert target["velocity_change"] == pytest.approx(500.0)
    assert target["relative_velocity_change"] == pytest.approx(5.0)
    assert target["acceleration_per_hour2"] == pytest.approx(500.0)
    assert target["acceleration_direction"] == "accelerating"
    assert target["acceleration_reason"] is None
    assert target["source_snapshot_ids"] == sorted(target_ids)
    assert target["snapshot_count"] == 3
    assert target["view_snapshot_count"] == 3
    assert target["velocity_1h"] == pytest.approx(600.0)
    assert target["velocity_6h"] == pytest.approx(350.0)
    assert target["windows"]["1h"]["snapshot_ids"] == target_ids[1:]
    assert target["windows"]["1h"]["reasons"] == []
    assert target["outlier_score"] is not None and target["outlier_score"] > 3.5
    assert target["outlier"] is True
    assert target["outlier_reason"] is None
    assert target["baseline_sample_size"] == 5
    assert target["baseline_format"] == "long_form"
    assert target["peer_snapshot_ids"] == expected_peer_latest_ids
    assert target["rapid_growth"] is True
    assert target["accelerating"] is True
    assert target["insufficient_data"] is False
    assert set(target["viral_labels"]) == {"rapid_growth", "accelerating", "outlier"}
    assert target["data_confidence"] == pytest.approx(0.7267, abs=0.001)
    assert target["confidence_reasons"] == []
    assert target["age_days"] == pytest.approx(1.0)

    peer = by_id["peer1"]
    assert peer["velocity_per_hour"] == pytest.approx(10.0)
    assert peer["rapid_growth"] is False
    assert peer["accelerating"] is None
    # Leave-one-out peer set has 5 publications (target + four other peers).
    assert peer["outlier"] is False
    assert peer["outlier_score"] is not None and peer["outlier_score"] < 3.5
    assert peer["baseline_sample_size"] == 5
    assert peer["insufficient_data"] is False

    with repository.db.session() as session:
        assert session.query(VideoSnapshot).count() == raw_count_before
        run = session.scalars(select(AnalyticsRun)).one()
        assert run.algorithm_version == ALGORITHM_VERSION
        assert run.as_of == AS_OF
        assert run.calculated_at == AS_OF
        assert run.period_days == 30
        assert run.min_confidence == 0.5
        assert run.videos_analyzed == 6
        assert run.videos_insufficient == 0
        assert run.parameters["outlier_threshold"] == 3.5
        assert run.parameters["velocity_windows_hours"] == {
            "1h": 1.0,
            "6h": 6.0,
            "24h": 24.0,
            "7d": 168.0,
        }

        metrics = session.scalars(select(VideoMetric).order_by(VideoMetric.video_id)).all()
        assert len(metrics) == 6
        stored_target = session.scalars(
            select(VideoMetric).where(VideoMetric.video_id == "target")
        ).one()
        assert stored_target.velocity_per_hour == pytest.approx(600.0)
        assert stored_target.acceleration_direction == "accelerating"
        assert stored_target.source_snapshot_ids == sorted(target_ids)
        assert stored_target.peer_snapshot_ids == expected_peer_latest_ids
        assert stored_target.outlier is True
        assert stored_target.viral_labels and "outlier" in stored_target.viral_labels

        baselines = session.scalars(select(ChannelBaseline)).all()
        assert len(baselines) == 1
        baseline = baselines[0]
        assert baseline.channel_id == "c1"
        assert baseline.format == "long_form"
        assert baseline.sample_size == 6
        assert baseline.as_of == AS_OF
        assert baseline.calculated_at == AS_OF
        assert baseline.window_start == AS_OF - timedelta(days=365)
        assert baseline.median_views is not None
        assert baseline.median_views_per_day is not None
        assert baseline.median_age_days == pytest.approx(1.0)
        assert set(baseline.sample_video_ids) == {
            "target",
            "peer1",
            "peer2",
            "peer3",
            "peer4",
            "peer5",
        }
        assert set(baseline.sample_snapshot_ids) == set(
            [target_ids[-1], *expected_peer_latest_ids]
        )


def test_engine_empty_database_creates_empty_analytics_run(repository, clock):
    clock.set(AS_OF)
    result = AnalyticsEngine(repository).calculate()

    assert result.rows == []
    assert result.videos_analyzed == 0
    assert result.videos_insufficient == 0
    assert result.baseline_count == 0
    assert result.as_of == AS_OF
    with repository.db.session() as session:
        run = session.scalars(select(AnalyticsRun)).one()
        assert run.status == "completed"
        assert run.videos_analyzed == 0
        assert session.query(VideoMetric).count() == 0
        assert session.query(ChannelBaseline).count() == 0


def test_historical_calculation_does_not_leak_future_snapshots_or_mutate_old_run(repository, clock):
    t0 = AS_OF - timedelta(hours=2)
    t1 = AS_OF
    t2 = AS_OF + timedelta(hours=2)
    with repository.db.session() as session:
        ids = add_video(
            session,
            "historical",
            [(t0, 100), (t1, 300), (t2, 1000)],
            published_at=AS_OF - timedelta(days=2),
        )

    clock.set(t2)  # calculation happens at t2, but we ask for the world as of t1
    engine = AnalyticsEngine(repository)
    first = engine.calculate(
        as_of=t1,
        config=AnalyticsConfig(period_days=30, min_confidence=0.5),
    )
    row_first = first.rows[0]
    assert first.calculated_at == t2
    assert first.as_of == t1
    assert row_first["latest_snapshot_at"] == t1
    assert row_first["latest_views"] == 300
    assert row_first["velocity_per_hour"] == pytest.approx(100.0)
    assert row_first["views_delta"] == 200
    assert row_first["source_snapshot_ids"] == sorted(ids[:2])
    assert ids[2] not in row_first["source_snapshot_ids"]
    assert row_first["snapshot_count"] == 2
    assert row_first["confidence_components"]["latest_age_hours"] == 0.0

    # The legacy leads report also respects the historical cutoff.
    legacy_rows = build_report(repository, limit=10, as_of=t1)
    legacy_video = [row for row in legacy_rows if row["video_id"] == "historical"][0]
    assert legacy_video["views"] == 300

    second = engine.calculate(
        as_of=t2,
        config=AnalyticsConfig(period_days=30, min_confidence=0.5),
    )
    row_second = second.rows[0]
    assert second.run_id != first.run_id
    assert row_second["latest_views"] == 1000
    assert row_second["source_snapshot_ids"] == sorted(ids)
    assert row_second["velocity_per_hour"] == pytest.approx(350.0)
    assert row_second["views_delta"] == 900

    with repository.db.session() as session:
        runs = session.scalars(select(AnalyticsRun).order_by(AnalyticsRun.id)).all()
        assert len(runs) == 2
        assert [run.as_of for run in runs] == [t1, t2]
        stored_first = session.scalars(
            select(VideoMetric).where(VideoMetric.analytics_run_id == first.run_id)
        ).one()
        assert stored_first.latest_views == 300
        assert stored_first.source_snapshot_ids == sorted(ids[:2])
        assert stored_first.velocity_per_hour == pytest.approx(100.0)


def test_format_separated_baselines_and_outlier_for_short_candidate(repository, clock):
    clock.set(AS_OF)
    with repository.db.session() as session:
        long_ids = seed_peer_group(
            session,
            "long",
            count=5,
            video_format="long_form",
            latest_views=[100, 110, 90, 105, 95],
            age_days=10.0,
        )
        short_target_ids = add_video(
            session,
            "short_target",
            [(AS_OF - timedelta(hours=1), 1000), (AS_OF, 2000)],
            video_format="short_candidate",
            published_at=AS_OF - timedelta(days=2),
        )

    engine = AnalyticsEngine(repository)
    first = engine.calculate(config=AnalyticsConfig(period_days=30))
    target = [row for row in first.rows if row["video_id"] == "short_target"][0]

    # Long-form peers must not be used for a short_candidate target.
    assert target["outlier_score"] is None
    assert target["outlier"] is None
    assert target["outlier_reason"] == "insufficient_baseline_sample"
    assert target["baseline_format"] == "short_candidate"
    assert target["baseline_sample_size"] == 0
    assert target["rapid_growth"] is True  # 1000 views/hour, confidence sufficient
    assert target["accelerating"] is None  # only two snapshots
    assert target["viral_labels"] == ["rapid_growth"]
    with repository.db.session() as session:
        baselines = session.scalars(select(ChannelBaseline)).all()
        assert [(b.format, b.sample_size) for b in baselines] == [("long_form", 5)]
        assert all("short_target" not in (b.sample_video_ids or []) for b in baselines)

    clock.advance(minutes=1)
    with repository.db.session() as session:
        short_peer_ids = seed_peer_group(
            session,
            "short_peer",
            count=5,
            video_format="short_candidate",
            latest_views=[40, 42, 38, 45, 41],
            age_days=2.0,
            end_at=clock.current,
        )
        # The old long-form snapshot set is untouched.
        assert sum(len(ids) for ids in long_ids.values()) == 10
        assert len(short_target_ids) == 2

    second = engine.calculate(config=AnalyticsConfig(period_days=30))
    target2 = [row for row in second.rows if row["video_id"] == "short_target"][0]
    assert target2["outlier_score"] is not None
    assert target2["outlier"] is True
    assert target2["outlier_reason"] is None
    assert target2["baseline_format"] == "short_candidate"
    assert target2["baseline_sample_size"] == 5
    assert target2["peer_snapshot_ids"] == sorted(
        ids[-1] for ids in short_peer_ids.values()
    )
    assert "rapid_growth" in target2["viral_labels"]
    assert "outlier" in target2["viral_labels"]

    with repository.db.session() as session:
        baselines = session.scalars(
            select(ChannelBaseline).where(
                ChannelBaseline.analytics_run_id == second.run_id
            )
        ).all()
        by_format = {baseline.format: baseline for baseline in baselines}
        assert set(by_format) == {"long_form", "short_candidate"}
        assert by_format["long_form"].sample_size == 5
        assert by_format["short_candidate"].sample_size == 6
        assert "short_target" in by_format["short_candidate"].sample_video_ids


def test_engine_persists_confidence_reasons_for_stale_missing_and_anomalous_data(repository, clock):
    clock.set(AS_OF)
    with repository.db.session() as session:
        add_video(
            session,
            "stale",
            [
                (AS_OF - timedelta(hours=52), 100),
                (AS_OF - timedelta(hours=50), 300),
                (AS_OF - timedelta(hours=48), 500),
            ],
            channel_id="c1",
            published_at=AS_OF - timedelta(days=5),
        )
        add_video(
            session,
            "missing_like",
            [
                (AS_OF - timedelta(hours=2), 100),
                (AS_OF - timedelta(hours=1), None),
                (AS_OF, 500),
            ],
            channel_id="c2",
            published_at=AS_OF - timedelta(days=1),
        )
        add_video(
            session,
            "decreasing",
            [
                (AS_OF - timedelta(hours=2), 1000),
                (AS_OF - timedelta(hours=1), 900),
                (AS_OF, 1500),
            ],
            channel_id="c3",
            published_at=AS_OF - timedelta(days=1),
        )

    result = AnalyticsEngine(repository).calculate(
        config=AnalyticsConfig(period_days=30, min_confidence=0.5)
    )
    by_id = {row["video_id"]: row for row in result.rows}

    stale = by_id["stale"]
    assert stale["data_confidence"] == pytest.approx(0.45)
    assert "stale_data" in stale["confidence_reasons"]
    assert stale["insufficient_data"] is True
    assert stale["rapid_growth"] is None
    assert stale["accelerating"] is None
    assert stale["viral_labels"] == ["insufficient_data"]
    assert stale["velocity_per_hour"] == pytest.approx(100.0)  # metric remains visible
    assert stale["latest_snapshot_at"] == AS_OF - timedelta(hours=48)

    missing = by_id["missing_like"]
    assert missing["data_confidence"] == pytest.approx(0.6333, abs=0.001)
    assert missing["confidence_reasons"] == ["missing_metrics"]
    assert missing["snapshot_count"] == 3
    assert missing["view_snapshot_count"] == 2
    assert missing["velocity_per_hour"] == pytest.approx(200.0)
    assert missing["acceleration_direction"] == "unknown"
    assert missing["acceleration_reason"] == "insufficient_snapshots"
    assert missing["insufficient_data"] is False
    assert missing["rapid_growth"] is True
    assert missing["accelerating"] is None

    decreasing = by_id["decreasing"]
    assert decreasing["data_confidence"] == pytest.approx(0.60)
    assert "anomalous_counter_change" in decreasing["confidence_reasons"]
    assert decreasing["views_delta"] == 500
    assert decreasing["velocity_per_hour"] == pytest.approx(600.0)
    assert decreasing["average_velocity_per_hour"] is None
    assert decreasing["acceleration_direction"] == "unknown"
    assert decreasing["acceleration_reason"] == "anomalous_counter_change"
    assert decreasing["insufficient_data"] is False
    assert decreasing["rapid_growth"] is True
    assert decreasing["viral_labels"] == ["rapid_growth"]

    with repository.db.session() as session:
        run = session.scalars(select(AnalyticsRun)).one()
        assert run.videos_insufficient == 1  # only stale has confidence < 0.5


def test_engine_small_channel_has_baseline_but_no_outlier_score(repository, clock):
    clock.set(AS_OF)
    with repository.db.session() as session:
        seed_peer_group(
            session,
            "small",
            count=5,  # target + 4 peers; leave-one-out baseline has only 4 peers
            video_format="long_form",
            latest_views=[100, 110, 90, 105, 50000],
            age_days=1.0,
        )

    result = AnalyticsEngine(repository).calculate(
        config=AnalyticsConfig(min_baseline_publications=5)
    )
    high = [row for row in result.rows if row["video_id"] == "small5"][0]
    assert high["outlier_score"] is None
    assert high["outlier"] is None
    assert high["outlier_reason"] == "insufficient_baseline_sample"
    assert high["baseline_sample_size"] == 4
    assert high["rapid_growth"] is False  # snapshot delta is only +10 views/hour
    assert high["accelerating"] is None
    assert "outlier" not in high["viral_labels"]

    with repository.db.session() as session:
        baseline = session.scalars(select(ChannelBaseline)).one()
        assert baseline.sample_size == 5
        assert baseline.channel_id == "c1"


def test_engine_validation_and_future_as_of_rejected_without_writes(repository, clock):
    clock.set(AS_OF)
    for kwargs in (
        {"period_days": 0},
        {"period_days": 3651},
        {"min_confidence": 1.1},
        {"min_baseline_publications": 0},
        {"baseline_window_days": 0},
        {"outlier_threshold": 0},
        {"rapid_velocity_per_hour": -1},
        {"stale_after_hours": 0},
        {"min_observation_span_hours": 0},
        {"acceleration_stable_relative": 1.1},
    ):
        with pytest.raises(ValueError):
            AnalyticsConfig(**kwargs)

    with pytest.raises(ValueError):
        AnalyticsEngine(repository).calculate(as_of=AS_OF + timedelta(seconds=1))
    with repository.db.session() as session:
        assert session.query(AnalyticsRun).count() == 0
        assert session.query(VideoMetric).count() == 0
