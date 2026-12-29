from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from discovery.config import Settings
from discovery.monitoring import (
    MonitoringSettings,
    TelegramAPIError,
    TelegramTransportError,
)

UTC = timezone.utc


def make_monitor_settings(**overrides) -> MonitoringSettings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "telegram_bot_token": "12345:TEST_TOKEN_SECRET",
        "telegram_allowed_chat_ids": "1001",
        "monitor_interval_minutes": 30,
        "monitor_enabled_by_default": False,
        "telegram_poll_timeout_seconds": 0,
        "alert_retry_base_seconds": 0,
        "alert_retry_max_seconds": 10,
    }
    defaults.update(overrides)
    return MonitoringSettings(**defaults)


def make_monitor_youtube_settings(**overrides) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "youtube_api_key": "test-youtube-key",
        "database_path": "unused-monitor-test.db",
        "max_search_queries": 1,
        "max_pages_per_query": 1,
        "max_results_per_query": 25,
        "lookback_days": 14,
        "refresh_video_limit": 100,
        "channel_refresh_limit": 100,
        "snapshot_dedup_minutes": 15,
        "search_daily_limit": 100,
        "general_daily_limit": 10000,
        "short_max_seconds": 180,
    }
    defaults.update(overrides)
    return Settings(**defaults)


class FakeTelegramClient:
    """In-memory Telegram Bot API double for monitor tests (no network)."""

    def __init__(
        self,
        *,
        updates: list[dict] | None = None,
        username: str = "test_monitor_bot",
        send_errors: list[Exception | None] | None = None,
        fail_me: Exception | None = None,
        empty_poll_delay: float = 0.002,
    ) -> None:
        self.updates = list(updates or [])
        self.username = username
        self.send_errors = list(send_errors or [])
        self.fail_me = fail_me
        self.empty_poll_delay = empty_poll_delay
        self.sent: list[dict[str, object]] = []
        self.send_attempts: list[dict[str, object]] = []
        self.get_updates_calls: list[dict[str, object]] = []
        self.get_me_calls = 0
        self.closed = False
        self._lock = threading.Lock()

    def get_me(self):
        self.get_me_calls += 1
        if self.fail_me is not None:
            raise self.fail_me
        return {"id": 1, "is_bot": True, "username": self.username}

    def get_updates(self, *, offset=None, timeout=25, allowed_updates=("message",)):
        self.get_updates_calls.append({"offset": offset, "timeout": timeout})
        if offset is not None:
            matching = [
                dict(item)
                for item in self.updates
                if isinstance(item.get("update_id"), int)
                and item["update_id"] >= offset
            ]
        else:
            matching = [dict(item) for item in self.updates]
        if matching:
            return matching
        if self.empty_poll_delay > 0:
            time.sleep(self.empty_poll_delay)
        return []

    def send_message(self, chat_id, text, **kwargs):
        with self._lock:
            attempt = {
                "chat_id": int(chat_id),
                "text": str(text),
                "parse_mode": kwargs.get("parse_mode"),
                "at": time.monotonic(),
            }
            self.send_attempts.append(attempt)
            error = self.send_errors.pop(0) if self.send_errors else None
            if error is not None:
                raise error
            message_id = len(self.sent) + 1
            response = {
                "chat_id": int(chat_id),
                "text": str(text),
                "parse_mode": kwargs.get("parse_mode"),
                "message_id": message_id,
            }
            self.sent.append(response)
            return {"message_id": message_id, **response}

    def close(self):
        self.closed = True


def make_update(
    update_id: int,
    chat_id: int | None,
    text: str,
    *,
    username: str = "test_monitor_bot",
) -> dict:
    message = {
        "message_id": update_id + 100,
        "from": {"id": chat_id or 0, "is_bot": False, "first_name": "Tester"},
        "text": text,
    }
    if chat_id is not None:
        message["chat"] = {"id": chat_id, "type": "private"}
    return {"update_id": update_id, "message": message}


def transport_error(message: str = "network timeout") -> TelegramTransportError:
    return TelegramTransportError(message, retryable=True)


def api_error(status: int = 429, message: str = "Too Many Requests") -> TelegramAPIError:
    return TelegramAPIError(
        f"Telegram sendMessage error {status}: {message}",
        status_code=status,
        error_code=status,
        retryable=status == 429 or status >= 500,
    )
