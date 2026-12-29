from __future__ import annotations

import json
from datetime import datetime, timezone

import main as main_module
from discovery.database import Database
from discovery.database.migrations import (
    get_head_revision,
    get_schema_version,
    upgrade_database,
)
from discovery.database import Repository
from discovery.patterns.jobs import AnalysisJobStore
from tests.conftest import MutableClock, sqlite_url
from tests.stage81_helpers import seed_video, sample_thumbnails

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _configure_env(monkeypatch, tmp_path, **env):
    values = {
        "DATABASE_PATH": str(tmp_path / "stage8_cli.db"),
        "YOUTUBE_API_KEY": "",
        "S8_THUMBNAIL_STORAGE_DIR": str(tmp_path / "thumbs"),
    }
    values.update(env)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    for key in ("S8_WORKER_ENABLED",):
        if key not in env:
            monkeypatch.delenv(key, raising=False)


def test_stage8_config_works_offline_without_database_or_secrets(monkeypatch, tmp_path, capsys):
    _configure_env(monkeypatch, tmp_path)
    assert main_module.main(["stage8", "config"]) == 0
    captured = capsys.readouterr()
    assert "STAGE 8 CONFIGURATION" in captured.out
    assert "worker_enabled: no" in captured.out
    assert "budget_max_vision_calls_per_day: 0" in captured.out
    assert "budget_max_paid_cost_micros_per_day: 0" in captured.out
    assert "vision_adapter_enabled: no" in captured.out
    assert not (tmp_path / "stage8_cli.db").exists()


def test_stage8_worker_requires_explicit_enable_flag_and_does_not_touch_db(
    monkeypatch, tmp_path, capsys
):
    _configure_env(monkeypatch, tmp_path)
    assert main_module.main(["stage8", "worker", "--once"]) == 2
    captured = capsys.readouterr()
    assert "disabled by default" in captured.err
    assert "S8_WORKER_ENABLED=true" in captured.err
    assert not (tmp_path / "stage8_cli.db").exists()

    _configure_env(monkeypatch, tmp_path, S8_WORKER_ENABLED="true")
    assert main_module.main(["stage8", "worker", "--once"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "null"
    with Database(sqlite_url(tmp_path / "stage8_cli.db")) as db:
        assert get_schema_version(db.engine) == get_head_revision() == "0015"


def test_stage8_status_enqueue_budget_and_reconcile_cli(monkeypatch, tmp_path, capsys):
    _configure_env(monkeypatch, tmp_path, S8_WORKER_ENABLED="false")
    url = sqlite_url(tmp_path / "stage8_cli.db")
    upgrade_database(url)
    clock = MutableClock(T0)
    with Database(url) as db:
        repository = Repository(db, clock=clock)
        seed_video(
            repository,
            video_id="vid00000081",
            channel_id="channel00081",
            description="CLI pipeline",
            thumbnail_urls=sample_thumbnails("vid00000081"),
        )

    assert main_module.main(["stage8", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["jobs"]["pending"] == 0
    assert payload["budget"]["limits"]["tasks"] == 1000
    assert payload["budget"]["limits"]["paid_cost_micros"] == 0

    assert main_module.main(["stage8", "enqueue", "vid00000081", "--variant", "maxres"]) == 0
    enqueue_out = capsys.readouterr().out
    assert "thumbnail_fetch job" in enqueue_out
    assert "metadata features job" in enqueue_out
    # Repeating the enqueue command is idempotent.
    assert main_module.main(["stage8", "enqueue", "vid00000081", "--variant", "maxres"]) == 0
    again = capsys.readouterr().out
    assert "already exists" in again

    with Database(url) as db:
        counts = AnalysisJobStore(db, clock=clock).status_counts()
        assert counts["pending"] == 2

    assert main_module.main(["stage8", "budget", "--json", "--events", "10"]) == 0
    budget_payload = json.loads(capsys.readouterr().out)
    assert budget_payload["budget"]["consumed"]["tasks"] == 0
    assert budget_payload["events"] == []

    assert main_module.main(["stage8", "reconcile-thumbnails"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["orphan_files"] == []


def test_stage8_config_rejects_invalid_limits_before_touching_database(
    monkeypatch, tmp_path, capsys
):
    _configure_env(monkeypatch, tmp_path, S8_BUDGET_MAX_TASKS_PER_DAY="-1")
    assert main_module.main(["stage8", "status"]) == 2
    captured = capsys.readouterr()
    assert "Stage 8 configuration error" in captured.err
    assert not (tmp_path / "stage8_cli.db").exists()
