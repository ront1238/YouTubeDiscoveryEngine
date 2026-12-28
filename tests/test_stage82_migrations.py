from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from sqlalchemy import inspect, select, text

from discovery.ai.backup import (
    STAGE6_SCHEMA_VERSIONS,
    STAGE81_TABLES,
    STAGE82_TABLES,
    STAGE8_TABLES,
    create_database_backup,
    verify_stage6_backup,
)
from discovery.database import (
    AnalysisJob,
    Database,
    Repository,
    ThumbnailAsset,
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
from discovery.patterns.budget import BudgetGuard
from discovery.patterns.features import FeatureStore
from discovery.patterns.jobs import AnalysisJobStore
from discovery.vision.thumbnails import ThumbnailFetcher, ThumbnailStore
from tests.conftest import MutableClock, sqlite_url
from tests.stage81_helpers import FakeResponse, FakeSession, make_jpeg, stage8_config

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
VIDEO_ID = "mig00000001"


def _seed_0011_database(path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO channels(channel_id,title,created_at,updated_at,tracked) "
            "VALUES (?,?,?,?,1)",
            (
                "legacy_channel",
                "Legacy Channel",
                "2026-01-01 09:00:00.000000",
                "2026-01-01 09:00:00.000000",
            ),
        )
        connection.execute(
            "INSERT INTO videos(video_id,channel_id,channel_title,title,description,"
            "published_at,video_url,created_at,updated_at,tags,topic_categories,"
            "format,format_is_estimate) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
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
            "VALUES (7,'discover','2026-01-01 09:00:00.000000',"
            "'2026-01-01 09:01:00.000000','completed')"
        )
        connection.execute(
            "INSERT INTO video_metadata_snapshots(video_id,run_id,captured_at,format,"
            "format_is_estimate,default_language,default_audio_language,category_id,"
            "duration_seconds,title,tags,channel_id) "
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
            "INSERT INTO video_snapshots(video_id,run_id,captured_at,view_count,"
            "like_count,comment_count) VALUES (?,7,?,1000,10,2)",
            (VIDEO_ID, "2026-01-01 09:00:00.000000"),
        )
        connection.execute(
            "INSERT INTO monitor_state(id,monitoring_active,cycles_total,cycles_failed,"
            "consecutive_failures,alerts_sent_total,alerts_failed_total,updated_at) "
            "VALUES (1,0,3,0,0,0,0,'2026-01-01 09:00:00.000000')"
        )
        connection.commit()
    finally:
        connection.close()


def _seed_stage81_data(db: Database, path, clock: MutableClock) -> dict:
    repository = Repository(db, clock=clock)
    run_id = repository.start_run("stage81_seed")
    repository.upsert_video(
        VideoData(
            video_id=VIDEO_ID,
            channel_id="legacy_channel",
            title="Legacy title",
            description="Stage 8.1 description",
            topic_categories=("topic-a",),
            stats=VideoStats(2000, 20, 3),
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)
    url_image = f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg"
    body = make_jpeg(320, 180)
    config = stage8_config(path)
    session = FakeSession(
        {url_image: FakeResponse(200, body, {"Content-Type": "image/jpeg"})}
    )
    observed = ThumbnailStore(
        db,
        config,
        fetcher=ThumbnailFetcher(config, session=session),
        clock=clock,
    ).observe(VIDEO_ID, url_image)
    asset_sha = str(observed["asset_sha256"])
    feature = FeatureStore(db, clock=clock).save_feature(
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
    job = AnalysisJobStore(db, clock=clock).enqueue(
        job_type="stage81_job", dedupe_key="stage81-job", payload={"video_id": VIDEO_ID}
    )["job"]
    return {
        "observed": observed,
        "asset_sha": asset_sha,
        "feature_id": int(feature["id"]),
        "job_id": int(job["id"]),
    }


def test_migration_0013_upgrade_preserves_0012_data_downgrade_and_reupgrade(tmp_path, clock):
    path = tmp_path / "migration_0012_to_0013.db"
    url = sqlite_url(path)
    upgrade_database(url, "0011")
    _seed_0011_database(path)
    upgrade_database(url, "0012")
    clock.set(T0)
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0012"
        tables = set(inspect(db.engine).get_table_names())
        assert set(STAGE81_TABLES) <= tables
        assert not any(name in tables for name in STAGE82_TABLES)
        seeded = _seed_stage81_data(db, tmp_path, clock)
        backup_0012 = create_database_backup(db, tmp_path / "backups" / "pre_0013.sqlite")
        assert backup_0012["schema_version"] == "0012"
        assert verify_stage6_backup(tmp_path / "backups" / "pre_0013.sqlite")[
            "schema_version"
        ] == "0012"

    upgrade_database(url, "head")
    with Database(url) as db:
        assert get_schema_version(db.engine) == get_head_revision() == "0014"
        tables = set(inspect(db.engine).get_table_names())
        assert set(STAGE8_TABLES) <= tables
        with db.session() as session:
            # Stage 1-7 and Stage 8.1 rows survived migration 0013 untouched.
            assert session.execute(
                text("SELECT title FROM videos WHERE video_id=:vid"), {"vid": VIDEO_ID}
            ).scalar_one() == "Legacy title"
            metadata_rows = session.scalars(
                select(VideoMetadataSnapshot)
                .where(VideoMetadataSnapshot.video_id == VIDEO_ID)
                .order_by(VideoMetadataSnapshot.id)
            ).all()
            assert len(metadata_rows) == 2
            assert metadata_rows[0].description is None  # legacy pre-0012 row
            assert metadata_rows[1].description == "Stage 8.1 description"
            assert session.scalars(select(ThumbnailAsset)).one().sha256 == seeded["asset_sha"]
            assert len(session.scalars(select(VideoThumbnailObservation)).all()) == 1
            feature = session.scalars(select(VideoFeatureRecord)).one()
            assert feature.id == seeded["feature_id"]
            assert session.get(AnalysisJob, seeded["job_id"]).status == "pending"
            assert session.execute(text("SELECT COUNT(*) FROM monitor_state")).scalar_one() == 1

        guard = BudgetGuard(db, stage8_config(tmp_path), clock=clock)
        reservation = guard.reserve(
            "migration-reservation", {"tasks": 1}, lease_token="token", ttl_seconds=60
        )["reservation"]
        guard.commit("migration-reservation", lease_token="token")
        guard.consume("migration-consumed", {"image_decodes": 2})
        status = guard.status(now=clock.current)
        assert status["consumed"]["tasks"] == 1
        assert status["consumed"]["image_decodes"] == 2
        assert status["consumed"]["paid_cost_micros"] == 0
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
            assert connection.execute(text("PRAGMA integrity_check")).scalar_one() == "ok"

        backup_0014 = create_database_backup(db, tmp_path / "backups" / "head_0014.sqlite")
        assert backup_0014["schema_version"] == "0014"
        assert verify_stage6_backup(tmp_path / "backups" / "head_0014.sqlite")[
            "schema_version"
        ] == "0014"
        # 0012 backups remain verifiable with the newer ORM/metadata.
        assert verify_stage6_backup(tmp_path / "backups" / "pre_0013.sqlite")[
            "schema_version"
        ] == "0012"

    downgrade_database(url, "0012")
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0012"
        tables = set(inspect(db.engine).get_table_names())
        assert not any(name in tables for name in STAGE82_TABLES)
        assert set(STAGE81_TABLES) <= tables
        with db.session() as session:
            assert session.scalars(select(ThumbnailAsset)).one().sha256 == seeded["asset_sha"]
            assert session.scalars(select(VideoFeatureRecord)).one().id == seeded["feature_id"]
            assert session.get(AnalysisJob, seeded["job_id"]).status == "pending"
            assert len(
                session.scalars(
                    select(VideoMetadataSnapshot).where(
                        VideoMetadataSnapshot.video_id == VIDEO_ID
                    )
                ).all()
            ) == 2
            assert session.execute(text("SELECT COUNT(*) FROM monitor_state")).scalar_one() == 1
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    # The backup including budget rows is still valid after downgrade.
    assert verify_stage6_backup(tmp_path / "backups" / "head_0014.sqlite")[
        "schema_version"
    ] == "0014"

    upgrade_database(url, "head")
    with Database(url) as db:
        assert get_schema_version(db.engine) == get_head_revision() == "0014"
        tables = set(inspect(db.engine).get_table_names())
        assert set(STAGE8_TABLES) <= tables
        # Budget tables were recreated empty; Stage 8.1 data is intact.
        with db.engine.connect() as connection:
            for table in STAGE82_TABLES:
                assert connection.execute(
                    text(f"SELECT COUNT(*) FROM {table}")
                ).scalar_one() == 0
        with db.session() as session:
            assert session.scalars(select(VideoFeatureRecord)).one().id == seeded["feature_id"]
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []


def test_migration_0013_downgrade_from_fresh_head_is_clean(tmp_path):
    path = tmp_path / "fresh_0013.db"
    url = sqlite_url(path)
    upgrade_database(url)
    assert get_head_revision() == "0014"
    with Database(url) as db:
        assert get_schema_version(db.engine) == get_head_revision() == "0014"
        tables = set(inspect(db.engine).get_table_names())
        assert set(STAGE8_TABLES) <= tables
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    downgrade_database(url, "0012")
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0012"
        tables = set(inspect(db.engine).get_table_names())
        assert not any(name in tables for name in STAGE82_TABLES)
        assert set(STAGE81_TABLES) <= tables
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    upgrade_database(url, "head")
    with Database(url) as db:
        assert get_schema_version(db.engine) == get_head_revision() == "0014"
        assert set(STAGE8_TABLES) <= set(inspect(db.engine).get_table_names())
    assert {"0013", "0014"} <= STAGE6_SCHEMA_VERSIONS
