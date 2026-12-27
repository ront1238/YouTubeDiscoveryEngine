from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from discovery.collector import Collector, parse_video
from discovery.database import (
    ThumbnailAsset,
    Video,
    VideoData,
    VideoMetadataSnapshot,
    VideoStats,
    VideoThumbnailObservation,
)
from tests.stage81_helpers import (
    UTC_VIDEO_ID,
    collector_video_payload,
    fake_collector,
    sample_thumbnails,
    seed_collector_query,
    seed_video,
)
from tests.test_collector import make_settings

UTC = timezone.utc
VIDEO_ID = UTC_VIDEO_ID


def _metadata_rows(repository, video_id: str = VIDEO_ID) -> list[VideoMetadataSnapshot]:
    with repository.db.session() as session:
        return list(
            session.scalars(
                select(VideoMetadataSnapshot)
                .where(VideoMetadataSnapshot.video_id == video_id)
                .order_by(VideoMetadataSnapshot.id)
            ).all()
        )


def _observations(repository, video_id: str = VIDEO_ID) -> list[VideoThumbnailObservation]:
    with repository.db.session() as session:
        return list(
            session.scalars(
                select(VideoThumbnailObservation)
                .where(VideoThumbnailObservation.video_id == video_id)
                .order_by(VideoThumbnailObservation.id)
            ).all()
        )


def _as_of_metadata(repository, cutoff: datetime, video_id: str = VIDEO_ID):
    with repository.db.session() as session:
        return list(
            session.scalars(
                select(VideoMetadataSnapshot)
                .where(
                    VideoMetadataSnapshot.video_id == video_id,
                    VideoMetadataSnapshot.captured_at <= cutoff,
                )
                .order_by(
                    VideoMetadataSnapshot.captured_at.asc(),
                    VideoMetadataSnapshot.id.asc(),
                )
            ).all()
        )


# ------------------------------------------------------------------- parser


def test_parser_collects_thumbnail_metadata_without_fetching_images():
    item = collector_video_payload(
        VIDEO_ID,
        "channel00001",
        description="Full description",
        topic_categories=("https://en.wikipedia.org/wiki/Technology",),
        thumbnails=sample_thumbnails(VIDEO_ID),
    )
    item["snippet"]["thumbnails"]["bogus"] = {"url": "", "width": 0}
    item["snippet"]["thumbnails"]["large"] = {
        "url": f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg",
        "width": "1280",
        "height": None,
    }
    parsed = parse_video(item)
    assert parsed is not None
    assert parsed.description == "Full description"
    assert parsed.topic_categories == ("https://en.wikipedia.org/wiki/Technology",)
    assert parsed.thumbnail_urls is not None
    assert set(parsed.thumbnail_urls) == {"default", "high", "maxres", "large"}
    assert parsed.thumbnail_urls["maxres"] == {
        "url": f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg",
        "width": 1280,
        "height": 720,
    }
    # Non-integer dimensions become NULL/None, not fabricated numbers.
    assert parsed.thumbnail_urls["large"] == {
        "url": f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg",
        "width": None,
        "height": None,
    }
    assert "bogus" not in parsed.thumbnail_urls


def test_parser_missing_thumbnails_and_missing_description_remain_none():
    item = collector_video_payload(
        VIDEO_ID, "channel00001", description=None, topic_categories=None, thumbnails=None
    )
    parsed = parse_video(item)
    assert parsed is not None
    assert parsed.description is None
    assert parsed.topic_categories is None
    assert parsed.thumbnail_urls is None

    item["snippet"]["thumbnails"] = {"default": {"url": "", "width": 120}}
    assert parse_video(item).thumbnail_urls is None  # type: ignore[union-attr]
    item["snippet"]["thumbnails"] = "not-a-mapping"
    assert parse_video(item).thumbnail_urls is None  # type: ignore[union-attr]


# --------------------------------------------------------- metadata history


def test_new_video_metadata_snapshot_contains_description_topics_and_thumbnails_history(
    repository, clock
):
    clock.set(datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    run_id = seed_video(
        repository,
        description="First description",
        topic_categories=("https://en.wikipedia.org/wiki/Technology", "topic-two"),
        thumbnail_urls=sample_thumbnails(VIDEO_ID),
    )
    rows = _metadata_rows(repository)
    assert len(rows) == 1
    snapshot = rows[0]
    assert snapshot.description == "First description"
    assert snapshot.topic_categories == [
        "https://en.wikipedia.org/wiki/Technology",
        "topic-two",
    ]
    assert snapshot.captured_at == clock.current
    assert snapshot.run_id == run_id

    observations = _observations(repository)
    assert len(observations) == 3
    assert {item.variant for item in observations} == {"default", "high", "maxres"}
    for item in observations:
        assert item.status == "url_observed"
        assert item.fetched_at is None
        assert item.asset_sha256 is None
        assert item.http_status is None
        assert item.run_id == run_id
        assert item.observed_at == clock.current
        assert item.width is not None and item.height is not None

    # Statistics-only refresh and unchanged metadata do not duplicate history.
    clock.advance(hours=1)
    run2 = seed_video(
        repository,
        description="First description",
        topic_categories=("https://en.wikipedia.org/wiki/Technology", "topic-two"),
        thumbnail_urls=sample_thumbnails(VIDEO_ID),
        stats=VideoStats(200, 20, 2),
    )
    assert run2 > run_id
    assert len(_metadata_rows(repository)) == 1
    assert len(_observations(repository)) == 3


def test_description_and_topic_changes_create_new_versions_and_as_of_is_point_in_time(
    repository, clock
):
    t0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t1 = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    t3 = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)

    clock.set(t0)
    seed_video(
        repository,
        description="old description",
        topic_categories=("old/topic",),
    )
    clock.set(t1)
    seed_video(
        repository,
        description="new description",
        topic_categories=("new/topic",),
        stats=VideoStats(200, 20, 2),
    )
    clock.set(t2)
    seed_video(
        repository,
        description="newer description",
        topic_categories=("new/topic",),
        stats=VideoStats(300, 30, 3),
    )
    clock.set(t3)
    rows = _metadata_rows(repository)
    assert [row.description for row in rows] == [
        "old description",
        "new description",
        "newer description",
    ]
    assert [row.topic_categories for row in rows] == [["old/topic"], ["new/topic"], ["new/topic"]]

    assert [row.description for row in _as_of_metadata(repository, t0)] == ["old description"]
    assert [row.description for row in _as_of_metadata(repository, t1)] == [
        "old description",
        "new description",
    ]
    assert t2 not in {row.captured_at for row in _as_of_metadata(repository, t1)}
    assert [row.description for row in _as_of_metadata(repository, t2 + timedelta(seconds=1))] == [
        "old description",
        "new description",
        "newer description",
    ]


def test_missing_api_fields_do_not_erase_known_metadata_or_create_false_history(
    repository, clock
):
    clock.set(datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    seed_video(
        repository,
        description="known description",
        topic_categories=("known/topic",),
        thumbnail_urls=sample_thumbnails(VIDEO_ID),
    )
    run_id = repository.start_run("partial_refresh")
    repository.upsert_video(
        VideoData(
            video_id=VIDEO_ID,
            channel_id="channel00001",
            title="Updated title only",
            description=None,
            topic_categories=None,
            thumbnail_urls=None,
            stats=VideoStats(150, 15, 1),
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)
    clock.advance(minutes=10)
    repository.upsert_video(
        VideoData(
            video_id=VIDEO_ID,
            channel_id="channel00001",
            title="Updated title only",
            description=None,
            topic_categories=None,
            thumbnail_urls={},
            stats=VideoStats(160, 16, 1),
        ),
        run_id=repository.start_run("partial_refresh_2"),
    )
    rows = _metadata_rows(repository)
    # Title changed once; missing description/topics did not overwrite or add a second version.
    assert len(rows) == 2
    latest = rows[-1]
    assert latest.title == "Updated title only"
    assert latest.description == "known description"
    assert latest.topic_categories == ["known/topic"]
    assert len(_observations(repository)) == 3
    with repository.db.session() as session:
        video = session.get(Video, VIDEO_ID)
        assert video is not None
        assert video.description == "known description"
        assert video.topic_categories == ["known/topic"]


def test_explicit_empty_description_is_known_empty_not_missing(repository, clock):
    clock.set(datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    seed_video(repository, description="initial")
    clock.advance(minutes=5)
    seed_video(
        repository,
        description="",
        stats=VideoStats(110, 11, 1),
    )
    rows = _metadata_rows(repository)
    assert [row.description for row in rows] == ["initial", ""]
    clock.advance(minutes=5)
    seed_video(
        repository,
        description=None,
        stats=VideoStats(120, 12, 1),
    )
    rows = _metadata_rows(repository)
    assert len(rows) == 2
    assert rows[-1].description == ""


def test_thumbnail_url_metadata_history_tracks_only_changed_variants(repository, clock):
    clock.set(datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    seed_video(repository, thumbnail_urls=sample_thumbnails(VIDEO_ID))
    initial = _observations(repository)
    assert len(initial) == 3

    # Same maxres URL: no new URL observation (content changes are detected by fetch, not URL).
    clock.advance(minutes=5)
    seed_video(repository, thumbnail_urls=sample_thumbnails(VIDEO_ID))
    assert len(_observations(repository)) == 3

    # Changed maxres URL and changed high dimensions; default omitted in a partial response.
    partial = {
        "maxres": {
            "url": f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg?v=2",
            "width": 1280,
            "height": 720,
        },
        "high": {
            "url": f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg",
            "width": 640,
            "height": 360,
        },
    }
    clock.advance(minutes=5)
    seed_video(repository, thumbnail_urls=partial)
    observations = _observations(repository)
    by_variant: dict[str, list[VideoThumbnailObservation]] = {}
    for item in observations:
        by_variant.setdefault(item.variant, []).append(item)
    assert len(by_variant["default"]) == 1  # untouched by omission
    assert len(by_variant["high"]) == 2
    assert by_variant["high"][0].width == 480
    assert by_variant["high"][1].width == 640
    assert by_variant["high"][0].source_url == f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg"
    assert by_variant["high"][1].source_url == f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg"
    assert len(by_variant["maxres"]) == 2
    assert by_variant["maxres"][0].source_url != by_variant["maxres"][1].source_url
    assert by_variant["maxres"][1].source_url.endswith("?v=2")


def test_collector_persists_thumbnail_metadata_and_description_without_extra_api_calls(
    repository, clock
):
    seed_collector_query(repository)
    video = collector_video_payload(
        VIDEO_ID,
        "channel00001",
        title="Collected title",
        description="Collected description",
        topic_categories=("https://en.wikipedia.org/wiki/Education",),
        thumbnails=sample_thumbnails(VIDEO_ID),
    )
    fake = fake_collector(video)
    result = Collector(fake, repository, make_settings()).discover()
    assert result["status"] == "completed"
    assert result["videos_list_calls"] == 1
    assert result["channels_list_calls"] == 1
    assert fake.video_calls == [[VIDEO_ID]]
    assert fake.api_calls == ["search.list", "videos.list", "channels.list"]

    rows = _metadata_rows(repository)
    assert len(rows) == 1
    assert rows[0].description == "Collected description"
    assert rows[0].topic_categories == ["https://en.wikipedia.org/wiki/Education"]
    observations = _observations(repository)
    assert len(observations) == 3
    assert all(item.status == "url_observed" and item.asset_sha256 is None for item in observations)
    # URL metadata observation did not download or store any image.
    with repository.db.session() as session:
        assert session.query(ThumbnailAsset).count() == 0
