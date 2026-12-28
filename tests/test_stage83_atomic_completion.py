"""Stage 8.3 Block 4 regression tests: atomic budget commit + job completion."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from discovery.patterns import AnalysisJobStore, BudgetGuard, Stage8Worker
from discovery.patterns.budget import BudgetConflictError
from discovery.patterns.jobs import JobLeaseError, JobStateError
from tests.conftest import MutableClock
from tests.stage81_helpers import stage8_config

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class ConstantHandler:
    def __init__(self, result: dict | None = None):
        self.result = result or {"ok": True}
        self.seen: list[int] = []

    def reserve_resources(self, job):
        return {"tasks": 1}

    def handle(self, job, context):
        self.seen.append(int(job["id"]))
        return dict(self.result)


def _config(tmp_path, **overrides):
    values = {
        "job_lease_seconds": 10,
        "budget_reservation_ttl_seconds": 600,
        "budget_max_tasks_per_day": 5,
        "job_max_attempts": 3,
        "job_retry_base_seconds": 10.0,
        "job_retry_max_seconds": 60.0,
    }
    values.update(overrides)
    return stage8_config(tmp_path, **values)


def _store(database, clock, **overrides) -> AnalysisJobStore:
    values = {
        "clock": clock,
        "lease_seconds": 10,
        "max_attempts": 3,
        "retry_base_seconds": 10.0,
        "retry_max_seconds": 60.0,
    }
    values.update(overrides)
    return AnalysisJobStore(database, **values)


def _worker(
    database,
    config,
    store,
    budget,
    clock,
    handler,
    *,
    worker_id="worker-1",
    job_types=("test_job",),
    concurrency=1,
):
    return Stage8Worker(
        database,
        config,
        job_store=store,
        budget_guard=budget,
        handlers={"test_job": handler},
        clock=clock,
        worker_id=worker_id,
        concurrency=concurrency,
        heartbeat_interval=60.0,
        poll_interval=0.01,
    )


def _reservation_key(job_id: int, token: str) -> str:
    return f"job:{job_id}:{token}"


def _assert_single_charge(budget: BudgetGuard, job_id: int) -> None:
    status = budget.status()
    assert status["consumed"]["tasks"] == 1
    assert status["active_reserved"]["tasks"] == 0
    assert status["reservation_counts"]["committed"] == 1
    committed_rows = [
        item
        for item in budget.list_reservations(status="committed")
        if item["job_id"] == job_id
    ]
    assert len(committed_rows) == 1
    assert committed_rows[0]["actual_resources"] == {"tasks": 1}
    assert len(
        budget.list_events(event_type="committed", reservation_key=committed_rows[0]["reservation_key"])
    ) == 1


# Scenario 1: lease expires between preparing the result and finalizing completion.
def test_lease_expired_before_finalization_does_not_commit_budget(
    database, clock, tmp_path
):
    clock.set(T0)
    config = _config(tmp_path)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)

    class ExpiringHandler(ConstantHandler):
        def handle(self, job, context):
            super().handle(job, context)
            clock.advance(seconds=20)
            return {"ok": True}

    job = store.enqueue(job_type="test_job", dedupe_key="lease-expiry")["job"]
    job_id = int(job["id"])
    worker = _worker(
        database,
        config,
        store,
        budget,
        clock,
        ExpiringHandler(),
        worker_id="stale-worker",
    )
    stale = worker.run_once()
    assert stale is not None
    assert stale.job_id == job_id
    assert stale.status == "lease_lost"
    assert stale.lease_lost is True

    job_row = store.get_job(job_id)
    assert job_row is not None
    assert job_row["status"] == "leased"
    assert clock.current > job_row["lease_expires_at"]
    status_after_stale = budget.status()
    assert status_after_stale["consumed"]["tasks"] == 0
    assert status_after_stale["active_reserved"]["tasks"] == 0
    assert status_after_stale["reservation_counts"]["released"] == 1
    assert status_after_stale["reservation_counts"]["committed"] == 0
    assert len(budget.list_events(event_type="committed")) == 0

    fresh = _worker(
        database,
        config,
        store,
        budget,
        clock,
        ConstantHandler({"fresh": True}),
        worker_id="fresh-worker",
    )
    recovered = fresh.run_once()
    assert recovered is not None
    assert recovered.job_id == job_id
    assert recovered.status == "completed"
    final_job = store.get_job(job_id)
    assert final_job is not None
    assert final_job["status"] == "completed"
    assert final_job["attempts"] == 2
    _assert_single_charge(budget, job_id)
    final_status = budget.status()
    assert final_status["reservation_counts"]["released"] == 1
    assert final_status["reservation_counts"]["committed"] == 1


# Scenarios 2, 3 and 4: legacy/partial committed budget without job completion;
# retry reuses that charge and repeated commit stays idempotent.
def test_committed_budget_without_job_completion_is_not_charged_twice(
    database, clock, tmp_path
):
    clock.set(T0)
    config = _config(tmp_path, budget_max_tasks_per_day=1)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="legacy-commit")["job"]
    job_id = int(job["id"])

    old_claim = store.claim("old-worker", now=T0, lease_seconds=10)
    assert old_claim is not None
    old_token = str(old_claim["lease_token"])
    old_key = _reservation_key(job_id, old_token)
    budget.reserve(
        old_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=old_token,
        ttl_seconds=600,
        now=T0,
    )
    # Simulate legacy state: budget committed, job still not completed.
    budget.commit(old_key, lease_token=old_token, now=T0)
    assert budget.status()["consumed"]["tasks"] == 1
    assert store.get_job(job_id)["status"] == "leased"

    clock.advance(seconds=20)
    fresh = _worker(
        database,
        config,
        store,
        budget,
        clock,
        ConstantHandler({"reused": True}),
        worker_id="fresh-worker",
    )
    result = fresh.run_once()
    assert result is not None
    assert result.job_id == job_id
    assert result.status == "completed"
    assert result.outcome == {"reused": True}

    final_job = store.get_job(job_id)
    assert final_job is not None
    assert final_job["status"] == "completed"
    assert final_job["attempts"] == 2
    _assert_single_charge(budget, job_id)
    final_status = budget.status()
    assert final_status["reservation_counts"] == {
        "active": 0,
        "committed": 1,
        "released": 0,
        "expired": 0,
    }
    events_before = budget.list_events()
    assert [event["event_type"] for event in events_before] == [
        "reserved",
        "committed",
    ]

    repeated = budget.commit(old_key, lease_token=old_token, now=clock.current)
    assert repeated["created"] is False
    assert budget.status()["consumed"]["tasks"] == 1
    assert len(budget.list_events(event_type="committed")) == 1
    assert len(budget.list_events()) == len(events_before)

    assert store.recover_expired_leases(now=clock.current) == 0
    assert budget.status()["consumed"]["tasks"] == 1
    assert len(budget.list_events()) == len(events_before)


# Scenario 5: stale Worker cannot finalize after another Worker owns a new lease.
def test_stale_worker_cannot_finalize_after_new_worker_lease(
    database, clock, tmp_path
):
    clock.set(T0)
    config = _config(tmp_path)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="stale-finalize")["job"]
    job_id = int(job["id"])

    old_claim = store.claim("old-worker", now=T0, lease_seconds=10)
    assert old_claim is not None
    old_token = str(old_claim["lease_token"])
    old_key = _reservation_key(job_id, old_token)
    budget.reserve(
        old_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=old_token,
        ttl_seconds=600,
        now=T0,
    )

    clock.advance(seconds=20)
    fresh_claim = store.claim("fresh-worker", now=clock.current, lease_seconds=10)
    assert fresh_claim is not None
    fresh_token = str(fresh_claim["lease_token"])
    fresh_key = _reservation_key(job_id, fresh_token)
    assert budget.get_reservation(old_key)["status"] == "released"
    budget.reserve(
        fresh_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=fresh_token,
        ttl_seconds=600,
        now=clock.current,
    )
    assert budget.status()["active_reserved"]["tasks"] == 1

    with pytest.raises(JobLeaseError):
        store.complete_with_budget(
            job_id,
            "old-worker",
            lease_token=old_token,
            budget_guard=budget,
            reservation_key=old_key,
            now=clock.current,
        )
    after_stale = budget.status()
    assert after_stale["consumed"]["tasks"] == 0
    assert after_stale["active_reserved"]["tasks"] == 1
    assert budget.get_reservation(old_key)["status"] == "released"
    assert budget.get_reservation(fresh_key)["status"] == "active"
    assert len(budget.list_events(event_type="committed")) == 0

    fresh_worker = _worker(
        database,
        config,
        store,
        budget,
        clock,
        ConstantHandler({"fresh": True}),
        worker_id="fresh-worker",
    )
    fresh_result = fresh_worker.process_job(
        fresh_claim, worker_id="fresh-worker"
    )
    assert fresh_result.status == "completed"
    assert fresh_result.job_id == job_id
    _assert_single_charge(budget, job_id)
    final_status = budget.status()
    assert final_status["reservation_counts"] == {
        "active": 0,
        "committed": 1,
        "released": 1,
        "expired": 0,
    }
    committed = budget.list_reservations(status="committed")
    assert len(committed) == 1
    assert committed[0]["job_id"] == job_id
    assert committed[0]["lease_token"] == fresh_token


# Scenario 6: crash/failure before transaction commit rolls back both updates.
def test_failure_before_commit_rolls_back_budget_and_job(
    database, clock, tmp_path, monkeypatch
):
    clock.set(T0)
    config = _config(tmp_path)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="rollback")["job"]
    job_id = int(job["id"])
    claimed = store.claim("worker-1", now=T0, lease_seconds=10)
    assert claimed is not None
    token = str(claimed["lease_token"])
    reservation_key = _reservation_key(job_id, token)
    budget.reserve(
        reservation_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )

    def crash_before_commit(*args, **kwargs):
        raise RuntimeError("simulated crash before transaction commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_update_leased", crash_before_commit)
        with pytest.raises(RuntimeError, match="simulated crash"):
            store.complete_with_budget(
                job_id,
                "worker-1",
                lease_token=token,
                budget_guard=budget,
                reservation_key=reservation_key,
                now=T0,
            )

    job_row = store.get_job(job_id)
    assert job_row is not None
    assert job_row["status"] == "leased"
    assert job_row["lease_token"] == token
    reservation = budget.get_reservation(reservation_key)
    assert reservation is not None
    assert reservation["status"] == "active"
    status = budget.status()
    assert status["consumed"]["tasks"] == 0
    assert status["active_reserved"]["tasks"] == 1
    assert status["reservation_counts"]["committed"] == 0
    assert [event["event_type"] for event in budget.list_events()] == ["reserved"]

    finalized = store.complete_with_budget(
        job_id,
        "worker-1",
        lease_token=token,
        budget_guard=budget,
        reservation_key=reservation_key,
        now=T0,
    )
    assert finalized["job"]["status"] == "completed"
    assert finalized["budget"]["created"] is True
    _assert_single_charge(budget, job_id)


# Scenario 7: crash after transaction commit but before Worker acknowledgement.
def test_commit_survives_lost_worker_acknowledgement_without_retry_charge(
    database, clock, tmp_path
):
    clock.set(T0)
    config = _config(tmp_path)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="ack-loss")["job"]
    job_id = int(job["id"])
    claimed = store.claim("worker-1", now=T0, lease_seconds=10)
    assert claimed is not None
    token = str(claimed["lease_token"])
    reservation_key = _reservation_key(job_id, token)
    budget.reserve(
        reservation_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )
    store.complete_with_budget(
        job_id,
        "worker-1",
        lease_token=token,
        budget_guard=budget,
        reservation_key=reservation_key,
        now=T0,
    )
    # The Worker died before observing/returning the result. The durable
    # transaction is already complete; a new Worker must not claim the job.
    restarted = _worker(
        database,
        config,
        _store(database, clock),
        BudgetGuard(database, config, clock=clock),
        clock,
        ConstantHandler(),
        worker_id="restarted-worker",
    )
    assert restarted.run_once() is None
    assert store.get_job(job_id)["status"] == "completed"
    _assert_single_charge(budget, job_id)
    assert budget.status()["reservation_counts"] == {
        "active": 0,
        "committed": 1,
        "released": 0,
        "expired": 0,
    }
    assert len(budget.list_events()) == 2


# Scenario 8: two different jobs charge the budget independently.
def test_two_different_jobs_commit_independent_budget_charges(
    database, clock, tmp_path
):
    clock.set(T0)
    config = _config(tmp_path)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job_a = store.enqueue(job_type="test_job", dedupe_key="job-a", priority=2)["job"]
    job_b = store.enqueue(job_type="test_job", dedupe_key="job-b", priority=1)["job"]
    job_ids = {int(job_a["id"]), int(job_b["id"])}
    handler = ConstantHandler()
    worker = _worker(
        database,
        config,
        store,
        budget,
        clock,
        handler,
        worker_id="worker-1",
    )
    stats = worker.run(max_jobs=2)
    assert stats["processed"] == 2
    assert stats["completed"] == 2
    assert store.status_counts()["completed"] == 2

    status = budget.status()
    assert status["consumed"]["tasks"] == 2
    assert status["active_reserved"]["tasks"] == 0
    assert status["reservation_counts"]["committed"] == 2
    committed = budget.list_reservations(status="committed")
    assert len(committed) == 2
    assert {item["job_id"] for item in committed} == job_ids
    assert len({item["lease_token"] for item in committed}) == 2
    for item in committed:
        assert item["job_id"] in job_ids
        assert item["lease_token"]
        assert item["reservation_key"] == _reservation_key(
            int(item["job_id"]), str(item["lease_token"])
        )
        assert item["actual_resources"] == {"tasks": 1}
    assert len(budget.list_events(event_type="committed")) == 2


# Scenario 9: multiple concurrent Worker threads charge each job exactly once.
def test_concurrent_workers_charge_each_job_once(database, clock, tmp_path):
    clock.set(T0)
    config = _config(tmp_path, budget_max_tasks_per_day=10)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    jobs = [
        store.enqueue(job_type="test_job", dedupe_key=f"conc-{index}")["job"]
        for index in range(6)
    ]
    job_ids = {int(job["id"]) for job in jobs}
    lock = threading.Lock()
    active = 0
    max_active = 0
    overlap = threading.Event()

    class SlowHandler(ConstantHandler):
        def handle(self, job, context):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                self.seen.append(int(job["id"]))
                if active >= 2:
                    overlap.set()
            try:
                overlap.wait(timeout=2.0)
                time.sleep(0.01)
                return {"ok": True}
            finally:
                with lock:
                    active -= 1

    worker = _worker(
        database,
        config,
        store,
        budget,
        clock,
        SlowHandler(),
        worker_id="pool-worker",
        concurrency=3,
    )
    stats = worker.run(max_jobs=6)
    assert stats["processed"] == 6
    assert stats["completed"] == 6
    assert max_active >= 2
    assert store.status_counts()["completed"] == 6

    status = budget.status()
    assert status["consumed"]["tasks"] == 6
    assert status["active_reserved"]["tasks"] == 0
    assert status["reservation_counts"]["committed"] == 6
    committed = budget.list_reservations(status="committed")
    assert len(committed) == 6
    assert {item["job_id"] for item in committed} == job_ids
    assert len({item["lease_token"] for item in committed}) == 6
    for job_id in job_ids:
        rows = [item for item in committed if item["job_id"] == job_id]
        assert len(rows) == 1
        assert rows[0]["actual_resources"] == {"tasks": 1}
    assert len(budget.list_events(event_type="committed")) == 6


# Scenario 10: repeated recovery never charges the same job twice.
def test_repeated_recovery_does_not_double_charge(database, clock, tmp_path):
    clock.set(T0)
    config = _config(tmp_path)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="recovery-idempotent")["job"]
    job_id = int(job["id"])
    claimed = store.claim("dead-worker", now=T0, lease_seconds=10)
    assert claimed is not None
    token = str(claimed["lease_token"])
    reservation_key = _reservation_key(job_id, token)
    budget.reserve(
        reservation_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )
    clock.advance(seconds=20)
    assert store.recover_expired_leases(now=clock.current) == 1
    assert store.recover_expired_leases(now=clock.current) == 0
    assert budget.get_reservation(reservation_key)["status"] == "released"
    assert len(
        budget.list_events(event_type="released", reservation_key=reservation_key)
    ) == 1
    assert budget.status()["active_reserved"]["tasks"] == 0
    assert budget.status()["consumed"]["tasks"] == 0

    worker = _worker(
        database,
        config,
        store,
        budget,
        clock,
        ConstantHandler({"recovered": True}),
        worker_id="recovery-worker",
    )
    result = worker.run_once()
    assert result is not None
    assert result.status == "completed"
    assert result.job_id == job_id
    events_after_completion = budget.list_events()
    assert [event["event_type"] for event in events_after_completion] == [
        "reserved",
        "released",
        "reserved",
        "committed",
    ]
    assert store.recover_expired_leases(now=clock.current) == 0
    assert store.recover_expired_leases(now=clock.current) == 0
    _assert_single_charge(budget, job_id)
    assert len(budget.list_events()) == len(events_after_completion)


# Scenario 4 direct budget API: one logical job has one committed charge even
# if another reservation key for the same job is committed later.
def test_repeated_commit_for_same_job_does_not_increase_consumed(
    database, clock, tmp_path
):
    clock.set(T0)
    config = _config(tmp_path)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="logical-job-commit")["job"]
    job_id = int(job["id"])
    claimed = store.claim("worker-a", now=T0, lease_seconds=10)
    assert claimed is not None
    token = str(claimed["lease_token"])
    first_key = _reservation_key(job_id, token)
    second_key = f"job:{job_id}:{token}:second"
    budget.reserve(
        first_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )
    first = budget.commit(first_key, lease_token=token, now=T0)
    assert first["created"] is True
    repeated = budget.commit(first_key, lease_token=token, now=T0)
    assert repeated["created"] is False
    assert budget.status()["consumed"]["tasks"] == 1

    budget.reserve(
        second_key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )
    second = budget.commit(second_key, lease_token=token, now=T0)
    assert second["created"] is False
    assert second["reservation"]["reservation_key"] == first_key
    second_row = budget.get_reservation(second_key)
    assert second_row is not None
    assert second_row["status"] == "released"
    status = budget.status()
    assert status["consumed"]["tasks"] == 1
    assert status["active_reserved"]["tasks"] == 0
    assert status["reservation_counts"] == {
        "active": 0,
        "committed": 1,
        "released": 1,
        "expired": 0,
    }
    events = budget.list_events()
    assert [event["event_type"] for event in events] == [
        "reserved",
        "committed",
        "reserved",
        "released",
    ]
    assert events[-1]["details"]["committed_reservation_key"] == first_key


# D1: public commit for a job-bound reservation must verify the live job lease.
def test_public_commit_requires_live_job_lease(database, clock, tmp_path):
    clock.set(T0)
    config = _config(tmp_path, budget_max_tasks_per_day=10)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    stale_job = store.enqueue(job_type="test_job", dedupe_key="stale-commit")["job"]
    stale_id = int(stale_job["id"])
    old_claim = store.claim("old-worker", now=T0, lease_seconds=10)
    assert old_claim is not None
    old_token = str(old_claim["lease_token"])
    stale_key = _reservation_key(stale_id, old_token)
    budget.reserve(
        stale_key,
        {"tasks": 1},
        job_id=stale_id,
        lease_token=old_token,
        ttl_seconds=600,
        now=T0,
    )
    clock.advance(seconds=20)
    with pytest.raises(BudgetConflictError, match="lease"):
        budget.commit(stale_key, lease_token=old_token, now=clock.current)
    stale_status = budget.status(now=clock.current)
    assert stale_status["consumed"]["tasks"] == 0
    assert stale_status["active_reserved"]["tasks"] == 1
    assert budget.get_reservation(stale_key)["status"] == "active"
    assert [event["event_type"] for event in budget.list_events()] == ["reserved"]

    live_job = store.enqueue(
        job_type="test_job", dedupe_key="live-commit", priority=10
    )["job"]
    live_id = int(live_job["id"])
    live_claim = store.claim("live-worker", now=clock.current, lease_seconds=10)
    assert live_claim is not None
    assert int(live_claim["id"]) == live_id
    live_token = str(live_claim["lease_token"])
    wrong_token = "wrong-token"
    wrong_key = _reservation_key(live_id, wrong_token)
    budget.reserve(
        wrong_key,
        {"tasks": 1},
        job_id=live_id,
        lease_token=wrong_token,
        ttl_seconds=600,
        now=clock.current,
    )
    with pytest.raises(BudgetConflictError, match="lease token"):
        budget.commit(wrong_key, lease_token=wrong_token, now=clock.current)
    assert budget.get_reservation(wrong_key)["status"] == "active"
    assert budget.status(now=clock.current)["consumed"]["tasks"] == 0

    live_key = _reservation_key(live_id, live_token)
    budget.reserve(
        live_key,
        {"tasks": 1},
        job_id=live_id,
        lease_token=live_token,
        ttl_seconds=600,
        now=clock.current,
    )
    committed = budget.commit(live_key, lease_token=live_token, now=clock.current)
    assert committed["created"] is True
    assert committed["reservation"]["status"] == "committed"
    assert budget.status(now=clock.current)["consumed"]["tasks"] == 1

    pending_job = store.enqueue(
        job_type="test_job", dedupe_key="pending-commit", priority=1
    )["job"]
    pending_id = int(pending_job["id"])
    pending_key = _reservation_key(pending_id, "pending-token")
    budget.reserve(
        pending_key,
        {"tasks": 1},
        job_id=pending_id,
        lease_token="pending-token",
        ttl_seconds=600,
        now=clock.current,
    )
    with pytest.raises(BudgetConflictError, match="not leased"):
        budget.commit(
            pending_key, lease_token="pending-token", now=clock.current
        )
    assert budget.get_reservation(pending_key)["status"] == "active"
    assert budget.status(now=clock.current)["consumed"]["tasks"] == 1


# D1: concurrent public commit attempts for the same live job reservation.
def test_concurrent_public_commit_charges_once(database, clock, tmp_path):
    clock.set(T0)
    config = _config(tmp_path, budget_max_tasks_per_day=10)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="concurrent-commit")["job"]
    job_id = int(job["id"])
    claimed = store.claim("worker-a", now=T0, lease_seconds=10)
    assert claimed is not None
    token = str(claimed["lease_token"])
    key = _reservation_key(job_id, token)
    budget.reserve(
        key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )
    barrier = threading.Barrier(2)
    created_flags: list[bool] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def call_commit() -> None:
        guard = BudgetGuard(database, config, clock=clock)
        barrier.wait()
        try:
            result = guard.commit(key, lease_token=token, now=T0)
            with lock:
                created_flags.append(bool(result["created"]))
        except BaseException as exc:  # pragma: no cover - defensive
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=call_commit) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert sorted(created_flags) == [False, True]
    status = budget.status(now=T0)
    assert status["consumed"]["tasks"] == 1
    assert status["reservation_counts"]["committed"] == 1
    events = budget.list_events()
    assert [event["event_type"] for event in events] == [
        "reserved",
        "committed",
    ]


# D2: consume with job_id enforces one committed charge per logical Job.
def test_consume_job_id_is_idempotent_and_preserves_unbound_semantics(
    database, clock, tmp_path
):
    clock.set(T0)
    config = _config(tmp_path, budget_max_tasks_per_day=10)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="consume-job")["job"]
    job_id = int(job["id"])

    first = budget.consume(
        "manual:first", {"tasks": 1}, job_id=job_id, now=T0
    )
    assert first["created"] is True
    assert first["reservation"]["actual_resources"] == {"tasks": 1}
    first_key = first["reservation"]["reservation_key"]
    second = budget.consume(
        "manual:second", {"tasks": 1}, job_id=job_id, now=T0
    )
    assert second["created"] is False
    assert second["reservation"]["reservation_key"] == first_key
    repeated_key = budget.consume(
        "manual:first", {"tasks": 1}, job_id=job_id, now=T0
    )
    assert repeated_key["created"] is False

    with pytest.raises(BudgetConflictError, match="different resources"):
        budget.consume(
            "manual:different", {"tasks": 2}, job_id=job_id, now=T0
        )
    status = budget.status(now=T0)
    assert status["consumed"]["tasks"] == 1
    assert status["reservation_counts"]["committed"] == 1
    consumed_events = budget.list_events(event_type="consumed")
    assert len(consumed_events) == 1
    assert consumed_events[0]["reservation_key"] == first_key
    assert len(budget.list_events()) == 1

    unbound_first = budget.consume("unbound:first", {"tasks": 1}, now=T0)
    unbound_second = budget.consume("unbound:second", {"tasks": 1}, now=T0)
    assert unbound_first["created"] is True
    assert unbound_second["created"] is True
    assert budget.status(now=T0)["consumed"]["tasks"] == 3
    assert budget.status(now=T0)["reservation_counts"]["committed"] == 3


# D2: concurrent consume calls for the same logical Job charge once.
def test_concurrent_consume_same_job_charges_once(database, clock, tmp_path):
    clock.set(T0)
    config = _config(tmp_path, budget_max_tasks_per_day=10)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="concurrent-consume")["job"]
    job_id = int(job["id"])

    barrier = threading.Barrier(2)
    outcomes: list[tuple[bool, str]] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def call_consume(index: int) -> None:
        guard = BudgetGuard(database, config, clock=clock)
        barrier.wait()
        try:
            result = guard.consume(
                f"manual:concurrent:{index}",
                {"tasks": 1},
                job_id=job_id,
                now=T0,
            )
            with lock:
                outcomes.append(
                    (bool(result["created"]), str(result["reservation"]["reservation_key"]))
                )
        except BaseException as exc:  # pragma: no cover - defensive
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=call_consume, args=(index,))
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert sorted(item[0] for item in outcomes) == [False, True]
    assert len({item[1] for item in outcomes}) == 1
    status = budget.status(now=T0)
    assert status["consumed"]["tasks"] == 1
    assert status["reservation_counts"]["committed"] == 1
    assert len(budget.list_events(event_type="consumed")) == 1


# D3: direct complete() must not complete a job with an active reservation.
def test_direct_complete_rejects_active_budget_reservation(
    database, clock, tmp_path
):
    clock.set(T0)
    config = _config(tmp_path, budget_max_tasks_per_day=10)
    store = _store(database, clock)
    budget = BudgetGuard(database, config, clock=clock)
    job = store.enqueue(job_type="test_job", dedupe_key="direct-complete")["job"]
    job_id = int(job["id"])
    claimed = store.claim("worker-a", now=T0, lease_seconds=10)
    assert claimed is not None
    token = str(claimed["lease_token"])
    key = _reservation_key(job_id, token)
    budget.reserve(
        key,
        {"tasks": 1},
        job_id=job_id,
        lease_token=token,
        ttl_seconds=600,
        now=T0,
    )

    with pytest.raises(JobStateError, match="active budget reservation"):
        store.complete(job_id, "worker-a", lease_token=token, now=T0)

    job_row = store.get_job(job_id)
    assert job_row is not None
    assert job_row["status"] == "leased"
    assert job_row["lease_token"] == token
    assert job_row["finished_at"] is None
    reservation = budget.get_reservation(key)
    assert reservation is not None
    assert reservation["status"] == "active"
    status = budget.status(now=T0)
    assert status["consumed"]["tasks"] == 0
    assert status["active_reserved"]["tasks"] == 1
    assert status["reservation_counts"]["active"] == 1
    assert [event["event_type"] for event in budget.list_events()] == [
        "reserved"
    ]

    finalized = store.complete_with_budget(
        job_id,
        "worker-a",
        lease_token=token,
        budget_guard=budget,
        reservation_key=key,
        now=T0,
    )
    assert finalized["job"]["status"] == "completed"
    assert finalized["budget"]["created"] is True
    _assert_single_charge(budget, job_id)
    assert budget.status(now=T0)["active_reserved"]["tasks"] == 0
