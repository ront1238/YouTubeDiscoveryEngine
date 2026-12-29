from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from sqlalchemy import inspect, select, text

from discovery.ai.backup import (
    STAGE6_SCHEMA_VERSIONS,
    STAGE81_TABLES,
    STAGE8_TABLES,
    create_database_backup,
    verify_stage6_backup,
)
from discovery.database import (
    AnalysisJob,
    Database,
    Repository,
    ThumbnailAsset,
    Video,
    VideoData,
    VideoFeatureRecord,
    VideoMetadataSnapshot,
    VideoStats,
    VideoThumbnailObservation,
)
from discovery.database.migrations import (
    downgrade_database,
    get_head_revision,
    get_schema_version,
    upgrade_database,
)
from discovery.patterns.features import FeatureStore
from discovery.patterns.jobs import AnalysisJobStore
from discovery.vision.thumbnails import ThumbnailFetcher, ThumbnailStore
from tests.conftest import MutableClock, sqlite_url
from tests.stage81_helpers import FakeResponse, FakeSession, make_jpeg, stage8_config

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
VIDEO_ID = "legacy00001"


def _seed_0011_database(path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO channels(channel_id,title,created_at,updated_at,tracked) VALUES (?,?,?,?,1)",
            ("legacy_channel", "Legacy Channel", "2026-01-01 09:00:00.000000", "2026-01-01 09:00:00.000000"),
        )
        connection.execute(
            "INSERT INTO videos(video_id,channel_id,channel_title,title,description,published_at,"
            "video_url,created_at,updated_at,tags,topic_categories,format,format_is_estimate) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                VIDEO_ID,
                "legacy_channel",
                "Legacy Channel",
                "Legacy title",
                "Legacy current description",
                "2025-12-31 10:00:00.000000",
                f"https://www.youtube.com/watch?v={VIDEO_ID}",
                "2026-01-01 09:00:00.000000",
                "2026-01-01 09:00:00.000000",
                '["old-tag"]',
                '["https://en.wikipedia.org/wiki/Technology"]',
                "long_form",
            ),
        )
        connection.execute(
            "INSERT INTO collection_runs(id,command,started_at,finished_at,status) "
            "VALUES (7,'discover','2026-01-01 09:00:00.000000','2026-01-01 09:01:00.000000','completed')"
        )
        connection.execute(
            "INSERT INTO video_metadata_snapshots(video_id,run_id,captured_at,format,format_is_estimate,"
            "default_language,default_audio_language,category_id,duration_seconds,title,tags,channel_id) "
            "VALUES (?,?,?,?,1,?,?,?,?,?,?,?)",
            (
                VIDEO_ID,
                7,
                "2026-01-01 09:00:00.000000",
                "long_form",
                "en",
                "en-US",
                "27",
                600,
                "Legacy title",
                '["old-tag"]',
                "legacy_channel",
            ),
        )
        connection.execute(
            "INSERT INTO video_snapshots(video_id,run_id,captured_at,view_count,like_count,comment_count) "
            "VALUES (?,7,?,1000,10,2)",
            (VIDEO_ID, "2026-01-01 09:00:00.000000"),
        )
        connection.execute(
            "INSERT INTO monitor_state(id,monitoring_active,cycles_total,cycles_failed,consecutive_failures,"
            "alerts_sent_total,alerts_failed_total,updated_at) "
            "VALUES (1,0,3,0,0,0,0,'2026-01-01 09:00:00.000000')"
        )
        connection.commit()
    finally:
        connection.close()


def test_migration_0012_upgrade_preserves_0011_data_and_old_metadata_is_null_not_fabricated(
    tmp_path,
):
    path = tmp_path / "migration_0011_to_0012.db"
    url = sqlite_url(path)
    upgrade_database(url, "0011")
    _seed_0011_database(path)
    backup_path = tmp_path / "backups" / "pre_0012.sqlite"

    with Database(url) as db:
        assert get_schema_version(db.engine) == "0011"
        tables_before = set(inspect(db.engine).get_table_names())
        assert not any(table in tables_before for table in STAGE81_TABLES)
        columns_before = {col["name"] for col in inspect(db.engine).get_columns("video_metadata_snapshots")}
        assert "description" not in columns_before and "topic_categories" not in columns_before
        backup = create_database_backup(db, backup_path)
        assert backup["schema_version"] == "0011"
        assert verify_stage6_backup(backup_path)["schema_version"] == "0011"

    upgrade_database(url, "0012")
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0012"
        inspector = inspect(db.engine)
        tables = set(inspector.get_table_names())
        assert set(STAGE81_TABLES) <= tables
        metadata_columns = {col["name"]: col for col in inspector.get_columns("video_metadata_snapshots")}
        assert "description" in metadata_columns and metadata_columns["description"]["nullable"] is True
        assert "topic_categories" in metadata_columns and metadata_columns["topic_categories"]["nullable"] is True

        with db.session() as session:
            video_row = session.execute(
                text(
                    "SELECT title, description, topic_categories, format FROM videos WHERE video_id=:vid"
                ),
                {"vid": VIDEO_ID},
            ).mappings().one()
            assert video_row["title"] == "Legacy title"
            assert video_row["description"] == "Legacy current description"
            assert video_row["topic_categories"] == '["https://en.wikipedia.org/wiki/Technology"]'
            assert video_row["format"] == "long_form"

            snapshot = session.scalars(select(VideoMetadataSnapshot)).one()
            # Old snapshot keeps every old value; newly added fields are unknown.
            assert snapshot.id == 1
            assert snapshot.title == "Legacy title"
            assert snapshot.tags == ["old-tag"]
            assert snapshot.default_language == "en"
            assert snapshot.category_id == "27"
            assert snapshot.duration_seconds == 600
            assert snapshot.run_id == 7
            assert snapshot.captured_at.replace(tzinfo=UTC) == T0.replace(hour=9)
            assert snapshot.description is None
            assert snapshot.topic_categories is None
            assert session.execute(text("SELECT COUNT(*) FROM video_snapshots")).scalar_one() == 1
            assert session.execute(text("SELECT cycles_total FROM monitor_state WHERE id=1")).scalar_one() == 3
            for table in STAGE81_TABLES:
                assert session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one() == 0
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []

        # Old 0011 backups remain verifiable after code/schema moved to 0012.
        assert verify_stage6_backup(backup_path)["schema_version"] == "0011"
        head_backup = tmp_path / "backups" / "head_0012.sqlite"
        created = create_database_backup(db, head_backup)
        assert created["schema_version"] == "0012"
        assert verify_stage6_backup(head_backup)["schema_version"] == "0012"
        assert set(STAGE6_SCHEMA_VERSIONS) >= {"0009", "0010", "0011", "0012", "0013"}


def test_migration_0012_to_head_downgrade_reupgrade_preserves_stage17_data(
    tmp_path, clock
):
    path = tmp_path / "migration_roundtrip.db"
    url = sqlite_url(path)
    upgrade_database(url, "0011")
    _seed_0011_database(path)
    upgrade_database(url, "head")

    clock.set(T0)
    with Database(url) as db:
        repository = Repository(db, clock=clock)
        # Seed real post-0012 Stage 8 rows to prove downgrade works with non-empty tables.
        body = make_jpeg(320, 180)
        url_image = f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg"
        config = stage8_config(tmp_path)
        session = FakeSession(
            {url_image: FakeResponse(200, body, {"Content-Type": "image/jpeg"})}
        )
        thumbnails = ThumbnailStore(
            db, config, fetcher=ThumbnailFetcher(config, session=session), clock=clock
        )
        observed = thumbnails.observe(VIDEO_ID, url_image)
        asset_sha = observed["asset_sha256"]
        assert asset_sha is not None
        features = FeatureStore(db, clock=clock)
        features.save_feature(
            video_id=VIDEO_ID,
            feature_type="perceptual_hash",
            feature_version="phash-v1",
            algorithm_version="dhash-1",
            source_kind="thumbnail_asset",
            source_hash=asset_sha,
            thumbnail_asset_sha256=asset_sha,
            thumbnail_observation_id=int(observed["id"]),
            result={"hash": "abc"},
        )
        jobs = AnalysisJobStore(db, clock=clock)
        jobs.enqueue(job_type="ocr", dedupe_key="roundtrip-job", payload={"video_id": VIDEO_ID})
        run_id = repository.start_run("stage81_metadata")
        repository.upsert_video(
            VideoData(
                video_id=VIDEO_ID,
                channel_id="legacy_channel",
                title="Legacy title",
                description="New post-0012 description",
                topic_categories=("new/topic",),
                stats=VideoStats(2000, 20, 3),
            ),
            run_id=run_id,
        )
        repository.finish_run(run_id)
        with db.session() as session:
            rows = session.scalars(
                select(VideoMetadataSnapshot)
                .where(VideoMetadataSnapshot.video_id == VIDEO_ID)
                .order_by(VideoMetadataSnapshot.id)
            ).all()
            assert [row.description for row in rows] == [None, "New post-0012 description"]
            assert session.scalars(select(ThumbnailAsset)).one().sha256 == asset_sha
            assert session.scalars(select(VideoThumbnailObservation)).one().asset_sha256 == asset_sha
            assert session.scalars(select(VideoFeatureRecord)).one().source_hash == asset_sha
            assert session.scalars(select(AnalysisJob)).one().status == "pending"

    downgrade_database(url, "0011")
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0011"
        inspector = inspect(db.engine)
        tables = set(inspector.get_table_names())
        assert not any(table in tables for table in STAGE8_TABLES)
        metadata_columns = {col["name"] for col in inspector.get_columns("video_metadata_snapshots")}
        assert "description" not in metadata_columns and "topic_categories" not in metadata_columns
        with db.session() as session:
            # Raw columns are used because the ORM model now includes 0012
            # fields that intentionally no longer exist after downgrade.
            raw_rows = session.execute(
                text(
                    "SELECT id, title, tags, format, run_id FROM video_metadata_snapshots "
                    "WHERE video_id=:vid ORDER BY id"
                ),
                {"vid": VIDEO_ID},
            ).mappings().all()
            assert len(raw_rows) == 2
            assert [row["title"] for row in raw_rows] == ["Legacy title", "Legacy title"]
            assert [row["format"] for row in raw_rows] == ["long_form", "long_form"]
            assert [row["id"] for row in raw_rows] == [1, 2]
            assert session.execute(text("SELECT COUNT(*) FROM video_snapshots")).scalar_one() == 2
            assert session.execute(text("SELECT title FROM videos WHERE video_id=:vid"), {"vid": VIDEO_ID}).scalar_one() == "Legacy title"
            assert session.execute(text("SELECT COUNT(*) FROM monitor_state")).scalar_one() == 1
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []

    # Downgrade again is idempotent at revision level (no-op).
    downgrade_database(url, "0011")
    upgrade_database(url, "head")
    with Database(url) as db:
        assert get_schema_version(db.engine) == get_head_revision() == "0015"
        tables = set(inspect(db.engine).get_table_names())
        assert set(STAGE8_TABLES) <= tables
        with db.session() as session:
            rows = session.scalars(
                select(VideoMetadataSnapshot)
                .where(VideoMetadataSnapshot.video_id == VIDEO_ID)
                .order_by(VideoMetadataSnapshot.id)
            ).all()
            assert len(rows) == 2
            assert [row.description for row in rows] == [None, None]
            assert [row.topic_categories for row in rows] == [None, None]
            for model in (
                ThumbnailAsset,
                VideoThumbnailObservation,
                VideoFeatureRecord,
                AnalysisJob,
            ):
                assert session.scalars(select(model)).all() == []
            assert session.execute(text("SELECT COUNT(*) FROM video_snapshots WHERE video_id=:vid"), {"vid": VIDEO_ID}).scalar_one() == 2
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []


def test_head_revision_is_0014(tmp_path):
    assert get_head_revision() == "0015"
    url = sqlite_url(tmp_path / "clean_0014.db")
    upgrade_database(url)
    upgrade_database(url)
    with Database(url) as db:
        assert get_schema_version(db.engine) == get_head_revision() == "0015"
        names = set(inspect(db.engine).get_table_names())
        assert set(STAGE8_TABLES) <= names
