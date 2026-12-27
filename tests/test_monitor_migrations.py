from __future__ import annotations

from datetime import timedelta

from sqlalchemy import inspect, text

from discovery.ai.backup import (
    STAGE6_TABLES,
    STAGE7_TABLES,
    create_stage6_backup,
    verify_stage6_backup,
)
from discovery.database import Database, Repository, VideoData, VideoStats
from discovery.database.migrations import (
    downgrade_database,
    get_schema_version,
    upgrade_database,
)
from tests.conftest import MutableClock, sqlite_url

AS_OF = __import__("datetime").datetime(
    2026, 1, 1, 12, 0, 0, tzinfo=__import__("datetime").timezone.utc
)


def test_migration_0011_creates_monitoring_tables_and_preserves_existing_data(tmp_path):
    path = tmp_path / "monitor_migration.db"
    url = sqlite_url(path)
    upgrade_database(url, "0010")
    clock = MutableClock(AS_OF)
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0010"
        tables_before = set(inspect(db.engine).get_table_names())
        assert not any(name in tables_before for name in STAGE7_TABLES)
        # Raw SQL seed: current ORM Repository targets Stage 8.1 schema (0012),
        # while this test intentionally starts from pre-monitoring 0010 schema.
        import sqlite3

        seed_connection = sqlite3.connect(path)
        try:
            seed_connection.execute(
                "INSERT INTO channels(channel_id,title,created_at,updated_at,tracked) "
                "VALUES (?,?,?,?,1)",
                ("keep_channel", "Keep Channel", "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000"),
            )
            seed_connection.execute(
                "INSERT INTO videos(video_id,channel_id,channel_title,title,description,published_at,"
                "video_url,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "keep_video", "keep_channel", "Keep Channel", "Keep Video", "Keep description",
                    "2025-12-31 12:00:00.000000", "https://www.youtube.com/watch?v=keep_video",
                    "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000",
                ),
            )
            seed_connection.execute(
                "INSERT INTO collection_runs(id,command,started_at,finished_at,status) "
                "VALUES (1,'seed_stage1_10','2026-01-01 10:00:00.000000','2026-01-01 10:01:00.000000','completed')"
            )
            seed_connection.execute(
                "INSERT INTO video_snapshots(video_id,run_id,captured_at,view_count,like_count,comment_count) "
                "VALUES ('keep_video',1,'2026-01-01 10:00:00.000000',100,5,1)"
            )
            seed_connection.commit()
        finally:
            seed_connection.close()

    upgrade_database(url, "head")
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0012"
        inspector = inspect(db.engine)
        tables = set(inspector.get_table_names())
        assert set(STAGE7_TABLES) <= tables
        for table in STAGE7_TABLES:
            with db.engine.connect() as connection:
                assert connection.execute(
                    text(f"SELECT COUNT(*) FROM {table}")
                ).scalar_one() == 0
        with db.session() as session:
            assert session.execute(
                text("SELECT title FROM videos WHERE video_id='keep_video'")
            ).scalar_one() == "Keep Video"
            assert session.execute(
                text("SELECT COUNT(*) FROM video_snapshots WHERE video_id='keep_video'")
            ).scalar_one() == 1

        backup_path = tmp_path / "monitor_stage6_backup.sqlite"
        backup = create_stage6_backup(db, backup_path, clock=clock)
        assert backup["schema_version"] == "0012"
        assert set(backup["table_counts"]) == set(STAGE6_TABLES)
        assert verify_stage6_backup(backup_path)["schema_version"] == "0012"

    downgrade_database(url, "0010")
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0010"
        tables = set(inspect(db.engine).get_table_names())
        assert not any(name in tables for name in STAGE7_TABLES)
        with db.session() as session:
            assert session.execute(
                text("SELECT title FROM videos WHERE video_id='keep_video'")
            ).scalar_one() == "Keep Video"

    upgrade_database(url, "head")
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0012"
        assert set(STAGE7_TABLES) <= set(inspect(db.engine).get_table_names())


def test_legacy_0010_backup_still_verified_but_0011_requires_monitor_tables(tmp_path):
    legacy = tmp_path / "legacy_0010.db"
    upgrade_database(sqlite_url(legacy), "0010")
    assert verify_stage6_backup(legacy)["schema_version"] == "0010"

    head_path = tmp_path / "head_0011.db"
    upgrade_database(sqlite_url(head_path), "head")
    assert verify_stage6_backup(head_path)["schema_version"] == "0012"
    # Removing a Stage 7 table breaks full-schema verification at 0011.
    import sqlite3

    connection = sqlite3.connect(head_path)
    try:
        connection.execute("DROP TABLE telegram_updates")
        connection.commit()
    finally:
        connection.close()
    try:
        verify_stage6_backup(head_path)
    except ValueError as exc:
        assert "telegram_updates" in str(exc) or "missing expected tables" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("0011 backup without monitor tables must be rejected")
