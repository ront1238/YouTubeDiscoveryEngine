"""Durable Stage 8.2 background analysis worker.

The worker is intentionally independent from MonitorRuntime and is never
started automatically by migrate/collector/monitor commands. It processes
``analysis_jobs`` with:

* atomic claim + lease + unique fencing token (from AnalysisJobStore);
* background heartbeat renewing both the job lease and the Budget Guard
  reservation;
* per-job persistent budget reservation/commit/release;
* bounded concurrency and graceful shutdown (finish in-flight jobs, stop
  claiming new ones);
* retries with exponential backoff through AnalysisJobStore;
* recovery of expired leases happens atomically during claim;
* no infinite processing loop: ``max_attempts`` bounds retries and handlers
  classify permanent failures as non-retryable.
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from discovery.patterns.budget import (
    BudgetConflictError,
    BudgetError,
    BudgetExceeded,
    BudgetGuard,
    BudgetReservationError,
)
from discovery.patterns.config import Stage8Config
from discovery.patterns.handlers import (
    JobExecutionError,
    build_default_handlers,
)
from discovery.patterns.jobs import AnalysisJobStore, JobLeaseError
from discovery.timeutils import to_utc, utc_now


@dataclass
class ProcessResult:
    job_id: int
    job_type: str
    status: str
    outcome: dict[str, object] | None = None
    error: str | None = None
    retryable: bool | None = None
    budget_denied: bool = False
    lease_lost: bool = False
    job: dict[str, object] | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "job_type": self.job_type,
            "status": self.status,
            "outcome": self.outcome,
            "error": self.error,
            "retryable": self.retryable,
            "budget_denied": self.budget_denied,
            "lease_lost": self.lease_lost,
        }


class JobContext:
    """Per-job execution context passed to handlers."""

    def __init__(
        self,
        *,
        worker: "Stage8Worker",
        job: Mapping[str, object],
        lease_token: str,
        reservation_key: str,
        committed_reused: bool = False,
    ) -> None:
        self.worker = worker
        self.job = dict(job)
        self.lease_token = lease_token
        self.reservation_key = reservation_key
        self.committed_reused = committed_reused
        self.usage: dict[str, int] | None = None
        self.lost_reason: str | None = None
        self._lost_lock = threading.Lock()
        self._stop_heartbeat = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None

    def set_usage(self, resources: Mapping[str, int]) -> None:
        self.usage = dict(resources)

    def mark_lost(self, reason: object) -> None:
        with self._lost_lock:
            if self.lost_reason is None:
                self.lost_reason = str(reason)[:1000]

    def raise_if_lease_lost(self) -> None:
        if self.lost_reason is not None:
            raise JobExecutionError(
                f"worker lease/budget heartbeat lost: {self.lost_reason}",
                retryable=True,
                code="lease_lost",
            )

    def stop_heartbeat(self) -> None:
        self._stop_heartbeat.set()
        thread = self._heartbeat_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._heartbeat_thread = None


class Stage8Worker:
    """Bounded-concurrency durable worker for Stage 8 analysis jobs."""

    def __init__(
        self,
        database,
        config: Stage8Config | None = None,
        *,
        job_store: AnalysisJobStore | None = None,
        budget_guard: BudgetGuard | None = None,
        handlers: Mapping[str, object] | None = None,
        clock: Callable[[], datetime] = utc_now,
        worker_id: str | None = None,
        concurrency: int | None = None,
        poll_interval: float | None = None,
        heartbeat_interval: float | None = None,
        job_types: Iterable[str] | None = None,
        logger: Callable[[str], None] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        if isinstance(concurrency, bool) and concurrency is not None:
            raise ValueError("concurrency must be a positive integer")
        self.db = database
        self.config = config or Stage8Config()
        self._clock = clock
        self._log_callback = logger
        self._sleeper = sleeper
        self.worker_id = worker_id or (
            f"stage8-worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        self.concurrency = (
            int(self.config.worker_max_concurrency)
            if concurrency is None
            else int(concurrency)
        )
        if self.concurrency < 1 or self.concurrency > 64:
            raise ValueError("concurrency must be an integer in [1, 64]")
        self.poll_interval = (
            float(self.config.worker_poll_interval_seconds)
            if poll_interval is None
            else float(poll_interval)
        )
        if self.poll_interval < 0:
            raise ValueError("poll_interval must be non-negative")
        if heartbeat_interval is not None:
            self.heartbeat_interval = float(heartbeat_interval)
        elif self.config.worker_heartbeat_seconds is not None:
            self.heartbeat_interval = float(self.config.worker_heartbeat_seconds)
        else:
            # Heartbeat must comfortably precede both TTLs (job lease and
            # budget reservation) so neither expires between renewals.
            ttl_bound = min(
                float(self.config.job_lease_seconds),
                float(self.config.budget_reservation_ttl_seconds),
            )
            self.heartbeat_interval = max(0.05, min(ttl_bound / 3.0, 60.0))
        if self.heartbeat_interval <= 0:
            raise ValueError("heartbeat_interval must be positive")

        self.job_store = job_store or AnalysisJobStore(
            database,
            clock=clock,
            lease_seconds=self.config.job_lease_seconds,
            max_attempts=self.config.job_max_attempts,
            retry_base_seconds=self.config.job_retry_base_seconds,
            retry_max_seconds=self.config.job_retry_max_seconds,
        )
        self.budget = budget_guard or BudgetGuard(
            database, self.config, clock=clock
        )
        if handlers is None:
            self.handlers = build_default_handlers(
                database,
                self.config,
                job_store=self.job_store,
                clock=clock,
            )
        else:
            self.handlers = dict(handlers)
        allowed = list(self.job_types_from_handlers())
        if job_types is not None:
            explicit = list(job_types)
            if not explicit:
                raise ValueError("job_types must not be empty when provided")
            allowed = explicit
        self.job_types = tuple(allowed)
        self._stop_event = threading.Event()

    def job_types_from_handlers(self) -> tuple[str, ...]:
        return tuple(str(name) for name in self.handlers)

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def _log(self, message: str) -> None:
        text = str(message)[:2000]
        if callable(self._log_callback):
            self._log_callback(text)

    def request_stop(self) -> None:
        self._stop_event.set()

    # --------------------------------------------------------- reservation IO

    @staticmethod
    def _reservation_key(job: Mapping[str, object], lease_token: str) -> str:
        return f"job:{int(job['id'])}:{lease_token}"

    def _release_budget(
        self,
        context: JobContext,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        if getattr(context, "committed_reused", False):
            return
        try:
            self.budget.release(
                context.reservation_key,
                reason=reason,
                lease_token=context.lease_token,
                now=now,
            )
        except (BudgetError, ValueError) as exc:
            self._log(
                f"job {context.job.get('id')}: budget release skipped: {exc}"
            )

    def _lease_is_live(
        self, job_id: int, owner: str, token: str, now: datetime
    ) -> bool:
        try:
            row = self.job_store.get_job(job_id)
        except Exception:
            return False
        if row is None or row.get("status") != "leased":
            return False
        if row.get("lease_owner") != owner:
            return False
        if row.get("lease_token") != token:
            return False
        expires_at = row.get("lease_expires_at")
        return isinstance(expires_at, datetime) and to_utc(expires_at) > now

    def _start_heartbeat(self, context: JobContext, owner: str) -> None:
        job_id = int(context.job["id"])
        token = context.lease_token

        def beat() -> None:
            while not context._stop_heartbeat.wait(self.heartbeat_interval):
                try:
                    now = self._now()
                    self.job_store.renew_lease(
                        job_id,
                        owner,
                        lease_token=token,
                        lease_seconds=self.config.job_lease_seconds,
                        now=now,
                    )
                    if not context.committed_reused:
                        self.budget.renew(
                            context.reservation_key,
                            ttl_seconds=self.config.budget_reservation_ttl_seconds,
                            lease_token=token,
                            now=now,
                        )
                except Exception as exc:
                    context.mark_lost(f"heartbeat failed: {type(exc).__name__}: {exc}")
                    self._log(
                        f"job {job_id}: heartbeat lost: {type(exc).__name__}: {exc}"
                    )
                    return

        thread = threading.Thread(
            target=beat,
            name=f"stage8-heartbeat-{job_id}",
            daemon=True,
        )
        context._heartbeat_thread = thread
        thread.start()

    # ------------------------------------------------------------ processing

    def _fail_job(
        self,
        job_id: int,
        worker_id: str,
        lease_token: str,
        error: object,
        *,
        retryable: bool,
        retry_delay_seconds: float | None = None,
        budget_denied: bool = False,
    ) -> ProcessResult:
        now = self._now()
        try:
            row = self.job_store.fail(
                job_id,
                worker_id,
                error,
                lease_token=lease_token,
                retryable=retryable,
                retry_delay_seconds=retry_delay_seconds,
                now=now,
            )
            return ProcessResult(
                job_id=job_id,
                job_type=str(row["job_type"]),
                status=str(row["status"]),
                error=str(error)[:2000],
                retryable=retryable,
                budget_denied=budget_denied,
                job=row,
            )
        except JobLeaseError as exc:
            self._log(f"job {job_id}: lease lost while recording failure: {exc}")
            try:
                job = self.job_store.get_job(job_id)
            except Exception:
                job = None
            return ProcessResult(
                job_id=job_id,
                job_type=str((job or {}).get("job_type") or "unknown"),
                status="lease_lost",
                error=str(error)[:2000],
                retryable=retryable,
                budget_denied=budget_denied,
                lease_lost=True,
                job=job,
            )

    def process_job(
        self, job: Mapping[str, object], *, worker_id: str | None = None
    ) -> ProcessResult:
        """Process an already-claimed job row."""

        if worker_id is not None:
            # The lease row itself carries the owner; changing owner locally
            # would make every fencing update fail, so only allow matching IDs.
            if worker_id != job.get("lease_owner"):
                raise ValueError("worker_id does not match the claimed lease owner")
        owner = str(job.get("lease_owner") or self.worker_id)
        token = str(job.get("lease_token") or "")
        job_id = int(job["id"])
        job_type = str(job["job_type"])
        if not token:
            return ProcessResult(
                job_id=job_id,
                job_type=job_type,
                status="lease_lost",
                error="claimed job has no fencing token",
                lease_lost=True,
            )
        handler = self.handlers.get(job_type)
        if handler is None:
            return self._fail_job(
                job_id,
                owner,
                token,
                f"no handler registered for job_type={job_type}",
                retryable=False,
            )
        handle = getattr(handler, "handle", None)
        if not callable(handle):
            return self._fail_job(
                job_id,
                owner,
                token,
                f"handler for job_type={job_type} is not callable",
                retryable=False,
            )
        try:
            if hasattr(handler, "reserve_resources"):
                resources = handler.reserve_resources(job)
            else:
                resources = {"tasks": 1}
            if not isinstance(resources, Mapping):
                raise ValueError("handler reserve_resources must return a mapping")
        except Exception as exc:
            return self._fail_job(
                job_id,
                owner,
                token,
                f"invalid budget request: {exc}",
                retryable=False,
            )
        existing_committed = self.budget.get_committed_reservation_for_job(job_id)
        committed_reused = existing_committed is not None
        if committed_reused:
            # A previous attempt already committed this logical job's budget
            # (for example legacy pre-atomic state). Reuse that charge without
            # reserving or consuming any additional budget.
            reservation_key = str(existing_committed["reservation_key"])
        else:
            reservation_key = self._reservation_key(job, token)
            now = self._now()
            try:
                self.budget.reserve(
                    reservation_key,
                    resources,
                    job_id=job_id,
                    lease_token=token,
                    ttl_seconds=self.config.budget_reservation_ttl_seconds,
                    now=now,
                )
            except BudgetExceeded as exc:
                self._log(f"job {job_id}: budget denied: {exc}")
                return self._fail_job(
                    job_id,
                    owner,
                    token,
                    f"budget denied: {exc}",
                    retryable=True,
                    budget_denied=True,
                )
            except (BudgetError, ValueError) as exc:
                return self._fail_job(
                    job_id,
                    owner,
                    token,
                    f"budget reservation error: {exc}",
                    retryable=False,
                )

        context = JobContext(
            worker=self,
            job=job,
            lease_token=token,
            reservation_key=reservation_key,
            committed_reused=committed_reused,
        )
        self._start_heartbeat(context, owner)
        outcome: dict[str, object] | None = None
        failure: tuple[object, bool] | None = None
        try:
            raw_outcome = handle(job, context)
            if raw_outcome is not None and not isinstance(raw_outcome, Mapping):
                outcome = {"result": raw_outcome}
            elif raw_outcome is not None:
                outcome = dict(raw_outcome)
            else:
                outcome = {}
        except JobExecutionError as exc:
            failure = (str(exc), bool(exc.retryable))
        except JobLeaseError as exc:
            failure = (f"job lease lost: {exc}", True)
        except (ValueError, TypeError, KeyError, LookupError) as exc:
            failure = (
                f"{type(exc).__name__}: {exc}",
                False,
            )
        except Exception as exc:
            # Unexpected handler failure is retried with bounded attempts so a
            # persistent bug can never loop forever.
            failure = (
                f"{type(exc).__name__}: {exc}",
                True,
            )
        finally:
            context.stop_heartbeat()

        if context.lost_reason is not None:
            self._release_budget(
                context,
                reason="worker heartbeat lost",
                now=self._now(),
            )
            return self._fail_job(
                job_id,
                owner,
                token,
                f"worker heartbeat lost: {context.lost_reason}",
                retryable=True,
            )

        if failure is not None:
            error_text, retryable = failure
            self._release_budget(
                context,
                reason="handler failed",
                now=self._now(),
            )
            return self._fail_job(
                job_id,
                owner,
                token,
                error_text,
                retryable=retryable,
            )

        # Handler succeeded. Budget commit and job completion happen in one
        # SQLite transaction guarded by the live lease/fencing token. If the
        # lease is stale or anything fails, both changes roll back together.
        commit_now = self._now()
        try:
            finalized = self.job_store.complete_with_budget(
                job_id,
                owner,
                lease_token=token,
                budget_guard=self.budget,
                reservation_key=None if context.committed_reused else reservation_key,
                reuse_committed=context.committed_reused,
                actual_resources=context.usage,
                now=commit_now,
            )
        except JobLeaseError as exc:
            self._log(f"job {job_id}: lease lost before completion: {exc}")
            self._release_budget(
                context,
                reason="lease lost before completion",
                now=self._now(),
            )
            job_row = self.job_store.get_job(job_id)
            return ProcessResult(
                job_id=job_id,
                job_type=job_type,
                status="lease_lost",
                outcome=outcome,
                error=str(exc),
                lease_lost=True,
                job=job_row,
            )
        except (BudgetError, ValueError) as exc:
            self._log(f"job {job_id}: budget commit failed: {exc}")
            self._release_budget(
                context,
                reason="budget commit failed",
                now=self._now(),
            )
            return self._fail_job(
                job_id,
                owner,
                token,
                f"budget commit failed: {exc}",
                retryable=True,
            )
        completed = finalized["job"]
        return ProcessResult(
            job_id=job_id,
            job_type=job_type,
            status=str(completed["status"]),
            outcome=outcome,
            job=completed,
        )

    def run_once(self, *, worker_id: str | None = None) -> ProcessResult | None:
        owner = worker_id or self.worker_id
        job = self.job_store.claim(
            owner,
            job_types=self.job_types,
            now=self._now(),
            lease_seconds=self.config.job_lease_seconds,
        )
        if job is None:
            return None
        return self.process_job(job, worker_id=owner)

    # ----------------------------------------------------------------- loops

    def _wait(
        self,
        event: threading.Event,
        abort_event: threading.Event | None = None,
    ) -> bool:
        if abort_event is not None and abort_event.is_set():
            return True
        if self._sleeper is not None:
            self._sleeper(self.poll_interval)
            return event.is_set() or (
                abort_event is not None and abort_event.is_set()
            )
        if self.poll_interval <= 0:
            time.sleep(0)
            return event.is_set() or (
                abort_event is not None and abort_event.is_set()
            )
        if abort_event is None:
            return event.wait(self.poll_interval)
        if self.poll_interval <= 0:
            return event.is_set() or abort_event.is_set()
        deadline = time.monotonic() + self.poll_interval
        while True:
            if event.is_set() or abort_event.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            # Wake quickly when another worker thread aborts on error.
            if event.wait(min(remaining, 0.05)):
                return True

    def run(
        self,
        *,
        max_jobs: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, object]:
        """Run until stopped or ``max_jobs`` processed, then return summary."""

        if max_jobs is not None and (
            isinstance(max_jobs, bool) or not isinstance(max_jobs, int) or max_jobs < 0
        ):
            raise ValueError("max_jobs must be a non-negative integer or None")
        if stop_event is None:
            stop_event = self._stop_event
        stats_lock = threading.Lock()
        abort_event = threading.Event()
        errors: list[BaseException] = []
        stats: dict[str, object] = {
            "processed": 0,
            "completed": 0,
            "failed": 0,
            "pending": 0,
            "lease_lost": 0,
            "budget_denied": 0,
        }
        in_flight_claim = 0

        def worker_loop() -> None:
            nonlocal in_flight_claim
            while not stop_event.is_set() and not abort_event.is_set():
                with stats_lock:
                    if (
                        max_jobs is not None
                        and int(stats["processed"]) + in_flight_claim >= max_jobs
                    ):
                        return
                    in_flight_claim += 1
                result: ProcessResult | None
                try:
                    result = self.run_once()
                except Exception as exc:
                    with stats_lock:
                        in_flight_claim -= 1
                        errors.append(exc)
                    self._log(
                        f"worker claim/process failure: {type(exc).__name__}: {exc}"
                    )
                    abort_event.set()
                    return
                with stats_lock:
                    in_flight_claim -= 1
                    if result is None:
                        had_job = False
                    else:
                        had_job = True
                        stats["processed"] = int(stats["processed"]) + 1
                        status = result.status
                        if status in {"completed", "failed", "pending", "lease_lost"}:
                            stats[status] = int(stats.get(status, 0)) + 1
                        if result.budget_denied:
                            stats["budget_denied"] = int(stats["budget_denied"]) + 1
                if not had_job:
                    if self._wait(stop_event, abort_event):
                        return
                elif stop_event.is_set():
                    return

        if self.concurrency == 1:
            worker_loop()
        else:
            threads = [
                threading.Thread(
                    target=worker_loop,
                    name=f"stage8-worker-{self.worker_id}-{index}",
                    daemon=True,
                )
                for index in range(self.concurrency)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        if errors:
            raise errors[0]
        stats["stopped"] = bool(stop_event.is_set() or self._stop_event.is_set())
        return stats


__all__ = [
    "JobContext",
    "ProcessResult",
    "Stage8Worker",
]
