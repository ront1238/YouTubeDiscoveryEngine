from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import inspect, text

from discovery.ai.backup import (
    STAGE8_TABLES,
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

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
AI_TABLES = (
    "ai_runs",
    "ai_analyses",
    "ai_concepts",
    "ai_analysis_concepts",
    "ai_llm_calls",
)
MONITOR_TABLES = (
    "monitor_state",
    "monitor_cycles",
    "monitor_alerts",
    "monitor_alert_state",
    "telegram_updates",
)


def _stage15_schema(db: Database) -> dict[str, object]:
    inspector = inspect(db.engine)
    tables = sorted(
        name
        for name in inspector.get_table_names()
        if name != "alembic_version"
        and name not in AI_TABLES
        and name not in MONITOR_TABLES
        and name not in STAGE8_TABLES
        and not name.startswith("sqlite_")
    )
    schema: dict[str, object] = {}
    for table in tables:
        columns = [
            (
                column["name"],
                str(column["type"]),
                bool(column["nullable"]),
                str(column.get("default")),
            )
            for column in inspector.get_columns(table)
            if not (
                table == "video_metadata_snapshots"
                and column["name"] in {"description", "topic_categories"}
            )
        ]
        indexes = sorted(
            (
                index["name"],
                tuple(index["column_names"]),
                bool(index.get("unique")),
            )
            for index in inspector.get_indexes(table)
        )
        uniques = sorted(
            (constraint["name"], tuple(constraint["column_names"]))
            for constraint in inspector.get_unique_constraints(table)
        )
        schema[table] = (columns, indexes, uniques)
    return schema


def _stage15_counts(db: Database) -> dict[str, int]:
    tables = sorted(_stage15_schema(db))
    with db.engine.connect() as connection:
        return {
            table: int(
                connection.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
            )
            for table in tables
        }


def test_migration_0009_upgrade_downgrade_reupgrade_and_backup(tmp_path):
    path = tmp_path / "stage6_migration.db"
    url = sqlite_url(path)
    upgrade_database(url, "0008")
    clock = MutableClock(AS_OF)
    backup_path = tmp_path / "backups" / "stage6_backup.sqlite"

    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0008"
        schema_before = _stage15_schema(db)
        assert all(table not in schema_before for table in AI_TABLES)

        # Seed Stage 1-5 data with raw SQL: the current ORM Repository expects
        # the Stage 8.1 schema and must not run before migration 0012.
        import sqlite3

        seed_connection = sqlite3.connect(path)
        try:
            seed_connection.execute(
                "INSERT INTO channels(channel_id,title,created_at,updated_at,tracked) "
                "VALUES (?,?,?,?,1)",
                ("legacy_channel", "Legacy Channel", "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000"),
            )
            seed_connection.execute(
                "INSERT INTO videos(video_id,channel_id,channel_title,title,description,published_at,"
                "video_url,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "legacy_video", "legacy_channel", "Legacy Channel", "Legacy video", "Legacy description",
                    "2025-12-31 12:00:00.000000", "https://www.youtube.com/watch?v=legacy_video",
                    "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000",
                ),
            )
            seed_connection.execute(
                "INSERT INTO collection_runs(id,command,started_at,finished_at,status) "
                "VALUES (1,'seed_stage1_5','2026-01-01 10:00:00.000000','2026-01-01 10:01:00.000000','completed')"
            )
            seed_connection.execute(
                "INSERT INTO video_snapshots(video_id,run_id,captured_at,view_count,like_count,comment_count) "
                "VALUES ('legacy_video',1,'2026-01-01 10:00:00.000000',1000,10,2)"
            )
            seed_connection.commit()
        finally:
            seed_connection.close()
        counts_before = _stage15_counts(db)
        assert counts_before["videos"] == 1
        assert counts_before["channels"] == 1
        assert counts_before["video_snapshots"] == 1
        assert counts_before["search_queries"] == 12
        with db.session() as session:
            video_title = session.execute(
                text("SELECT title FROM videos WHERE video_id='legacy_video'")
            ).scalar_one()
            assert video_title == "Legacy video"
    finally:
        db.dispose()

    # Upgrade 0008 -> 0009: only Stage 6 tables are added.
    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0012"
        assert _stage15_schema(db) == schema_before
        assert _stage15_counts(db) == counts_before
        inspector = inspect(db.engine)
        tables = set(inspector.get_table_names())
        assert set(AI_TABLES) <= tables
        with db.engine.connect() as connection:
            for table in AI_TABLES:
                assert connection.execute(
                    text(f"SELECT COUNT(*) FROM {table}")
                ).scalar_one() == 0
        with db.session() as session:
            assert session.execute(
                text("SELECT title FROM videos WHERE video_id='legacy_video'")
            ).scalar_one() == "Legacy video"

        # Seed Stage 6 data and create a verified backup before downgrade.
        repository = Repository(db, clock=clock)
        ai_run_id = repository.create_ai_run(
            run_key="migration-run-key",
            calculated_at=AS_OF,
            as_of=AS_OF,
            analysis_type="trend_explanation",
            target_type="trend",
            target_id="1",
            target_key="trend-key",
            algorithm_version="stage6-analyst-v1",
            schema_version="stage6-analyst-v1",
            evidence_fingerprint="f" * 64,
            estimated_cost=Decimal("1.234567"),
            cost_currency="USD",
        )
        analysis_id = repository.create_ai_analysis(
            ai_run_id=ai_run_id, summary="Stage 6 analysis", result={"claims": []}
        )
        concept_id = repository.create_ai_concept(
            concept_key="stage6-concept",
            concept_language="ru",
            name="Концепция Stage 6",
            format_description="format",
            core_mechanic="mechanic",
            priority_analysis_id=analysis_id,
        )
        assert repository.link_analysis_concept(
            analysis_id=analysis_id, concept_id=concept_id
        ) is True
        call_id = repository.create_ai_llm_call(
            ai_run_id=ai_run_id,
            ai_analysis_id=analysis_id,
            budget_day="2026-01-01",
            provider="openai_compatible",
            model="test-model",
            request_hash="q" * 64,
            reserved_at=AS_OF,
            expires_at=AS_OF + timedelta(minutes=2),
            reserved_input_tokens=10,
            reserved_output_tokens=20,
            reserved_cost=Decimal("0.010000"),
        )
        assert call_id > 0
        backup = create_stage6_backup(db, backup_path, clock=clock)
        assert backup["integrity_check"] == "ok"
        assert backup["schema_version"] == "0012"
        assert backup["table_counts"] == {
            "ai_runs": 1,
            "ai_analyses": 1,
            "ai_concepts": 1,
            "ai_analysis_concepts": 1,
            "ai_llm_calls": 1,
        }
        verified = verify_stage6_backup(backup_path)
        assert verified["table_counts"] == backup["table_counts"]
        assert verified["schema_version"] == "0012"
    finally:
        db.dispose()

    # Downgrade 0009 -> 0008 removes only Stage 6 tables/data.
    downgrade_database(url, "0008")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0008"
        assert _stage15_schema(db) == schema_before
        assert _stage15_counts(db) == counts_before
        tables = set(inspect(db.engine).get_table_names())
        assert not any(table in tables for table in AI_TABLES)
        with db.session() as session:
            assert session.execute(
                text("SELECT title FROM videos WHERE video_id='legacy_video'")
            ).scalar_one() == "Legacy video"
    finally:
        db.dispose()

    # The pre-downgrade backup still contains Stage 6 rows.
    assert verify_stage6_backup(backup_path)["table_counts"]["ai_runs"] == 1

    # Repeated upgrade after downgrade recreates empty Stage 6 tables and keeps Stage 1-5.
    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0012"
        assert _stage15_schema(db) == schema_before
        assert _stage15_counts(db) == counts_before
        tables = set(inspect(db.engine).get_table_names())
        assert set(AI_TABLES) <= tables
        with db.engine.connect() as connection:
            for table in AI_TABLES:
                assert connection.execute(
                    text(f"SELECT COUNT(*) FROM {table}")
                ).scalar_one() == 0
    finally:
        db.dispose()
