from __future__ import annotations

import threading
import time
from datetime import timedelta

from discovery.collector import SearchPage
from discovery.collector.errors import QuotaExceededError, TransientAPIError
from discovery.database import MonitorCycle, PatternHypothesis, PatternRun
from discovery.monitoring import AlertEngine, MonitorRuntime, MonitorStore
from tests.fakes import FakeClient
from tests.monitor_helpers import (
    FakeTelegramClient,
    make_monitor_settings,
    make_monitor_youtube_settings,
    make_update,
    transport_error,
)
from tests.test_opportunities_engine import seed_rich_ai_dataset

AS_OF = __import__("datetime").datetime(
    2026, 1, 1, 12, 0, 0, tzinfo=__import__("datetime").timezone.utc
)


def low_threshold_overrides(**overrides):
    values = {
        "alert_viral_min_confidence": 0.0,
        "alert_viral_min_velocity_per_hour": 0.0,
        "alert_trend_statuses": ("emerging", "growing", "established"),
        "alert_trend_min_score": 0.0,
        "alert_trend_min_confidence": 0.0,
        "alert_opportunity_categories": ("exceptional", "high", "moderate", "low"),
        "alert_opportunity_min_score": 0.0,
        "alert_opportunity_min_confidence": 0.0,
        "alert_retry_base_seconds": 0,
        "alert_retry_max_seconds": 10,
    }
    values.update(overrides)
    return values


def build_runtime(
    repository,
    clock,
    *,
    monitoring=None,
    youtube_settings=None,
    youtube_client=None,
    telegram_client=None,
    logs=None,
    **kwargs,
):
    monitoring = monitoring or make_monitor_settings(**low_threshold_overrides())
    store = MonitorStore(repository.db, clock=clock)
    logs = logs if logs is not None else []
    runtime = MonitorRuntime(
        settings=make_monitor_youtube_settings(**(youtube_settings or {})),
        monitoring=monitoring,
        repository=repository,
        store=store,
        youtube_client=youtube_client or FakeClient(),
        telegram_client=telegram_client or FakeTelegramClient(),
        clock=clock,
        logger=logs.append,
        **kwargs,
    )
    return runtime


def test_monitor_cycle_runs_existing_pipeline_sends_alerts_and_deduplicates(
    repository, clock
):
    capture_at = AS_OF - timedelta(hours=1)
    seed_rich_ai_dataset(repository, clock, AS_OF, capture_at)
    clock.set(AS_OF)
    telegram = FakeTelegramClient()
    logs = []
    runtime = build_runtime(repository, clock, telegram_client=telegram, logs=logs)
    try:
        runtime.initialize()
        runtime.activate()
        first = runtime.run_cycle()
        assert first is not None
        assert first["status"] in {"completed", "partial"}
        assert first["status"] == "completed"
        assert first["alerts_created"] >= 1
        assert first["alerts_sent"] == len(telegram.sent)
        assert first["alerts_failed"] == 0
        assert first["videos_new"] == 0
        assert first["videos_updated"] == 0
        assert len(telegram.sent) == first["alerts_sent"]
        assert any(
            marker in text
            for text in (item["text"] for item in telegram.sent)
            for marker in (
                "VIRAL VIDEO ALERT",
                "EMERGING TREND ALERT",
                "OPPORTUNITY ALERT",
            )
        )
        viral_sent = [
            item
            for item in telegram.sent
            if "VIRAL VIDEO ALERT" in str(item["text"])
        ]
        assert viral_sent
        assert all(item["parse_mode"] == "HTML" for item in viral_sent)
        assert all("<b>VIRAL VIDEO ALERT</b>" in str(item["text"]) for item in viral_sent)
        state = runtime.store.get_state()
        assert state["last_cycle_status"] == "completed"
        assert state["last_successful_collection_at"] is not None
        assert state["cycles_total"] == 1
        sent_after_first = len(telegram.sent)
        first_events = runtime.store.get_stats()["alerts_sent_events_total"]
        assert first_events == first["alerts_created"]

        # Same data + same clock: no duplicate alerts on the next cycle.
        second = runtime.run_cycle()
        assert second is not None
        assert second["alerts_created"] == 0
        assert second["alerts_sent"] == 0
        assert len(telegram.sent) == sent_after_first
        assert runtime.store.get_stats()["alerts_sent_events_total"] == first_events
        assert any("Monitor cycle #1 finished" in line for line in logs)
        assert any("Monitor cycle #2 finished" in line for line in logs)
    finally:
        runtime.close()

    # Telegram state is not stored; nothing secret should be in logs.
    assert "TEST_TOKEN_SECRET" not in " ".join(logs)


def test_monitor_restart_keeps_active_state_history_and_does_not_resend_old_alerts(
    repository, clock
):
    seed_rich_ai_dataset(repository, clock, AS_OF, AS_OF - timedelta(hours=1))
    clock.set(AS_OF)
    telegram1 = FakeTelegramClient()
    runtime1 = build_runtime(repository, clock, telegram_client=telegram1)
    try:
        runtime1.initialize()
        runtime1.activate()
        cycle = runtime1.run_cycle()
        assert cycle is not None and cycle["alerts_sent"] > 0
        sent_before = len(telegram1.sent)
        events_before = runtime1.store.get_stats()["alerts_sent_events_total"]
    finally:
        runtime1.close()

    # Simulate an unclean stop with a cycle marked running; new runtime must
    # recover it as interrupted and resume persisted active monitoring.
    stale_cycle_id = runtime1.store.start_cycle(started_at=AS_OF, trigger="scheduled")
    telegram2 = FakeTelegramClient()
    runtime2 = build_runtime(repository, clock, telegram_client=telegram2)
    try:
        state = runtime2.initialize()
        assert state["monitoring_active"] is True
        assert runtime2.is_active is True
        assert state["last_cycle_status"] == "interrupted"
        with repository.db.session() as session:
            stale = session.get(MonitorCycle, stale_cycle_id)
            assert stale is not None and stale.status == "interrupted"
        # The recovery updated the stale row; a new cycle sees old alert state.
        second = runtime2.run_cycle()
        assert second is not None
        assert second["alerts_created"] == 0
        assert len(telegram2.sent) == 0
        assert runtime2.store.get_stats()["alerts_sent_events_total"] == events_before
        assert sent_before == len(telegram1.sent)
    finally:
        runtime2.close()


def test_temporary_telegram_error_is_retried_without_duplicate_alerts(repository, clock):
    seed_rich_ai_dataset(repository, clock, AS_OF, AS_OF - timedelta(hours=1))
    clock.set(AS_OF)
    telegram = FakeTelegramClient(send_errors=[transport_error("temporary outage")])
    runtime = build_runtime(repository, clock, telegram_client=telegram)
    try:
        runtime.initialize()
        runtime.activate()
        first = runtime.run_cycle()
        assert first is not None
        assert first["alerts_failed"] == 1
        assert first["alerts_sent"] >= 0
        pending = runtime.store.count_pending_alerts()
        assert pending["deliveries"] >= 1
        failed_deliveries = [
            row
            for row in runtime.store.list_due_alert_deliveries(
                now=AS_OF + timedelta(seconds=1), limit=100
            )
        ]
        assert failed_deliveries

        # A later cycle retries the same pending delivery; no new event is
        # created for the same alert key while it is pending.
        clock.advance(minutes=5)
        second = runtime.run_cycle()
        assert second is not None
        assert second["alerts_failed"] == 0
        assert runtime.store.count_pending_alerts()["deliveries"] == 0
        stats = runtime.store.get_stats()
        assert stats["alerts_sent_events_total"] >= 1
        assert stats["alerts_sent_events_total"] == first["alerts_created"] + second["alerts_created"]
        assert len(telegram.sent) >= 1
    finally:
        runtime.close()


def test_quota_exhaustion_pauses_collection_and_notifies_once(repository, clock):
    seed_rich_ai_dataset(repository, clock, AS_OF, AS_OF - timedelta(hours=1))
    clock.set(AS_OF)
    telegram = FakeTelegramClient()
    runtime = build_runtime(
        repository,
        clock,
        youtube_settings={"search_daily_limit": 0},
        telegram_client=telegram,
    )
    try:
        runtime.initialize()
        runtime.activate()
        first = runtime.run_cycle()
        assert first is not None
        assert first["status"] in {"quota_blocked", "partial"}
        assert first["quota_exhausted"] is True
        assert any("YouTube quota" in item["text"] for item in telegram.sent)
        state = runtime.store.get_state()
        assert state["quota_blocked_kind"] == "search"
        assert state["quota_blocked_until"] is not None
        notice_count = sum("YouTube quota" in item["text"] for item in telegram.sent)
        assert notice_count == 1

        # Same quota day: collection remains paused and notice is not repeated.
        clock.advance(minutes=30)
        second = runtime.run_cycle()
        assert second is not None
        assert second["quota_exhausted"] is True
        assert sum("YouTube quota" in item["text"] for item in telegram.sent) == 1
        # Existing offline data was still evaluated.
        assert runtime.store.get_state()["last_successful_collection_at"] is not None
    finally:
        runtime.close()


def test_youtube_api_quota_error_and_transient_errors_do_not_kill_monitor(
    repository, clock
):
    clock.set(AS_OF)
    runtime_settings = {"max_search_queries": 1}
    quota_client = FakeClient(
        search_fn=lambda *args, **kwargs: (_ for _ in ()).throw(
            QuotaExceededError("YouTube quotaExceeded", method="search.list")
        )
    )
    telegram = FakeTelegramClient()
    runtime = build_runtime(
        repository,
        clock,
        youtube_settings=runtime_settings,
        youtube_client=quota_client,
        telegram_client=telegram,
    )
    try:
        runtime.initialize()
        runtime.activate()
        cycle = runtime.run_cycle()
        assert cycle is not None
        assert cycle["quota_exhausted"] is True
        assert any("search.list" in item["text"] for item in telegram.sent)
        # Monitor is still alive and state active after the quota error.
        assert runtime.is_active is True
    finally:
        runtime.close()

    transient_telegram = FakeTelegramClient()
    transient_client = FakeClient(
        search_fn=lambda *args, **kwargs: (_ for _ in ()).throw(
            TransientAPIError("temporary network failure")
        )
    )
    runtime2 = build_runtime(
        repository,
        clock,
        youtube_settings=runtime_settings,
        youtube_client=transient_client,
        telegram_client=transient_telegram,
    )
    try:
        runtime2.initialize()
        runtime2.activate()
        first = runtime2.run_cycle()
        assert first is not None
        assert first["status"] in {"partial", "completed"}
        # Next cycle can succeed after the temporary YouTube error.
        transient_client.search_fn = lambda *args, **kwargs: SearchPage(
            items=[], next_page_token=None
        )
        clock.advance(minutes=30)
        second = runtime2.run_cycle()
        assert second is not None
        assert second["status"] in {"completed", "partial"}
        assert runtime2.is_active is True
    finally:
        runtime2.close()


def test_telegram_commands_authorization_deduplication_and_stop_keep_bot_alive(
    repository, clock
):
    seed_rich_ai_dataset(repository, clock, AS_OF, AS_OF - timedelta(hours=1))
    clock.set(AS_OF)
    telegram = FakeTelegramClient()
    runtime = build_runtime(
        repository,
        clock,
        telegram_client=telegram,
        monitoring=make_monitor_settings(
            telegram_allowed_chat_ids="1001",
            **low_threshold_overrides(),
        ),
    )
    try:
        runtime.initialize()
        from discovery.monitoring import TelegramPoller

        poller = TelegramPoller(
            client=telegram,
            store=runtime.store,
            allowed_chat_ids=runtime.monitoring.telegram_allowed_chat_ids,
            command_handler=runtime.handle_telegram_command,
            stop_event=threading.Event(),
            clock=clock,
            logger=lambda message: None,
            poll_timeout_seconds=0,
            backoff_base_seconds=0,
        )
        # Unauthorized user cannot activate or control monitoring.
        assert poller.process_update(make_update(1, 9999, "/start")) is False
        assert runtime.is_active is False
        assert len(telegram.sent) == 0

        # Authorized /start works and duplicate update_id is ignored.
        assert poller.process_update(make_update(2, 1001, "/start@test_monitor_bot")) is True
        assert runtime.is_active is True
        assert len(telegram.sent) == 1
        assert "Мониторинг запущен" in telegram.sent[-1]["text"]
        assert poller.process_update(make_update(2, 1001, "/start")) is False
        assert len(telegram.sent) == 1

        cycle = runtime.run_cycle()
        assert cycle is not None and cycle["alerts_sent"] > 0

        assert poller.process_update(make_update(3, 1001, "/status")) is True
        status_text = telegram.sent[-1]["text"]
        assert "СТАТУС МОНИТОРИНГА" in status_text
        assert "ЗАПУЩЕН" in status_text

        assert poller.process_update(make_update(4, 1001, "/stats")) is True
        assert "СТАТИСТИКА МОНИТОРИНГА" in telegram.sent[-1]["text"]

        assert poller.process_update(make_update(5, 1001, "/last")) is True
        assert "ПОСЛЕДНИЕ НАХОДКИ" in telegram.sent[-1]["text"]

        assert poller.process_update(make_update(6, 1001, "/help")) is True
        assert "/start" in telegram.sent[-1]["text"]
        assert "/stop" in telegram.sent[-1]["text"]

        assert poller.process_update(make_update(7, 1001, "/stop")) is True
        assert runtime.is_active is False
        assert "Мониторинг остановлен" in telegram.sent[-1]["text"]
        # Bot still answers commands after /stop.
        assert poller.process_update(make_update(8, 1001, "/status")) is True
        assert "ОСТАНОВЛЕН" in telegram.sent[-1]["text"]
        # Next cycle does not start while stopped.
        assert runtime.run_cycle() is None
        assert runtime.store.get_state()["monitoring_active"] is False
        # /start resumes without restarting the process.
        assert poller.process_update(make_update(9, 1001, "/start")) is True
        assert runtime.is_active is True
        assert "Мониторинг запущен" in telegram.sent[-1]["text"]
        assert runtime.store.get_state()["monitoring_active"] is True
    finally:
        runtime.close()


def test_active_runtime_loop_runs_one_cycle_and_releases_lock(repository, clock):
    clock.set(AS_OF)
    telegram = FakeTelegramClient()
    logs = []
    runtime = build_runtime(
        repository,
        clock,
        telegram_client=telegram,
        logs=logs,
        interval_seconds=0,
        max_cycles=1,
        monitoring=make_monitor_settings(
            monitor_enabled_by_default=True,
            **low_threshold_overrides(),
        ),
    )
    try:
        runtime.run()
        assert runtime.store.get_stats()["cycles_total"] == 1
        assert runtime.store.get_state()["monitoring_active"] is True
        assert any("Monitor cycle #1 finished" in line for line in logs)
    finally:
        runtime.close()


def test_runtime_loop_waits_for_telegram_start_and_stops_via_stop_command(
    repository, clock
):
    clock.set(AS_OF)
    telegram = FakeTelegramClient(updates=[make_update(1, 1001, "/start")])
    runtime = build_runtime(
        repository,
        clock,
        telegram_client=telegram,
        interval_seconds=60,
        poller_backoff_seconds=0,
    )
    runtime.monitoring = make_monitor_settings(
        telegram_allowed_chat_ids="1001",
        monitor_enabled_by_default=False,
        alert_retry_base_seconds=0,
        alert_retry_max_seconds=10,
    )
    thread = threading.Thread(target=runtime.run, daemon=True)
    try:
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if runtime.store.get_stats().get("cycles_total", 0) >= 1:
                break
            time.sleep(0.01)
        assert runtime.store.get_stats()["cycles_total"] >= 1
        assert runtime.is_active is True
        assert any("Мониторинг запущен" in item["text"] for item in telegram.sent)

        telegram.updates.append(make_update(2, 1001, "/stop"))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and runtime.is_active:
            time.sleep(0.01)
        assert runtime.is_active is False
        runtime.request_shutdown()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert runtime.store.get_state()["monitoring_active"] is False
        assert any("Мониторинг остановлен" in item["text"] for item in telegram.sent)
    finally:
        runtime.request_shutdown()
        thread.join(timeout=5)
        runtime.close()


def test_poller_survives_telegram_network_error_and_continues_long_polling(
    repository, clock
):
    clock.set(AS_OF)
    from discovery.monitoring import TelegramPoller

    class FlakyTelegramClient(FakeTelegramClient):
        def __init__(self):
            super().__init__(updates=[make_update(9, 1001, "/help")])
            self.errors = [transport_error("polling timeout")]

        def get_updates(self, *, offset=None, timeout=25, allowed_updates=("message",)):
            if self.errors:
                raise self.errors.pop(0)
            return super().get_updates(
                offset=offset, timeout=timeout, allowed_updates=allowed_updates
            )

    telegram = FlakyTelegramClient()
    store = MonitorStore(repository.db, clock=clock)
    stop_event = threading.Event()
    handled: list[tuple[int, str]] = []
    logs: list[str] = []
    poller = TelegramPoller(
        client=telegram,
        store=store,
        allowed_chat_ids=(1001,),
        command_handler=lambda chat_id, command, args, update: handled.append(
            (chat_id, command)
        ),
        stop_event=stop_event,
        clock=clock,
        logger=logs.append,
        poll_timeout_seconds=0,
        backoff_base_seconds=0,
    )
    thread = threading.Thread(target=poller.run, daemon=True)
    try:
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not handled:
            time.sleep(0.01)
        assert handled == [(1001, "/help")]
        assert any("Telegram polling error" in line for line in logs)
        state = store.get_state()
        assert state["last_telegram_error"] is not None
        assert "12345:TEST_TOKEN_SECRET" not in str(state["last_telegram_error"])
        stop_event.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
    finally:
        stop_event.set()
        thread.join(timeout=5)


def test_store_common_denominator_uses_only_sufficient_completed_patterns(
    repository, clock
):
    clock.set(AS_OF)
    store = MonitorStore(repository.db, clock=clock)
    assert store.get_common_denominator() is None

    with repository.db.session() as session:
        run = PatternRun(
            run_key="run-1",
            calculated_at=AS_OF,
            as_of=AS_OF,
            algorithm_version="stage83-pattern-v1",
            input_fingerprint="f" * 64,
            parameters={},
            status="completed",
            dataset_summary={},
            limitations=[],
            created_at=AS_OF,
        )
        session.add(run)
        session.flush()

        def add_hypothesis(
            key: str,
            *,
            status: str,
            feature: str,
            direction: str = "positive",
            videos: int = 10,
            channels: int = 4,
            evidence: float = 0.7,
        ) -> None:
            session.add(
                PatternHypothesis(
                    hypothesis_key=key,
                    version=1,
                    pattern_run_id=int(run.id),
                    name=f"Pattern {key}",
                    mechanic_type="thumbnail_visual",
                    description="association",
                    definition={"feature_name": feature, "direction": direction},
                    observed_facts={"feature_name": feature},
                    association={"direction": direction},
                    status=status,
                    validation_status="holdout_supported",
                    data_confidence=0.8,
                    evidence_confidence=evidence,
                    association_strength=0.6,
                    replication_confidence=0.7,
                    sample_videos=videos,
                    sample_channels=channels,
                    supporting_videos=videos,
                    supporting_channels=channels,
                    control_videos=10,
                    control_channels=4,
                    early_signal=False,
                    early_signal_reasons=[],
                    limitations=[],
                    created_at=AS_OF,
                )
            )

        add_hypothesis(
            "feature_association:bright_thumbnail",
            status="supported",
            feature="bright_thumbnail",
            evidence=0.8,
        )
        add_hypothesis(
            "feature_association:title_has_question",
            status="supported",
            feature="title_has_question",
            direction="negative",
            videos=5,
            channels=3,
            evidence=0.6,
        )
        add_hypothesis(
            "feature_association:high_contrast_thumbnail",
            status="emerging",
            feature="high_contrast_thumbnail",
            videos=5,
            channels=3,
            evidence=0.6,
        )
        add_hypothesis(
            "feature_association:dark_thumbnail",
            status="supported",
            feature="dark_thumbnail",
            videos=1,
            channels=1,
        )
        add_hypothesis(
            "feature_association:warm_thumbnail",
            status="rejected",
            feature="warm_thumbnail",
        )
        session.flush()

    summary = store.get_common_denominator()
    assert summary is not None
    patterns = summary["patterns"]
    assert [item["feature_name"] for item in patterns] == [
        "bright_thumbnail",
        "title_has_question",
    ]
    assert patterns[0]["supporting_videos"] == 10
    assert patterns[0]["supporting_channels"] == 4
    assert patterns[1]["direction"] == "negative"


def test_overlapping_cycle_trigger_is_skipped(repository, clock):
    clock.set(AS_OF)
    entered = threading.Event()
    release = threading.Event()

    def blocking_search(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return SearchPage(items=[], next_page_token=None)

    youtube = FakeClient(search_fn=blocking_search)
    runtime = build_runtime(repository, clock, youtube_client=youtube)
    try:
        runtime.initialize()
        runtime.activate()
        result: list[dict | None] = []
        thread = threading.Thread(target=lambda: result.append(runtime.run_cycle()))
        thread.start()
        assert entered.wait(timeout=5)
        # Second trigger sees the active cycle lock and must not start another cycle.
        assert runtime.run_cycle() is None
        release.set()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert result and result[0] is not None
        with repository.db.session() as session:
            assert session.query(MonitorCycle).count() == 1
    finally:
        release.set()
        runtime.close()
