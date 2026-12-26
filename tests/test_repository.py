from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from discovery.database import (
    Channel,
    ChannelData,
    ChannelSnapshot,
    ChannelStats,
    CollectionRun,
    Repository,
    SearchRun,
    Video,
    VideoData,
    VideoSnapshot,
    VideoStats,
)
from discovery.database.records import VideoStats as Stats

UTC = timezone.utc


def _channel(stats: ChannelStats | None = None, **overrides) -> ChannelData:
    values = {
        "channel_id": "c1",
        "title": "Channel One",
        "published_at": datetime(2020, 1, 1, tzinfo=UTC),
        "country": "US",
        "stats": stats,
    }
    values.update(overrides)
    return ChannelData(**values)


def _video(stats: VideoStats | None = None, **overrides) -> VideoData:
    values = {
        "video_id": "v1",
        "channel_id": "c1",
        "channel_title": "Channel One",
        "title": "Video One",
        "description": "Description",
        "published_at": datetime(2025, 12, 31, 12, 0, tzinfo=UTC),
        "duration": "PT5M",
        "video_url": "https://www.youtube.com/watch?v=v1",
        "stats": stats,
    }
    values.update(overrides)
    return VideoData(**values)


def _all(session, model):
    return list(session.scalars(select(model).order_by(model.id)).all())


def test_hidden_and_missing_statistics_remain_null_and_entities_have_no_stat_columns(repository):
    run_id = repository.start_run("discover")
    added_channel = repository.upsert_channel(
        _channel(
            ChannelStats(subscriber_count=None, total_views=12345, video_count=7),
            country="us",
        ),
        run_id=run_id,
    )
    added_video = repository.upsert_video(
        _video(VideoStats(view_count=1000, like_count=None, comment_count=None)),
        run_id=run_id,
    )
    assert added_channel is True
    assert added_video is True

    assert not hasattr(Channel, "subscriber_count")
    assert not hasattr(Channel, "view_count")
    assert not hasattr(Channel, "video_count")
    assert not hasattr(Video, "subscriber_count")
    assert not hasattr(Video, "view_count")
    assert not hasattr(Video, "like_count")
    assert not hasattr(Video, "comment_count")

    with repository.db.session() as session:
        channel = session.get(Channel, "c1")
        video = session.get(Video, "v1")
        channel_snap = _all(session, ChannelSnapshot)[0]
        video_snap = _all(session, VideoSnapshot)[0]

        assert channel.country == "US"
        assert channel.title == "Channel One"
        assert video.channel_id == "c1"
        assert video.video_url == "https://www.youtube.com/watch?v=v1"

        assert channel_snap.subscriber_count is None
        assert channel_snap.total_views == 12345
        assert channel_snap.video_count == 7
        assert channel_snap.run_id == run_id

        assert video_snap.view_count == 1000
        assert video_snap.like_count is None
        assert video_snap.comment_count is None
        assert video_snap.run_id == run_id


def test_absent_or_empty_statistics_payload_creates_no_snapshot(repository):
    run_id = repository.start_run("discover")
    repository.upsert_channel(_channel(stats=None, channel_id="c_none"), run_id=run_id)
    repository.upsert_channel(
        _channel(stats=ChannelStats(), channel_id="c_empty"), run_id=run_id
    )
    added_video_none = repository.upsert_video(
        _video(stats=None, video_id="v_none", channel_id="c_none"), run_id=run_id
    )
    added_video_empty = repository.upsert_video(
        _video(stats=VideoStats(), video_id="v_empty", channel_id="c_empty"), run_id=run_id
    )
    assert added_video_none is False
    assert added_video_empty is False

    with repository.db.session() as session:
        assert _all(session, ChannelSnapshot) == []
        assert _all(session, VideoSnapshot) == []
        assert session.get(Video, "v_none") is not None
        assert session.get(Channel, "c_none") is not None


def test_video_and_channel_history_accumulates_across_runs(repository, clock):
    expected = []
    for index in range(3):
        if index:
            clock.advance(hours=1)
        run_id = repository.start_run("discover", started_at=clock.current)
        assert repository.upsert_channel(
            _channel(ChannelStats(100 + index * 10, 1000 + index * 100, 5 + index)),
            run_id=run_id,
        )
        assert repository.upsert_video(
            _video(VideoStats(200 + index * 50, 20 + index, 2 + index)),
            run_id=run_id,
        )
        expected.append(run_id)

    with repository.db.session() as session:
        channels = session.scalars(select(Channel)).all()
        videos = session.scalars(select(Video)).all()
        channel_snaps = _all(session, ChannelSnapshot)
        video_snaps = _all(session, VideoSnapshot)

        assert len(channels) == 1
        assert len(videos) == 1
        assert len(channel_snaps) == 3
        assert len(video_snaps) == 3
        assert [s.subscriber_count for s in channel_snaps] == [100, 110, 120]
        assert [s.total_views for s in channel_snaps] == [1000, 1100, 1200]
        assert [s.view_count for s in video_snaps] == [200, 250, 300]
        assert [s.like_count for s in video_snaps] == [20, 21, 22]
        assert [s.run_id for s in channel_snaps] == expected
        assert [s.run_id for s in video_snaps] == expected
        assert [s.captured_at.hour for s in video_snaps] == [12, 13, 14]


def test_incomplete_statistics_do_not_erase_previously_known_data(repository, clock):
    run1 = repository.start_run("discover")
    repository.upsert_channel(
        _channel(ChannelStats(100, 1000, 5)), run_id=run1
    )
    repository.upsert_video(
        _video(VideoStats(100, 10, 1)), run_id=run1
    )

    clock.advance(minutes=20)
    run2 = repository.start_run("refresh")
    # Partial statistics: only one metric is present on each payload.
    assert repository.upsert_channel(
        _channel(
            ChannelStats(total_views=1500),
            title=None,
            published_at=None,
            country=None,
        ),
        run_id=run2,
    )
    assert repository.upsert_video(
        _video(
            VideoStats(view_count=175),
            title=None,
            description=None,
            channel_title=None,
            published_at=None,
            duration=None,
            video_url=None,
        ),
        run_id=run2,
    )

    clock.advance(minutes=20)
    run3 = repository.start_run("refresh")
    # A response without a statistics block must not create a false-zero snapshot.
    assert repository.upsert_channel(
        _channel(stats=None, title=None), run_id=run3
    ) is False
    assert repository.upsert_video(
        _video(stats=None, title=None), run_id=run3
    ) is False

    with repository.db.session() as session:
        channel = session.get(Channel, "c1")
        video = session.get(Video, "v1")
        channel_snaps = _all(session, ChannelSnapshot)
        video_snaps = _all(session, VideoSnapshot)

        assert len(channel_snaps) == 2
        assert len(video_snaps) == 2
        assert (channel_snaps[0].subscriber_count, channel_snaps[0].total_views, channel_snaps[0].video_count) == (100, 1000, 5)
        assert (channel_snaps[1].subscriber_count, channel_snaps[1].total_views, channel_snaps[1].video_count) == (None, 1500, None)
        assert (video_snaps[0].view_count, video_snaps[0].like_count, video_snaps[0].comment_count) == (100, 10, 1)
        assert (video_snaps[1].view_count, video_snaps[1].like_count, video_snaps[1].comment_count) == (175, None, None)

        # Historical rows are intact and metadata was not nulled out.
        assert channel.title == "Channel One"
        assert channel.country == "US"
        assert channel.published_at == datetime(2020, 1, 1, tzinfo=UTC)
        assert video.title == "Video One"
        assert video.description == "Description"
        assert video.channel_title == "Channel One"
        assert video.duration == "PT5M"
        assert video.video_url == "https://www.youtube.com/watch?v=v1"
        assert video.published_at == datetime(2025, 12, 31, 12, 0, tzinfo=UTC)


def test_same_run_never_adds_a_second_snapshot_for_same_entity(repository, clock):
    run_id = repository.start_run("discover")
    assert repository.upsert_channel(_channel(ChannelStats(100, 1000, 5)), run_id=run_id) is True
    assert repository.upsert_video(_video(VideoStats(100, 10, 1)), run_id=run_id) is True

    clock.advance(minutes=30)
    # Even with changed values and elapsed time, a run records at most one snapshot.
    assert repository.upsert_channel(_channel(ChannelStats(999, 9999, 99)), run_id=run_id) is False
    assert repository.upsert_video(_video(VideoStats(999, 99, 99)), run_id=run_id) is False

    with repository.db.session() as session:
        channel_snaps = _all(session, ChannelSnapshot)
        video_snaps = _all(session, VideoSnapshot)
        assert len(channel_snaps) == 1
        assert len(video_snaps) == 1
        assert channel_snaps[0].subscriber_count == 100
        assert video_snaps[0].view_count == 100
        assert len(session.scalars(select(Channel)).all()) == 1
        assert len(session.scalars(select(Video)).all()) == 1


def test_identical_snapshots_across_runs_respect_default_15_minute_interval(repository, clock):
    clock.set(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    timestamps = [
        datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 14, 59, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 15, 0, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 29, 59, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 30, 0, tzinfo=UTC),
    ]
    video_results = []
    channel_results = []
    for timestamp in timestamps:
        clock.set(timestamp)
        run_id = repository.start_run("discover")
        channel_results.append(
            repository.upsert_channel(_channel(ChannelStats(100, 1000, 5)), run_id=run_id)
        )
        video_results.append(
            repository.upsert_video(_video(VideoStats(100, 10, 1)), run_id=run_id)
        )

    assert video_results == [True, False, True, False, True]
    assert channel_results == [True, False, True, False, True]

    with repository.db.session() as session:
        video_snaps = _all(session, VideoSnapshot)
        channel_snaps = _all(session, ChannelSnapshot)
        assert [s.captured_at for s in video_snaps] == [timestamps[0], timestamps[2], timestamps[4]]
        assert [s.captured_at for s in channel_snaps] == [timestamps[0], timestamps[2], timestamps[4]]
        # Skipped duplicate runs still update the entity's last-seen timestamp.
        assert session.get(Video, "v1").updated_at == timestamps[4]


def test_changed_statistics_are_recorded_inside_cooldown_but_repeat_is_not(repository, clock):
    timestamps = [
        datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 5, 0, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 6, 0, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 19, 59, tzinfo=UTC),
        datetime(2026, 1, 1, 12, 20, 0, tzinfo=UTC),
    ]
    views = [100, 101, 101, 101, 101]
    results = []
    for timestamp, view_count in zip(timestamps, views, strict=True):
        clock.set(timestamp)
        run_id = repository.start_run("refresh")
        results.append(
            repository.upsert_video(_video(VideoStats(view_count, 10, 1)), run_id=run_id)
        )

    assert results == [True, True, False, False, True]
    with repository.db.session() as session:
        snaps = _all(session, VideoSnapshot)
        assert [s.view_count for s in snaps] == [100, 101, 101]
        assert [s.captured_at for s in snaps] == [timestamps[0], timestamps[1], timestamps[4]]


def test_deduplication_interval_is_configurable(database, clock):
    repo_30 = Repository(
        database,
        snapshot_dedup_interval=timedelta(minutes=30),
        clock=clock,
    )
    clock.set(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    run1 = repo_30.start_run("discover")
    assert repo_30.upsert_video(_video(VideoStats(100, 10, 1), video_id="v30"), run_id=run1) is True
    clock.set(datetime(2026, 1, 1, 12, 20, 0, tzinfo=UTC))
    run2 = repo_30.start_run("discover")
    assert repo_30.upsert_video(_video(VideoStats(100, 10, 1), video_id="v30"), run_id=run2) is False
    clock.set(datetime(2026, 1, 1, 12, 30, 0, tzinfo=UTC))
    run3 = repo_30.start_run("discover")
    assert repo_30.upsert_video(_video(VideoStats(100, 10, 1), video_id="v30"), run_id=run3) is True

    repo_0 = Repository(
        database,
        snapshot_dedup_interval=timedelta(0),
        clock=clock,
    )
    run4 = repo_0.start_run("discover")
    assert repo_0.upsert_video(_video(VideoStats(100, 10, 1), video_id="v0"), run_id=run4) is True
    run5 = repo_0.start_run("discover")
    assert repo_0.upsert_video(_video(VideoStats(100, 10, 1), video_id="v0"), run_id=run5) is True


def test_timestamps_are_normalized_to_utc(database):
    naive_now = [datetime(2026, 1, 1, 10, 0, 0)]
    repo = Repository(database, clock=lambda: naive_now[0])
    run_id = repo.start_run("discover")
    repo.upsert_channel(
        _channel(
            ChannelStats(100, 1000, 5),
            published_at=datetime(2026, 1, 1, 15, 0, tzinfo=timezone(timedelta(hours=3))),
        ),
        run_id=run_id,
    )
    repo.upsert_video(
        _video(
            VideoStats(100, 10, 1),
            published_at=datetime(2026, 1, 1, 8, 0, 0),
        ),
        run_id=run_id,
    )
    naive_now[0] = datetime(2026, 1, 1, 10, 5, 0)
    repo.finish_run(run_id)

    with database.session() as session:
        channel = session.get(Channel, "c1")
        video = session.get(Video, "v1")
        channel_snap = _all(session, ChannelSnapshot)[0]
        video_snap = _all(session, VideoSnapshot)[0]
        run = session.get(CollectionRun, run_id)

        assert channel.published_at == datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        assert video.published_at == datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
        assert channel_snap.captured_at == datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
        assert video_snap.captured_at == datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
        assert run.started_at == datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
        assert run.finished_at == datetime(2026, 1, 1, 10, 5, tzinfo=UTC)
        for value in (
            channel.published_at,
            channel.created_at,
            channel.updated_at,
            video.published_at,
            video.created_at,
            video.updated_at,
            channel_snap.captured_at,
            video_snap.captured_at,
            run.started_at,
            run.finished_at,
        ):
            assert value.tzinfo is UTC
            assert value.utcoffset() == timedelta(0)


def test_video_upsert_creates_stub_channel_only_when_channel_is_missing(repository):
    run_id = repository.start_run("discover")
    added = repository.upsert_video(
        _video(
            VideoStats(10, 1, 0),
            channel_id="ghost",
            channel_title="Ghost TV",
        ),
        run_id=run_id,
    )
    assert added is True

    with repository.db.session() as session:
        ghost = session.get(Channel, "ghost")
        assert ghost is not None
        assert ghost.title == "Ghost TV"
        assert ghost.country is None
        assert _all(session, ChannelSnapshot) == []
        assert len(_all(session, VideoSnapshot)) == 1
        assert session.get(Video, "v1").channel_id == "ghost"

    run2 = repository.start_run("discover")
    repository.upsert_channel(
        _channel(ChannelStats(50, 500, 2), channel_id="ghost", title="Ghost TV Real"),
        run_id=run2,
    )
    with repository.db.session() as session:
        assert session.get(Channel, "ghost").title == "Ghost TV Real"
        snaps = _all(session, ChannelSnapshot)
        assert len(snaps) == 1
        assert snaps[0].subscriber_count == 50


def test_unknown_run_is_rejected_without_partial_writes(repository):
    with pytest.raises(LookupError):
        repository.upsert_video(_video(VideoStats(10, 1, 0)), run_id=9999)
    with pytest.raises(LookupError):
        repository.upsert_channel(_channel(ChannelStats(10, 100, 1)), run_id=9999)
    with pytest.raises(LookupError):
        repository.add_search_run("query", 1, run_id=9999)
    with pytest.raises(LookupError):
        repository.finish_run(9999)

    with repository.db.session() as session:
        assert session.scalars(select(Video)).all() == []
        assert session.scalars(select(Channel)).all() == []
        assert session.scalars(select(SearchRun)).all() == []


def test_repository_input_validation(database, clock):
    with pytest.raises(ValueError):
        Repository(database, snapshot_dedup_interval=timedelta(minutes=-1), clock=clock)
    repo = Repository(database, clock=clock)
    with pytest.raises(ValueError):
        repo.start_run("  ")
    run_id = repo.start_run("discover")
    with pytest.raises(ValueError):
        repo.finish_run(run_id, status="unknown")
    with pytest.raises(ValueError):
        repo.add_search_run("", 1, run_id=run_id)
    with pytest.raises(ValueError):
        repo.add_search_run("query", -1, run_id=run_id)
    for limit in (0, -1, True):
        with pytest.raises(ValueError):
            repo.get_video_ids(limit=limit)


def test_records_reject_invalid_stats():
    with pytest.raises(ValueError):
        ChannelStats(subscriber_count=-1)
    with pytest.raises(ValueError):
        ChannelStats(total_views=-1)
    with pytest.raises(ValueError):
        Stats(view_count=-1)
    with pytest.raises(TypeError):
        VideoStats(view_count=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        VideoData(video_id="  ")
    with pytest.raises(ValueError):
        ChannelData(channel_id="")
