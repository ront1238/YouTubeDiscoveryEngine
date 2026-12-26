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
        repo = Repository(db, clock=clock)
        run_id = repo.start_run("seed_stage1_10")
        repo.upsert_video(
            VideoData(
                "keep_video",
                channel_id="keep_channel",
                channel_title="Keep Channel",
                title="Keep Video",
                published_at=AS_OF - timedelta(days=1),
                stats=VideoStats(100, 5, 1),
            ),
            run_id=run_id,
        )
        repo.finish_run(run_id)

    upgrade_database(url, "head")
    with Database(url) as db:
        assert get_schema_version(db.engine) == "0011"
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
        assert backup["schema_version"] == "0011"
        assert set(backup["table_counts"]) == set(STAGE6_TABLES)
        assert verify_stage6_backup(backup_path)["schema_version"] == "0011"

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
        assert get_schema_version(db.engine) == "0011"
        assert set(STAGE7_TABLES) <= set(inspect(db.engine).get_table_names())


def test_legacy_0010_backup_still_verified_but_0011_requires_monitor_tables(tmp_path):
    legacy = tmp_path / "legacy_0010.db"
    upgrade_database(sqlite_url(legacy), "0010")
    assert verify_stage6_backup(legacy)["schema_version"] == "0010"

    head_path = tmp_path / "head_0011.db"
    upgrade_database(sqlite_url(head_path), "head")
    assert verify_stage6_backup(head_path)["schema_version"] == "0011"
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
