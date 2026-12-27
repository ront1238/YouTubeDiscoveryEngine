from __future__ import annotations

import main as main_module
from discovery.database import Database, MonitorState
from discovery.database.migrations import get_schema_version
from discovery.monitoring import MonitorRuntime
from tests.conftest import sqlite_url
from tests.fakes import FakeClient
from tests.monitor_helpers import FakeTelegramClient


def _set_monitor_env(monkeypatch, tmp_path, **overrides):
    values = {
        "DATABASE_PATH": str(tmp_path / "cli_monitor.db"),
        "YOUTUBE_API_KEY": "test-cli-youtube-key",
        "TELEGRAM_BOT_TOKEN": "123456:CLI_SECRET_TOKEN",
        "TELEGRAM_ALLOWED_CHAT_IDS": "1001",
        "MONITOR_INTERVAL_MINUTES": "5",
        "MONITOR_ENABLED_BY_DEFAULT": "false",
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_monitor_cli_validates_telegram_config_before_touching_database(
    monkeypatch, tmp_path, capsys
):
    _set_monitor_env(
        monkeypatch,
        tmp_path,
        TELEGRAM_BOT_TOKEN="",
        TELEGRAM_ALLOWED_CHAT_IDS="",
    )
    assert main_module.main(["monitor"]) == 2
    captured = capsys.readouterr()
    assert "Monitoring configuration error" in captured.err
    assert not (tmp_path / "cli_monitor.db").exists()

    _set_monitor_env(
        monkeypatch,
        tmp_path,
        YOUTUBE_API_KEY="",
        TELEGRAM_BOT_TOKEN="123456:CLI_SECRET_TOKEN",
        TELEGRAM_ALLOWED_CHAT_IDS="1001",
    )
    assert main_module.main(["monitor"]) == 2
    captured = capsys.readouterr()
    assert "YouTube API key is missing" in captured.err
    assert not (tmp_path / "cli_monitor.db").exists()


def test_monitor_cli_checks_availability_prints_config_without_token_and_runs(
    monkeypatch, tmp_path, capsys
):
    _set_monitor_env(monkeypatch, tmp_path)
    fake_youtube = FakeClient()
    fake_telegram = FakeTelegramClient(username="cli_monitor_bot")
    monkeypatch.setattr(
        main_module, "YouTubeClient", lambda api_key, **kwargs: fake_youtube
    )
    monkeypatch.setattr(
        main_module, "TelegramBotClient", lambda token, **kwargs: fake_telegram
    )
    called = []

    def fake_run(self):
        called.append(self.initialize())
        assert self.is_active is False

    monkeypatch.setattr(MonitorRuntime, "run", fake_run)
    assert main_module.main(["monitor"]) == 0
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "MONITOR CONFIGURATION" in output
    assert "Telegram availability: OK (@cli_monitor_bot)" in output
    assert "YouTube API availability: OK" in output
    assert "MONITOR READY" in output
    assert "interval_minutes: 5" in output
    assert "CLI_SECRET_TOKEN" not in output
    assert called and called[0]["monitoring_active"] is False
    assert fake_youtube.video_calls == [["dQw4w9WgXcQ"]]
    with Database(sqlite_url(tmp_path / "cli_monitor.db")) as db:
        assert get_schema_version(db.engine) == "0012"
        with db.session() as session:
            state = session.get(MonitorState, 1)
            assert state is not None
            assert "CLI_SECRET_TOKEN" not in str(state.settings_snapshot)


def test_monitor_cli_fails_if_telegram_unavailable(monkeypatch, tmp_path, capsys):
    _set_monitor_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        main_module, "YouTubeClient", lambda api_key, **kwargs: FakeClient()
    )
    telegram = FakeTelegramClient(
        fail_me=__import__(
            "discovery.monitoring", fromlist=["TelegramAPIError"]
        ).TelegramAPIError(
            "Telegram getMe error 401: Unauthorized 123456:CLI_SECRET_TOKEN",
            status_code=401,
            error_code=401,
            retryable=False,
        )
    )
    monkeypatch.setattr(
        main_module, "TelegramBotClient", lambda token, **kwargs: telegram
    )
    monkeypatch.setattr(MonitorRuntime, "run", lambda self: None)
    assert main_module.main(["monitor"]) == 1
    captured = capsys.readouterr()
    assert "Telegram availability: FAILED" in captured.err
    assert "CLI_SECRET_TOKEN" not in captured.err
    assert telegram.get_me_calls == 1
