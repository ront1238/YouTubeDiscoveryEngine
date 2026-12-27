from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from discovery.collector import parse_video
from discovery.database import Video, VideoData, VideoMetadataSnapshot, VideoStats
from tests.stage81_helpers import (
    UTC_VIDEO_ID,
    collector_video_payload,
    seed_video,
)

UTC = timezone.utc
VIDEO_ID = UTC_VIDEO_ID


def _upsert(repository, video_id: str, **overrides) -> None:
    values = dict(
        video_id=video_id,
        channel_id="channel00001",
        title="Seed video",
        description="Known description",
        topic_categories=None,
        stats=VideoStats(100, 10, 1),
    )
    values.update(overrides)
    run_id = repository.start_run("topic_edge")
    repository.upsert_video(VideoData(**values), run_id=run_id)
    repository.finish_run(run_id)


def _rows(repository, video_id: str) -> list[VideoMetadataSnapshot]:
    with repository.db.session() as session:
        return list(
            session.scalars(
                select(VideoMetadataSnapshot)
                .where(VideoMetadataSnapshot.video_id == video_id)
                .order_by(VideoMetadataSnapshot.id)
            ).all()
        )


def test_parser_distinguishes_absent_empty_and_populated_topic_categories():
    absent = collector_video_payload(VIDEO_ID, "channel00001", topic_categories=None)
    empty = collector_video_payload(VIDEO_ID, "channel00001", topic_categories=())
    populated = collector_video_payload(
        VIDEO_ID, "channel00001", topic_categories=("https://en.wikipedia.org/wiki/Technology",)
    )
    assert parse_video(absent).topic_categories is None  # type: ignore[union-attr]
    assert parse_video(empty).topic_categories == ()  # type: ignore[union-attr]
    assert parse_video(populated).topic_categories == (  # type: ignore[union-attr]
        "https://en.wikipedia.org/wiki/Technology",
    )


def test_empty_topic_categories_do_not_erase_previously_known_nonempty_value(
    repository, clock
):
    clock.set(datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    _upsert(
        repository,
        VIDEO_ID,
        topic_categories=("known/topic",),
        description="Known description",
    )
    assert len(_rows(repository, VIDEO_ID)) == 1
    with repository.db.session() as session:
        assert session.get(Video, VIDEO_ID).topic_categories == ["known/topic"]

    # Present-but-empty topicCategories after known non-empty: keep known value
    # and do not create a false metadata history version.
    clock.advance(minutes=5)
    _upsert(
        repository,
        VIDEO_ID,
        topic_categories=(),
        description="Known description",
        stats=VideoStats(110, 11, 1),
    )
    with repository.db.session() as session:
        assert session.get(Video, VIDEO_ID).topic_categories == ["known/topic"]
    rows = _rows(repository, VIDEO_ID)
    assert len(rows) == 1
    assert rows[0].topic_categories == ["known/topic"]

    # Absent field after known non-empty: also keep known value.
    clock.advance(minutes=5)
    _upsert(
        repository,
        VIDEO_ID,
        topic_categories=None,
        description="Known description",
        stats=VideoStats(120, 12, 1),
    )
    with repository.db.session() as session:
        assert session.get(Video, VIDEO_ID).topic_categories == ["known/topic"]
    assert len(_rows(repository, VIDEO_ID)) == 1

    # Present with data: confirmed replacement creates a new version.
    clock.advance(minutes=5)
    _upsert(
        repository,
        VIDEO_ID,
        topic_categories=("new/topic",),
        description="Known description",
        stats=VideoStats(130, 13, 1),
    )
    with repository.db.session() as session:
        assert session.get(Video, VIDEO_ID).topic_categories == ["new/topic"]
    rows = _rows(repository, VIDEO_ID)
    assert [row.topic_categories for row in rows] == [["known/topic"], ["new/topic"]]

    # Empty list after the replacement still does not erase "new/topic".
    clock.advance(minutes=5)
    _upsert(
        repository,
        VIDEO_ID,
        topic_categories=(),
        description="Known description",
        stats=VideoStats(140, 14, 1),
    )
    with repository.db.session() as session:
        assert session.get(Video, VIDEO_ID).topic_categories == ["new/topic"]
    assert len(_rows(repository, VIDEO_ID)) == 2


def test_absent_and_empty_topic_categories_states_for_new_video(repository, clock):
    clock.set(datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    video_absent = "vid00000021"
    video_empty = "vid00000022"
    _upsert(repository, video_absent, topic_categories=None)
    _upsert(repository, video_empty, topic_categories=())
    with repository.db.session() as session:
        assert session.get(Video, video_absent).topic_categories is None
        assert session.get(Video, video_empty).topic_categories == []
    absent_rows = _rows(repository, video_absent)
    empty_rows = _rows(repository, video_empty)
    assert absent_rows[0].topic_categories is None  # unknown, not fabricated empty
    assert empty_rows[0].topic_categories == []  # explicitly observed empty
