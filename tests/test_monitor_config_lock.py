from __future__ import annotations

import pytest

from discovery.monitoring import (
    MonitorInstanceLock,
    MonitoringConfigurationError,
    MonitoringSettings,
    monitor_lock_path_for_database,
)
from tests.monitor_helpers import make_monitor_settings


def test_monitoring_config_defaults_and_secret_is_hidden(capsys):
    config = MonitoringSettings(
        _env_file=None,
        telegram_bot_token="12345:SUPER_SECRET_TOKEN",
        telegram_allowed_chat_ids="1001, -100200300; 1001",
    )
    assert config.telegram_bot_token is not None
    assert config.telegram_bot_token.get_secret_value() == "12345:SUPER_SECRET_TOKEN"
    assert config.telegram_allowed_chat_ids == (1001, -100200300)
    assert config.monitor_interval_minutes == 30
    assert config.monitor_enabled_by_default is False
    assert config.alert_viral_min_confidence == pytest.approx(0.60)
    assert config.alert_trend_statuses == ("emerging", "growing")
    assert config.alert_opportunity_categories == ("high", "exceptional")
    assert "SUPER_SECRET_TOKEN" not in repr(config)
    public = config.public_settings()
    assert "SUPER_SECRET_TOKEN" not in str(public)
    assert public["telegram_token_configured"] is True
    assert config.require_telegram_token() == "12345:SUPER_SECRET_TOKEN"
    assert config.require_allowed_chat_ids() == (1001, -100200300)


def test_monitoring_config_rejects_missing_token_and_allowed_ids():
    config = MonitoringSettings(_env_file=None, telegram_allowed_chat_ids="")
    assert config.telegram_bot_token is None
    with pytest.raises(MonitoringConfigurationError, match="TELEGRAM_BOT_TOKEN"):
        config.require_telegram_token()
    with pytest.raises(MonitoringConfigurationError, match="TELEGRAM_ALLOWED_CHAT_IDS"):
        config.require_allowed_chat_ids()


def test_monitoring_config_placeholder_token_and_invalid_values():
    config = MonitoringSettings(
        _env_file=None,
        telegram_bot_token="PASTE_YOUR_TELEGRAM_BOT_TOKEN_HERE",
        telegram_allowed_chat_ids="",
    )
    assert config.telegram_bot_token is None
    assert config.telegram_allowed_chat_ids == ()

    with pytest.raises(ValueError):
        MonitoringSettings(_env_file=None, telegram_allowed_chat_ids="abc")
    with pytest.raises(ValueError):
        MonitoringSettings(_env_file=None, telegram_allowed_chat_ids="0")
    with pytest.raises(ValueError):
        MonitoringSettings(_env_file=None, monitor_interval_minutes=0)
    with pytest.raises(ValueError):
        MonitoringSettings(_env_file=None, alert_trend_statuses="unknown")
    with pytest.raises(ValueError):
        MonitoringSettings(_env_file=None, alert_opportunity_categories="exceptional,unknown")
    with pytest.raises(ValueError):
        make_monitor_settings(
            alert_retry_base_seconds=10, alert_retry_max_seconds=5
        )


def test_monitoring_config_accepts_custom_thresholds():
    config = make_monitor_settings(
        alert_viral_min_confidence=0.7,
        alert_viral_min_velocity_per_hour=250,
        alert_trend_min_score=70,
        alert_trend_min_confidence=0.8,
        alert_opportunity_min_score=75,
        alert_opportunity_min_confidence=0.7,
        alert_repeat_cooldown_minutes=15,
        monitor_interval_minutes=5,
        monitor_enabled_by_default=True,
    )
    assert config.alert_viral_min_confidence == pytest.approx(0.7)
    assert config.alert_viral_min_velocity_per_hour == pytest.approx(250)
    assert config.alert_trend_min_score == pytest.approx(70)
    assert config.alert_opportunity_min_confidence == pytest.approx(0.7)
    assert config.alert_repeat_cooldown_minutes == 15
    assert config.monitor_interval_minutes == 5
    assert config.monitor_enabled_by_default is True


def test_monitor_instance_lock_prevents_second_owner_and_releases(tmp_path):
    lock_path = monitor_lock_path_for_database(tmp_path / "discovery.db")
    assert str(lock_path).endswith("discovery.db.monitor.lock")
    first = MonitorInstanceLock(lock_path)
    second = MonitorInstanceLock(lock_path)
    first.acquire()
    try:
        assert first.acquired is True
        with pytest.raises(Exception, match="already running"):
            second.acquire()
    finally:
        first.release()
    assert first.acquired is False
    second.acquire()
    try:
        assert second.acquired is True
    finally:
        second.release()
