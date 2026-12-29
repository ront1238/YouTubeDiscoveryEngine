from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from discovery.analytics import AnalyticsConfig, AnalyticsEngine
from discovery.collector import Collector
from discovery.collector.errors import AuthenticationError, QuotaExceededError
from discovery.collector.quota import QuotaManager, quota_day_bounds
from discovery.config import Settings
from discovery.database import Repository
from discovery.monitoring.alerts import (
    ALERT_OPPORTUNITY,
    ALERT_TREND,
    ALERT_TYPES,
    ALERT_VIRAL,
    AlertCandidate,
    AlertEngine,
    truncate_message,
)
from discovery.monitoring.bot import TelegramPoller
from discovery.monitoring.config import MonitoringSettings
from discovery.monitoring.lock import (
    MonitorInstanceLock,
    monitor_lock_path_for_database,
)
from discovery.monitoring.store import MonitorStore
from discovery.monitoring.telegram import TelegramError, safe_telegram_error
from discovery.opportunities import OpportunityConfig, OpportunityEngine
from discovery.redaction import safe_error_message
from discovery.timeutils import to_utc
from discovery.trends import TrendConfig, TrendEngine

STARTUP_CHECK_VIDEO_ID = "dQw4w9WgXcQ"
ALERT_TYPE_LABEL = {
    ALERT_VIRAL: "VIRAL VIDEO",
    ALERT_TREND: "EMERGING TREND",
    ALERT_OPPORTUNITY: "OPPORTUNITY",
}


class MonitorRuntime:
    """Local continuous monitoring runtime with Telegram command control.

    The monitor cycle uses the existing Collector, AnalyticsEngine, TrendEngine
    and OpportunityEngine unchanged. Telegram polling runs in a separate thread
    so commands remain responsive while a cycle is executing; only the monitor
    thread executes cycles, and the instance lock prevents a second process.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        monitoring: MonitoringSettings,
        repository: Repository,
        store: MonitorStore,
        youtube_client: object,
        telegram_client: object,
        clock: Callable[[], datetime] | None = None,
        logger: Callable[[str], None] | None = None,
        analytics_config: AnalyticsConfig | None = None,
        trend_config: TrendConfig | None = None,
        opportunity_config: OpportunityConfig | None = None,
        interval_seconds: float | None = None,
        max_cycles: int | None = None,
        instance_lock: MonitorInstanceLock | None = None,
        poller_backoff_seconds: float = 1.0,
    ) -> None:
        self.settings = settings
        self.monitoring = monitoring
        self.repository = repository
        self.store = store
        self.youtube_client = youtube_client
        self.telegram_client = telegram_client
        self._clock = clock if clock is not None else repository.now
        self._logger = logger
        self.analytics_config = analytics_config or AnalyticsConfig()
        self.trend_config = trend_config or TrendConfig()
        self.opportunity_config = opportunity_config or OpportunityConfig()
        self._interval_seconds = (
            float(interval_seconds)
            if interval_seconds is not None
            else float(monitoring.monitor_interval_minutes) * 60.0
        )
        self._max_cycles = max_cycles
        self._instance_lock = instance_lock
        self._poller_backoff_seconds = max(0.0, float(poller_backoff_seconds))

        self._shutdown_event = threading.Event()
        self._wake_event = threading.Event()
        self._active_event = threading.Event()
        self._cycle_lock = threading.Lock()
        self._poller_thread: threading.Thread | None = None
        self._poller: TelegramPoller | None = None
        self._initialized = False

    # --------------------------------------------------------------- helpers

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def _log(self, message: str) -> None:
        # Regex-based token redaction is applied even if a caller supplied an
        # unsanitized Telegram transport error.
        from discovery.monitoring.telegram import redact_telegram_text

        text = redact_telegram_text(message)[:2000]
        if self._logger is not None:
            self._logger(text)
        else:
            print(f"[{self._now().isoformat()}] {text}", flush=True)

    @property
    def is_active(self) -> bool:
        return self._active_event.is_set()

    def _should_stop(self) -> bool:
        return self._shutdown_event.is_set() or not self._active_event.is_set()

    def _api_key(self) -> object:
        return getattr(self.youtube_client, "api_key", None)

    def _safe_youtube_error(self, exc: BaseException) -> str:
        return safe_error_message(exc, self._api_key())

    def _safe_telegram_error(self, exc: BaseException) -> str:
        try:
            proxy_url = self.monitoring.get_telegram_proxy_url()
        except Exception:
            proxy_url = None
        return safe_telegram_error(exc, proxy_url=proxy_url)

    # ------------------------------------------------------------ lifecycle

    def initialize(self) -> dict[str, object]:
        if self._initialized:
            return self.store.get_state()
        now = self._now()
        existed = self.store.state_exists()
        self.store.recover_stale_cycles(now=now)
        state = self.store.get_state()
        if existed:
            active = bool(state.get("monitoring_active"))
        else:
            active = bool(self.monitoring.monitor_enabled_by_default)
        if active:
            self._active_event.set()
        else:
            self._active_event.clear()
        updates: dict[str, object] = {
            "settings_snapshot": self.monitoring.public_settings(),
            "next_cycle_at": None,
        }
        if not existed:
            updates["monitoring_active"] = active
        state = self.store.update_state(**updates)
        self._initialized = True
        self._log(
            "Monitor initialized: "
            f"active={active}, interval={self.monitoring.monitor_interval_minutes}m, "
            f"allowed_chats={len(self.monitoring.telegram_allowed_chat_ids)}"
        )
        return state

    def activate(self, *, command: str = "/start", at: datetime | None = None) -> bool:
        if not self._initialized:
            self.initialize()
        was_active = self._active_event.is_set()
        self._active_event.set()
        self.store.set_active(True, command=command, at=at or self._now())
        self._wake_event.set()
        if not was_active:
            self._log("Monitoring activated")
        return not was_active

    def deactivate(self, *, command: str = "/stop", at: datetime | None = None) -> bool:
        if not self._initialized:
            self.initialize()
        was_active = self._active_event.is_set()
        self._active_event.clear()
        self.store.set_active(False, command=command, at=at or self._now())
        self._wake_event.set()
        if was_active:
            self._log("Monitoring deactivated; bot remains available for commands")
        return was_active

    def request_shutdown(self) -> None:
        self._shutdown_event.set()
        self._wake_event.set()

    def close(self) -> None:
        self.request_shutdown()
        self._stop_poller()
        for client in (self.telegram_client, self.youtube_client):
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    # --------------------------------------------------------- availability

    def check_telegram_availability(self) -> dict[str, object]:
        try:
            me = self.telegram_client.get_me()
            username = me.get("username") if isinstance(me, Mapping) else None
            return {"ok": True, "username": username, "error": None}
        except Exception as exc:
            return {
                "ok": False,
                "username": None,
                "error": self._safe_telegram_error(exc),
            }

    def check_youtube_availability(self) -> dict[str, object]:
        now = self._now()
        run_id = self.repository.start_run("monitor_check", started_at=now)
        quota = QuotaManager(
            self.repository,
            run_id,
            now=now,
            search_daily_limit=self.settings.search_daily_limit,
            general_daily_limit=self.settings.general_daily_limit,
        )
        old_callback = getattr(self.youtube_client, "on_request", None)
        try:
            try:
                setattr(self.youtube_client, "on_request", quota.reserve)
            except (AttributeError, TypeError):
                pass
            self.youtube_client.get_videos([STARTUP_CHECK_VIDEO_ID])  # type: ignore[attr-defined]
            self.repository.finish_run(
                run_id, status="completed", finished_at=self._now()
            )
            return {
                "ok": True,
                "quota_exhausted": False,
                "error": None,
                "error_type": None,
            }
        except QuotaExceededError as exc:
            message = self._safe_youtube_error(exc)
            try:
                self.repository.finish_run(
                    run_id, status="failed", error=message, finished_at=self._now()
                )
            except Exception:
                pass
            return {
                "ok": False,
                "quota_exhausted": True,
                "error": message,
                "error_type": type(exc).__name__,
            }
        except Exception as exc:
            message = self._safe_youtube_error(exc)
            try:
                self.repository.finish_run(
                    run_id, status="failed", error=message, finished_at=self._now()
                )
            except Exception:
                pass
            return {
                "ok": False,
                "quota_exhausted": isinstance(exc, QuotaExceededError),
                "error": message,
                "error_type": type(exc).__name__,
            }
        finally:
            try:
                setattr(self.youtube_client, "on_request", old_callback)
            except (AttributeError, TypeError):
                pass

    # --------------------------------------------------------- telegram loop

    def handle_telegram_command(
        self, chat_id: int, command: str, args: list[str], update: dict
    ) -> None:
        if int(chat_id) not in set(self.monitoring.telegram_allowed_chat_ids):
            return
        now = self._now()
        if command == "/start":
            activated = self.activate(command="/start", at=now)
            text = (
                "Мониторинг запущен. Первый цикл начнётся сразу; уведомления будут "
                "приходить в этот чат. /stop — остановить, /status — состояние."
                if activated
                else "Мониторинг уже запущен. /status — состояние, /stop — остановить."
            )
            self._reply(chat_id, text)
            return
        if command == "/stop":
            was_active = self.deactivate(command="/stop", at=now)
            text = (
                "Мониторинг остановлен. Telegram-бот остаётся доступен для команд; "
                "текущий шаг цикла (если он выполнялся) завершится без запуска следующего. "
                "/start — возобновить."
                if was_active
                else "Мониторинг уже остановлен. /start — возобновить."
            )
            self._reply(chat_id, text)
            return
        if command == "/status":
            self._reply(chat_id, self._status_text())
            return
        if command == "/help":
            self._reply(chat_id, self._help_text())
            return
        if command == "/last":
            limit = 5
            if args:
                try:
                    limit = max(1, min(10, int(args[0])))
                except ValueError:
                    limit = 5
            self._reply(chat_id, self._last_text(limit))
            return
        if command == "/stats":
            self._reply(chat_id, self._stats_text())
            return
        if command == "/patterns":
            self._reply(chat_id, self._patterns_text())
            return
        self._reply(chat_id, "Неизвестная команда.\n\n" + self._help_text())

    def _reply(self, chat_id: int, text: str) -> None:
        message = truncate_message(text, self.monitoring.monitor_message_max_chars)
        try:
            self.telegram_client.send_message(int(chat_id), message)  # type: ignore[attr-defined]
        except Exception as exc:
            error = self._safe_telegram_error(exc)
            self._log(f"Telegram reply failed for chat_id={chat_id}: {error}")
            try:
                self.store.record_telegram_error(error, at=self._now())
            except Exception:
                pass

    @staticmethod
    def _fmt_dt(value: object) -> str:
        from discovery.timeutils import parse_utc

        parsed = parse_utc(value) if isinstance(value, (datetime, str)) else None
        return parsed.strftime("%Y-%m-%d %H:%M UTC") if parsed is not None else "н/д"

    def _help_text(self) -> str:
        return "\n".join(
            [
                "Команды мониторинга:",
                "/start — запустить непрерывный мониторинг",
                "/stop — остановить мониторинг (бот продолжает работать)",
                "/status — состояние системы и последнего цикла",
                "/last — последние отправленные находки",
                "/stats — накопленная статистика работы",
                "/patterns — подтверждённые общие закономерности",
                "/help — эта справка",
                f"Интервал цикла: {self.monitoring.monitor_interval_minutes} мин.",
            ]
        )

    def _status_text(self) -> str:
        state = self.store.get_state()
        pending = self.store.count_pending_alerts()
        active = self.is_active and bool(state.get("monitoring_active"))
        lines = [
            "СТАТУС МОНИТОРИНГА",
            f"Мониторинг: {'ЗАПУЩЕН' if active else 'ОСТАНОВЛЕН'}",
            f"Интервал: {self.monitoring.monitor_interval_minutes} мин.",
            f"Последняя команда: {state.get('last_command') or 'н/д'} "
            f"({self._fmt_dt(state.get('last_command_at'))})",
            f"Последний цикл: {state.get('last_cycle_status') or 'ещё не запускался'}",
            f"Начат: {self._fmt_dt(state.get('last_cycle_started_at'))}",
            f"Завершён: {self._fmt_dt(state.get('last_cycle_finished_at'))}",
            f"Последний успешный сбор: {self._fmt_dt(state.get('last_successful_collection_at'))}",
            f"Следующий цикл: {self._fmt_dt(state.get('next_cycle_at'))}",
            f"Циклов всего: {state.get('cycles_total') or 0} "
            f"(ошибок: {state.get('cycles_failed') or 0})",
            f"Алертов отправлено: {state.get('alerts_sent_total') or 0} "
            f"(ошибок отправки: {state.get('alerts_failed_total') or 0})",
            f"В очереди алертов: событий {pending['events']}, доставок {pending['deliveries']}",
        ]
        if state.get("quota_blocked_until"):
            lines.append(
                f"YouTube сбор приостановлен по квоте ({state.get('quota_blocked_kind') or 'quota'}) "
                f"до {self._fmt_dt(state.get('quota_blocked_until'))}"
            )
        if state.get("last_error"):
            lines.append(f"Последняя ошибка: {state.get('last_error')}")
        if state.get("last_telegram_error"):
            lines.append(
                f"Последняя ошибка Telegram ({self._fmt_dt(state.get('last_telegram_error_at'))}): "
                f"{state.get('last_telegram_error')}"
            )
        return "\n".join(lines)

    def _stats_text(self) -> str:
        stats = self.store.get_stats()
        lines = [
            "СТАТИСТИКА МОНИТОРИНГА",
            f"Циклов: {stats.get('cycles_total') or 0} "
            f"(ошибок: {stats.get('cycles_failed') or 0})",
            f"Видео найдено: {stats.get('videos_found_total') or 0}, "
            f"новых: {stats.get('videos_new_total') or 0}, "
            f"обновлено: {stats.get('videos_updated_total') or 0}",
            f"Событий-алертов создано: {stats.get('alerts_created_total') or 0}",
            f"Событий-алертов доставлено: {stats.get('alerts_sent_events_total') or 0}",
            f"Доставок отправлено: {stats.get('alerts_sent_total') or 0}, "
            f"ошибок отправки: {stats.get('alerts_failed_total') or 0}, "
            f"в очереди: {stats.get('alerts_pending_deliveries') or 0}",
            f"Последний цикл: {stats.get('last_cycle_status') or 'н/д'} "
            f"({self._fmt_dt(stats.get('last_cycle_finished_at'))})",
            f"Последний успешный сбор: {self._fmt_dt(stats.get('last_successful_collection_at'))}",
            f"Последний алерт: {self._fmt_dt(stats.get('last_alert_at'))}",
        ]
        if stats.get("last_error"):
            lines.append(f"Последняя ошибка: {stats.get('last_error')}")
        return "\n".join(lines)

    def _patterns_text(self) -> str:
        summary = self.store.get_common_denominator(limit=5)
        if not summary or not summary.get("patterns"):
            return (
                "ПОДТВЕРЖДЁННЫЕ ЗАКОНОМЕРНОСТИ\n"
                "Пока нет подтверждённых ассоциаций по нескольким видео и каналам."
            )
        from discovery.monitoring.alerts import _PATTERN_FEATURE_LABELS

        lines = ["ПОДТВЕРЖДЁННЫЕ ЗАКОНОМЕРНОСТИ (ассоциации, не доказанная причина)"]
        for index, item in enumerate(summary.get("patterns") or [], start=1):
            feature = str(item.get("feature_name") or "")
            label = _PATTERN_FEATURE_LABELS.get(feature, feature.replace("_", " "))
            direction = str(item.get("direction") or "")
            relation = "чаще/выше у быстрорастущих" if direction == "positive" else "реже/ниже у быстрорастущих"
            lines.append(
                f"{index}. {label}: {relation} "
                f"(видео {item.get('supporting_videos')}, каналы {item.get('supporting_channels')}, "
                f"ниши {item.get('niche_count')})"
            )
        return "\n".join(lines)

    def _last_text(self, limit: int) -> str:
        alerts = self.store.list_recent_sent_alerts(limit=limit)
        if not alerts:
            return "Отправленных находок пока нет."
        lines = [f"ПОСЛЕДНИЕ НАХОДКИ ({len(alerts)}):"]
        for index, alert in enumerate(alerts, start=1):
            alert_type = str(alert.get("alert_type") or "")
            label = ALERT_TYPE_LABEL.get(alert_type, alert_type)
            lines.append(
                f"{index}. [{label}] {alert.get('title') or alert.get('entity_id')} — "
                f"{self._fmt_dt(alert.get('sent_at'))}"
            )
            metrics = alert.get("metrics")
            links: list[str] = []
            if isinstance(metrics, Mapping):
                raw_links = metrics.get("example_links")
                if isinstance(raw_links, list):
                    links.extend(str(item) for item in raw_links if item)
                if metrics.get("video_url"):
                    links.append(str(metrics["video_url"]))
            links = list(dict.fromkeys(links))
            for link in links[:3]:
                lines.append(f"   {link}")
        return "\n".join(lines)

    # ----------------------------------------------------------- polling

    def _start_poller(self) -> None:
        if self._poller_thread is not None and self._poller_thread.is_alive():
            return
        self._poller = TelegramPoller(
            client=self.telegram_client,  # type: ignore[arg-type]
            store=self.store,
            allowed_chat_ids=self.monitoring.telegram_allowed_chat_ids,
            command_handler=self.handle_telegram_command,
            stop_event=self._shutdown_event,
            clock=self._clock,
            logger=self._log,
            poll_timeout_seconds=self.monitoring.telegram_poll_timeout_seconds,
            backoff_base_seconds=self._poller_backoff_seconds,
            proxy_url=self.monitoring.get_telegram_proxy_url(),
        )
        self._poller_thread = threading.Thread(
            target=self._poller.run,
            name="telegram-poller",
            daemon=True,
        )
        self._poller_thread.start()

    def _stop_poller(self) -> None:
        thread = self._poller_thread
        if thread is None:
            return
        self._poller_thread = None
        thread.join(timeout=2.0)

    # --------------------------------------------------------------- run

    def run(self) -> None:
        self._shutdown_event.clear()
        lock = self._instance_lock
        already_acquired = bool(lock is not None and lock.acquired)
        if lock is None:
            database_path = str(self.repository.db.url.database or ":memory:")
            lock = MonitorInstanceLock(
                monitor_lock_path_for_database(database_path), clock=self._clock
            )
        if not already_acquired:
            lock.acquire()
        try:
            self.initialize()
            self._start_poller()
            cycles_run = 0
            while not self._shutdown_event.is_set():
                if not self._active_event.is_set():
                    self._wake_event.wait(0.5)
                    self._wake_event.clear()
                    continue
                if self._max_cycles is not None and cycles_run >= self._max_cycles:
                    break
                self.run_cycle(trigger="scheduled")
                cycles_run += 1
                if self._max_cycles is not None and cycles_run >= self._max_cycles:
                    break
                if self._shutdown_event.is_set():
                    break
                if not self._active_event.is_set():
                    continue
                deadline = self._now() + timedelta(seconds=self._interval_seconds)
                self.store.set_next_cycle_at(deadline)
                self._wait_interval(self._interval_seconds)
                if self._shutdown_event.is_set():
                    break
        finally:
            self._shutdown_event.set()
            self._wake_event.set()
            self._stop_poller()
            if not already_acquired:
                lock.release()

    def _wait_interval(self, seconds: float) -> None:
        if seconds <= 0:
            return
        target = time.monotonic() + float(seconds)
        while not self._should_stop():
            remaining = target - time.monotonic()
            if remaining <= 0:
                return
            if self._wake_event.wait(remaining):
                self._wake_event.clear()

    # --------------------------------------------------------- cycle steps

    @staticmethod
    def _merge_run_counts(target: dict[str, int], run: Mapping[str, object]) -> None:
        for key in (
            "videos_found",
            "videos_new",
            "videos_updated",
            "channels_processed",
        ):
            value = run.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                target[key] = target.get(key, 0) + value

    @staticmethod
    def _run_error_text(run: Mapping[str, object]) -> str:
        errors = run.get("errors")
        if isinstance(errors, list) and errors:
            return "; ".join(str(item) for item in errors)
        return str(run.get("error") or "collection run failed")

    @staticmethod
    def _run_has_error_type(run: Mapping[str, object], error_type: str) -> bool:
        text = MonitorRuntime._run_error_text(run).lower()
        marker = error_type.lower()
        if marker in text:
            return True
        if error_type == "QuotaExceededError":
            return "local quota guard" in text or "quotaexceeded" in text
        return False

    @staticmethod
    def _quota_kind_from_text(text: str, *, default: str = "api") -> str:
        lowered = text.lower()
        kinds: list[str] = []
        if "search" in lowered:
            kinds.append("search")
        if "general" in lowered or "videos.list" in lowered or "channels.list" in lowered:
            kinds.append("general")
        if not kinds:
            return default
        return "+".join(sorted(kinds))

    def _preflight_quota(self, now: datetime) -> dict[str, object]:
        day_start, day_end = quota_day_bounds(now)
        try:
            usage = self.repository.get_api_usage(day_start, day_end)
            search_calls = int(usage.search_list_calls)
            general_calls = int(usage.general_calls)
        except Exception:
            search_calls = 0
            general_calls = 0
        return {
            "day_start": day_start,
            "day_end": day_end,
            "search_calls": search_calls,
            "general_calls": general_calls,
            "search_blocked": search_calls >= self.settings.search_daily_limit,
            "general_blocked": general_calls >= self.settings.general_daily_limit,
        }

    def _ordered_candidates(
        self, candidates: Iterable[AlertCandidate]
    ) -> list[AlertCandidate]:
        groups: dict[str, list[AlertCandidate]] = {kind: [] for kind in ALERT_TYPES}
        for candidate in candidates:
            groups.setdefault(candidate.alert_type, []).append(candidate)
        for group in groups.values():
            group.sort(key=lambda item: item.priority, reverse=True)
        ordered: list[AlertCandidate] = []
        while any(groups.values()):
            for kind in (*ALERT_TYPES, *sorted(set(groups) - set(ALERT_TYPES))):
                if groups.get(kind):
                    ordered.append(groups[kind].pop(0))
        return ordered

    def _dispatch_alerts(
        self,
        candidates: Iterable[AlertCandidate],
        *,
        cycle_id: int,
        now: datetime,
    ) -> dict[str, object]:
        chat_ids = list(self.monitoring.telegram_allowed_chat_ids)
        max_alerts = int(self.monitoring.monitor_max_alerts_per_cycle)
        due = self.store.list_due_alert_deliveries(now=now, limit=max_alerts)
        send_queue: list[dict[str, object]] = list(due)
        retry_event_keys = {str(item.get("event_key")) for item in due}
        remaining_slots = max(0, max_alerts - len(retry_event_keys))
        created = 0
        common_denominator_digest: str | None = None
        if remaining_slots > 0:
            engine = AlertEngine(self.monitoring)
            for candidate in self._ordered_candidates(candidates):
                if remaining_slots <= 0 or self._should_stop():
                    break
                if self.store.get_open_alert_deliveries(candidate.alert_key):
                    # Existing pending event will be retried in a later cycle;
                    # never create a second delivery for the same alert.
                    continue
                state = self.store.get_alert_state(candidate.alert_key)
                if not engine.should_create_event(candidate, state, now=now):
                    continue
                event = self.store.create_alert_event(
                    alert_key=candidate.alert_key,
                    alert_type=candidate.alert_type,
                    entity_id=candidate.entity_id,
                    title=candidate.title,
                    message_text=candidate.message,
                    metrics=candidate.metrics,
                    chat_ids=chat_ids,
                    now=now,
                    cycle_id=cycle_id,
                )
                if event["created"]:
                    created += 1
                    remaining_slots -= 1
                    send_queue.extend(event["deliveries"])
                    candidate_digest = candidate.metrics.get("common_denominator_digest")
                    if candidate_digest:
                        common_denominator_digest = str(candidate_digest)

        sent = 0
        failed = 0
        errors: list[str] = []
        allowed_chats = {int(item) for item in chat_ids}
        for delivery in send_queue:
            if self._should_stop():
                break
            chat_id = int(delivery["chat_id"])
            if chat_id not in allowed_chats:
                try:
                    self.store.cancel_alert_delivery(
                        int(delivery["id"]),
                        reason="chat_id is no longer in TELEGRAM_ALLOWED_CHAT_IDS",
                        cancelled_at=self._now(),
                    )
                except Exception:
                    pass
                self._log(
                    "Pending alert cancelled for chat_id not in allowed list: "
                    f"{chat_id}"
                )
                continue
            try:
                result = self.telegram_client.send_message(  # type: ignore[attr-defined]
                    chat_id,
                    str(delivery["message_text"]),
                    **(
                        {"parse_mode": "HTML"}
                        if str(delivery.get("alert_type") or "") == ALERT_VIRAL
                        else {}
                    ),
                )
                message_id = (
                    result.get("message_id") if isinstance(result, Mapping) else None
                )
                self.store.mark_alert_sent(
                    int(delivery["id"]),
                    sent_at=self._now(),
                    message_id=message_id,
                )
                sent += 1
            except Exception as exc:
                error = self._safe_telegram_error(exc)
                attempts = int(delivery.get("attempts") or 0) + 1
                base = float(self.monitoring.alert_retry_base_seconds)
                cap = float(self.monitoring.alert_retry_max_seconds)
                delay = min(cap, base * (2 ** max(0, attempts - 1))) if base > 0 else 0.0
                if isinstance(exc, TelegramError):
                    if exc.retry_after is not None:
                        delay = max(delay, float(exc.retry_after))
                    if not exc.retryable:
                        delay = max(delay, cap)
                delay = min(cap, delay) if cap > 0 else delay
                attempted_at = self._now()
                next_attempt = attempted_at + timedelta(seconds=delay)
                try:
                    self.store.mark_alert_attempt_failed(
                        int(delivery["id"]),
                        error=error,
                        failed_at=attempted_at,
                        next_attempt_at=next_attempt,
                    )
                except Exception as store_exc:
                    self._log(
                        "Failed to persist alert delivery failure: "
                        + safe_error_message(store_exc)
                    )
                failed += 1
                errors.append(error)
                try:
                    self.store.record_telegram_error(error, at=attempted_at)
                except Exception:
                    pass
                self._log(
                    f"Telegram alert send failed (delivery_id={delivery.get('id')}, "
                    f"attempt={attempts}): {error}"
                )
        return {
            "created": created,
            "sent": sent,
            "failed": failed,
            "errors": errors,
            "common_denominator_digest": common_denominator_digest,
        }

    def _notify_quota(
        self,
        *,
        quota_kind: str,
        started: datetime,
        quota_parts: set[str],
    ) -> tuple[int, list[str]]:
        day_start, day_end = quota_day_bounds(started)
        day_key = day_start.date().isoformat()
        state = self.store.get_state()
        if (
            state.get("last_quota_notice_day") == day_key
            and state.get("last_quota_notice_kind") == quota_kind
        ):
            return 0, []
        preflight = self._preflight_quota(started)
        labels = {
            "search": "search.list",
            "general": "videos.list/channels.list",
            "api": "YouTube API",
            "search+general": "search.list и videos.list/channels.list",
            "general+search": "search.list и videos.list/channels.list",
        }
        label = labels.get(quota_kind, quota_kind)
        text = "\n".join(
            [
                "⚠️ YouTube quota: сбор приостановлен",
                f"Исчерпан лимит: {label}.",
                (
                    f"Локальный расход: search.list {preflight['search_calls']}/"
                    f"{self.settings.search_daily_limit}, general "
                    f"{preflight['general_calls']}/{self.settings.general_daily_limit}."
                ),
                f"Сброс квоты YouTube: полночь America/Los_Angeles "
                f"({day_end.strftime('%Y-%m-%d %H:%M UTC')}).",
                "Offline Analytics/Trends/Opportunities и алерты по уже собранным данным продолжают работать.",
            ]
        )
        sent = 0
        errors: list[str] = []
        for chat_id in self.monitoring.telegram_allowed_chat_ids:
            if self._should_stop():
                break
            try:
                self.telegram_client.send_message(  # type: ignore[attr-defined]
                    int(chat_id),
                    truncate_message(text, self.monitoring.monitor_message_max_chars),
                )
                sent += 1
            except Exception as exc:
                error = self._safe_telegram_error(exc)
                errors.append(error)
                try:
                    self.store.record_telegram_error(error, at=self._now())
                except Exception:
                    pass
                self._log(f"Telegram quota notice failed: {error}")
        if sent > 0:
            self.store.update_state(
                last_quota_notice_day=day_key,
                last_quota_notice_kind=quota_kind,
            )
        return sent, errors

    def run_cycle(self, *, trigger: str = "scheduled") -> dict[str, object] | None:
        if not self._initialized:
            self.initialize()
        if not self._active_event.is_set():
            return None
        if not self._cycle_lock.acquire(blocking=False):
            self._log("Cycle already running; overlapping trigger skipped")
            return None
        cycle_id: int | None = None
        old_callback = getattr(self.youtube_client, "on_request", None)
        try:
            started = self._now()
            cycle_id = self.store.start_cycle(started_at=started, trigger=trigger)
            self._log(f"Monitor cycle #{cycle_id} started (trigger={trigger})")
            counts = {
                "videos_found": 0,
                "videos_new": 0,
                "videos_updated": 0,
                "channels_processed": 0,
            }
            youtube_errors: list[str] = []
            telegram_errors: list[str] = []
            cycle_errors: list[str] = []
            quota_parts: set[str] = set()
            quota_exhausted = False
            collection_succeeded = False
            fatal_youtube = False
            stopped = False
            as_of: datetime | None = None

            collector = Collector(
                self.youtube_client,
                self.repository,
                self.settings,
                clock=self._clock,
            )

            # 1. Discovery (search.list bucket + general bucket for details).
            if self._should_stop():
                stopped = True
            else:
                preflight = self._preflight_quota(started)
                if preflight["search_blocked"]:
                    quota_parts.add("search")
                if preflight["general_blocked"]:
                    quota_parts.add("general")
                if preflight["search_blocked"] or preflight["general_blocked"]:
                    quota_exhausted = True
                    self._log(
                        "Discovery skipped by local YouTube quota guard: "
                        f"search={preflight['search_calls']}/{self.settings.search_daily_limit}, "
                        f"general={preflight['general_calls']}/{self.settings.general_daily_limit}"
                    )
                else:
                    try:
                        run = collector.discover()
                        self._merge_run_counts(counts, run)
                        if self._run_has_error_type(run, "QuotaExceededError"):
                            quota_exhausted = True
                            error_text = self._run_error_text(run)
                            kind = self._quota_kind_from_text(error_text, default="search")
                            quota_parts.update(kind.split("+"))
                            self._log("Discovery hit YouTube quota: " + error_text[:500])
                        elif self._run_has_error_type(run, "AuthenticationError"):
                            fatal_youtube = True
                            youtube_errors.append(self._run_error_text(run))
                        else:
                            errors = run.get("errors")
                            if isinstance(errors, list):
                                youtube_errors.extend(str(item) for item in errors)
                            if run.get("status") == "failed":
                                if not errors:
                                    youtube_errors.append("discover run failed")
                            elif run.get("status") in {"completed", "partial"}:
                                collection_succeeded = True
                    except QuotaExceededError as exc:
                        quota_exhausted = True
                        message = self._safe_youtube_error(exc)
                        kind = self._quota_kind_from_text(message, default="search")
                        quota_parts.update(kind.split("+"))
                        self._log("Discovery quota error: " + message)
                    except AuthenticationError as exc:
                        fatal_youtube = True
                        youtube_errors.append(self._safe_youtube_error(exc))
                    except Exception as exc:
                        message = self._safe_youtube_error(exc)
                        youtube_errors.append("discover: " + message)
                        self._log("Discovery error: " + message)

            # 2. Refresh (general videos.list/channels.list bucket).
            if self._should_stop():
                stopped = True
            elif not fatal_youtube:
                preflight = self._preflight_quota(self._now())
                if preflight["general_blocked"]:
                    quota_exhausted = True
                    quota_parts.add("general")
                    self._log(
                        "Refresh skipped by local YouTube quota guard: "
                        f"general={preflight['general_calls']}/{self.settings.general_daily_limit}"
                    )
                else:
                    try:
                        run = collector.refresh()
                        self._merge_run_counts(counts, run)
                        if self._run_has_error_type(run, "QuotaExceededError"):
                            quota_exhausted = True
                            error_text = self._run_error_text(run)
                            kind = self._quota_kind_from_text(error_text, default="general")
                            quota_parts.update(kind.split("+"))
                            self._log("Refresh hit YouTube quota: " + error_text[:500])
                        elif self._run_has_error_type(run, "AuthenticationError"):
                            fatal_youtube = True
                            youtube_errors.append(self._run_error_text(run))
                        else:
                            errors = run.get("errors")
                            if isinstance(errors, list):
                                youtube_errors.extend(str(item) for item in errors)
                            if run.get("status") == "failed":
                                if not errors:
                                    youtube_errors.append("refresh run failed")
                            elif run.get("status") in {"completed", "partial"}:
                                collection_succeeded = True
                    except QuotaExceededError as exc:
                        quota_exhausted = True
                        message = self._safe_youtube_error(exc)
                        kind = self._quota_kind_from_text(message, default="general")
                        quota_parts.update(kind.split("+"))
                        self._log("Refresh quota error: " + message)
                    except AuthenticationError as exc:
                        fatal_youtube = True
                        youtube_errors.append(self._safe_youtube_error(exc))
                    except Exception as exc:
                        message = self._safe_youtube_error(exc)
                        youtube_errors.append("refresh: " + message)
                        self._log("Refresh error: " + message)

            if self._should_stop():
                stopped = True

            # 3-5. Existing offline engines; formulas are not modified.
            analysis_result = None
            trend_result = None
            opportunity_result = None
            trend_engine = TrendEngine(self.repository, clock=self._clock)
            if not stopped:
                as_of = self._now()
                try:
                    analysis_result = AnalyticsEngine(
                        self.repository, clock=self._clock
                    ).calculate(as_of=as_of, config=self.analytics_config)
                except Exception as exc:
                    message = "analytics: " + safe_error_message(exc)
                    cycle_errors.append(message)
                    self._log(message)
                if self._should_stop():
                    stopped = True
                if not stopped:
                    try:
                        trend_result = trend_engine.calculate(
                            as_of=as_of, config=self.trend_config
                        )
                    except Exception as exc:
                        message = "trends: " + safe_error_message(exc)
                        cycle_errors.append(message)
                        self._log(message)
                if self._should_stop():
                    stopped = True
                if not stopped:
                    try:
                        opportunity_result = OpportunityEngine(
                            self.repository, clock=self._clock
                        ).calculate(
                            as_of=as_of,
                            config=self.opportunity_config,
                            trend_config=self.trend_config,
                        )
                    except Exception as exc:
                        message = "opportunities: " + safe_error_message(exc)
                        cycle_errors.append(message)
                        self._log(message)

            if self._should_stop():
                stopped = True

            # 6-7. Alert Engine + Telegram delivery.
            alerts_created = 0
            alerts_sent = 0
            alerts_failed = 0
            if not stopped and as_of is not None:
                try:
                    common_denominator = self.store.get_common_denominator()
                    if common_denominator is not None:
                        state = self.store.get_state()
                        if (
                            common_denominator.get("digest")
                            == state.get("last_common_denominator_digest")
                        ):
                            common_denominator = None
                except Exception:
                    common_denominator = None
                try:
                    candidates = AlertEngine(self.monitoring).evaluate(
                        analytics_rows=(
                            analysis_result.rows if analysis_result is not None else []
                        ),
                        trend_rows=(
                            trend_result.rows if trend_result is not None else []
                        ),
                        opportunity_rows=(
                            opportunity_result.rows
                            if opportunity_result is not None
                            else []
                        ),
                        channel_subscriber_lookup=lambda channel_ids: (
                            self.store.get_latest_channel_subscribers(
                                channel_ids, as_of=as_of
                            )
                        ),
                        trend_detail_lookup=trend_engine.get_trend_detail,
                        common_denominator=common_denominator,
                        now=as_of,
                    )
                    dispatched = self._dispatch_alerts(
                        candidates, cycle_id=cycle_id, now=self._now()
                    )
                    alerts_created = int(dispatched["created"])
                    alerts_sent = int(dispatched["sent"])
                    alerts_failed = int(dispatched["failed"])
                    telegram_errors.extend(str(item) for item in dispatched["errors"])
                    denominator_digest = dispatched.get("common_denominator_digest")
                    if denominator_digest:
                        self.store.update_state(
                            last_common_denominator_digest=str(denominator_digest)
                        )
                except Exception as exc:
                    message = "alerts: " + self._safe_telegram_error(exc)
                    cycle_errors.append(message)
                    self._log(message)

            if self._should_stop():
                stopped = True

            quota_kind = "+".join(sorted(quota_parts)) if quota_parts else None
            quota_notice_sent = 0
            if quota_exhausted and not stopped:
                if quota_kind is None:
                    quota_kind = "api"
                try:
                    quota_notice_sent, quota_notice_errors = self._notify_quota(
                        quota_kind=quota_kind,
                        started=started,
                        quota_parts=quota_parts,
                    )
                    telegram_errors.extend(quota_notice_errors)
                except Exception as exc:
                    message = "quota_notice: " + self._safe_telegram_error(exc)
                    telegram_errors.append(message)
                    self._log(message)

            finished = self._now()
            all_errors = cycle_errors + youtube_errors + telegram_errors
            if stopped or self._shutdown_event.is_set():
                status = "stopped"
            elif quota_exhausted and not all_errors:
                status = "quota_blocked"
            elif all_errors:
                status = "partial"
            else:
                status = "completed"
            error_text = "; ".join(dict.fromkeys(all_errors))[:2000] or None
            summary = {
                "trigger": trigger,
                "quota_kind": quota_kind,
                "quota_notice_sent": quota_notice_sent,
                "collection_succeeded": collection_succeeded,
                "analytics_run_id": (
                    analysis_result.run_id if analysis_result is not None else None
                ),
                "trend_run_id": (
                    trend_result.run_id if trend_result is not None else None
                ),
                "opportunity_run_id": (
                    opportunity_result.run_id if opportunity_result is not None else None
                ),
                "stage_errors": list(cycle_errors),
                "stopped_early": stopped,
            }
            cycle = self.store.finish_cycle(
                cycle_id,
                finished_at=finished,
                status=status,
                as_of=as_of,
                videos_found=counts["videos_found"],
                videos_new=counts["videos_new"],
                videos_updated=counts["videos_updated"],
                channels_processed=counts["channels_processed"],
                alerts_created=alerts_created,
                alerts_sent=alerts_sent,
                alerts_failed=alerts_failed,
                quota_exhausted=quota_exhausted,
                youtube_errors=youtube_errors,
                telegram_errors=telegram_errors,
                summary=summary,
                error=error_text,
                collection_succeeded=collection_succeeded and not stopped,
            )
            if quota_exhausted and quota_kind is not None:
                _, day_end = quota_day_bounds(started)
                self.store.update_state(
                    quota_blocked_until=day_end,
                    quota_blocked_kind=quota_kind,
                )
            elif collection_succeeded and not stopped:
                self.store.update_state(
                    quota_blocked_until=None,
                    quota_blocked_kind=None,
                )
            self._log(
                f"Monitor cycle #{cycle_id} finished: status={status}, "
                f"videos_new={counts['videos_new']}, videos_updated={counts['videos_updated']}, "
                f"alerts_created={alerts_created}, alerts_sent={alerts_sent}, "
                f"alerts_failed={alerts_failed}, errors={len(all_errors)}"
            )
            return cycle
        except Exception as exc:
            message = safe_error_message(exc, self._api_key())
            self._log(f"Monitor cycle fatal error: {message}")
            if cycle_id is not None:
                try:
                    return self.store.finish_cycle(
                        cycle_id,
                        finished_at=self._now(),
                        status="failed",
                        error=message,
                        summary={"fatal_error": message, "trigger": trigger},
                    )
                except Exception as finish_exc:
                    self._log(
                        "Failed to persist fatal monitor cycle: "
                        + safe_error_message(finish_exc)
                    )
            return None
        finally:
            try:
                setattr(self.youtube_client, "on_request", old_callback)
            except (AttributeError, TypeError):
                pass
            self._cycle_lock.release()


__all__ = ["MonitorRuntime", "STARTUP_CHECK_VIDEO_ID"]
