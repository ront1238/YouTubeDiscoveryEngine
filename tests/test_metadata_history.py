from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from discovery.analytics import AnalyticsConfig, AnalyticsEngine
from discovery.collector import Collector, SearchPage
from discovery.database import (
    Channel,
    ChannelBaseline,
    Video,
    VideoData,
    VideoMetadataSnapshot,
    VideoMetric,
    VideoSnapshot,
    VideoStats,
)
from tests.fakes import FakeClient
from tests.test_collector import (
    clear_seed_queries,
    full_channel,
    make_settings,
    stats,
    video_item,
)

UTC = timezone.utc
BASE_PUBLISHED = datetime(2025, 12, 31, 10, 0, 0, tzinfo=UTC)


def video_data(
    video_id: str = "v1",
    channel_id: str = "c1",
    *,
    title: str = "Old title",
    video_format: str = "long_form",
    duration_seconds: int = 600,
    duration: str = "PT10M",
    language: str | None = "en",
    audio_language: str | None = "en-US",
    category_id: str | None = "27",
    published_at: datetime = BASE_PUBLISHED,
    tags: tuple[str, ...] | None = None,
    stats: VideoStats | None = None,
) -> VideoData:
    return VideoData(
        video_id=video_id,
        channel_id=channel_id,
        channel_title=f"Channel {channel_id}",
        title=title,
        description="",
        published_at=published_at,
        duration=duration,
        duration_seconds=duration_seconds,
        video_url=f"https://www.youtube.com/watch?v={video_id}",
        stats=stats or VideoStats(100, 10, 1),
        default_language=language,
        default_audio_language=audio_language,
        category_id=category_id,
        tags=tags,
        format=video_format,
        format_is_estimate=True,
    )


def metadata_rows(repository, video_id: str = "v1") -> list[VideoMetadataSnapshot]:
    with repository.db.session() as session:
        return list(
            session.scalars(
                select(VideoMetadataSnapshot)
                .where(VideoMetadataSnapshot.video_id == video_id)
                .order_by(VideoMetadataSnapshot.id)
            ).all()
        )


def seed_timeline(repository, clock):
    """Create metadata versions M0 (long_form/en) at 10:00 and M1 (short/de) at 11:30."""

    t0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t1 = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    t_mid = datetime(2026, 1, 1, 11, 30, tzinfo=UTC)
    t2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    t_calc = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)

    clock.set(t0)
    run0 = repository.start_run("discover")
    repository.upsert_video(
        video_data(
            title="Old title",
            video_format="long_form",
            duration_seconds=600,
            duration="PT10M",
            language="en",
            audio_language="en-US",
            category_id="27",
            stats=VideoStats(100, 1, 0),
        ),
        run_id=run0,
    )
    repository.finish_run(run0)

    clock.set(t1)
    run1 = repository.start_run("refresh")
    repository.upsert_video(
        video_data(
            title="Old title",
            video_format="long_form",
            duration_seconds=600,
            duration="PT10M",
            language="en",
            audio_language="en-US",
            category_id="27",
            stats=VideoStats(200, 2, 0),
        ),
        run_id=run1,
    )
    repository.finish_run(run1)

    clock.set(t_mid)
    run2 = repository.start_run("refresh")
    repository.upsert_video(
        video_data(
            title="New title",
            video_format="short_candidate",
            duration_seconds=45,
            duration="PT45S",
            language="de",
            audio_language="de-DE",
            category_id="28",
            stats=VideoStats(400, 4, 0),
        ),
        run_id=run2,
    )
    repository.finish_run(run2)

    clock.set(t2)
    run3 = repository.start_run("refresh")
    repository.upsert_video(
        video_data(
            title="New title",
            video_format="short_candidate",
            duration_seconds=45,
            duration="PT45S",
            language="de",
            audio_language="de-DE",
            category_id="28",
            stats=VideoStats(800, 8, 0),
        ),
        run_id=run3,
    )
    repository.finish_run(run3)

    versions = metadata_rows(repository)
    assert len(versions) == 2
    clock.set(t_calc)
    return {
        "t0": t0,
        "t1": t1,
        "t_mid": t_mid,
        "t2": t2,
        "t_calc": t_calc,
        "m0": versions[0].id,
        "m1": versions[1].id,
    }


def test_new_video_gets_metadata_snapshot_and_unchanged_updates_do_not_duplicate(repository, clock):
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock.set(t0)
    run1 = repository.start_run("discover")
    repository.upsert_video(video_data(stats=VideoStats(100, 10, 1)), run_id=run1)
    repository.finish_run(run1)

    rows = metadata_rows(repository)
    assert len(rows) == 1
    first = rows[0]
    assert first.video_id == "v1"
    assert first.run_id == run1
    assert first.captured_at == t0
    assert first.format == "long_form"
    assert first.format_is_estimate is True
    assert first.default_language == "en"
    assert first.default_audio_language == "en-US"
    assert first.category_id == "27"
    assert first.duration_seconds == 600
    assert first.title == "Old title"
    assert first.channel_id == "c1"

    # A later run with only changed statistics must not duplicate metadata.
    clock.advance(minutes=20)
    run2 = repository.start_run("refresh")
    repository.upsert_video(
        video_data(stats=VideoStats(200, 20, 2)),
        run_id=run2,
    )
    repository.finish_run(run2)

    rows = metadata_rows(repository)
    assert len(rows) == 1
    assert rows[0].id == first.id
    assert rows[0].run_id == run1
    assert rows[0].captured_at == t0
    with repository.db.session() as session:
        assert session.query(VideoSnapshot).count() == 2  # statistics history did grow


def test_metadata_history_tracks_tags_and_is_insensitive_to_tag_order(repository, clock):
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock.set(t0)
    run1 = repository.start_run("discover")
    repository.upsert_video(video_data(tags=("tools", "ai")), run_id=run1)
    repository.finish_run(run1)
    rows = metadata_rows(repository)
    assert len(rows) == 1
    assert rows[0].tags == ["ai", "tools"]

    # Same tag set in a different order is not a metadata change.
    clock.advance(minutes=20)
    run2 = repository.start_run("refresh")
    repository.upsert_video(video_data(tags=("ai", "tools"), stats=VideoStats(200, 20, 2)), run_id=run2)
    repository.finish_run(run2)
    assert len(metadata_rows(repository)) == 1

    # Adding a tag creates a new metadata version; the old version keeps old tags.
    clock.advance(minutes=20)
    run3 = repository.start_run("refresh")
    repository.upsert_video(
        video_data(tags=("ai", "tools", "education"), stats=VideoStats(300, 30, 3)),
        run_id=run3,
    )
    repository.finish_run(run3)
    rows = metadata_rows(repository)
    assert len(rows) == 2
    assert rows[0].tags == ["ai", "tools"]
    assert rows[1].tags == ["ai", "education", "tools"]
    assert rows[1].captured_at > rows[0].captured_at


def test_changed_metadata_creates_new_version_and_preserves_previous(repository, clock):
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock.set(t0)
    run1 = repository.start_run("discover")
    repository.upsert_video(video_data(), run_id=run1)
    repository.finish_run(run1)

    clock.advance(hours=1)
    t1 = clock.current
    run2 = repository.start_run("refresh")
    repository.upsert_video(
        video_data(
            video_id="v1",
            channel_id="c2",
            title="New title",
            video_format="short_candidate",
            duration_seconds=45,
            duration="PT45S",
            language="de",
            audio_language="de-DE",
            category_id="28",
            stats=VideoStats(500, 50, 5),
        ),
        run_id=run2,
    )
    repository.finish_run(run2)

    rows = metadata_rows(repository)
    assert len(rows) == 2
    old, new = rows
    assert old.captured_at == t0 and old.run_id == run1
    assert (old.format, old.default_language, old.default_audio_language, old.category_id, old.duration_seconds, old.title, old.channel_id) == (
        "long_form",
        "en",
        "en-US",
        "27",
        600,
        "Old title",
        "c1",
    )
    assert new.captured_at == t1 and new.run_id == run2
    assert (new.format, new.default_language, new.default_audio_language, new.category_id, new.duration_seconds, new.title, new.channel_id) == (
        "short_candidate",
        "de",
        "de-DE",
        "28",
        45,
        "New title",
        "c2",
    )
    assert old.id < new.id
    with repository.db.session() as session:
        video = session.get(Video, "v1")
        assert video.title == "New title"
        assert video.channel_id == "c2"
        assert video.format == "short_candidate"
        assert session.get(Channel, "c1") is not None
        assert session.get(Channel, "c2") is not None

    # Partial update without metadata fields keeps effective metadata unchanged.
    clock.advance(minutes=20)
    run3 = repository.start_run("refresh")
    repository.upsert_video(
        VideoData("v1", stats=VideoStats(900, 90, 9)),
        run_id=run3,
    )
    repository.finish_run(run3)
    assert len(metadata_rows(repository)) == 2
    with repository.db.session() as session:
        video = session.get(Video, "v1")
        assert video.format == "short_candidate"
        assert video.default_language == "de"
        assert video.default_audio_language == "de-DE"
        assert video.title == "New title"
        assert video.channel_id == "c2"
        assert session.query(VideoSnapshot).count() == 3


def test_collector_discover_and_refresh_write_metadata_history_through_repository(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("metadata history")
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock.set(t0)
    settings = make_settings()

    def search_client(video):
        return FakeClient(
            search_pages={"metadata history": [SearchPage([{"id": {"videoId": "v1"}}])]},
            videos={"v1": video},
            channels={"c1": full_channel("c1")},
        )

    first_video = video_item(
        "v1",
        "c1",
        video_stats=stats(view=100, like=10, comment=1),
        duration="PT5M",
        language="en",
        audio_language="en-US",
        title="Old title",
    )
    assert Collector(search_client(first_video), repository, settings).discover()["status"] == "completed"
    rows = metadata_rows(repository)
    assert len(rows) == 1
    assert (rows[0].format, rows[0].default_language, rows[0].default_audio_language, rows[0].duration_seconds, rows[0].title, rows[0].channel_id) == (
        "long_form",
        "en",
        "en-US",
        300,
        "Old title",
        "c1",
    )

    clock.advance(minutes=20)
    second_video = video_item(
        "v1",
        "c1",
        video_stats=stats(view=500, like=40, comment=4),
        duration="PT30S",
        language="de",
        audio_language="de-DE",
        title="New title",
    )
    assert Collector(search_client(second_video), repository, settings).discover()["status"] == "completed"
    rows = metadata_rows(repository)
    assert len(rows) == 2
    assert (rows[1].format, rows[1].default_language, rows[1].default_audio_language, rows[1].duration_seconds, rows[1].title) == (
        "short_candidate",
        "de",
        "de-DE",
        30,
        "New title",
    )

    # refresh with changed statistics but unchanged metadata creates no third version.
    clock.advance(minutes=20)
    refresh_client = FakeClient(
        videos={
            "v1": video_item(
                "v1",
                "c1",
                video_stats=stats(view=900, like=70, comment=7),
                duration="PT30S",
                language="de",
                audio_language="de-DE",
                title="New title",
            )
        },
        channels={"c1": full_channel("c1")},
    )
    assert Collector(refresh_client, repository, settings).refresh()["status"] == "completed"
    assert len(metadata_rows(repository)) == 2
    with repository.db.session() as session:
        assert session.query(VideoSnapshot).count() == 3


def test_historical_calculation_uses_metadata_version_as_of_cutoff(repository, clock):
    timeline = seed_timeline(repository, clock)
    engine = AnalyticsEngine(repository)

    at_t1 = engine.calculate(as_of=timeline["t1"], config=AnalyticsConfig(period_days=30))
    row_t1 = at_t1.rows[0]
    assert row_t1["metadata_known"] is True
    assert row_t1["metadata_snapshot_id"] == timeline["m0"]
    assert row_t1["format"] == "long_form"
    assert row_t1["title"] == "Old title"
    assert row_t1["default_language"] == "en"
    assert row_t1["default_audio_language"] == "en-US"
    assert row_t1["category_id"] == "27"
    assert row_t1["duration_seconds"] == 600
    assert row_t1["channel_id"] == "c1"
    assert row_t1["latest_views"] == 200
    assert row_t1["velocity_per_hour"] == 100.0
    assert "missing_metadata" not in row_t1["confidence_reasons"]

    at_mid = engine.calculate(as_of=timeline["t_mid"], config=AnalyticsConfig(period_days=30))
    row_mid = at_mid.rows[0]
    assert row_mid["metadata_known"] is True
    assert row_mid["metadata_snapshot_id"] == timeline["m1"]
    assert row_mid["format"] == "short_candidate"
    assert row_mid["title"] == "New title"
    assert row_mid["default_language"] == "de"
    assert row_mid["default_audio_language"] == "de-DE"
    assert row_mid["category_id"] == "28"
    assert row_mid["duration_seconds"] == 45
    assert row_mid["latest_views"] == 400

    ordinary = engine.calculate(config=AnalyticsConfig(period_days=30))
    row_now = ordinary.rows[0]
    assert row_now["metadata_snapshot_id"] == timeline["m1"]  # latest available version
    assert row_now["format"] == "short_candidate"
    assert row_now["latest_views"] == 800
    assert row_now["metadata_known"] is True

    with repository.db.session() as session:
        stored_first = session.scalars(
            select(VideoMetric).where(VideoMetric.analytics_run_id == at_t1.run_id)
        ).one()
        assert stored_first.metadata_snapshot_id == timeline["m0"]
        assert stored_first.metadata_known is True
        assert stored_first.format == "long_form"
        assert stored_first.latest_views == 200
        assert stored_first.velocity_per_hour == 100.0
        assert session.get(VideoMetadataSnapshot, timeline["m0"]).title == "Old title"

        stored_mid = session.scalars(
            select(VideoMetric).where(VideoMetric.analytics_run_id == at_mid.run_id)
        ).one()
        assert stored_mid.metadata_snapshot_id == timeline["m1"]
        assert stored_mid.format == "short_candidate"
        assert session.get(VideoMetadataSnapshot, timeline["m1"]).title == "New title"


def test_format_change_does_not_retroactively_change_earlier_calculations(repository, clock):
    t0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t1 = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    t_change = datetime(2026, 1, 1, 11, 30, tzinfo=UTC)
    t_calc = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)

    clock.set(t0)
    run0 = repository.start_run("discover")
    repository.upsert_video(
        video_data(video_format="long_form", stats=VideoStats(100, 1, 0)),
        run_id=run0,
    )
    repository.finish_run(run0)
    clock.set(t1)
    run1 = repository.start_run("refresh")
    repository.upsert_video(
        video_data(video_format="long_form", stats=VideoStats(200, 2, 0)),
        run_id=run1,
    )
    repository.finish_run(run1)
    m0 = metadata_rows(repository)[0].id

    # First historical calculation while the video was still long_form.
    clock.set(t_calc)
    engine = AnalyticsEngine(repository)
    before_change = engine.calculate(as_of=t1, config=AnalyticsConfig(period_days=30))
    before_row = before_change.rows[0]
    assert before_row["format"] == "long_form"
    assert before_row["metadata_snapshot_id"] == m0
    assert before_row["latest_views"] == 200

    # Later the format changes to short_candidate, with a newer snapshot.
    clock.set(t_change)
    run2 = repository.start_run("refresh")
    repository.upsert_video(
        video_data(
            title="Changed later",
            video_format="short_candidate",
            duration_seconds=45,
            duration="PT45S",
            stats=VideoStats(500, 5, 0),
        ),
        run_id=run2,
    )
    repository.finish_run(run2)
    m1 = metadata_rows(repository)[1].id

    # Historical rerun for the same past as_of must still use M0 and old values.
    clock.set(t_calc)
    after_change = engine.calculate(as_of=t1, config=AnalyticsConfig(period_days=30))
    after_row = after_change.rows[0]
    assert after_row["format"] == "long_form"
    assert after_row["title"] == "Old title"
    assert after_row["metadata_snapshot_id"] == m0
    assert after_row["latest_views"] == 200
    assert after_row["velocity_per_hour"] == before_row["velocity_per_hour"]
    assert after_row["data_confidence"] == before_row["data_confidence"]
    assert after_change.run_id != before_change.run_id

    # The earlier stored run is immutable, while an ordinary calculation uses M1.
    ordinary = engine.calculate(config=AnalyticsConfig(period_days=30))
    ordinary_row = ordinary.rows[0]
    assert ordinary_row["format"] == "short_candidate"
    assert ordinary_row["title"] == "Changed later"
    assert ordinary_row["metadata_snapshot_id"] == m1
    assert ordinary_row["latest_views"] == 500

    with repository.db.session() as session:
        first_run_metric = session.scalars(
            select(VideoMetric).where(VideoMetric.analytics_run_id == before_change.run_id)
        ).one()
        assert first_run_metric.metadata_snapshot_id == m0
        assert first_run_metric.format == "long_form"
        assert first_run_metric.latest_views == 200
        assert session.get(VideoMetadataSnapshot, m0).title == "Old title"
        assert session.get(Video, "v1").format == "short_candidate"


def test_missing_historical_metadata_is_unknown_and_excluded_from_comparisons(repository, clock):
    as_of = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock.set(as_of - timedelta(hours=1))

    # Five comparable long-form peers on c1, each with a metadata version.
    for index in range(5):
        run_id = repository.start_run("discover")
        repository.upsert_video(
            video_data(
                video_id=f"peer{index + 1}",
                title=f"Peer {index + 1}",
                video_format="long_form",
                duration_seconds=600,
                stats=VideoStats(100 + index, 5, 1),
            ),
            run_id=run_id,
        )
        repository.finish_run(run_id)

    # Legacy video with no metadata history at all (as if created before 0005).
    clock.set(as_of)
    legacy_published = as_of - timedelta(days=1)
    with repository.db.session() as session:
        session.add(
            Video(
                video_id="legacy",
                channel_id="c1",
                channel_title="Channel c1",
                title="Legacy title",
                description="",
                published_at=legacy_published,
                duration="PT10M",
                duration_seconds=600,
                video_url="https://www.youtube.com/watch?v=legacy",
                default_language="en",
                default_audio_language="en-US",
                category_id="27",
                format="long_form",
                format_is_estimate=True,
                created_at=as_of - timedelta(days=2),
                updated_at=as_of - timedelta(days=2),
            )
        )
        session.flush()
        session.add_all(
            [
                VideoSnapshot(video_id="legacy", captured_at=as_of - timedelta(hours=1), view_count=100),
                VideoSnapshot(video_id="legacy", captured_at=as_of, view_count=800),
            ]
        )
    assert metadata_rows(repository, "legacy") == []

    engine = AnalyticsEngine(repository)
    historical = engine.calculate(as_of=as_of, config=AnalyticsConfig(period_days=30, min_confidence=0.5))
    legacy = [row for row in historical.rows if row["video_id"] == "legacy"][0]

    assert legacy["metadata_known"] is False
    assert legacy["metadata_snapshot_id"] is None
    assert legacy["format"] == "unknown"
    assert legacy["title"] is None
    assert legacy["channel_id"] is None
    assert legacy["channel_title"] is None
    assert legacy["default_language"] is None
    assert legacy["default_audio_language"] is None
    assert legacy["category_id"] is None
    assert legacy["duration_seconds"] is None
    # No automatic fallback to the current videos row.
    assert legacy["outlier_score"] is None
    assert legacy["outlier"] is None
    assert legacy["outlier_reason"] == "missing_metadata_at_as_of"
    assert legacy["baseline_sample_size"] is None
    assert "missing_metadata" in legacy["confidence_reasons"]
    assert legacy["data_confidence"] == 0.40
    assert legacy["insufficient_data"] is True
    assert legacy["rapid_growth"] is None
    assert legacy["accelerating"] is None
    assert legacy["viral_labels"] == ["insufficient_data"]
    # Velocity does not depend on metadata and is still computed from raw snapshots.
    assert legacy["velocity_per_hour"] == 700.0

    with repository.db.session() as session:
        baselines = session.scalars(
            select(ChannelBaseline).where(
                ChannelBaseline.analytics_run_id == historical.run_id
            )
        ).all()
        assert len(baselines) == 1
        assert baselines[0].format == "long_form"
        assert baselines[0].sample_size == 5
        assert "legacy" not in baselines[0].sample_video_ids
        stored_legacy = session.scalars(
            select(VideoMetric).where(
                VideoMetric.analytics_run_id == historical.run_id,
                VideoMetric.video_id == "legacy",
            )
        ).one()
        assert stored_legacy.metadata_known is False
        assert stored_legacy.metadata_snapshot_id is None
        assert stored_legacy.format == "unknown"

    # Ordinary calculation without an explicit as_of keeps legacy videos working
    # via the current metadata row (no missing_metadata penalty).
    ordinary = engine.calculate(config=AnalyticsConfig(period_days=30))
    legacy_now = [row for row in ordinary.rows if row["video_id"] == "legacy"][0]
    assert legacy_now["metadata_known"] is True
    assert legacy_now["metadata_snapshot_id"] is None
    assert legacy_now["format"] == "long_form"
    assert legacy_now["title"] == "Legacy title"
    assert legacy_now["channel_id"] == "c1"
    assert legacy_now["outlier_score"] is not None
    assert "missing_metadata" not in legacy_now["confidence_reasons"]


def test_metadata_version_created_after_as_of_is_not_used_for_that_as_of(repository, clock):
    as_of = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    clock.set(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    # Legacy video plus a metadata version created later than as_of, and raw
    # snapshots that do exist at/before as_of.
    with repository.db.session() as session:
        session.add(
            Channel(
                channel_id="c1",
                title="Channel c1",
                tracked=True,
                created_at=as_of - timedelta(days=2),
                updated_at=as_of - timedelta(days=2),
            )
        )
        session.add(
            Video(
                video_id="v1",
                channel_id="c1",
                channel_title="Channel c1",
                title="Current title",
                description="",
                published_at=as_of - timedelta(days=1),
                duration="PT45S",
                duration_seconds=45,
                video_url="https://www.youtube.com/watch?v=v1",
                default_language="de",
                default_audio_language="de-DE",
                category_id="28",
                format="short_candidate",
                format_is_estimate=True,
                created_at=as_of - timedelta(days=2),
                updated_at=as_of - timedelta(days=2),
            )
        )
        session.flush()
        session.add(
            VideoMetadataSnapshot(
                video_id="v1",
                captured_at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
                format="short_candidate",
                format_is_estimate=True,
                default_language="de",
                default_audio_language="de-DE",
                category_id="28",
                duration_seconds=45,
                title="Current title",
                channel_id="c1",
            )
        )
        session.add_all(
            [
                VideoSnapshot(video_id="v1", captured_at=as_of - timedelta(hours=1), view_count=100),
                VideoSnapshot(video_id="v1", captured_at=as_of, view_count=300),
            ]
        )

    result = AnalyticsEngine(repository).calculate(
        as_of=as_of, config=AnalyticsConfig(period_days=30)
    )
    row = result.rows[0]
    assert row["metadata_known"] is False
    assert row["metadata_snapshot_id"] is None
    assert row["format"] == "unknown"
    assert row["title"] is None
    assert row["channel_id"] is None
    assert row["outlier"] is None
    assert row["outlier_reason"] == "missing_metadata_at_as_of"
    assert "missing_metadata" in row["confidence_reasons"]
    assert row["data_confidence"] == 0.40
    assert row["velocity_per_hour"] == 200.0
    assert metadata_rows(repository, "v1")[0].captured_at > as_of


def test_explicit_unknown_format_metadata_is_excluded_from_outlier_comparisons(repository, clock):
    as_of = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock.set(as_of - timedelta(hours=1))
    for index in range(5):
        run_id = repository.start_run("discover")
        repository.upsert_video(
            video_data(
                video_id=f"long{index + 1}",
                video_format="long_form",
                stats=VideoStats(100 + index, 5, 1),
            ),
            run_id=run_id,
        )
        repository.finish_run(run_id)

    clock.set(as_of)
    run_id = repository.start_run("discover")
    repository.upsert_video(
        video_data(
            video_id="unknown_format",
            title="Unknown format",
            video_format="unknown",
            duration_seconds=None,
            duration=None,
            stats=VideoStats(5000, 10, 1),
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)

    result = AnalyticsEngine(repository).calculate(as_of=as_of, config=AnalyticsConfig(period_days=30))
    target = [row for row in result.rows if row["video_id"] == "unknown_format"][0]
    assert target["metadata_known"] is True
    assert target["metadata_snapshot_id"] is not None
    assert target["format"] == "unknown"
    assert target["outlier_score"] is None
    assert target["outlier"] is None
    assert target["outlier_reason"] == "unknown_format"
    assert target["baseline_sample_size"] is None
    assert "missing_metadata" not in target["confidence_reasons"]

    with repository.db.session() as session:
        baselines = session.scalars(
            select(ChannelBaseline).where(ChannelBaseline.analytics_run_id == result.run_id)
        ).all()
        assert [(b.format, b.sample_size) for b in baselines] == [("long_form", 5)]
        assert all("unknown_format" not in (b.sample_video_ids or []) for b in baselines)


def test_existing_video_records_are_untouched_and_no_metadata_rows_are_fabricated(repository, clock):
    clock.set(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    with repository.db.session() as session:
        session.add(
            Channel(
                channel_id="old_channel",
                title="Old channel",
                tracked=True,
                created_at=clock.current,
                updated_at=clock.current,
            )
        )
        session.add(
            Video(
                video_id="old_video",
                channel_id="old_channel",
                channel_title="Old channel",
                title="Old video",
                description="",
                published_at=clock.current - timedelta(days=1),
                duration="PT10M",
                duration_seconds=600,
                video_url="https://www.youtube.com/watch?v=old_video",
                default_language="en",
                default_audio_language="en-US",
                category_id="27",
                format="long_form",
                format_is_estimate=True,
                created_at=clock.current,
                updated_at=clock.current,
            )
        )
    with repository.db.session() as session:
        assert session.query(VideoMetadataSnapshot).count() == 0
        video = session.get(Video, "old_video")
        assert video.title == "Old video"
        assert video.format == "long_form"
        assert video.channel_id == "old_channel"

    result = AnalyticsEngine(repository).calculate(
        as_of=clock.current, config=AnalyticsConfig(period_days=30)
    )
    row = result.rows[0]
    assert row["metadata_known"] is False
    assert row["outlier_reason"] == "missing_metadata_at_as_of"
    assert row["title"] is None
    assert metadata_rows(repository, "old_video") == []
