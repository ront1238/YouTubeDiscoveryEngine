from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from discovery.monitoring.store import MonitorStore
from discovery.monitoring.telegram import TelegramError, safe_telegram_error
from discovery.timeutils import to_utc, utc_now

if TYPE_CHECKING:  # pragma: no cover
    from discovery.monitoring.telegram import TelegramBotClient

CommandHandler = Callable[[int, str, list[str], dict], None]


def parse_command(text: object) -> tuple[str, list[str]] | None:
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split()
    if not parts:
        return None
    command = parts[0].split("@", 1)[0].lower()
    if len(command) < 2:
        return None
    return command, parts[1:]


class TelegramPoller:
    """Long-polling Telegram update loop with persistent duplicate protection."""

    def __init__(
        self,
        *,
        client: "TelegramBotClient",
        store: MonitorStore,
        allowed_chat_ids: tuple[int, ...],
        command_handler: CommandHandler,
        stop_event: threading.Event,
        clock: Callable[[], datetime] = utc_now,
        logger: Callable[[str], None] | None = None,
        poll_timeout_seconds: int = 25,
        backoff_base_seconds: float = 1.0,
        backoff_max_seconds: float = 60.0,
        proxy_url: str | None = None,
    ) -> None:
        self.client = client
        self.store = store
        self.allowed_chat_ids = frozenset(int(item) for item in allowed_chat_ids)
        self.command_handler = command_handler
        self.stop_event = stop_event
        self._clock = clock
        self._logger = logger or (lambda message: None)
        self.poll_timeout_seconds = int(poll_timeout_seconds)
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self.backoff_max_seconds = max(0.0, float(backoff_max_seconds))
        self._proxy_url = proxy_url

    def _safe_error(self, exc: BaseException) -> str:
        return safe_telegram_error(exc, proxy_url=self._proxy_url)

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def _log(self, message: str) -> None:
        try:
            self._logger(message)
        except Exception:
            pass

    def process_update(self, update: dict) -> bool:
        """Parse and handle one update. Returns True when a new update was claimed."""

        update_id = update.get("update_id")
        if not isinstance(update_id, int) or isinstance(update_id, bool):
            return False
        message = update.get("message")
        chat_id: int | None = None
        parsed: tuple[str, list[str]] | None = None
        if isinstance(message, dict):
            chat = message.get("chat")
            if isinstance(chat, dict) and isinstance(chat.get("id"), int):
                chat_id = int(chat["id"])
            parsed = parse_command(message.get("text"))
        command = parsed[0] if parsed is not None else None
        claimed = self.store.claim_update(
            update_id,
            chat_id=chat_id,
            command=command,
            processed_at=self._now(),
        )
        if not claimed:
            return False
        if parsed is None or chat_id is None:
            return False
        if chat_id not in self.allowed_chat_ids:
            self._log(
                f"Telegram command {command!r} ignored from unauthorized chat_id={chat_id}"
            )
            return False
        command, args = parsed
        self.command_handler(chat_id, command, args, update)
        return True

    def run(self) -> None:
        max_id = self.store.get_max_update_id()
        offset = max_id + 1 if max_id is not None else None
        backoff = self.backoff_base_seconds
        while not self.stop_event.is_set():
            try:
                updates = self.client.get_updates(
                    offset=offset,
                    timeout=self.poll_timeout_seconds,
                )
                backoff = self.backoff_base_seconds
                for update in updates:
                    if self.stop_event.is_set():
                        break
                    update_id = update.get("update_id")
                    if isinstance(update_id, int) and not isinstance(update_id, bool):
                        offset = update_id + 1 if offset is None else max(offset, update_id + 1)
                    try:
                        self.process_update(update)
                    except Exception as exc:
                        self._log(
                            "Telegram update handler error: "
                            + self._safe_error(exc)
                        )
            except TelegramError as exc:
                message = self._safe_error(exc)
                self._log("Telegram polling error: " + message)
                try:
                    self.store.record_telegram_error(message, at=self._now())
                except Exception:
                    pass
                if self.stop_event.wait(backoff):
                    break
                backoff = min(
                    self.backoff_max_seconds,
                    max(backoff * 2.0, self.backoff_base_seconds),
                )
            except Exception as exc:
                message = self._safe_error(exc)
                self._log("Telegram polling unexpected error: " + message)
                try:
                    self.store.record_telegram_error(message, at=self._now())
                except Exception:
                    pass
                if self.stop_event.wait(backoff):
                    break
                backoff = min(
                    self.backoff_max_seconds,
                    max(backoff * 2.0, self.backoff_base_seconds),
                )
