from __future__ import annotations

import sqlite3
from datetime import timedelta

import alembic.op as alembic_op
import pytest
from alembic import command
from sqlalchemy import inspect, text

from discovery.database import (
    AnalyticsRun,
    Channel,
    ChannelBaseline,
    ChannelData,
    ChannelSnapshot,
    ChannelStats,
    CollectionRun,
    ChannelMetadataSnapshot,
    Database,
    Opportunity,
    OpportunityRun,
    OpportunityScoreHistory,
    Repository,
    SearchQuery,
    SearchRun,
    Trend,
    TrendGroupVideo,
    TrendRun,
    TrendScoreHistory,
    Video,
    VideoData,
    VideoMetadataSnapshot,
    VideoMetric,
    VideoSearchHit,
    VideoSnapshot,
    VideoStats,
)
from discovery.database.migrations import (
    downgrade_database,
    get_head_revision,
    get_schema_version,
    make_alembic_config,
    upgrade_database,
)
from tests.conftest import sqlite_url

LEGACY_DDL = """
CREATE TABLE channels (
    channel_id TEXT PRIMARY KEY,
    title TEXT,
    published_at TEXT,
    subscriber_count INTEGER DEFAULT 0,
    video_count INTEGER DEFAULT 0,
    view_count INTEGER DEFAULT 0,
    updated_at TEXT
);
CREATE TABLE videos (
    video_id TEXT PRIMARY KEY,
    channel_id TEXT,
    channel_title TEXT,
    title TEXT,
    description TEXT,
    published_at TEXT,
    duration TEXT,
    url TEXT,
    view_count INTEGER DEFAULT 0,
    like_count INTEGER DEFAULT 0,
    comment_count INTEGER DEFAULT 0,
    subscriber_count INTEGER DEFAULT 0,
    updated_at TEXT
);
CREATE TABLE snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    view_count INTEGER DEFAULT 0,
    like_count INTEGER DEFAULT 0,
    comment_count INTEGER DEFAULT 0
);
CREATE INDEX idx_snapshots_video_time ON snapshots(video_id, captured_at);
CREATE TABLE search_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query TEXT NOT NULL,
    searched_at TEXT NOT NULL,
    results_count INTEGER DEFAULT 0
);
"""


def _create_legacy_database(path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(LEGACY_DDL)
        conn.executemany(
            "INSERT INTO channels VALUES (?,?,?,?,?,?,?)",
            [
                ("c1", "Channel One", "2020-01-01T00:00:00Z", 1000, 10, 50000, "2026-01-01T10:00:00+00:00"),
                ("c2", "Hidden subs", "2021-01-01T00:00:00Z", 0, 3, 500, "2026-01-01T11:00:00+02:00"),
                ("c3", "All zero", None, 0, 0, 0, "2026-01-02T00:00:00Z"),
            ],
        )
        conn.executemany(
            "INSERT INTO videos VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "v1", "c1", "Channel One", "Video 1", "Description 1",
                    "2025-12-31T23:30:00-02:00", "PT5M", "https://www.youtube.com/watch?v=v1",
                    1500, 150, 20, 999, "2026-01-01T12:00:00+00:00",
                ),
                (
                    "v2", "c2", "Hidden subs", "Video 2", "Description 2",
                    "2025-12-31T00:00:00Z", "PT1M", "https://www.youtube.com/watch?v=v2",
                    0, 0, 0, 0, "2026-01-01T13:00:00+00:00",
                ),
                (
                    "v3", "missing-channel", "Ghost", "Video 3", None,
                    "2026-01-01T00:00:00Z", "PT30S", "https://www.youtube.com/watch?v=v3",
                    200, 0, 0, 0, "2026-01-02T05:00:00+00:00",
                ),
                (
                    "v4", "c1", "Channel One", "Video 4", None,
                    "2026-01-01T00:00:00Z", "PT2M", "https://www.youtube.com/watch?v=v4",
                    300, 30, 3, 999, "2026-01-02T06:00:00+00:00",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO snapshots(id, video_id, captured_at, view_count, like_count, comment_count) VALUES (?,?,?,?,?,?)",
            [
                (5, "v1", "2026-01-01T10:00:00+00:00", 1000, 100, 10),
                (7, "v1", "2026-01-01T12:00:00+00:00", 1500, 150, 20),
                (9, "v2", "2026-01-01T13:00:00+00:00", 0, 0, 0),
                (11, "v4", "2025-12-31T00:00:00+00:00", 100, 5, 1),
            ],
        )
        conn.execute(
            "INSERT INTO search_runs(id, query, searched_at, results_count) VALUES (?,?,?,?)",
            (3, "ai animation", "2026-01-01T10:00:00+00:00", 25),
        )
        conn.commit()
    finally:
        conn.close()


def _assert_aware_utc(value):
    assert value.tzinfo is not None
    assert value.utcoffset() == timedelta(0)


def test_upgrade_clean_database_creates_normalized_schema(tmp_path):
    path = tmp_path / "clean.db"
    url = sqlite_url(path)
    assert get_head_revision() == "0013"

    upgrade_database(url)
    db = Database(url)
    try:
        inspector = inspect(db.engine)
        assert set(inspector.get_table_names()) == {
            "alembic_version",
            "channels",
            "collection_runs",
            "search_queries",
            "search_runs",
            "video_search_hits",
            "video_snapshots",
            "videos",
            "channel_snapshots",
            "analytics_runs",
            "channel_baselines",
            "video_metrics",
            "video_metadata_snapshots",
            "trend_runs",
            "trends",
            "trend_group_videos",
            "trend_score_history",
            "opportunity_runs",
            "opportunities",
            "opportunity_score_history",
            "channel_metadata_snapshots",
            "ai_runs",
            "ai_analyses",
            "ai_concepts",
            "ai_analysis_concepts",
            "ai_llm_calls",
            "monitor_state",
            "monitor_cycles",
            "monitor_alerts",
            "monitor_alert_state",
            "telegram_updates",
            "thumbnail_assets",
            "video_thumbnail_observations",
            "video_feature_records",
            "analysis_jobs",
            "stage8_budget_reservations",
            "stage8_budget_events",
        }
        assert get_schema_version(db.engine) == "0013"

        video_columns = {col["name"] for col in inspector.get_columns("videos")}
        assert "subscriber_count" not in video_columns
        assert "view_count" not in video_columns
        assert "like_count" not in video_columns
        assert "comment_count" not in video_columns
        assert {
            "video_url",
            "published_at",
            "created_at",
            "updated_at",
            "duration_seconds",
            "default_language",
            "default_audio_language",
            "category_id",
            "live_broadcast_content",
            "definition",
            "has_captions",
            "licensed_content",
            "embeddable",
            "tags",
            "topic_categories",
            "format",
            "format_is_estimate",
        } <= video_columns

        channel_columns = {col["name"] for col in inspector.get_columns("channels")}
        assert "subscriber_count" not in channel_columns
        assert "view_count" not in channel_columns
        assert "video_count" not in channel_columns
        assert {"title", "published_at", "country", "tracked", "created_at", "updated_at"} <= channel_columns

        snapshot_columns = {col["name"] for col in inspector.get_columns("video_snapshots")}
        assert {"run_id", "captured_at", "view_count", "like_count", "comment_count"} <= snapshot_columns
        channel_snapshot_columns = {col["name"] for col in inspector.get_columns("channel_snapshots")}
        assert {"run_id", "captured_at", "subscriber_count", "total_views", "video_count"} <= channel_snapshot_columns

        run_columns = {col["name"] for col in inspector.get_columns("collection_runs")}
        assert {
            "search_list_calls",
            "videos_list_calls",
            "channels_list_calls",
            "search_queries_processed",
            "search_pages_fetched",
            "videos_found",
            "videos_new",
            "videos_updated",
            "channels_processed",
            "items_skipped",
        } <= run_columns
        search_run_columns = {col["name"] for col in inspector.get_columns("search_runs")}
        assert {"search_query_id", "pages_fetched", "status", "error"} <= search_run_columns
        hit_columns = {col["name"] for col in inspector.get_columns("video_search_hits")}
        assert {"search_run_id", "video_id", "position", "page_number"} <= hit_columns

        with db.session() as session:
            queries = session.query(SearchQuery).order_by(SearchQuery.id).all()
            assert len(queries) == 12
            assert queries[0].phrase == "viral challenge"
            assert queries[0].language == "en"
            assert queries[0].active is True
            assert queries[0].content_type == "any"
            assert queries[0].order == "date"

        with db.engine.connect() as conn:
            assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert conn.execute(text("PRAGMA journal_mode")).scalar_one().lower() == "wal"
            assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        db.dispose()


def test_upgrade_is_idempotent_on_clean_database(tmp_path):
    url = sqlite_url(tmp_path / "clean.db")
    upgrade_database(url)
    upgrade_database(url)
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM videos")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM search_queries")).scalar_one() == 12
    finally:
        db.dispose()


def test_upgrade_existing_legacy_database_preserves_and_normalizes_data(tmp_path):
    path = tmp_path / "legacy.db"
    url = sqlite_url(path)
    _create_legacy_database(path)
    upgrade_database(url)

    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            channels = {c.channel_id: c for c in session.query(Channel).all()}
            videos = {v.video_id: v for v in session.query(Video).all()}
            video_snapshots = session.query(VideoSnapshot).order_by(VideoSnapshot.video_id, VideoSnapshot.captured_at).all()
            channel_snapshots = session.query(ChannelSnapshot).order_by(ChannelSnapshot.channel_id).all()
            search_runs = session.query(SearchRun).all()

            assert set(channels) == {"c1", "c2", "c3"}
            assert all(channel.tracked is True for channel in channels.values())
            assert channels["c1"].country is None
            _assert_aware_utc(channels["c1"].updated_at)
            assert channels["c2"].updated_at == channels["c2"].updated_at.replace(month=1, day=1, hour=9, minute=0, second=0, microsecond=0)
            assert channels["c2"].updated_at.hour == 9
            _assert_aware_utc(channels["c2"].updated_at)

            assert len(channel_snapshots) == 2
            cs = {snapshot.channel_id: snapshot for snapshot in channel_snapshots}
            assert "c3" not in cs
            assert (cs["c1"].subscriber_count, cs["c1"].total_views, cs["c1"].video_count) == (1000, 50000, 10)
            assert cs["c2"].subscriber_count is None
            assert (cs["c2"].total_views, cs["c2"].video_count) == (500, 3)
            assert cs["c2"].captured_at.hour == 9
            assert cs["c2"].run_id is None
            _assert_aware_utc(cs["c2"].captured_at)

            assert set(videos) == {"v1", "v2", "v3", "v4"}
            assert videos["v1"].video_url == "https://www.youtube.com/watch?v=v1"
            assert videos["v1"].duration == "PT5M"
            assert videos["v1"].published_at.hour == 1
            assert videos["v1"].published_at.minute == 30
            _assert_aware_utc(videos["v1"].published_at)
            assert videos["v3"].channel_id is None
            assert videos["v1"].format == "unknown"
            assert videos["v1"].format_is_estimate is True
            assert videos["v1"].duration_seconds is None
            assert videos["v1"].default_language is None
            assert videos["v1"].tags is None
            _assert_aware_utc(videos["v1"].updated_at)
            assert not hasattr(videos["v1"], "subscriber_count")
            assert not hasattr(videos["v1"], "view_count")

            by_video = {}
            for snapshot in video_snapshots:
                by_video.setdefault(snapshot.video_id, []).append(snapshot)
            assert len(video_snapshots) == 6
            assert [s.id for s in by_video["v1"]] == [5, 7]
            assert [(s.view_count, s.like_count, s.comment_count) for s in by_video["v1"]] == [
                (1000, 100, 10),
                (1500, 150, 20),
            ]
            assert len(by_video["v2"]) == 1
            assert (by_video["v2"][0].view_count, by_video["v2"][0].like_count, by_video["v2"][0].comment_count) == (None, None, None)
            assert by_video["v2"][0].id == 9
            assert len(by_video["v3"]) == 1
            assert (by_video["v3"][0].view_count, by_video["v3"][0].like_count, by_video["v3"][0].comment_count) == (200, None, None)
            assert len(by_video["v4"]) == 2
            assert by_video["v4"][0].id == 11
            assert (by_video["v4"][1].view_count, by_video["v4"][1].like_count, by_video["v4"][1].comment_count) == (300, 30, 3)
            assert by_video["v4"][1].id > 11
            assert all(s.run_id is None for s in video_snapshots)
            assert all(s.captured_at.tzinfo is not None for s in video_snapshots)

            assert len(search_runs) == 1
            assert search_runs[0].id == 3
            assert search_runs[0].query == "ai animation"
            assert search_runs[0].results_count == 25
            assert search_runs[0].collection_run_id is None
            assert search_runs[0].search_query_id is None
            assert search_runs[0].pages_fetched == 0
            assert search_runs[0].status == "completed"
            _assert_aware_utc(search_runs[0].searched_at)

        with db.engine.connect() as conn:
            assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        db.dispose()

    # A second upgrade must not duplicate or alter migrated rows.
    upgrade_database(url)
    db = Database(url)
    try:
        with db.session() as session:
            assert session.query(VideoSnapshot).count() == 6
            assert session.query(ChannelSnapshot).count() == 2
        with db.engine.connect() as conn:
            assert "subscriber_count" not in {
                row[1] for row in conn.execute(text("PRAGMA table_info(videos)")).all()
            }
    finally:
        db.dispose()


def test_failed_data_migration_rolls_back_all_ddl_and_preserves_legacy_data(tmp_path, monkeypatch):
    path = tmp_path / "legacy_fail.db"
    url = sqlite_url(path)
    _create_legacy_database(path)

    original_drop_table = alembic_op.drop_table
    calls = {"count": 0}

    def failing_drop_table(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("simulated migration failure")
        return original_drop_table(*args, **kwargs)

    monkeypatch.setattr(alembic_op, "drop_table", failing_drop_table)
    with pytest.raises(RuntimeError, match="simulated migration failure"):
        upgrade_database(url)
    monkeypatch.setattr(alembic_op, "drop_table", original_drop_table)

    # The failed migration must leave the legacy database intact: all tables,
    # rows and the original data survive and no alembic_version is committed.
    conn = sqlite3.connect(path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"channels", "videos", "snapshots", "search_runs"} <= tables
        assert "alembic_version" not in tables
        assert conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 4
        assert conn.execute("SELECT view_count FROM videos WHERE video_id='v1'").fetchone()[0] == 1500
    finally:
        conn.close()

    # A subsequent retry succeeds.
    upgrade_database(url)
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM video_snapshots")).scalar_one() == 6
            assert connection.execute(text("SELECT COUNT(*) FROM search_queries")).scalar_one() == 12
    finally:
        db.dispose()


def test_downgrade_to_legacy_and_upgrade_again(tmp_path, clock):
    path = tmp_path / "roundtrip.db"
    url = sqlite_url(path)
    upgrade_database(url)
    db = Database(url)
    try:
        repo = Repository(db, clock=clock)
        run_id = repo.start_run("discover")
        repo.upsert_channel(
            ChannelData("c1", title="Channel", country="US", stats=ChannelStats(100, 2000, 5)),
            run_id=run_id,
        )
        repo.upsert_video(
            VideoData("v1", channel_id="c1", title="Video", stats=VideoStats(50, None, 2)),
            run_id=run_id,
        )
        repo.add_search_run("query", 1, run_id=run_id)
        repo.finish_run(run_id)
    finally:
        db.dispose()

    downgrade_database(url, "0001")
    conn = sqlite3.connect(path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"channels", "videos", "snapshots", "search_runs"} <= tables
        assert "collection_runs" not in tables
        assert conn.execute("SELECT subscriber_count FROM channels WHERE channel_id='c1'").fetchone()[0] == 100
        assert conn.execute("SELECT view_count, like_count, comment_count, subscriber_count FROM videos WHERE video_id='v1'").fetchone() == (50, 0, 2, 100)
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM search_runs").fetchone()[0] == 1
    finally:
        conn.close()

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM channels")).scalar_one() == 1
            assert conn.execute(text("SELECT COUNT(*) FROM video_snapshots")).scalar_one() == 1
            assert conn.execute(text("SELECT subscriber_count FROM channel_snapshots")).scalar_one() == 100
            # Legacy zero was ambiguous, so the round-trip maps it back to NULL.
            assert conn.execute(text("SELECT like_count FROM video_snapshots")).scalar_one() is None
    finally:
        db.dispose()


def test_orm_models_match_migrated_schema(tmp_path):
    url = sqlite_url(tmp_path / "models_match.db")
    upgrade_database(url)
    # Raises AutogenerateDiffsDetected if ORM metadata drifts from migrations.
    command.check(make_alembic_config(url))


def test_upgrade_0002_to_0003_preserves_existing_rows_and_applies_defaults(tmp_path):
    path = tmp_path / "v2.db"
    url = sqlite_url(path)
    upgrade_database(url, "0002")

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO channels(channel_id,title,published_at,country,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            ("c1", "Existing channel", "2020-01-01 00:00:00.000000", "US", "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000"),
        )
        conn.execute(
            "INSERT INTO videos(video_id,channel_id,channel_title,title,description,published_at,duration,video_url,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("v1", "c1", "Existing channel", "Existing video", None, "2025-12-31 12:00:00.000000", "PT5M", "https://www.youtube.com/watch?v=v1", "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000"),
        )
        conn.execute(
            "INSERT INTO collection_runs(id,command,started_at,finished_at,status,error) VALUES (?,?,?,?,?,?)",
            (7, "discover", "2026-01-01 10:00:00.000000", "2026-01-01 10:05:00.000000", "completed", None),
        )
        conn.execute(
            "INSERT INTO search_runs(id,query,searched_at,results_count,collection_run_id) VALUES (?,?,?,?,?)",
            (9, "legacy search", "2026-01-01 10:01:00.000000", 25, 7),
        )
        conn.commit()
    finally:
        conn.close()

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            channel = session.get(Channel, "c1")
            assert channel.title == "Existing channel"
            assert channel.tracked is True
            video = session.get(Video, "v1")
            assert video.title == "Existing video"
            assert video.duration == "PT5M"
            assert video.duration_seconds is None  # filled on the next refresh
            assert video.format == "unknown"
            assert video.format_is_estimate is True
            assert video.default_language is None
            assert video.category_id is None
            assert video.tags is None
            run = session.get(CollectionRun, 7)
            assert run.status == "completed"
            assert run.search_list_calls == 0
            assert run.videos_list_calls == 0
            assert run.channels_list_calls == 0
            assert run.search_queries_processed == 0
            assert run.videos_new == 0
            search_run = session.get(SearchRun, 9)
            assert search_run.query == "legacy search"
            assert search_run.results_count == 25
            assert search_run.collection_run_id == 7
            assert search_run.search_query_id is None
            assert search_run.pages_fetched == 0
            assert search_run.status == "completed"
            assert session.query(SearchQuery).count() == 12
            assert session.query(VideoSearchHit).count() == 0

        # Downgrading below 0003 (through 0004) keeps existing entities intact.
        db.dispose()
        downgrade_database(url, "0002")
        conn = sqlite3.connect(path)
        try:
            assert conn.execute("SELECT title FROM channels").fetchone() == ("Existing channel",)
            assert "tracked" not in {row[1] for row in conn.execute("PRAGMA table_info(channels)")}
            assert "format" not in {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
            assert conn.execute("SELECT title FROM videos").fetchone() == ("Existing video",)
            assert "search_query_id" not in {row[1] for row in conn.execute("PRAGMA table_info(search_runs)")}
            assert conn.execute("SELECT query FROM search_runs").fetchone() == ("legacy search",)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "search_queries" not in tables
            assert "video_search_hits" not in tables
        finally:
            conn.close()
    finally:
        try:
            db.dispose()
        except Exception:
            pass


def test_upgrade_0003_to_0004_preserves_existing_rows_and_adds_analytics_tables(tmp_path):
    path = tmp_path / "v3.db"
    url = sqlite_url(path)
    upgrade_database(url, "0003")

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO channels(channel_id,title,country,tracked,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            ("c1", "Existing channel", "US", 1, "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000"),
        )
        conn.execute(
            "INSERT INTO videos(video_id,channel_id,channel_title,title,description,published_at,duration,duration_seconds,video_url,"
            "default_language,default_audio_language,category_id,live_broadcast_content,definition,has_captions,licensed_content,embeddable,"
            "tags,topic_categories,format,format_is_estimate,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "v1", "c1", "Existing channel", "Existing video", None,
                "2025-12-31 12:00:00.000000", "PT5M", 300, "https://www.youtube.com/watch?v=v1",
                "en", "en-US", "27", "none", "hd", 1, 0, 1, None, None, "long_form", 1,
                "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000",
            ),
        )
        conn.execute(
            "INSERT INTO video_snapshots(video_id,run_id,captured_at,view_count,like_count,comment_count) VALUES (?,?,?,?,?,?)",
            ("v1", None, "2026-01-01 10:00:00.000000", 1000, None, None),
        )
        conn.execute(
            "INSERT INTO collection_runs(id,command,started_at,finished_at,status,error,search_list_calls,"
            "videos_list_calls,channels_list_calls,search_queries_processed,search_pages_fetched,videos_found,"
            "videos_new,videos_updated,channels_processed,items_skipped) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (5, "discover", "2026-01-01 10:00:00.000000", "2026-01-01 10:05:00.000000", "completed", None, 2, 1, 1, 2, 2, 1, 1, 0, 1, 0),
        )
        conn.commit()
    finally:
        conn.close()

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            assert session.get(Channel, "c1").title == "Existing channel"
            assert session.get(Video, "v1").format == "long_form"
            assert session.get(VideoSnapshot, 1).view_count == 1000
            assert session.get(CollectionRun, 5).search_list_calls == 2
            assert session.query(AnalyticsRun).count() == 0
            assert session.query(VideoMetric).count() == 0
            assert session.query(ChannelBaseline).count() == 0
        db.dispose()

        downgrade_database(url, "0003")
        conn = sqlite3.connect(path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "analytics_runs" not in tables
            assert "video_metrics" not in tables
            assert "channel_baselines" not in tables
            assert conn.execute("SELECT title FROM channels").fetchone() == ("Existing channel",)
            assert conn.execute("SELECT view_count FROM video_snapshots").fetchone() == (1000,)
            assert conn.execute("SELECT search_list_calls FROM collection_runs WHERE id=5").fetchone() == (2,)
        finally:
            conn.close()
    finally:
        try:
            db.dispose()
        except Exception:
            pass

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM video_snapshots")).scalar_one() == 1
            assert conn.execute(text("SELECT COUNT(*) FROM analytics_runs")).scalar_one() == 0
    finally:
        db.dispose()


def test_upgrade_0004_to_0005_adds_metadata_history_without_fabricating_old_rows(tmp_path):
    path = tmp_path / "v4.db"
    url = sqlite_url(path)
    upgrade_database(url, "0004")

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO channels(channel_id,title,country,tracked,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            ("c1", "Existing channel", "US", 1, "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000"),
        )
        conn.execute(
            "INSERT INTO videos(video_id,channel_id,channel_title,title,description,published_at,duration,duration_seconds,video_url,"
            "default_language,default_audio_language,category_id,live_broadcast_content,definition,has_captions,licensed_content,embeddable,"
            "tags,topic_categories,format,format_is_estimate,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "v1", "c1", "Existing channel", "Existing video", None,
                "2025-12-31 12:00:00.000000", "PT5M", 300, "https://www.youtube.com/watch?v=v1",
                "en", "en-US", "27", "none", "hd", 1, 0, 1, None, None, "long_form", 1,
                "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000",
            ),
        )
        conn.execute(
            "INSERT INTO analytics_runs(id,calculated_at,as_of,algorithm_version,period_days,min_confidence) "
            "VALUES (?,?,?,?,?,?)",
            (3, "2026-01-01 12:00:00.000000", "2026-01-01 12:00:00.000000", "stage3-analytics-v1", 30, 0.5),
        )
        conn.execute(
            "INSERT INTO video_metrics(id,analytics_run_id,video_id,channel_id,calculated_at,as_of,algorithm_version,latest_views,data_confidence) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (11, 3, "v1", "c1", "2026-01-01 12:00:00.000000", "2026-01-01 12:00:00.000000", "stage3-analytics-v1", 1000, 0.7),
        )
        conn.commit()
    finally:
        conn.close()

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            assert session.get(Video, "v1").title == "Existing video"
            # Existing videos do not receive a fabricated, backdated metadata version.
            assert session.query(VideoMetadataSnapshot).count() == 0
            metric = session.get(VideoMetric, 11)
            assert metric is not None
            assert metric.latest_views == 1000
            assert metric.metadata_known is True  # old calculations are preserved as-is
            assert metric.metadata_snapshot_id is None
        db.dispose()

        downgrade_database(url, "0004")
        conn = sqlite3.connect(path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "video_metadata_snapshots" not in tables
            metric_columns = {row[1] for row in conn.execute("PRAGMA table_info(video_metrics)")}
            assert "metadata_snapshot_id" not in metric_columns
            assert "metadata_known" not in metric_columns
            assert conn.execute("SELECT latest_views FROM video_metrics WHERE id=11").fetchone() == (1000,)
            assert conn.execute("SELECT title FROM videos WHERE video_id='v1'").fetchone() == ("Existing video",)
        finally:
            conn.close()
    finally:
        try:
            db.dispose()
        except Exception:
            pass

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            assert session.query(VideoMetadataSnapshot).count() == 0
            assert session.get(VideoMetric, 11).latest_views == 1000
    finally:
        db.dispose()


def test_upgrade_0005_to_0006_adds_trend_tables_and_tags_without_touching_data(tmp_path):
    path = tmp_path / "v5.db"
    url = sqlite_url(path)
    upgrade_database(url, "0005")

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO channels(channel_id,title,country,tracked,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            ("c1", "Existing channel", "US", 1, "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000"),
        )
        conn.execute(
            "INSERT INTO videos(video_id,channel_id,channel_title,title,description,published_at,duration,duration_seconds,video_url,"
            "default_language,default_audio_language,category_id,live_broadcast_content,definition,has_captions,licensed_content,embeddable,"
            "tags,topic_categories,format,format_is_estimate,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "v1", "c1", "Existing channel", "Existing video", None,
                "2025-12-31 12:00:00.000000", "PT5M", 300, "https://www.youtube.com/watch?v=v1",
                "en", "en-US", "27", "none", "hd", 1, 0, 1, None, None, "long_form", 1,
                "2026-01-01 10:00:00.000000", "2026-01-01 10:00:00.000000",
            ),
        )
        conn.execute(
            "INSERT INTO video_metadata_snapshots(id,video_id,run_id,captured_at,format,format_is_estimate,default_language,"
            "default_audio_language,category_id,duration_seconds,title,channel_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (4, "v1", None, "2026-01-01 10:00:00.000000", "long_form", 1, "en", "en-US", "27", 300, "Existing video", "c1"),
        )
        conn.commit()
    finally:
        conn.close()

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            assert session.get(Video, "v1").title == "Existing video"
            metadata = session.get(VideoMetadataSnapshot, 4)
            assert metadata is not None
            assert metadata.title == "Existing video"
            assert metadata.tags is None  # no fabricated tags for old versions
            assert session.query(TrendRun).count() == 0
            assert session.query(Trend).count() == 0
            assert session.query(TrendGroupVideo).count() == 0
            assert session.query(TrendScoreHistory).count() == 0
        db.dispose()

        downgrade_database(url, "0005")
        conn = sqlite3.connect(path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table_name in ("trend_runs", "trends", "trend_group_videos", "trend_score_history"):
                assert table_name not in tables
            metadata_columns = {row[1] for row in conn.execute("PRAGMA table_info(video_metadata_snapshots)")}
            assert "tags" not in metadata_columns
            assert conn.execute("SELECT title FROM video_metadata_snapshots WHERE id=4").fetchone() == ("Existing video",)
            assert conn.execute("SELECT title FROM videos WHERE video_id='v1'").fetchone() == ("Existing video",)
        finally:
            conn.close()
    finally:
        try:
            db.dispose()
        except Exception:
            pass

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            assert session.get(VideoMetadataSnapshot, 4).tags is None
            assert session.query(TrendRun).count() == 0
    finally:
        db.dispose()


def test_upgrade_0006_to_0007_adds_opportunity_tables_and_preserves_trend_data(
    tmp_path,
):
    path = tmp_path / "v6_opportunity.db"
    url = sqlite_url(path)
    upgrade_database(url, "0006")
    trend_key = "a" * 64

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO channels(channel_id,title,published_at,country,tracked,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                "c1",
                "Existing channel",
                "2024-01-01 00:00:00.000000",
                "US",
                1,
                "2026-01-01 10:00:00.000000",
                "2026-01-01 10:00:00.000000",
            ),
        )
        conn.execute(
            "INSERT INTO videos(video_id,channel_id,channel_title,title,published_at,duration,"
            "duration_seconds,video_url,format,format_is_estimate,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "v1",
                "c1",
                "Existing channel",
                "Existing video",
                "2025-12-31 10:00:00.000000",
                "PT5M",
                300,
                "https://www.youtube.com/watch?v=v1",
                "long_form",
                1,
                "2026-01-01 10:00:00.000000",
                "2026-01-01 10:00:00.000000",
            ),
        )
        conn.execute(
            "INSERT INTO trend_runs(id,run_key,calculated_at,as_of,algorithm_version,"
            "input_fingerprint,trends_count,videos_in_scope,videos_with_historical_metadata,"
            "videos_grouped,status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                "b" * 64,
                "2026-01-01 12:00:00.000000",
                "2026-01-01 12:00:00.000000",
                "stage4-trends-v1",
                "c" * 64,
                1,
                1,
                1,
                1,
                "completed",
            ),
        )
        conn.execute(
            "INSERT INTO trends(id,trend_run_id,trend_key,label,status,trend_score,videos_count,"
            "total_videos,channels_count,total_channels,new_channels_count,"
            "high_velocity_count,high_acceleration_count,outlier_count,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                1,
                trend_key,
                "ai / ai tools",
                "growing",
                55.0,
                1,
                1,
                1,
                1,
                1,
                0,
                0,
                0,
                "2026-01-01 12:00:00.000000",
            ),
        )
        conn.execute(
            "INSERT INTO trend_score_history(id,trend_id,trend_run_id,trend_key,as_of,"
            "calculated_at,algorithm_version,trend_score,status,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                1,
                1,
                trend_key,
                "2026-01-01 12:00:00.000000",
                "2026-01-01 12:00:00.000000",
                "stage4-trends-v1",
                55.0,
                "growing",
                "2026-01-01 12:00:00.000000",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    # Upgrade only to 0007: Stage 5 tables appear, 0008 history does not yet exist.
    upgrade_database(url, "0007")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0007"
        inspector = inspect(db.engine)
        tables = set(inspector.get_table_names())
        assert {
            "opportunity_runs",
            "opportunities",
            "opportunity_score_history",
        } <= tables
        assert "channel_metadata_snapshots" not in tables
        with db.session() as session:
            trend = session.get(Trend, 1)
            assert trend is not None
            assert trend.trend_key == trend_key
            assert trend.trend_score == 55.0
            assert session.query(TrendRun).count() == 1
            assert session.query(TrendScoreHistory).count() == 1
        with db.engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM opportunity_runs")).scalar_one() == 0
            assert connection.execute(text("SELECT COUNT(*) FROM opportunities")).scalar_one() == 0
            assert connection.execute(text("SELECT COUNT(*) FROM opportunity_score_history")).scalar_one() == 0
    finally:
        db.dispose()

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            trend = session.get(Trend, 1)
            assert trend is not None and trend.trend_key == trend_key
            assert session.query(OpportunityRun).count() == 0
            assert session.query(Opportunity).count() == 0
            assert session.query(OpportunityScoreHistory).count() == 0
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        db.dispose()

    downgrade_database(url, "0006")
    conn = sqlite3.connect(path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for table_name in (
            "opportunity_runs",
            "opportunities",
            "opportunity_score_history",
            "channel_metadata_snapshots",
        ):
            assert table_name not in tables
        assert conn.execute("SELECT COUNT(*) FROM trends").fetchone()[0] == 1
        assert (
            conn.execute("SELECT trend_key FROM trends").fetchone()[0] == trend_key
        )
        assert conn.execute("SELECT COUNT(*) FROM trend_runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0] == 1
    finally:
        conn.close()

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        with db.session() as session:
            assert session.query(Trend).count() == 1
            assert session.query(OpportunityRun).count() == 0
            assert session.query(Opportunity).count() == 0
            assert session.query(OpportunityScoreHistory).count() == 0
    finally:
        db.dispose()


def test_upgrade_0007_to_0008_adds_channel_metadata_history_without_fabricating_rows(
    tmp_path,
):
    path = tmp_path / "v7_channel_metadata.db"
    url = sqlite_url(path)
    upgrade_database(url, "0007")

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO channels(channel_id,title,published_at,country,tracked,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                "c1",
                "Existing channel",
                "2024-01-01 00:00:00.000000",
                "US",
                1,
                "2026-01-01 10:00:00.000000",
                "2026-01-01 10:00:00.000000",
            ),
        )
        conn.execute(
            "INSERT INTO opportunity_runs(id,run_key,calculated_at,as_of,algorithm_version,"
            "input_fingerprint,status) VALUES (?,?,?,?,?,?,?)",
            (
                1,
                "a" * 64,
                "2026-01-01 12:00:00.000000",
                "2026-01-01 12:00:00.000000",
                "stage5-opportunities-v1",
                "b" * 64,
                "completed",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    upgrade_database(url, "0008")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0008"
        inspector = inspect(db.engine)
        assert "channel_metadata_snapshots" in inspector.get_table_names()
        run_columns = {
            column["name"] for column in inspector.get_columns("opportunity_runs")
        }
        assert "channel_metadata_snapshot_ids" in run_columns
        with db.session() as session:
            channel = session.get(Channel, "c1")
            assert channel is not None and channel.published_at is not None
            # No fabricated history for channels that existed before 0008.
            assert session.query(ChannelMetadataSnapshot).count() == 0
            existing_run = session.get(OpportunityRun, 1)
            assert existing_run is not None
            assert existing_run.channel_metadata_snapshot_ids is None
        with db.engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        db.dispose()

    downgrade_database(url, "0007")
    conn = sqlite3.connect(path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "channel_metadata_snapshots" not in tables
        run_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(opportunity_runs)")
        }
        assert "channel_metadata_snapshot_ids" not in run_columns
        assert (
            conn.execute("SELECT title FROM channels WHERE channel_id='c1'").fetchone()[0]
            == "Existing channel"
        )
        assert conn.execute("SELECT COUNT(*) FROM opportunity_runs").fetchone()[0] == 1
    finally:
        conn.close()

    upgrade_database(url, "head")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) == "0013"
        inspector = inspect(db.engine)
        assert "channel_metadata_snapshots" in inspector.get_table_names()
        assert "ai_runs" in inspector.get_table_names()
        with db.session() as session:
            # Re-upgrade still creates no fake historical channel metadata rows.
            assert session.query(ChannelMetadataSnapshot).count() == 0
            assert session.get(Channel, "c1") is not None
            assert session.get(OpportunityRun, 1) is not None
    finally:
        db.dispose()


def test_schema_version_is_none_for_unmigrated_database(tmp_path):
    url = sqlite_url(tmp_path / "empty.db")
    db = Database(url)
    try:
        assert get_schema_version(db.engine) is None
    finally:
        db.dispose()
