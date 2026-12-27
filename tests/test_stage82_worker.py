from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from discovery.database import Database
from discovery.patterns.budget import BudgetGuard
from discovery.patterns.handlers import JobExecutionError
from discovery.patterns.jobs import AnalysisJobStore
from discovery.patterns.worker import Stage8Worker
from tests.stage81_helpers import stage8_config

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _job_store(database, clock, **overrides) -> AnalysisJobStore:
    values = {
        "clock": clock,
        "lease_seconds": 300,
        "max_attempts": 2,
        "retry_base_seconds": 60.0,
        "retry_max_seconds": 600.0,
    }
    values.update(overrides)
    return AnalysisJobStore(database, **values)


class ConstantHandler:
    job_type = "test_job"

    def __init__(self, result: dict | None = None, resources: dict | None = None):
        self.result = result or {"ok": True}
        self.resources = resources or {"tasks": 1}
        self.seen: list[int] = []
        self.usage: dict | None = None

    def reserve_resources(self, job):
        return dict(self.resources)

    def handle(self, job, context):
        self.seen.append(int(job["id"]))
        if self.usage is not None:
            context.set_usage(self.usage)
        return dict(self.result)


def test_worker_processes_priority_and_commits_budget(database, clock, tmp_path):
    clock.set(T0)
    config = stage8_config(tmp_path, job_max_attempts=2)
    store = _job_store(database, clock)
    low = store.enqueue(job_type="test_job", dedupe_key="low", priority=1)["job"]
    high = store.enqueue(job_type="test_job", dedupe_key="high", priority=10)["job"]
    handler = ConstantHandler({"value": 42})
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"test_job": handler},
        clock=clock,
        worker_id="worker-1",
        heartbeat_interval=5.0,
    )
    result = worker.run_once()
    assert result is not None and result.status == "completed"
    assert result.job_id == high["id"]
    assert result.outcome == {"value": 42}
    assert handler.seen == [high["id"]]
    assert store.get_job(int(high["id"]))["status"] == "completed"
    assert store.get_job(int(low["id"]))["status"] == "pending"
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 1
    assert status["active_reserved"]["tasks"] == 0
    assert status["available"]["tasks"] == config.budget_max_tasks_per_day - 1
    assert [event["event_type"] for event in budget.list_events()] == [
        "reserved",
        "committed",
    ]
    assert worker.run_once().job_id == low["id"]
    assert store.status_counts() == {
        "pending": 0,
        "leased": 0,
        "completed": 2,
        "failed": 0,
        "cancelled": 0,
    }


def test_worker_actual_usage_override_and_release_on_retryable_then_nonretryable_failure(
    database, clock, tmp_path
):
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_max_attempts=2,
        job_retry_base_seconds=60.0,
        job_retry_max_seconds=600.0,
    )
    store = _job_store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    zero_usage = ConstantHandler({"ok": True})
    zero_usage.usage = {"tasks": 0}
    job_zero = store.enqueue(job_type="test_job", dedupe_key="zero")["job"]
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        budget_guard=budget,
        handlers={"test_job": zero_usage},
        clock=clock,
        worker_id="worker-1",
        heartbeat_interval=5.0,
    )
    result = worker.run_once()
    assert result.status == "completed"
    assert result.job_id == job_zero["id"]
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 0
    assert status["reservation_counts"]["committed"] == 1

    class FailingHandler:
        job_type = "fail_job"

        def __init__(self):
            self.mode = "retry"
            self.calls = 0

        def reserve_resources(self, job):
            return {"tasks": 1}

        def handle(self, job, context):
            self.calls += 1
            if self.mode == "retry":
                raise JobExecutionError("transient", retryable=True)
            if self.mode == "permanent":
                raise JobExecutionError("bad input", retryable=False)
            raise RuntimeError("unexpected bug")

    failing = FailingHandler()
    failing_job = store.enqueue(
        job_type="fail_job", dedupe_key="fail-once", max_attempts=2
    )["job"]
    fail_worker = Stage8Worker(
        database,
        config,
        job_store=store,
        budget_guard=budget,
        handlers={"fail_job": failing},
        clock=clock,
        worker_id="worker-2",
        heartbeat_interval=5.0,
    )
    first = fail_worker.run_once()
    assert first.status == "pending"
    assert first.retryable is True
    assert "transient" in (first.error or "")
    job_row = store.get_job(int(failing_job["id"]))
    assert job_row["attempts"] == 1
    assert job_row["next_attempt_at"] == T0 + timedelta(seconds=60)
    assert budget.status(now=clock.current)["active_reserved"]["tasks"] == 0
    assert budget.status(now=clock.current)["consumed"]["tasks"] == 0
    # Not due yet, and no busy loop.
    assert fail_worker.run_once() is None
    clock.advance(seconds=60)
    second = fail_worker.run_once()
    assert second.status == "failed"
    assert second.retryable is True
    assert failing.calls == 2
    assert store.get_job(int(failing_job["id"]))["attempts"] == 2
    assert fail_worker.run_once() is None
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 0
    assert status["reservation_counts"]["released"] == 2

    failing.mode = "permanent"
    permanent = store.enqueue(
        job_type="fail_job", dedupe_key="fail-permanent", max_attempts=5
    )["job"]
    third = fail_worker.run_once()
    assert third.job_id == permanent["id"]
    assert third.status == "failed"
    assert third.retryable is False
    assert store.get_job(int(permanent["id"]))["attempts"] == 1
    assert store.get_job(int(permanent["id"]))["last_error"] == "bad input"

    failing.mode = "bug"
    bug = store.enqueue(
        job_type="fail_job", dedupe_key="fail-bug", max_attempts=1
    )["job"]
    fourth = fail_worker.run_once()
    assert fourth.status == "failed"
    assert fourth.retryable is True
    assert "RuntimeError" in (fourth.error or "")
    # Unexpected exceptions are bounded by max_attempts (no infinite loop).
    assert store.get_job(int(bug["id"]))["attempts"] == 1
    assert store.get_job(int(bug["id"]))["status"] == "failed"


def test_worker_budget_denial_is_bounded_and_journaled(database, clock, tmp_path):
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_max_attempts=2,
        job_retry_base_seconds=10.0,
        job_retry_max_seconds=60.0,
        budget_max_tasks_per_day=0,
    )
    store = _job_store(
        database, clock, max_attempts=2, retry_base_seconds=10.0, retry_max_seconds=60.0
    )
    job = store.enqueue(
        job_type="test_job", dedupe_key="denied", max_attempts=2
    )["job"]
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"test_job": ConstantHandler()},
        clock=clock,
        worker_id="worker-1",
        heartbeat_interval=5.0,
    )
    first = worker.run_once()
    assert first.status == "pending"
    assert first.budget_denied is True
    assert "budget denied" in (first.error or "")
    budget = BudgetGuard(database, config, clock=clock)
    assert budget.list_reservations() == []
    assert len(budget.list_events(event_type="denied")) == 1
    assert worker.run_once() is None
    clock.advance(seconds=10)
    second = worker.run_once()
    assert second.status == "failed"
    assert second.budget_denied is True
    assert store.get_job(int(job["id"]))["attempts"] == 2
    assert len(budget.list_events(event_type="denied")) == 2
    assert worker.run_once() is None


def test_worker_heartbeat_renews_lease_and_budget_reservation(database, clock, tmp_path):
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_lease_seconds=10,
        budget_reservation_ttl_seconds=10,
        worker_heartbeat_seconds=0.05,
        job_max_attempts=2,
    )
    store = _job_store(database, clock, lease_seconds=10)
    started = threading.Event()
    release = threading.Event()

    class BlockingHandler:
        def reserve_resources(self, job):
            return {"tasks": 1}

        def handle(self, job, context):
            started.set()
            assert release.wait(timeout=10)
            return {"ok": True}

    job = store.enqueue(job_type="blocking", dedupe_key="blocking")["job"]
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"blocking": BlockingHandler()},
        clock=clock,
        worker_id="worker-hb",
        heartbeat_interval=0.05,
    )
    results = []
    thread = threading.Thread(target=lambda: results.append(worker.run_once()))
    thread.start()
    assert started.wait(timeout=10)
    clock.advance(seconds=5)
    time.sleep(0.25)
    leased = store.get_job(int(job["id"]))
    assert leased["status"] == "leased"
    assert leased["lease_expires_at"] == clock.current + timedelta(seconds=10)
    budget = BudgetGuard(database, config, clock=clock)
    reservations = budget.list_reservations(status="active")
    assert len(reservations) == 1
    assert reservations[0]["expires_at"] == clock.current + timedelta(seconds=10)
    assert any(e["event_type"] == "renewed" for e in budget.list_events())
    release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert results and results[0].status == "completed"
    assert store.get_job(int(job["id"]))["status"] == "completed"
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 1
    assert status["active_reserved"]["tasks"] == 0


def test_stale_worker_after_lease_expiry_cannot_commit_or_complete(
    database, clock, tmp_path
):
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_lease_seconds=10,
        budget_reservation_ttl_seconds=300,
        job_max_attempts=3,
    )
    store = _job_store(database, clock, lease_seconds=10)
    started = threading.Event()
    release = threading.Event()

    class BlockingHandler:
        def reserve_resources(self, job):
            return {"tasks": 1}

        def handle(self, job, context):
            started.set()
            assert release.wait(timeout=10)
            return {"attempt": job["attempts"]}

    job = store.enqueue(
        job_type="blocking", dedupe_key="stale", max_attempts=3
    )["job"]
    stale_worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"blocking": BlockingHandler()},
        clock=clock,
        worker_id="stale-worker",
        heartbeat_interval=60.0,
    )
    stale_result: list = []
    thread = threading.Thread(
        target=lambda: stale_result.append(stale_worker.run_once())
    )
    thread.start()
    assert started.wait(timeout=10)
    # Old attempt loses its lease without heartbeat running in this window.
    clock.advance(seconds=11)
    fresh_worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"blocking": ConstantHandler({"attempt": 2})},
        clock=clock,
        worker_id="fresh-worker",
        heartbeat_interval=60.0,
    )
    fresh = fresh_worker.run_once()
    assert fresh.status == "completed"
    assert fresh.job_id == job["id"]
    assert store.get_job(int(job["id"]))["attempts"] == 2
    release.set()
    thread.join(timeout=10)
    assert stale_result and stale_result[0].lease_lost is True
    assert stale_result[0].status == "lease_lost"
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    # Only the fresh attempt is counted; the stale reservation was released.
    assert status["consumed"]["tasks"] == 1
    assert status["active_reserved"]["tasks"] == 0
    assert status["reservation_counts"]["released"] == 1
    assert status["reservation_counts"]["committed"] == 1


def test_worker_graceful_stop_finishes_inflight_and_leaves_remaining_pending(
    database, clock, tmp_path
):
    clock.set(T0)
    config = stage8_config(tmp_path, job_max_attempts=2)
    store = _job_store(database, clock)
    jobs = [
        store.enqueue(job_type="test_job", dedupe_key=f"stop-{index}", priority=index)["job"]
        for index in range(3)
    ]
    started = threading.Event()
    release = threading.Event()
    processed: list[int] = []

    class BlockingFirstHandler:
        def reserve_resources(self, job):
            return {"tasks": 1}

        def handle(self, job, context):
            processed.append(int(job["id"]))
            if len(processed) == 1:
                started.set()
                assert release.wait(timeout=10)
            return {"ok": True}

    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"test_job": BlockingFirstHandler()},
        clock=clock,
        worker_id="worker-stop",
        heartbeat_interval=5.0,
        poll_interval=0.05,
    )
    stats_holder: list[dict] = []
    thread = threading.Thread(target=lambda: stats_holder.append(worker.run()))
    thread.start()
    assert started.wait(timeout=10)
    worker.request_stop()
    release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    stats = stats_holder[0]
    assert stats["processed"] == 1
    assert stats["completed"] == 1
    assert stats["stopped"] is True
    assert processed == [jobs[2]["id"]]  # priorities 2,1,0
    counts = store.status_counts()
    assert counts["completed"] == 1
    assert counts["pending"] == 2
    assert counts["leased"] == 0
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 1
    assert status["active_reserved"]["tasks"] == 0


def test_worker_concurrency_limit_and_each_job_once(database, clock, tmp_path):
    clock.set(T0)
    config = stage8_config(tmp_path, job_max_attempts=2)
    store = _job_store(database, clock)
    jobs = [
        store.enqueue(job_type="test_job", dedupe_key=f"conc-{index}")["job"]
        for index in range(8)
    ]
    lock = threading.Lock()
    active = 0
    max_active = 0
    seen: list[int] = []
    overlap = threading.Event()

    class SlowHandler:
        def reserve_resources(self, job):
            return {"tasks": 1}

        def handle(self, job, context):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                seen.append(int(job["id"]))
                if active >= 2:
                    overlap.set()
            overlap.wait(timeout=2.0)
            time.sleep(0.03)
            with lock:
                active -= 1
            return {"ok": True}

    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"test_job": SlowHandler()},
        clock=clock,
        worker_id="pool-worker",
        concurrency=3,
        heartbeat_interval=5.0,
        poll_interval=0.01,
    )
    stats = worker.run(max_jobs=8)
    assert stats["processed"] == 8
    assert stats["completed"] == 8
    assert 1 <= max_active <= 3
    assert max_active >= 2
    assert sorted(seen) == sorted(int(job["id"]) for job in jobs)
    assert len(seen) == len(set(seen)) == 8
    assert store.status_counts()["completed"] == 8
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 8
    assert status["active_reserved"]["tasks"] == 0


def test_worker_unknown_job_type_not_claimed_by_default_but_custom_handler_works(
    database, clock, tmp_path
):
    clock.set(T0)
    config = stage8_config(tmp_path)
    store = _job_store(database, clock)
    unknown = store.enqueue(job_type="future_job", dedupe_key="future")["job"]
    default_worker = Stage8Worker(
        database,
        config,
        job_store=store,
        clock=clock,
        worker_id="default-worker",
        heartbeat_interval=5.0,
    )
    assert default_worker.run_once() is None
    assert store.get_job(int(unknown["id"]))["status"] == "pending"

    custom_worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"future_job": ConstantHandler({"custom": True})},
        clock=clock,
        worker_id="custom-worker",
        heartbeat_interval=5.0,
    )
    result = custom_worker.run_once()
    assert result.status == "completed"
    assert result.outcome == {"custom": True}

    # Explicitly allowing an unregistered type records a bounded failure.
    orphan = store.enqueue(job_type="orphan_job", dedupe_key="orphan")["job"]
    wrong_worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"future_job": ConstantHandler()},
        job_types=("orphan_job",),
        clock=clock,
        worker_id="wrong-worker",
        heartbeat_interval=5.0,
    )
    failed = wrong_worker.run_once()
    assert failed.job_id == orphan["id"]
    assert failed.status == "failed"
    assert failed.retryable is False
    assert "no handler" in (failed.error or "")


def test_worker_heartbeat_loss_releases_budget_and_recovers_cleanly(
    database, clock, tmp_path
):
    clock.set(T0)
    config = stage8_config(
        tmp_path,
        job_lease_seconds=5,
        budget_reservation_ttl_seconds=300,
        worker_heartbeat_seconds=0.02,
        job_max_attempts=3,
    )
    store = _job_store(database, clock, lease_seconds=5, max_attempts=3)
    started = threading.Event()
    release = threading.Event()

    class BlockingHandler:
        def reserve_resources(self, job):
            return {"tasks": 1}

        def handle(self, job, context):
            started.set()
            assert release.wait(timeout=10)
            return {"ok": True}

    job = store.enqueue(
        job_type="blocking", dedupe_key="heartbeat-loss", max_attempts=3
    )["job"]
    worker = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"blocking": BlockingHandler()},
        clock=clock,
        worker_id="worker-loss",
        heartbeat_interval=0.02,
    )
    results: list = []
    thread = threading.Thread(target=lambda: results.append(worker.run_once()))
    thread.start()
    assert started.wait(timeout=10)
    clock.advance(seconds=6)
    time.sleep(0.2)
    release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert results and results[0].lease_lost is True
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["active_reserved"]["tasks"] == 0
    assert status["consumed"]["tasks"] == 0
    assert status["reservation_counts"]["released"] == 1

    recovery = Stage8Worker(
        database,
        config,
        job_store=store,
        handlers={"blocking": ConstantHandler({"recovered": True})},
        clock=clock,
        worker_id="recovery-worker",
        heartbeat_interval=5.0,
    )
    recovered = recovery.run_once()
    assert recovered.status == "completed"
    assert recovered.job_id == job["id"]
    assert store.get_job(int(job["id"]))["attempts"] == 2
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 1
    assert status["active_reserved"]["tasks"] == 0
