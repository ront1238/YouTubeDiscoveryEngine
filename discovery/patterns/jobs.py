"""Durable SQLite analysis-job queue foundation (Stage 8.1).

Only persistence and queue operations live here. No worker process/thread is
started and MonitorRuntime is not connected to this module yet.

Concurrency model
-----------------
* every mutating operation uses ``BEGIN IMMEDIATE`` on a dedicated connection,
  so two SQLite writers cannot claim the same job;
* WAL keeps readers (monitor, CLI, status queries) unblocked;
* a claimed job is ``leased`` with ``lease_owner`` and ``lease_expires_at``;
* an expired lease is recovered before each claim: it is returned to
  ``pending`` (or marked ``failed`` when attempts are exhausted);
* completion/failure/renewal require the caller to still own an unexpired lease.
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.engine import Connection

from discovery.database.models import AnalysisJob, Stage8BudgetReservation
from discovery.timeutils import to_utc, utc_now

JOB_STATUSES = ("pending", "leased", "completed", "failed", "cancelled")
_JOB_TYPE_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_WORKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_JOBS = AnalysisJob.__table__
_BUDGET_RESERVATIONS = Stage8BudgetReservation.__table__


class AnalysisJobError(RuntimeError):
    """Base error for the analysis-job queue."""


class JobLeaseError(AnalysisJobError):
    """The caller does not own a live lease for the job."""


class JobStateError(AnalysisJobError):
    """The requested transition is invalid for the current job state."""


def _validate_job_type(value: object) -> str:
    if not isinstance(value, str) or not _JOB_TYPE_RE.fullmatch(value):
        raise ValueError("job_type must match ^[a-z][a-z0-9_.-]{0,63}$")
    return value


def _validate_worker_id(value: object) -> str:
    if not isinstance(value, str) or not _WORKER_RE.fullmatch(value):
        raise ValueError(
            "worker_id must be 1-64 characters of letters, digits, '.', '_', ':', '-'"
        )
    return value


def _validate_lease_token(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise JobLeaseError("a non-empty lease_token from claim() is required")
    return value


def _validate_dedupe_key(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("dedupe_key must be a non-empty string up to 128 characters")
    return value


def _validate_payload(value: object) -> dict[str, object]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("payload must be a JSON object or None")
    payload = dict(value)
    try:
        json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("payload must be finite JSON-serializable data") from exc
    return payload


class AnalysisJobStore:
    """Repository and state machine for durable analysis jobs."""

    def __init__(
        self,
        database,
        *,
        clock: Callable[[], datetime] = utc_now,
        lease_seconds: int = 300,
        max_attempts: int = 3,
        retry_base_seconds: float = 60.0,
        retry_max_seconds: float = 3600.0,
    ) -> None:
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 100:
            raise ValueError("max_attempts must be an integer in [1, 100]")
        if retry_base_seconds < 0 or retry_max_seconds < retry_base_seconds:
            raise ValueError("retry delays must satisfy 0 <= base <= max")
        self.db = database
        self._clock = clock
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.retry_base_seconds = float(retry_base_seconds)
        self.retry_max_seconds = float(retry_max_seconds)

    def _now(self, value: datetime | None = None) -> datetime:
        return to_utc(value) if value is not None else to_utc(self._clock())

    @contextmanager
    def _write_transaction(self):
        connection: Connection = self.db.engine.connect()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.rollback()
                raise
            else:
                connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _select(connection: Connection, job_id: int) -> dict[str, object] | None:
        row = (
            connection.execute(select(_JOBS).where(_JOBS.c.id == int(job_id)))
            .mappings()
            .first()
        )
        return dict(row) if row is not None else None

    @staticmethod
    def _update(
        connection: Connection, job_id: int, changes: Mapping[str, object]
    ) -> dict[str, object]:
        connection.execute(
            update(_JOBS).where(_JOBS.c.id == int(job_id)).values(**dict(changes))
        )
        row = AnalysisJobStore._select(connection, job_id)
        if row is None:  # pragma: no cover - defensive
            raise LookupError(f"Analysis job {job_id} does not exist")
        return row

    @staticmethod
    def _update_leased(
        connection: Connection,
        job_id: int,
        worker_id: str,
        token: str,
        now: datetime,
        changes: Mapping[str, object],
    ) -> dict[str, object]:
        """UPDATE guarded by the fencing token in the SQL WHERE clause itself."""

        result = connection.execute(
            update(_JOBS)
            .where(
                _JOBS.c.id == int(job_id),
                _JOBS.c.status == "leased",
                _JOBS.c.lease_owner == worker_id,
                _JOBS.c.lease_token == token,
                _JOBS.c.lease_expires_at.is_not(None),
                _JOBS.c.lease_expires_at > now,
            )
            .values(**dict(changes))
        )
        if int(result.rowcount or 0) != 1:
            raise JobLeaseError(
                f"lease token/ownership for job {job_id} is stale or expired"
            )
        row = AnalysisJobStore._select(connection, job_id)
        if row is None:  # pragma: no cover - defensive
            raise LookupError(f"Analysis job {job_id} does not exist")
        return row

    # ------------------------------------------------------------- enqueue/read

    def enqueue(
        self,
        *,
        job_type: str,
        dedupe_key: str,
        payload: Mapping[str, object] | None = None,
        priority: int = 0,
        max_attempts: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Create a pending job or return the existing row for the dedupe key."""

        job_type = _validate_job_type(job_type)
        dedupe_key = _validate_dedupe_key(dedupe_key)
        payload_dict = _validate_payload(payload)
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError("priority must be an integer")
        attempts_limit = self.max_attempts if max_attempts is None else max_attempts
        if isinstance(attempts_limit, bool) or not isinstance(attempts_limit, int) or not 1 <= attempts_limit <= 100:
            raise ValueError("max_attempts must be an integer in [1, 100]")
        timestamp = self._now(now)
        with self._write_transaction() as connection:
            existing = (
                connection.execute(
                    select(_JOBS).where(_JOBS.c.dedupe_key == dedupe_key)
                )
                .mappings()
                .first()
            )
            if existing is not None:
                return {"job": dict(existing), "created": False}
            result = connection.execute(
                insert(_JOBS).values(
                    job_type=job_type,
                    dedupe_key=dedupe_key,
                    payload=payload_dict,
                    status="pending",
                    priority=priority,
                    attempts=0,
                    max_attempts=attempts_limit,
                    created_at=timestamp,
                    updated_at=timestamp,
                    started_at=None,
                    finished_at=None,
                    next_attempt_at=None,
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    last_error=None,
                )
            )
            job_id = int(result.inserted_primary_key[0])
            row = self._select(connection, job_id)
            assert row is not None
            return {"job": row, "created": True}

    def get_job(self, job_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            row = session.get(AnalysisJob, int(job_id))
            return (
                {column.name: getattr(row, column.name) for column in row.__table__.columns}
                if row is not None
                else None
            )

    def get_job_by_dedupe_key(self, dedupe_key: str) -> dict[str, object] | None:
        with self.db.session() as session:
            row = session.scalar(
                select(AnalysisJob).where(AnalysisJob.dedupe_key == dedupe_key)
            )
            return (
                {column.name: getattr(row, column.name) for column in row.__table__.columns}
                if row is not None
                else None
            )

    def list_jobs(
        self,
        *,
        status: str | None = None,
        job_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        if status is not None and status not in JOB_STATUSES:
            raise ValueError("unsupported job status")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        statement = select(AnalysisJob)
        if status is not None:
            statement = statement.where(AnalysisJob.status == status)
        if job_type is not None:
            statement = statement.where(AnalysisJob.job_type == job_type)
        statement = statement.order_by(AnalysisJob.id.asc()).limit(limit)
        with self.db.session() as session:
            rows = session.scalars(statement).all()
            return [
                {column.name: getattr(row, column.name) for column in row.__table__.columns}
                for row in rows
            ]

    def status_counts(self) -> dict[str, int]:
        counts = {status: 0 for status in JOB_STATUSES}
        with self.db.session() as session:
            rows = session.execute(
                select(AnalysisJob.status, func.count()).group_by(AnalysisJob.status)
            ).all()
            for status, count in rows:
                counts[str(status)] = int(count)
        return counts

    # ----------------------------------------------------------------- leases

    def _recover_expired(
        self, connection: Connection, now: datetime
    ) -> int:
        expired = (
            connection.execute(
                select(_JOBS).where(
                    _JOBS.c.status == "leased",
                    or_(
                        _JOBS.c.lease_expires_at.is_(None),
                        _JOBS.c.lease_expires_at <= now,
                    ),
                )
            )
            .mappings()
            .all()
        )
        recovered = 0
        stale_leases: list[tuple[int, str]] = []
        for row in expired:
            job_id = int(row["id"])
            attempts = int(row["attempts"] or 0)
            max_attempts = int(row["max_attempts"] or 1)
            lease_token = row["lease_token"]
            if isinstance(lease_token, str) and lease_token:
                stale_leases.append((job_id, lease_token))
            if attempts >= max_attempts:
                changes: dict[str, object] = {
                    "status": "failed",
                    "finished_at": now,
                    "next_attempt_at": None,
                    "lease_owner": None,
                    "lease_token": None,
                    "lease_expires_at": None,
                    "updated_at": now,
                    "last_error": "lease expired after maximum attempts",
                }
            else:
                changes = {
                    "status": "pending",
                    "finished_at": None,
                    "next_attempt_at": now,
                    "lease_owner": None,
                    "lease_token": None,
                    "lease_expires_at": None,
                    "updated_at": now,
                    "last_error": "lease expired; job returned to queue",
                }
            self._update(connection, job_id, changes)
            recovered += 1
        if stale_leases:
            from discovery.patterns.budget import release_recovered_lease_reservations

            release_recovered_lease_reservations(
                connection,
                now=now,
                stale_leases=stale_leases,
            )
        return recovered

    def recover_expired_leases(self, *, now: datetime | None = None) -> int:
        timestamp = self._now(now)
        with self._write_transaction() as connection:
            return self._recover_expired(connection, timestamp)

    def claim(
        self,
        worker_id: str,
        *,
        job_types: Iterable[str] | None = None,
        now: datetime | None = None,
        lease_seconds: int | None = None,
    ) -> dict[str, object] | None:
        """Atomically recover expired leases and claim the next due job."""

        worker_id = _validate_worker_id(worker_id)
        timestamp = self._now(now)
        if lease_seconds is None:
            lease_seconds = self.lease_seconds
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or lease_seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        allowed_types: list[str] | None = None
        if job_types is not None:
            allowed_types = [_validate_job_type(item) for item in job_types]
            if not allowed_types:
                raise ValueError("job_types must not be empty when provided")
        with self._write_transaction() as connection:
            self._recover_expired(connection, timestamp)
            statement = select(_JOBS).where(
                _JOBS.c.status == "pending",
                or_(
                    _JOBS.c.next_attempt_at.is_(None),
                    _JOBS.c.next_attempt_at <= timestamp,
                ),
            )
            if allowed_types is not None:
                statement = statement.where(_JOBS.c.job_type.in_(allowed_types))
            statement = statement.order_by(
                _JOBS.c.priority.desc(),
                _JOBS.c.created_at.asc(),
                _JOBS.c.id.asc(),
            ).limit(1)
            candidate = connection.execute(statement).mappings().first()
            if candidate is None:
                return None
            job_id = int(candidate["id"])
            started_at = candidate["started_at"] or timestamp
            lease_token = secrets.token_hex(16)
            return self._update(
                connection,
                job_id,
                {
                    "status": "leased",
                    "attempts": int(candidate["attempts"] or 0) + 1,
                    "started_at": started_at,
                    "finished_at": None,
                    "next_attempt_at": None,
                    "lease_owner": worker_id,
                    "lease_token": lease_token,
                    "lease_expires_at": timestamp + timedelta(seconds=lease_seconds),
                    "updated_at": timestamp,
                },
            )

    def _require_live_lease(
        self,
        connection: Connection,
        job_id: int,
        worker_id: str,
        lease_token: object,
        now: datetime,
    ) -> dict[str, object]:
        worker_id = _validate_worker_id(worker_id)
        token = _validate_lease_token(lease_token)
        row = self._select(connection, job_id)
        if row is None:
            raise LookupError(f"Analysis job {job_id} does not exist")
        if row["status"] != "leased":
            raise JobLeaseError(
                f"job {job_id} is not leased (status={row['status']})"
            )
        if row["lease_owner"] != worker_id:
            raise JobLeaseError(f"job {job_id} is leased by another worker")
        stored_token = row["lease_token"]
        if not isinstance(stored_token, str) or not hmac.compare_digest(
            stored_token, token
        ):
            raise JobLeaseError(
                f"lease token for job {job_id} is stale or invalid"
            )
        expires_at = row["lease_expires_at"]
        if not isinstance(expires_at, datetime) or expires_at <= now:
            raise JobLeaseError(f"lease for job {job_id} has expired")
        return row

    def renew_lease(
        self,
        job_id: int,
        worker_id: str,
        *,
        lease_token: object,
        lease_seconds: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        timestamp = self._now(now)
        seconds = self.lease_seconds if lease_seconds is None else lease_seconds
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        with self._write_transaction() as connection:
            row = self._require_live_lease(
                connection, int(job_id), worker_id, lease_token, timestamp
            )
            return self._update_leased(
                connection,
                int(job_id),
                worker_id,
                str(row["lease_token"]),
                timestamp,
                {
                    "lease_expires_at": timestamp + timedelta(seconds=seconds),
                    "updated_at": timestamp,
                },
            )

    @staticmethod
    def _completed_changes(timestamp: datetime) -> dict[str, object]:
        return {
            "status": "completed",
            "finished_at": timestamp,
            "next_attempt_at": None,
            "lease_owner": None,
            "lease_token": None,
            "lease_expires_at": None,
            "updated_at": timestamp,
            "last_error": None,
        }

    def _complete_on_connection(
        self,
        connection: Connection,
        job_id: int,
        worker_id: str,
        lease_token: object,
        timestamp: datetime,
    ) -> dict[str, object]:
        row = self._require_live_lease(
            connection, int(job_id), worker_id, lease_token, timestamp
        )
        active_reservation = connection.execute(
            select(_BUDGET_RESERVATIONS.c.reservation_key)
            .where(
                _BUDGET_RESERVATIONS.c.job_id == int(job_id),
                _BUDGET_RESERVATIONS.c.status == "active",
            )
            .order_by(_BUDGET_RESERVATIONS.c.id.asc())
            .limit(1)
        ).scalar_one_or_none()
        if active_reservation is not None:
            raise JobStateError(
                f"cannot complete job {job_id} while active budget reservation "
                f"exists ({active_reservation}); use complete_with_budget() "
                "or release the reservation first"
            )
        return self._update_leased(
            connection,
            int(job_id),
            worker_id,
            str(row["lease_token"]),
            timestamp,
            self._completed_changes(timestamp),
        )

    def complete(
        self,
        job_id: int,
        worker_id: str,
        *,
        lease_token: object,
        now: datetime | None = None,
    ) -> dict[str, object]:
        timestamp = self._now(now)
        with self._write_transaction() as connection:
            return self._complete_on_connection(
                connection, int(job_id), worker_id, lease_token, timestamp
            )

    def complete_with_budget(
        self,
        job_id: int,
        worker_id: str,
        *,
        lease_token: object,
        budget_guard,
        reservation_key: str | None = None,
        reuse_committed: bool = False,
        actual_resources: Mapping[str, int] | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Commit budget usage and complete the job in one transaction.

        Both updates run on the same SQLite connection inside one
        ``BEGIN IMMEDIATE`` transaction. If the lease/fencing token is stale
        or either update fails, the entire transaction rolls back so budget
        consumption and job completion can never diverge.
        """

        timestamp = self._now(now)
        with self._write_transaction() as connection:
            live_row = self._require_live_lease(
                connection, int(job_id), worker_id, lease_token, timestamp
            )
            if reuse_committed:
                budget_result = budget_guard.reuse_committed_for_job_on_connection(
                    connection,
                    job_id=int(job_id),
                    now=timestamp,
                )
            else:
                if reservation_key is None:
                    raise ValueError("reservation_key is required")
                budget_result = budget_guard.commit_for_job_on_connection(
                    connection,
                    job_id=int(job_id),
                    reservation_key=reservation_key,
                    actual_resources=actual_resources,
                    lease_token=lease_token,
                    now=timestamp,
                )
            completed = self._update_leased(
                connection,
                int(job_id),
                worker_id,
                str(live_row["lease_token"]),
                timestamp,
                self._completed_changes(timestamp),
            )
        return {"job": completed, "budget": budget_result}

    def fail(
        self,
        job_id: int,
        worker_id: str,
        error: object,
        *,
        lease_token: object,
        retryable: bool = True,
        retry_delay_seconds: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        timestamp = self._now(now)
        message = str(error).strip()[:2000] if error is not None else "analysis job failed"
        if not message:
            message = "analysis job failed"
        if retry_delay_seconds is not None:
            if (
                isinstance(retry_delay_seconds, bool)
                or not isinstance(retry_delay_seconds, (int, float))
                or retry_delay_seconds < 0
            ):
                raise ValueError("retry_delay_seconds must be a non-negative number")
        with self._write_transaction() as connection:
            row = self._require_live_lease(
                connection, int(job_id), worker_id, lease_token, timestamp
            )
            attempts = int(row["attempts"] or 0)
            max_attempts = int(row["max_attempts"] or 1)
            can_retry = bool(retryable) and attempts < max_attempts
            token = str(row["lease_token"])
            if can_retry:
                if retry_delay_seconds is None:
                    delay = min(
                        self.retry_max_seconds,
                        self.retry_base_seconds * (2 ** max(0, attempts - 1)),
                    )
                else:
                    delay = float(retry_delay_seconds)
                return self._update_leased(
                    connection,
                    int(job_id),
                    worker_id,
                    token,
                    timestamp,
                    {
                        "status": "pending",
                        "finished_at": None,
                        "next_attempt_at": timestamp + timedelta(seconds=delay),
                        "lease_owner": None,
                        "lease_token": None,
                        "lease_expires_at": None,
                        "updated_at": timestamp,
                        "last_error": message,
                    },
                )
            return self._update_leased(
                connection,
                int(job_id),
                worker_id,
                token,
                timestamp,
                {
                    "status": "failed",
                    "finished_at": timestamp,
                    "next_attempt_at": None,
                    "lease_owner": None,
                    "lease_token": None,
                    "lease_expires_at": None,
                    "updated_at": timestamp,
                    "last_error": message,
                },
            )

    def cancel(
        self,
        job_id: int,
        *,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        timestamp = self._now(now)
        with self._write_transaction() as connection:
            row = self._select(connection, int(job_id))
            if row is None:
                raise LookupError(f"Analysis job {job_id} does not exist")
            if row["status"] == "cancelled":
                return row
            if row["status"] != "pending":
                raise JobStateError(
                    f"only pending jobs can be cancelled (status={row['status']})"
                )
            return self._update(
                connection,
                int(job_id),
                {
                    "status": "cancelled",
                    "finished_at": timestamp,
                    "next_attempt_at": None,
                    "lease_owner": None,
                    "lease_token": None,
                    "lease_expires_at": None,
                    "updated_at": timestamp,
                    "last_error": (str(reason).strip()[:2000] if reason else None),
                },
            )


__all__ = [
    "AnalysisJobError",
    "AnalysisJobStore",
    "JOB_STATUSES",
    "JobLeaseError",
    "JobStateError",
]
