from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from discovery.config import ConfigurationError, Settings
from discovery.database import (
    ChannelData,
    ChannelStats,
    Database,
    Repository,
    VideoData,
    VideoStats,
)
from discovery.database.migrations import get_schema_version
from main import main
from tests.conftest import MutableClock, sqlite_url

UTC = timezone.utc


def _configure_cli_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    monkeypatch.setenv("SNAPSHOT_DEDUP_MINUTES", "15")
    monkeypatch.setenv("MAX_SEARCH_QUERIES", "6")
    monkeypatch.setenv("MAX_RESULTS_PER_QUERY", "25")
    monkeypatch.setenv("LOOKBACK_DAYS", "14")


def _seed_database(tmp_path):
    url = sqlite_url(tmp_path / "cli.db")
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    with Database(url) as db:
        repo = Repository(db, clock=clock)
        run_id = repo.start_run("discover")
        repo.upsert_channel(
            ChannelData(
                "c1",
                title="Seeded Channel",
                stats=ChannelStats(1000, 50000, 20),
            ),
            run_id=run_id,
        )
        repo.upsert_video(
            VideoData(
                "v1",
                channel_id="c1",
                title="Seeded Video",
                published_at=datetime(2025, 12, 31, 12, 0, tzinfo=UTC),
                video_url="https://www.youtube.com/watch?v=v1",
                stats=VideoStats(5000, 250, 40),
            ),
            run_id=run_id,
        )
        repo.finish_run(run_id)


def test_report_works_offline_without_youtube_api_key(monkeypatch, tmp_path, capsys):
    _configure_cli_env(monkeypatch, tmp_path)

    assert main(["report"]) == 0
    first = capsys.readouterr()
    assert "No videos in the database yet" in first.out

    _seed_database(tmp_path)

    assert main(["report", "--limit", "5"]) == 0
    second = capsys.readouterr()
    assert "Seeded Video" in second.out
    assert "Seeded Channel" in second.out
    assert "https://www.youtube.com/watch?v=v1" in second.out
    assert "preliminary Stage 1 heuristic" in second.out
    assert "Configuration error" not in second.err
    assert "YouTube API key is missing" not in second.err


def test_migrate_works_without_youtube_api_key(monkeypatch, tmp_path, capsys):
    _configure_cli_env(monkeypatch, tmp_path)
    assert main(["migrate"]) == 0
    out = capsys.readouterr().out
    assert "Database schema is up to date" in out

    db = Database(sqlite_url(tmp_path / "cli.db"))
    try:
        assert get_schema_version(db.engine) == "0006"
    finally:
        db.dispose()


@pytest.mark.parametrize("command", ["discover", "refresh", "channels", "run"])
def test_commands_that_need_youtube_reject_missing_key_before_touching_database(
    command, monkeypatch, tmp_path, capsys
):
    _configure_cli_env(monkeypatch, tmp_path)
    assert main([command]) == 2
    captured = capsys.readouterr()
    assert "YouTube API key is missing" in captured.err
    assert not (tmp_path / "cli.db").exists()


def test_report_rejects_non_positive_limit(monkeypatch, tmp_path):
    _configure_cli_env(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        main(["report", "--limit", "0"])
    assert exc_info.value.code == 2
    assert not (tmp_path / "cli.db").exists()


def test_invalid_configuration_returns_clear_error(monkeypatch, tmp_path, capsys):
    _configure_cli_env(monkeypatch, tmp_path)
    monkeypatch.setenv("SNAPSHOT_DEDUP_MINUTES", "-5")
    assert main(["report"]) == 2
    captured = capsys.readouterr()
    assert "Configuration error" in captured.err
    assert "snapshot_dedup_minutes" in captured.err
    assert not (tmp_path / "cli.db").exists()


def test_settings_defaults_and_validation(tmp_path, monkeypatch):
    for name in (
        "YOUTUBE_API_KEY",
        "MAX_SEARCH_QUERIES",
        "MAX_RESULTS_PER_QUERY",
        "LOOKBACK_DAYS",
        "DATABASE_PATH",
        "SNAPSHOT_DEDUP_MINUTES",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = Settings(_env_file=None)
    assert settings.youtube_api_key is None
    assert settings.max_search_queries == 12
    assert settings.max_results_per_query == 25
    assert settings.max_pages_per_query == 2
    assert settings.lookback_days == 14
    assert settings.snapshot_dedup_minutes == 15
    assert settings.refresh_video_limit == 500
    assert settings.channel_refresh_limit == 500
    assert settings.short_max_seconds == 180
    assert settings.search_daily_limit == 100
    assert settings.general_daily_limit == 10000
    assert settings.max_retries == 3
    assert settings.request_timeout_seconds == 20.0
    assert settings.database_path == Path("data/discovery.db")
    assert settings.database_url.get_backend_name() == "sqlite"

    for field, value in (
        ("max_search_queries", 0),
        ("max_search_queries", 101),
        ("max_results_per_query", 51),
        ("lookback_days", 0),
        ("snapshot_dedup_minutes", -1),
    ):
        with pytest.raises(ValueError):
            Settings(_env_file=None, **{field: value})

    env_path = tmp_path / "custom.env"
    env_path.write_text(
        "YOUTUBE_API_KEY=PASTE_YOUR_API_KEY_HERE\n"
        f"DATABASE_PATH={tmp_path / 'from_env.db'}\n"
        "SNAPSHOT_DEDUP_MINUTES=7\n",
        encoding="utf-8",
    )
    loaded = Settings(_env_file=env_path)
    assert loaded.youtube_api_key is None
    assert loaded.snapshot_dedup_minutes == 7
    assert Path(loaded.database_path) == tmp_path / "from_env.db"
    assert loaded.database_url.database == str((tmp_path / "from_env.db").resolve())
    with pytest.raises(ConfigurationError):
        loaded.require_youtube_api_key()

    with_key = Settings(_env_file=None, youtube_api_key="  real-key  ")
    assert with_key.youtube_api_key == "real-key"
    assert with_key.require_youtube_api_key() == "real-key"
    placeholder = Settings(_env_file=None, youtube_api_key="PASTE_YOUR_API_KEY_HERE")
    assert placeholder.youtube_api_key is None
