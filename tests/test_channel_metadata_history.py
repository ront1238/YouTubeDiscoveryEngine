from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from discovery.database import (
    Channel,
    ChannelData,
    ChannelMetadataSnapshot,
    ChannelStats,
    VideoData,
    VideoStats,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
PUBLISHED = datetime(2024, 5, 1, 0, 0, 0, tzinfo=UTC)


def test_repository_records_channel_metadata_versions_only_on_effective_change(
    repository, clock
):
    clock.set(T0)
    run_id = repository.start_run("channels")
    repository.upsert_channel(
        ChannelData(
            "c1",
            title="Channel One",
            published_at=PUBLISHED,
            country="US",
            stats=ChannelStats(1000, 50_000, 20),
        ),
        run_id=run_id,
    )
    with repository.db.session() as session:
        snapshots = list(
            session.scalars(
                select(ChannelMetadataSnapshot)
                .where(ChannelMetadataSnapshot.channel_id == "c1")
                .order_by(ChannelMetadataSnapshot.id)
            ).all()
        )
    assert len(snapshots) == 1
    first = snapshots[0]
    assert first.captured_at == T0
    assert first.title == "Channel One"
    assert first.published_at == PUBLISHED
    assert first.country == "US"
    assert first.run_id == run_id
    first_id = int(first.id)

    # Same effective metadata (even later with stats only) creates no new version.
    clock.advance(hours=2)
    run_id2 = repository.start_run("channels")
    repository.upsert_channel(
        ChannelData(
            "c1",
            title="Channel One",
            published_at=PUBLISHED,
            country="US",
            stats=ChannelStats(1200, 60_000, 21),
        ),
        run_id=run_id2,
    )
    with repository.db.session() as session:
        snapshots = list(
            session.scalars(
                select(ChannelMetadataSnapshot)
                .where(ChannelMetadataSnapshot.channel_id == "c1")
                .order_by(ChannelMetadataSnapshot.id)
            ).all()
        )
    assert len(snapshots) == 1
    assert int(snapshots[0].id) == first_id

    # Later metadata change appends a new version; the old version is immutable.
    clock.advance(days=1)
    changed_published = PUBLISHED + timedelta(days=30)
    run_id3 = repository.start_run("channels")
    repository.upsert_channel(
        ChannelData(
            "c1",
            title="Channel One Renamed",
            published_at=changed_published,
            country="GB",
            stats=None,
        ),
        run_id=run_id3,
    )
    with repository.db.session() as session:
        snapshots = list(
            session.scalars(
                select(ChannelMetadataSnapshot)
                .where(ChannelMetadataSnapshot.channel_id == "c1")
                .order_by(ChannelMetadataSnapshot.id)
            ).all()
        )
        assert len(snapshots) == 2
        assert int(snapshots[0].id) == first_id
        assert snapshots[0].title == "Channel One"
        assert snapshots[0].published_at == PUBLISHED
        assert snapshots[0].country == "US"
        assert snapshots[0].run_id == run_id
        assert snapshots[1].title == "Channel One Renamed"
        assert snapshots[1].published_at == changed_published
        assert snapshots[1].country == "GB"
        assert snapshots[1].run_id == run_id3
        # Current channel row reflects the latest metadata.
        channel = session.get(Channel, "c1")
        assert channel is not None
        assert channel.title == "Channel One Renamed"
        assert channel.published_at == changed_published
        assert channel.country == "GB"

    # Partial updates with None do not erase known metadata or create versions.
    clock.advance(hours=1)
    run_id4 = repository.start_run("channels")
    repository.upsert_channel(
        ChannelData("c1", title=None, published_at=None, country=None, stats=ChannelStats(1300, 70_000, 22)),
        run_id=run_id4,
    )
    with repository.db.session() as session:
        assert session.query(ChannelMetadataSnapshot).filter_by(channel_id="c1").count() == 2
        channel = session.get(Channel, "c1")
        assert channel.title == "Channel One Renamed"
        assert channel.published_at == changed_published


def test_channel_created_via_video_gets_metadata_version_without_fabricated_creation_date(
    repository, clock
):
    clock.set(T0)
    run_id = repository.start_run("discover")
    repository.upsert_video(
        VideoData(
            "v1",
            channel_id="c_auto",
            channel_title="Auto Channel",
            title="Video title",
            published_at=T0 - timedelta(days=1),
            stats=VideoStats(100, 10, 1),
        ),
        run_id=run_id,
    )
    with repository.db.session() as session:
        auto_snapshots = list(
            session.scalars(
                select(ChannelMetadataSnapshot).where(
                    ChannelMetadataSnapshot.channel_id == "c_auto"
                )
            ).all()
        )
    assert len(auto_snapshots) == 1
    assert auto_snapshots[0].title == "Auto Channel"
    assert auto_snapshots[0].published_at is None  # not invented from video date
    assert auto_snapshots[0].country is None
    assert auto_snapshots[0].captured_at == T0
    assert auto_snapshots[0].run_id == run_id

    # A later channel refresh fills the real channel creation date as a new version.
    clock.advance(hours=1)
    run_id2 = repository.start_run("channels")
    repository.upsert_channel(
        ChannelData(
            "c_auto",
            title="Auto Channel",
            published_at=PUBLISHED,
            country="DE",
            stats=ChannelStats(500, 20_000, 10),
        ),
        run_id=run_id2,
    )
    with repository.db.session() as session:
        snapshots = list(
            session.scalars(
                select(ChannelMetadataSnapshot)
                .where(ChannelMetadataSnapshot.channel_id == "c_auto")
                .order_by(ChannelMetadataSnapshot.id)
            ).all()
        )
    assert len(snapshots) == 2
    assert snapshots[0].published_at is None
    assert snapshots[1].published_at == PUBLISHED
    assert snapshots[1].country == "DE"
    assert snapshots[1].captured_at == T0 + timedelta(hours=1)


def test_channel_metadata_snapshots_are_removed_with_channel(repository, clock):
    clock.set(T0)
    run_id = repository.start_run("channels")
    repository.upsert_channel(
        ChannelData("c_del", title="To delete", published_at=PUBLISHED),
        run_id=run_id,
    )
    with repository.db.session() as session:
        assert session.query(ChannelMetadataSnapshot).filter_by(channel_id="c_del").count() == 1
        channel = session.get(Channel, "c_del")
        session.delete(channel)
    with repository.db.session() as session:
        assert session.query(ChannelMetadataSnapshot).filter_by(channel_id="c_del").count() == 0