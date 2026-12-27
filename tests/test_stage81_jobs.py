from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from discovery.database import AnalysisJob, Database
from discovery.patterns.jobs import AnalysisJobStore, JobLeaseError, JobStateError
from tests.conftest import sqlite_url

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _store(db, clock, **overrides) -> AnalysisJobStore:
    values = {
        "clock": clock,
        "lease_seconds": 300,
        "max_attempts": 2,
        "retry_base_seconds": 60.0,
        "retry_max_seconds": 600.0,
    }
    values.update(overrides)
    return AnalysisJobStore(db, **values)


def _token(job: dict) -> str:
    token = job["lease_token"]
    assert isinstance(token, str) and len(token) == 32
    return token


def test_enqueue_defaults_and_deduplication(database, clock):
    clock.set(T0)
    store = _store(database, clock)
    created = store.enqueue(
        job_type="thumbnail_fetch",
        dedupe_key="thumb:vid00000001:maxres:v1",
        payload={"video_id": "vid00000001", "variant": "maxres"},
        priority=10,
    )
    assert created["created"] is True
    job = created["job"]
    assert job["job_type"] == "thumbnail_fetch"
    assert job["dedupe_key"] == "thumb:vid00000001:maxres:v1"
    assert job["payload"] == {"video_id": "vid00000001", "variant": "maxres"}
    assert job["status"] == "pending"
    assert job["priority"] == 10
    assert job["attempts"] == 0
    assert job["max_attempts"] == 2
    assert job["created_at"] == T0
    assert job["updated_at"] == T0
    assert job["started_at"] is None
    assert job["finished_at"] is None
    assert job["next_attempt_at"] is None
    assert job["lease_owner"] is None
    assert job["lease_token"] is None
    assert job["lease_expires_at"] is None
    assert job["last_error"] is None

    duplicate = store.enqueue(
        job_type="different_type",
        dedupe_key="thumb:vid00000001:maxres:v1",
        payload={"ignored": True},
        priority=99,
    )
    assert duplicate["created"] is False
    assert duplicate["job"]["id"] == job["id"]
    assert duplicate["job"]["job_type"] == "thumbnail_fetch"
    assert duplicate["job"]["payload"] == {"video_id": "vid00000001", "variant": "maxres"}
    assert store.status_counts() == {
        "pending": 1,
        "leased": 0,
        "completed": 0,
        "failed": 0,
        "cancelled": 0,
    }
    assert store.get_job(int(job["id"]))["dedupe_key"] == job["dedupe_key"]
    assert store.get_job_by_dedupe_key(job["dedupe_key"])["id"] == job["id"]
    assert store.get_job(999999) is None
    assert len(store.list_jobs(status="pending")) == 1
    assert store.list_jobs(job_type="other") == []


def test_enqueue_validation(database, clock):
    clock.set(T0)
    store = _store(database, clock)
    with pytest.raises(ValueError):
        store.enqueue(job_type="Bad Type", dedupe_key="k")
    with pytest.raises(ValueError):
        store.enqueue(job_type="ocr", dedupe_key="")
    with pytest.raises(ValueError):
        store.enqueue(job_type="ocr", dedupe_key="x" * 129)
    with pytest.raises(ValueError):
        store.enqueue(job_type="ocr", dedupe_key="k", payload=["not", "object"])
    with pytest.raises(ValueError):
        store.enqueue(job_type="ocr", dedupe_key="k", payload={"x": float("nan")})
    with pytest.raises(ValueError):
        store.enqueue(job_type="ocr", dedupe_key="k", priority=True)
    with pytest.raises(ValueError):
        store.enqueue(job_type="ocr", dedupe_key="k", max_attempts=0)
    assert store.status_counts()["pending"] == 0


def test_claim_orders_by_priority_then_creation_and_returns_unique_fencing_tokens(database, clock):
    clock.set(T0)
    store = _store(database, clock)
    low = store.enqueue(job_type="low_priority", dedupe_key="low", priority=1)["job"]
    clock.advance(seconds=1)
    high_old = store.enqueue(job_type="ocr", dedupe_key="high-old", priority=10)["job"]
    clock.advance(seconds=1)
    high_new = store.enqueue(job_type="ocr", dedupe_key="high-new", priority=10)["job"]
    clock.advance(seconds=1)

    only_ocr = store.claim("worker-1", job_types=["ocr"])
    assert only_ocr is not None and only_ocr["id"] == high_old["id"]
    assert only_ocr["status"] == "leased"
    assert only_ocr["attempts"] == 1
    assert only_ocr["lease_owner"] == "worker-1"
    assert only_ocr["lease_expires_at"] == clock.current + timedelta(seconds=300)
    assert only_ocr["started_at"] == clock.current
    first_token = _token(only_ocr)

    second_ocr = store.claim("worker-2", job_types=["ocr"])
    assert second_ocr is not None and second_ocr["id"] == high_new["id"]
    second_token = _token(second_ocr)
    assert second_token != first_token
    assert store.claim("worker-3", job_types=["ocr"]) is None

    low_claim = store.claim("worker-4")
    assert low_claim is not None and low_claim["id"] == low["id"]
    low_token = _token(low_claim)
    assert len({first_token, second_token, low_token}) == 3
    assert store.claim("worker-5") is None
    assert store.status_counts()["leased"] == 3


def test_complete_renew_and_ownership_token_errors(database, clock):
    clock.set(T0)
    store = _store(database, clock)
    job = store.enqueue(job_type="ocr", dedupe_key="k1")["job"]
    job_id = int(job["id"])
    claimed = store.claim("worker-a")
    assert claimed is not None
    token = _token(claimed)

    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-b", lease_token=token)
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-a", lease_token="wrong-token")
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-a", lease_token=None)
    with pytest.raises(LookupError):
        store.complete(job_id + 100, "worker-a", lease_token=token)
    with pytest.raises(JobLeaseError):
        store.renew_lease(job_id, "worker-b", lease_token=token)
    with pytest.raises(JobLeaseError):
        store.renew_lease(job_id, "worker-a", lease_token="wrong-token")
    with pytest.raises(JobLeaseError):
        store.fail(job_id, "worker-b", "not owner", lease_token=token)
    with pytest.raises(JobLeaseError):
        store.fail(job_id, "worker-a", "wrong token", lease_token="wrong-token")
    # Failed attempts with wrong tokens did not consume leases or alter state.
    unchanged = store.get_job(job_id)
    assert unchanged["status"] == "leased"
    assert unchanged["lease_owner"] == "worker-a"
    assert unchanged["lease_token"] == token
    assert unchanged["attempts"] == 1

    clock.advance(seconds=100)
    renewed = store.renew_lease(
        job_id, "worker-a", lease_token=token, lease_seconds=200
    )
    assert renewed["lease_expires_at"] == clock.current + timedelta(seconds=200)
    assert renewed["lease_owner"] == "worker-a"
    assert renewed["lease_token"] == token

    completed = store.complete(job_id, "worker-a", lease_token=token)
    assert completed["status"] == "completed"
    assert completed["finished_at"] == clock.current
    assert completed["lease_owner"] is None
    assert completed["lease_token"] is None
    assert completed["lease_expires_at"] is None
    assert completed["next_attempt_at"] is None
    assert completed["last_error"] is None
    assert completed["attempts"] == 1
    assert store.claim("worker-a") is None
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-a", lease_token=token)
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-a", lease_token=_token(claimed))
    with pytest.raises(JobStateError):
        store.cancel(job_id)


def test_same_worker_id_reclaim_rejects_stale_fencing_token(database, clock):
    """Regression from independent audit: owner id alone is not a fencing token."""

    clock.set(T0)
    store = _store(database, clock, lease_seconds=300, max_attempts=3)
    job = store.enqueue(job_type="ocr", dedupe_key="same-worker-fencing")["job"]
    job_id = int(job["id"])

    first = store.claim("worker-a")
    assert first is not None
    old_token = _token(first)
    assert first["attempts"] == 1
    assert first["lease_owner"] == "worker-a"

    # Lease expires; the SAME worker_id reclaims the task.
    clock.advance(seconds=301)
    second = store.claim("worker-a")
    assert second is not None
    new_token = _token(second)
    assert second["id"] == job_id
    assert second["lease_owner"] == "worker-a"
    assert second["attempts"] == 2
    assert new_token != old_token

    # Old execution (attempt 1) still knows worker_id and job_id but only the
    # stale token. All three lease operations must be rejected.
    with pytest.raises(JobLeaseError, match="token"):
        store.complete(job_id, "worker-a", lease_token=old_token)
    with pytest.raises(JobLeaseError, match="token"):
        store.fail(job_id, "worker-a", "stale failure", lease_token=old_token)
    with pytest.raises(JobLeaseError, match="token"):
        store.renew_lease(job_id, "worker-a", lease_token=old_token)

    still_second = store.get_job(job_id)
    assert still_second["status"] == "leased"
    assert still_second["lease_owner"] == "worker-a"
    assert still_second["lease_token"] == new_token
    assert still_second["attempts"] == 2
    assert still_second["finished_at"] is None

    # New attempt continues normally with its own token.
    clock.advance(seconds=10)
    renewed = store.renew_lease(
        job_id, "worker-a", lease_token=new_token, lease_seconds=120
    )
    assert renewed["lease_expires_at"] == clock.current + timedelta(seconds=120)
    completed = store.complete(job_id, "worker-a", lease_token=new_token)
    assert completed["status"] == "completed"
    assert completed["attempts"] == 2
    assert completed["lease_token"] is None
    # Even after completion the stale token remains invalid.
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-a", lease_token=old_token)


def test_retry_after_failure_until_max_attempts_and_backoff(database, clock):
    clock.set(T0)
    store = _store(database, clock, max_attempts=2, retry_base_seconds=60, retry_max_seconds=600)
    job = store.enqueue(job_type="ocr", dedupe_key="retry-me", payload={"x": 1})["job"]
    job_id = int(job["id"])

    first = store.claim("worker-a")
    assert first is not None and first["attempts"] == 1
    first_token = _token(first)
    failed_once = store.fail(
        job_id,
        "worker-a",
        "temporary OCR failure " + "x" * 5000,
        lease_token=first_token,
        retryable=True,
    )
    assert failed_once["status"] == "pending"
    assert failed_once["attempts"] == 1
    assert failed_once["finished_at"] is None
    assert failed_once["lease_owner"] is None
    assert failed_once["lease_token"] is None
    assert failed_once["lease_expires_at"] is None
    assert failed_once["started_at"] == T0
    assert failed_once["next_attempt_at"] == T0 + timedelta(seconds=60)
    assert failed_once["last_error"].startswith("temporary OCR failure")
    assert len(failed_once["last_error"]) == 2000
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-a", lease_token=first_token)

    # Not due before next_attempt_at.
    assert store.claim("worker-b") is None
    clock.advance(seconds=59)
    assert store.claim("worker-b") is None
    clock.advance(seconds=1)
    second = store.claim("worker-b")
    assert second is not None
    second_token = _token(second)
    assert second_token != first_token
    assert second["attempts"] == 2
    assert second["lease_owner"] == "worker-b"
    assert second["started_at"] == T0  # first start is preserved

    failed_final = store.fail(
        job_id,
        "worker-b",
        "still failing",
        lease_token=second_token,
        retryable=True,
    )
    assert failed_final["status"] == "failed"
    assert failed_final["finished_at"] == clock.current
    assert failed_final["next_attempt_at"] is None
    assert failed_final["lease_owner"] is None
    assert failed_final["lease_token"] is None
    assert failed_final["attempts"] == 2
    assert failed_final["last_error"] == "still failing"
    assert store.claim("worker-c") is None
    assert store.status_counts()["failed"] == 1

    # Dedupe key remains unique after terminal state; a new run needs a new key.
    assert store.enqueue(job_type="ocr", dedupe_key="retry-me")["created"] is False


def test_non_retryable_failure_and_custom_delay(database, clock):
    clock.set(T0)
    store = _store(database, clock, max_attempts=5)
    permanent = store.enqueue(job_type="ocr", dedupe_key="permanent")["job"]
    claimed = store.claim("worker-a")
    failed = store.fail(
        int(permanent["id"]),
        "worker-a",
        "bad payload",
        lease_token=_token(claimed),
        retryable=False,
    )
    assert failed["status"] == "failed"
    assert failed["attempts"] == 1
    assert failed["finished_at"] == clock.current

    custom = store.enqueue(job_type="ocr", dedupe_key="custom-delay")["job"]
    claimed = store.claim("worker-a")
    retried = store.fail(
        int(custom["id"]),
        "worker-a",
        "wait a bit",
        lease_token=_token(claimed),
        retryable=True,
        retry_delay_seconds=0,
    )
    assert retried["status"] == "pending"
    assert retried["next_attempt_at"] == clock.current
    assert store.claim("worker-b")["id"] == custom["id"]

    backoff_job = store.enqueue(job_type="ocr", dedupe_key="backoff", max_attempts=4)["job"]
    claimed = store.claim("worker-a")
    store.fail(
        int(backoff_job["id"]),
        "worker-a",
        "e1",
        lease_token=_token(claimed),
        retry_delay_seconds=0,
    )
    claimed = store.claim("worker-b")
    second_fail = store.fail(
        int(backoff_job["id"]),
        "worker-b",
        "e2",
        lease_token=_token(claimed),
        retry_delay_seconds=0,
    )
    assert second_fail["status"] == "pending" and second_fail["attempts"] == 2
    claimed = store.claim("worker-c")
    third_fail = store.fail(
        int(backoff_job["id"]),
        "worker-c",
        "e3",
        lease_token=_token(claimed),
        retryable=True,
    )
    # Default backoff for attempt 3: base * 2^(3-1) = 240 seconds.
    assert third_fail["next_attempt_at"] == clock.current + timedelta(seconds=240)


def test_lease_expiration_recovery_prevents_stale_worker_completion(database, clock):
    clock.set(T0)
    store = _store(database, clock, lease_seconds=300, max_attempts=2)
    job = store.enqueue(job_type="ocr", dedupe_key="crashy")["job"]
    job_id = int(job["id"])

    first = store.claim("worker-a")
    assert first is not None and first["attempts"] == 1
    first_token = _token(first)
    # Simulated crash: worker-a disappears; after lease expiry worker-b recovers it.
    clock.advance(seconds=301)
    second = store.claim("worker-b")
    assert second is not None
    second_token = _token(second)
    assert second["id"] == job_id
    assert second["lease_owner"] == "worker-b"
    assert second["attempts"] == 2
    assert second_token != first_token
    assert "lease expired" in second["last_error"]
    assert second["status"] == "leased"

    # A stale worker cannot complete/fail/renew after losing its lease.
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-a", lease_token=first_token)
    with pytest.raises(JobLeaseError):
        store.fail(job_id, "worker-a", "stale result", lease_token=first_token)
    with pytest.raises(JobLeaseError):
        store.renew_lease(job_id, "worker-a", lease_token=first_token)
    assert store.get_job(job_id)["lease_owner"] == "worker-b"
    assert store.get_job(job_id)["lease_token"] == second_token

    # Second crash exhausts max_attempts -> failed, never leased again.
    clock.advance(seconds=301)
    recovered = store.recover_expired_leases()
    assert recovered == 1
    terminal = store.get_job(job_id)
    assert terminal["status"] == "failed"
    assert terminal["attempts"] == 2
    assert terminal["finished_at"] == clock.current
    assert terminal["lease_owner"] is None
    assert terminal["lease_token"] is None
    assert terminal["lease_expires_at"] is None
    assert "maximum attempts" in terminal["last_error"]
    assert store.claim("worker-c") is None
    assert store.recover_expired_leases() == 0
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "worker-b", lease_token=second_token)


def test_claim_recovers_expired_lease_in_same_transaction(database, clock):
    clock.set(T0)
    store = _store(database, clock, lease_seconds=10, max_attempts=3)
    first_job = store.enqueue(job_type="ocr", dedupe_key="first", priority=1)["job"]
    second_job = store.enqueue(job_type="ocr", dedupe_key="second", priority=5)["job"]
    # Claim the higher-priority second job first.
    claimed = store.claim("crashed-worker")
    assert claimed is not None and claimed["id"] == second_job["id"]
    old_token = _token(claimed)
    # First job remains pending; advance beyond lease of the crashed job.
    clock.advance(seconds=11)
    # Claim should recover crashed job and then choose highest-priority pending: the recovered job (priority 5).
    recovered_claim = store.claim("recovery-worker")
    assert recovered_claim is not None
    assert recovered_claim["id"] == second_job["id"]
    assert recovered_claim["attempts"] == 2
    assert recovered_claim["lease_owner"] == "recovery-worker"
    assert _token(recovered_claim) != old_token
    next_claim = store.claim("worker-2")
    assert next_claim is not None and next_claim["id"] == first_job["id"]


def test_pending_job_is_not_affected_by_lease_recovery_and_retry_wait_not_claimable(
    database, clock
):
    clock.set(T0)
    store = _store(database, clock)
    job = store.enqueue(job_type="ocr", dedupe_key="waiting")["job"]
    claimed = store.claim("worker-a")
    waiting = store.fail(
        int(job["id"]),
        "worker-a",
        "temporary",
        lease_token=_token(claimed),
        retryable=True,
    )
    assert waiting["next_attempt_at"] == T0 + timedelta(seconds=60)
    clock.advance(seconds=30)
    assert store.recover_expired_leases() == 0
    assert store.claim("worker-b") is None
    clock.advance(seconds=31)
    claimed = store.claim("worker-b")
    assert claimed is not None and claimed["attempts"] == 2


def test_cancel_pending_job(database, clock):
    clock.set(T0)
    store = _store(database, clock)
    pending = store.enqueue(job_type="ocr", dedupe_key="cancel-me")["job"]
    cancelled = store.cancel(int(pending["id"]), reason="no longer needed")
    assert cancelled["status"] == "cancelled"
    assert cancelled["finished_at"] == T0
    assert cancelled["lease_token"] is None
    assert cancelled["last_error"] == "no longer needed"
    assert store.cancel(int(pending["id"]))["status"] == "cancelled"
    assert store.claim("worker") is None

    leased = store.enqueue(job_type="ocr", dedupe_key="cancel-leased")["job"]
    store.claim("worker")
    with pytest.raises(JobStateError):
        store.cancel(int(leased["id"]))
    with pytest.raises(LookupError):
        store.cancel(999999)


def test_concurrent_claims_return_each_job_once(database, clock):
    clock.set(T0)
    store = _store(database, clock)
    job = store.enqueue(job_type="ocr", dedupe_key="concurrent-single", priority=1)["job"]
    barrier = threading.Barrier(4)
    results: list[object] = []
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        local_db = Database(database.url)
        try:
            local_store = _store(local_db, clock)
            barrier.wait(timeout=10)
            results.append(local_store.claim(f"worker-{index}"))
        except BaseException as exc:  # pragma: no cover - failure diagnostics
            errors.append(exc)
        finally:
            local_db.dispose()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(4)))
    assert errors == []
    claimed = [item for item in results if item is not None]
    assert len(claimed) == 1
    assert claimed[0]["id"] == job["id"]
    assert claimed[0]["attempts"] == 1
    assert _token(claimed[0])
    assert store.get_job(int(job["id"]))["status"] == "leased"
    assert store.status_counts()["leased"] == 1


def test_concurrent_workers_do_not_double_process_multiple_jobs(database, clock):
    clock.set(T0)
    store = _store(database, clock)
    jobs = [
        store.enqueue(job_type="ocr", dedupe_key=f"multi-{index}", priority=index)["job"]
        for index in range(6)
    ]
    barrier = threading.Barrier(3)
    claimed: list[int] = []
    tokens: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        local_db = Database(database.url)
        try:
            local_store = _store(local_db, clock)
            barrier.wait(timeout=10)
            while True:
                job = local_store.claim(f"pool-{index}")
                if job is None:
                    break
                with lock:
                    claimed.append(int(job["id"]))
                    tokens.append(_token(job))
                local_store.complete(
                    int(job["id"]), f"pool-{index}", lease_token=_token(job)
                )
        finally:
            local_db.dispose()

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(worker, range(3)))
    assert sorted(claimed) == sorted(int(job["id"]) for job in jobs)
    assert len(claimed) == len(set(claimed)) == 6
    assert len(tokens) == len(set(tokens)) == 6
    assert store.status_counts() == {
        "pending": 0,
        "leased": 0,
        "completed": 6,
        "failed": 0,
        "cancelled": 0,
    }


def test_concurrent_same_worker_id_claim_still_has_distinct_tokens(database, clock):
    clock.set(T0)
    store = _store(database, clock)
    store.enqueue(job_type="ocr", dedupe_key="same-id-1", priority=2)
    store.enqueue(job_type="ocr", dedupe_key="same-id-2", priority=1)
    barrier = threading.Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def worker() -> None:
        local_db = Database(database.url)
        try:
            local_store = _store(local_db, clock)
            barrier.wait(timeout=10)
            results.append(local_store.claim("shared-worker-id"))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            local_db.dispose()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: worker(), range(2)))
    assert errors == []
    claimed = [item for item in results if item is not None]
    assert len(claimed) == 2
    assert len({item["id"] for item in claimed}) == 2
    tokens = [_token(item) for item in claimed]
    assert len(set(tokens)) == 2
    # Cross-token operations must be rejected even with identical worker_id.
    first, second = claimed
    with pytest.raises(JobLeaseError):
        store.complete(
            int(first["id"]), "shared-worker-id", lease_token=_token(second)
        )
    with pytest.raises(JobLeaseError):
        store.complete(
            int(second["id"]), "shared-worker-id", lease_token=_token(first)
        )


def test_database_check_constraints_reject_invalid_states(database):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        with database.session() as session:
            session.add(
                AnalysisJob(
                    job_type="ocr",
                    dedupe_key="bad-state",
                    status="leased",
                    lease_owner="worker",
                    lease_token=None,
                    lease_expires_at=T0,
                    max_attempts=3,
                    attempts=1,
                    created_at=T0,
                    updated_at=T0,
                )
            )
            session.flush()
    with pytest.raises(IntegrityError):
        with database.session() as session:
            session.add(
                AnalysisJob(
                    job_type="ocr",
                    dedupe_key="bad-token-state",
                    status="pending",
                    lease_owner=None,
                    lease_token="should-be-null",
                    lease_expires_at=None,
                    max_attempts=3,
                    attempts=0,
                    created_at=T0,
                    updated_at=T0,
                )
            )
            session.flush()
