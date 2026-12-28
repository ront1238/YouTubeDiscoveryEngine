"""Persistent Stage 8 Budget Guard.

The guard tracks integer resource usage per UTC day in three strictly disjoint
categories:

* ``consumed``        - actual usage from committed reservations / consumption;
* ``active_reserved`` - live reservations that may still become consumption;
* ``expired_reserved`` - expired reservations kept for auditing (not available
  for spending and not double counted with active reserves).

``available = limit - consumed - active_reserved``. Expired and released
reservations never reduce the available remainder.

Every mutating operation runs in ``BEGIN IMMEDIATE`` on a dedicated SQLite
connection, so concurrent workers cannot over-reserve or double-commit the
same reservation key. Every decision, including denials, is appended to the
``stage8_budget_events`` journal.

Default Stage 8 limits allow only local processing: tasks, image fetches and
image decodes have bounded daily budgets while ``vision_calls`` and
``paid_cost_micros`` are zero (denied) until an operator explicitly raises them.
"""
from __future__ import annotations

import hmac
import json
import re
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.engine import Connection

from discovery.database.models import (
    AnalysisJob,
    Stage8BudgetEvent,
    Stage8BudgetReservation,
)
from discovery.patterns.config import Stage8Config
from discovery.timeutils import to_utc, utc_now

RESOURCE_NAMES: tuple[str, ...] = (
    "tasks",
    "image_fetches",
    "image_decodes",
    "vision_calls",
    "paid_cost_micros",
)
RESERVATION_STATUSES = ("active", "committed", "released", "expired")
EVENT_TYPES = (
    "reserved",
    "denied",
    "committed",
    "released",
    "expired",
    "renewed",
    "consumed",
)
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
_PERIOD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RESERVATIONS = Stage8BudgetReservation.__table__
_EVENTS = Stage8BudgetEvent.__table__
_JOBS = AnalysisJob.__table__


class BudgetError(RuntimeError):
    """Base error for Budget Guard failures."""


class BudgetExceeded(BudgetError):
    """Requested resources exceed the available daily remainder."""

    def __init__(self, message: str, *, details: Mapping[str, object] | None = None):
        super().__init__(message)
        self.details = dict(details or {})


class BudgetConflictError(BudgetError):
    """Reservation key/token/amount reuse conflicts with an existing record."""


class BudgetReservationError(BudgetError):
    """Reservation is missing or not in a state that allows the transition."""


def limits_from_config(config: Stage8Config) -> dict[str, int]:
    return {
        "tasks": int(config.budget_max_tasks_per_day),
        "image_fetches": int(config.budget_max_image_fetches_per_day),
        "image_decodes": int(config.budget_max_image_decodes_per_day),
        "vision_calls": int(config.budget_max_vision_calls_per_day),
        "paid_cost_micros": int(config.budget_max_paid_cost_micros_per_day),
    }


def _validate_key(value: object, *, name: str = "reservation_key") -> str:
    if not isinstance(value, str) or not _KEY_RE.fullmatch(value):
        raise ValueError(
            f"{name} must be 1-128 characters of letters, digits, '.', '_', ':', '@', '/' or '-'"
        )
    return value


def _validate_token(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 64:
        raise ValueError("lease_token must be a non-empty string up to 64 characters")
    return value


def _validate_job_id(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("job_id must be a positive integer or None")
    return value


def _normalize_resources(
    resources: object,
    *,
    allow_zero: bool,
    require_non_empty: bool = True,
) -> dict[str, int]:
    if not isinstance(resources, Mapping) or not resources:
        raise ValueError("resources must be a non-empty mapping")
    normalized: dict[str, int] = {}
    for key, value in resources.items():
        if key not in RESOURCE_NAMES:
            raise ValueError(
                "unknown budget resource; allowed: " + ", ".join(RESOURCE_NAMES)
            )
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("budget resource amounts must be integers")
        minimum = 0 if allow_zero else 1
        if value < minimum:
            raise ValueError(
                "budget resource amounts must be "
                + ("non-negative" if allow_zero else "positive")
            )
        if value or not allow_zero:
            normalized[str(key)] = int(value)
    if require_non_empty and not any(normalized.values()):
        raise ValueError("resources must contain at least one positive amount")
    return normalized


def _empty_resources() -> dict[str, int]:
    return {name: 0 for name in RESOURCE_NAMES}


def _row_dict(row: Mapping[str, Any] | None) -> dict[str, object] | None:
    return dict(row) if row is not None else None


class BudgetGuard:
    """Atomic persistent resource reservations, usage accounting and journal."""

    def __init__(
        self,
        database,
        config: Stage8Config | None = None,
        *,
        limits: Mapping[str, int] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config or Stage8Config()
        self._clock = clock
        base_limits = limits_from_config(self.config)
        if limits is not None:
            if not isinstance(limits, Mapping):
                raise ValueError("limits must be a mapping")
            for key, value in limits.items():
                if key not in RESOURCE_NAMES:
                    raise ValueError(f"unknown budget resource limit: {key}")
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(
                        "budget resource limits must be non-negative integers"
                    )
                base_limits[str(key)] = int(value)
        self.limits: dict[str, int] = base_limits
        if isinstance(config.job_lease_seconds, bool) or self.config.budget_reservation_ttl_seconds < 1:
            raise ValueError("budget reservation TTL must be positive")

    def _now(self, value: datetime | None = None) -> datetime:
        return to_utc(value) if value is not None else to_utc(self._clock())

    @staticmethod
    def period_key(now: datetime) -> str:
        return to_utc(now).date().isoformat()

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
    def _select_by_key(
        connection: Connection, reservation_key: str
    ) -> dict[str, object] | None:
        row = (
            connection.execute(
                select(_RESERVATIONS).where(
                    _RESERVATIONS.c.reservation_key == reservation_key
                )
            )
            .mappings()
            .first()
        )
        return _row_dict(row)

    @staticmethod
    def _select_by_id(
        connection: Connection, reservation_id: int
    ) -> dict[str, object] | None:
        row = (
            connection.execute(
                select(_RESERVATIONS).where(_RESERVATIONS.c.id == int(reservation_id))
            )
            .mappings()
            .first()
        )
        return _row_dict(row)

    @staticmethod
    def _insert_event(
        connection: Connection,
        *,
        event_type: str,
        reservation_key: str | None,
        job_id: int | None,
        period_key: str,
        resources: Mapping[str, int],
        details: Mapping[str, object] | None,
        now: datetime,
    ) -> None:
        connection.execute(
            insert(_EVENTS).values(
                event_type=event_type,
                reservation_key=reservation_key,
                job_id=job_id,
                period_key=period_key,
                resources=dict(resources),
                details=dict(details) if details is not None else None,
                created_at=now,
            )
        )

    @staticmethod
    def _check_token(
        row: Mapping[str, object], lease_token: str | None
    ) -> None:
        stored = row.get("lease_token")
        if stored is None:
            if lease_token is not None:
                raise BudgetConflictError(
                    "reservation is not bound to a lease token"
                )
            return
        if not isinstance(stored, str) or not isinstance(lease_token, str) or not hmac.compare_digest(
            stored, lease_token
        ):
            raise BudgetConflictError("lease token does not match the reservation")

    @staticmethod
    def _require_live_job_lease_for_commit(
        connection: Connection,
        *,
        job_id: int,
        lease_token: str | None,
        timestamp: datetime,
    ) -> None:
        job = (
            connection.execute(
                select(
                    _JOBS.c.id,
                    _JOBS.c.status,
                    _JOBS.c.lease_token,
                    _JOBS.c.lease_expires_at,
                ).where(_JOBS.c.id == int(job_id))
            )
            .mappings()
            .first()
        )
        if job is None:
            raise BudgetConflictError(
                f"job {job_id} does not exist for this reservation"
            )
        if job["status"] != "leased":
            raise BudgetConflictError(
                f"job {job_id} is not leased (status={job['status']})"
            )
        stored_token = job["lease_token"]
        if (
            not isinstance(stored_token, str)
            or not isinstance(lease_token, str)
            or not hmac.compare_digest(stored_token, lease_token)
        ):
            raise BudgetConflictError(
                "lease token does not match the live job lease"
            )
        expires_at = job["lease_expires_at"]
        if not isinstance(expires_at, datetime) or to_utc(expires_at) <= timestamp:
            raise BudgetConflictError(f"job {job_id} lease has expired")

    @staticmethod
    def _usage(connection: Connection, period_key: str) -> dict[str, object]:
        rows = (
            connection.execute(
                select(
                    _RESERVATIONS.c.status,
                    _RESERVATIONS.c.reserved_resources,
                    _RESERVATIONS.c.actual_resources,
                ).where(_RESERVATIONS.c.period_key == period_key)
            )
            .mappings()
            .all()
        )
        consumed = _empty_resources()
        active = _empty_resources()
        expired = _empty_resources()
        counts = {status: 0 for status in RESERVATION_STATUSES}
        for row in rows:
            status = str(row["status"])
            counts[status] = counts.get(status, 0) + 1
            if status == "committed":
                actual = row["actual_resources"] or {}
                for name in RESOURCE_NAMES:
                    consumed[name] += int(actual.get(name, 0) or 0)
            elif status == "active":
                reserved = row["reserved_resources"] or {}
                for name in RESOURCE_NAMES:
                    active[name] += int(reserved.get(name, 0) or 0)
            elif status == "expired":
                reserved = row["reserved_resources"] or {}
                for name in RESOURCE_NAMES:
                    expired[name] += int(reserved.get(name, 0) or 0)
        return {
            "consumed": consumed,
            "active_reserved": active,
            "expired_reserved": expired,
            "counts": counts,
        }

    def _available(
        self, usage: Mapping[str, object]
    ) -> dict[str, int]:
        consumed = usage["consumed"]
        active = usage["active_reserved"]
        assert isinstance(consumed, dict) and isinstance(active, dict)
        return {
            name: int(self.limits[name])
            - int(consumed.get(name, 0))
            - int(active.get(name, 0))
            for name in RESOURCE_NAMES
        }

    def _expire_due(self, connection: Connection, now: datetime) -> int:
        rows = (
            connection.execute(
                select(_RESERVATIONS)
                .where(
                    _RESERVATIONS.c.status == "active",
                    _RESERVATIONS.c.expires_at <= now,
                )
                .order_by(_RESERVATIONS.c.id.asc())
            )
            .mappings()
            .all()
        )
        expired = 0
        for row in rows:
            key = str(row["reservation_key"])
            connection.execute(
                update(_RESERVATIONS)
                .where(
                    _RESERVATIONS.c.id == int(row["id"]),
                    _RESERVATIONS.c.status == "active",
                )
                .values(
                    status="expired",
                    updated_at=now,
                    finalized_at=now,
                    reason="reservation expired",
                )
            )
            self._insert_event(
                connection,
                event_type="expired",
                reservation_key=key,
                job_id=row["job_id"],
                period_key=str(row["period_key"]),
                resources=dict(row["reserved_resources"] or {}),
                details={
                    "expires_at": to_utc(row["expires_at"]).isoformat(),
                    "expired_at": now.isoformat(),
                },
                now=now,
            )
            expired += 1
        return expired

    # ------------------------------------------------------------ public API

    def reserve(
        self,
        reservation_key: str,
        resources: Mapping[str, int],
        *,
        job_id: int | None = None,
        lease_token: str | None = None,
        ttl_seconds: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Atomically reserve resources or raise :class:`BudgetExceeded`.

        Repeating the exact same ``reservation_key`` while it is still active
        is idempotent and returns the existing row without double reservation.
        """

        key = _validate_key(reservation_key)
        requested = _normalize_resources(resources, allow_zero=False)
        job = _validate_job_id(job_id)
        token = _validate_token(lease_token)
        timestamp = self._now(now)
        period = self.period_key(timestamp)
        ttl = (
            int(self.config.budget_reservation_ttl_seconds)
            if ttl_seconds is None
            else ttl_seconds
        )
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1:
            raise ValueError("ttl_seconds must be a positive integer")

        denial: dict[str, object] | None = None
        result: dict[str, object] | None = None
        with self._write_transaction() as connection:
            self._expire_due(connection, timestamp)
            existing = self._select_by_key(connection, key)
            if existing is not None:
                if (
                    existing["job_id"] != job
                    or existing["lease_token"] != token
                    or dict(existing["reserved_resources"] or {}) != requested
                ):
                    raise BudgetConflictError(
                        "reservation_key already exists with different parameters"
                    )
                if existing["status"] != "active":
                    raise BudgetConflictError(
                        "reservation_key already finalized "
                        f"(status={existing['status']})"
                    )
                result = {"created": False, "reservation": existing}
            else:
                usage = self._usage(connection, period)
                available = self._available(usage)
                shortfalls = {
                    name: {
                        "requested": amount,
                        "available": available[name],
                        "limit": int(self.limits[name]),
                    }
                    for name, amount in requested.items()
                    if amount > available[name]
                }
                if shortfalls:
                    self._insert_event(
                        connection,
                        event_type="denied",
                        reservation_key=key,
                        job_id=job,
                        period_key=period,
                        resources=requested,
                        details={
                            "operation": "reserve",
                            "shortfalls": shortfalls,
                            "available": available,
                            "limits": dict(self.limits),
                            "consumed": usage["consumed"],
                            "active_reserved": usage["active_reserved"],
                        },
                        now=timestamp,
                    )
                    denial = {
                        "resources": requested,
                        "available": available,
                        "shortfalls": shortfalls,
                    }
                else:
                    expires_at = timestamp + timedelta(seconds=ttl)
                    proxy = connection.execute(
                        insert(_RESERVATIONS).values(
                            reservation_key=key,
                            job_id=job,
                            lease_token=token,
                            period_key=period,
                            status="active",
                            reserved_resources=requested,
                            actual_resources=None,
                            created_at=timestamp,
                            updated_at=timestamp,
                            expires_at=expires_at,
                            finalized_at=None,
                            reason=None,
                        )
                    )
                    reservation_id = int(proxy.inserted_primary_key[0])
                    self._insert_event(
                        connection,
                        event_type="reserved",
                        reservation_key=key,
                        job_id=job,
                        period_key=period,
                        resources=requested,
                        details={"expires_at": expires_at.isoformat()},
                        now=timestamp,
                    )
                    row = self._select_by_id(connection, reservation_id)
                    assert row is not None
                    result = {"created": True, "reservation": row}
        if denial is not None:
            raise BudgetExceeded(
                "budget exceeded: "
                + ", ".join(
                    f"{name} requested {item['requested']} > available {item['available']}"
                    for name, item in dict(denial["shortfalls"]).items()
                ),
                details=denial,
            )
        assert result is not None
        return result

    @staticmethod
    def _compute_actual_resources(
        row: Mapping[str, object],
        actual_resources: Mapping[str, int] | None,
    ) -> dict[str, int]:
        reserved = dict(row["reserved_resources"] or {})
        if actual_resources is None:
            return reserved
        requested_actual = _normalize_resources(
            actual_resources, allow_zero=True, require_non_empty=False
        )
        if not actual_resources and row["status"] != "committed":
            raise ValueError("actual_resources must not be empty")
        unknown = set(requested_actual) - set(reserved)
        if unknown:
            raise BudgetConflictError(
                "actual_resources contains resources not reserved: "
                + ", ".join(sorted(unknown))
            )
        return {
            name: int(requested_actual.get(name, 0)) for name in reserved
        }

    def _commit_row_on_connection(
        self,
        connection: Connection,
        row: Mapping[str, object],
        actual: Mapping[str, int],
        timestamp: datetime,
    ) -> dict[str, object]:
        key = str(row["reservation_key"])
        reserved = dict(row["reserved_resources"] or {})
        if row["status"] == "committed":
            if dict(row["actual_resources"] or {}) != dict(actual):
                raise BudgetConflictError(
                    "reservation already committed with different actual_resources"
                )
            return {"created": False, "reservation": dict(row)}
        if row["status"] != "active":
            raise BudgetReservationError(
                f"reservation {key} is not active (status={row['status']})"
            )
        exceeded = {
            name: {"requested_actual": amount, "reserved": int(reserved[name])}
            for name, amount in actual.items()
            if amount > int(reserved[name])
        }
        if exceeded:
            raise BudgetConflictError(
                "actual_resources exceed reserved resources: "
                + ", ".join(sorted(exceeded))
            )
        updated = connection.execute(
            update(_RESERVATIONS)
            .where(
                _RESERVATIONS.c.id == int(row["id"]),
                _RESERVATIONS.c.status == "active",
            )
            .values(
                status="committed",
                actual_resources=dict(actual),
                updated_at=timestamp,
                finalized_at=timestamp,
            )
        )
        if int(updated.rowcount or 0) != 1:
            raise BudgetReservationError(
                f"reservation {key} is no longer active"
            )
        self._insert_event(
            connection,
            event_type="committed",
            reservation_key=key,
            job_id=row["job_id"],
            period_key=str(row["period_key"]),
            resources=dict(actual),
            details={
                "reserved": reserved,
                "released_unused": {
                    name: int(reserved[name]) - int(actual.get(name, 0))
                    for name in reserved
                },
            },
            now=timestamp,
        )
        updated_row = self._select_by_id(connection, int(row["id"]))
        assert updated_row is not None
        return {"created": True, "reservation": updated_row}

    def _commit_job_row_on_connection(
        self,
        connection: Connection,
        *,
        row: Mapping[str, object],
        job_id: int,
        lease_token: str | None,
        actual_resources: Mapping[str, int] | None,
        timestamp: datetime,
    ) -> dict[str, object]:
        """Commit one logical job at most once across all lease attempts."""

        key = str(row["reservation_key"])
        if row["job_id"] != job_id:
            raise BudgetConflictError(
                "reservation is not bound to the expected job"
            )
        existing = (
            connection.execute(
                select(_RESERVATIONS)
                .where(
                    _RESERVATIONS.c.job_id == job_id,
                    _RESERVATIONS.c.status == "committed",
                )
                .order_by(_RESERVATIONS.c.id.asc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        if existing is not None:
            existing_dict = dict(existing)
            if int(existing["id"]) == int(row["id"]):
                actual = self._compute_actual_resources(row, actual_resources)
                if dict(existing["actual_resources"] or {}) != actual:
                    raise BudgetConflictError(
                        "reservation already committed with different actual_resources"
                    )
                return {"created": False, "reservation": existing_dict}
            released_row: dict[str, object] | None = None
            if row["status"] == "active":
                reason = "job budget already committed"
                updated = connection.execute(
                    update(_RESERVATIONS)
                    .where(
                        _RESERVATIONS.c.id == int(row["id"]),
                        _RESERVATIONS.c.status == "active",
                        _RESERVATIONS.c.job_id == job_id,
                        _RESERVATIONS.c.lease_token == lease_token,
                    )
                    .values(
                        status="released",
                        updated_at=timestamp,
                        finalized_at=timestamp,
                        reason=reason,
                    )
                )
                if int(updated.rowcount or 0) == 1:
                    self._insert_event(
                        connection,
                        event_type="released",
                        reservation_key=key,
                        job_id=job_id,
                        period_key=str(row["period_key"]),
                        resources=dict(row["reserved_resources"] or {}),
                        details={
                            "reason": reason,
                            "committed_reservation_key": str(
                                existing["reservation_key"]
                            ),
                        },
                        now=timestamp,
                    )
                    released_row = self._select_by_id(
                        connection, int(row["id"])
                    )
            return {
                "created": False,
                "reservation": existing_dict,
                "released_reservation": released_row,
            }
        actual = self._compute_actual_resources(row, actual_resources)
        return self._commit_row_on_connection(
            connection, row, actual, timestamp
        )

    def commit(
        self,
        reservation_key: str,
        *,
        actual_resources: Mapping[str, int] | None = None,
        lease_token: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Convert an active reservation into actual consumption (idempotent)."""

        key = _validate_key(reservation_key)
        token = _validate_token(lease_token)
        timestamp = self._now(now)
        with self._write_transaction() as connection:
            self._expire_due(connection, timestamp)
            row = self._select_by_key(connection, key)
            if row is None:
                raise BudgetReservationError(f"reservation {key} does not exist")
            self._check_token(row, token)
            if row["job_id"] is not None:
                if row["status"] == "active":
                    self._require_live_job_lease_for_commit(
                        connection,
                        job_id=int(row["job_id"]),
                        lease_token=token,
                        timestamp=timestamp,
                    )
                return self._commit_job_row_on_connection(
                    connection,
                    row=row,
                    job_id=int(row["job_id"]),
                    lease_token=token,
                    actual_resources=actual_resources,
                    timestamp=timestamp,
                )
            actual = self._compute_actual_resources(row, actual_resources)
            return self._commit_row_on_connection(
                connection, row, actual, timestamp
            )

    def get_committed_reservation_for_job(
        self, job_id: int
    ) -> dict[str, object] | None:
        """Return an existing committed charge for a logical job, if any."""

        checked_job_id = _validate_job_id(job_id)
        if checked_job_id is None:
            raise ValueError("job_id is required")
        with self.db.session() as session:
            row = session.scalar(
                select(Stage8BudgetReservation)
                .where(
                    Stage8BudgetReservation.job_id == checked_job_id,
                    Stage8BudgetReservation.status == "committed",
                )
                .order_by(Stage8BudgetReservation.id.asc())
                .limit(1)
            )
            if row is None:
                return None
            return {
                column.name: getattr(row, column.name)
                for column in row.__table__.columns
            }

    def reuse_committed_for_job_on_connection(
        self,
        connection: Connection,
        *,
        job_id: int,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Return an existing committed job charge inside a caller transaction."""

        expected_job_id = _validate_job_id(job_id)
        if expected_job_id is None:
            raise ValueError("job_id is required")
        timestamp = self._now(now)
        self._expire_due(connection, timestamp)
        existing = (
            connection.execute(
                select(_RESERVATIONS)
                .where(
                    _RESERVATIONS.c.job_id == expected_job_id,
                    _RESERVATIONS.c.status == "committed",
                )
                .order_by(_RESERVATIONS.c.id.asc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        if existing is None:
            raise BudgetReservationError(
                f"job {expected_job_id} has no committed reservation to reuse"
            )
        return {"created": False, "reservation": dict(existing)}

    def commit_for_job_on_connection(
        self,
        connection: Connection,
        *,
        job_id: int,
        reservation_key: str,
        actual_resources: Mapping[str, int] | None = None,
        lease_token: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Commit a job reservation inside a caller-owned transaction.

        The caller must hold ``BEGIN IMMEDIATE`` on ``connection``. The
        reservation must belong to ``job_id`` and its ``lease_token``. If an
        earlier attempt already has a committed reservation for this logical
        job, the current active reservation is released instead of charging
        the job a second time.
        """

        expected_job_id = _validate_job_id(job_id)
        if expected_job_id is None:
            raise ValueError("job_id is required")
        key = _validate_key(reservation_key)
        token = _validate_token(lease_token)
        timestamp = self._now(now)
        self._expire_due(connection, timestamp)
        row = self._select_by_key(connection, key)
        if row is None:
            raise BudgetReservationError(f"reservation {key} does not exist")
        self._check_token(row, token)
        if row["job_id"] != expected_job_id:
            raise BudgetConflictError(
                "reservation is not bound to the expected job"
            )
        return self._commit_job_row_on_connection(
            connection,
            row=row,
            job_id=expected_job_id,
            lease_token=token,
            actual_resources=actual_resources,
            timestamp=timestamp,
        )

    def release(
        self,
        reservation_key: str,
        *,
        reason: str | None = None,
        lease_token: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Release an active reservation; releasing expired/released is idempotent."""

        key = _validate_key(reservation_key)
        token = _validate_token(lease_token)
        timestamp = self._now(now)
        text_reason = str(reason).strip()[:1000] if reason is not None else None
        with self._write_transaction() as connection:
            self._expire_due(connection, timestamp)
            row = self._select_by_key(connection, key)
            if row is None:
                raise BudgetReservationError(f"reservation {key} does not exist")
            self._check_token(row, token)
            if row["status"] == "committed":
                raise BudgetConflictError(
                    "committed consumption cannot be released"
                )
            if row["status"] in {"released", "expired"}:
                return {"created": False, "reservation": row}
            connection.execute(
                update(_RESERVATIONS)
                .where(
                    _RESERVATIONS.c.id == int(row["id"]),
                    _RESERVATIONS.c.status == "active",
                )
                .values(
                    status="released",
                    updated_at=timestamp,
                    finalized_at=timestamp,
                    reason=text_reason,
                )
            )
            self._insert_event(
                connection,
                event_type="released",
                reservation_key=key,
                job_id=row["job_id"],
                period_key=str(row["period_key"]),
                resources=dict(row["reserved_resources"] or {}),
                details={"reason": text_reason},
                now=timestamp,
            )
            updated = self._select_by_id(connection, int(row["id"]))
            assert updated is not None
            return {"created": True, "reservation": updated}

    def renew(
        self,
        reservation_key: str,
        *,
        ttl_seconds: int | None = None,
        lease_token: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Extend an active reservation TTL (bounded by the same budget period)."""

        key = _validate_key(reservation_key)
        token = _validate_token(lease_token)
        timestamp = self._now(now)
        ttl = (
            int(self.config.budget_reservation_ttl_seconds)
            if ttl_seconds is None
            else ttl_seconds
        )
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1:
            raise ValueError("ttl_seconds must be a positive integer")
        with self._write_transaction() as connection:
            self._expire_due(connection, timestamp)
            row = self._select_by_key(connection, key)
            if row is None:
                raise BudgetReservationError(f"reservation {key} does not exist")
            self._check_token(row, token)
            if row["status"] != "active":
                raise BudgetReservationError(
                    f"reservation {key} is not active (status={row['status']})"
                )
            expires_at = timestamp + timedelta(seconds=ttl)
            connection.execute(
                update(_RESERVATIONS)
                .where(
                    _RESERVATIONS.c.id == int(row["id"]),
                    _RESERVATIONS.c.status == "active",
                )
                .values(expires_at=expires_at, updated_at=timestamp)
            )
            self._insert_event(
                connection,
                event_type="renewed",
                reservation_key=key,
                job_id=row["job_id"],
                period_key=str(row["period_key"]),
                resources=dict(row["reserved_resources"] or {}),
                details={"expires_at": expires_at.isoformat()},
                now=timestamp,
            )
            updated = self._select_by_id(connection, int(row["id"]))
            assert updated is not None
            return {"renewed": True, "reservation": updated}

    def consume(
        self,
        idempotency_key: str,
        resources: Mapping[str, int],
        *,
        job_id: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Record already-incurred actual consumption atomically and idempotently."""

        key = _validate_key(idempotency_key, name="idempotency_key")
        requested = _normalize_resources(resources, allow_zero=False)
        job = _validate_job_id(job_id)
        timestamp = self._now(now)
        period = self.period_key(timestamp)
        denial: dict[str, object] | None = None
        result: dict[str, object] | None = None
        with self._write_transaction() as connection:
            self._expire_due(connection, timestamp)
            existing = self._select_by_key(connection, key)
            if existing is not None:
                if (
                    existing["job_id"] != job
                    or dict(existing["actual_resources"] or {}) != requested
                    or existing["status"] != "committed"
                ):
                    raise BudgetConflictError(
                        "consumption idempotency_key already used with different data"
                    )
                result = {"created": False, "reservation": existing}
            else:
                existing_job_charge = None
                if job is not None:
                    existing_job_charge = (
                        connection.execute(
                            select(_RESERVATIONS)
                            .where(
                                _RESERVATIONS.c.job_id == job,
                                _RESERVATIONS.c.status == "committed",
                            )
                            .order_by(_RESERVATIONS.c.id.asc())
                            .limit(1)
                        )
                        .mappings()
                        .first()
                    )
                if existing_job_charge is not None:
                    if dict(existing_job_charge["actual_resources"] or {}) != requested:
                        raise BudgetConflictError(
                            "job already has committed consumption with different resources"
                        )
                    result = {
                        "created": False,
                        "reservation": dict(existing_job_charge),
                    }
                else:
                    usage = self._usage(connection, period)
                    available = self._available(usage)
                    shortfalls = {
                        name: {
                            "requested": amount,
                            "available": available[name],
                            "limit": int(self.limits[name]),
                        }
                        for name, amount in requested.items()
                        if amount > available[name]
                    }
                    if shortfalls:
                        self._insert_event(
                            connection,
                            event_type="denied",
                            reservation_key=key,
                            job_id=job,
                            period_key=period,
                            resources=requested,
                            details={
                                "operation": "consume",
                                "shortfalls": shortfalls,
                                "available": available,
                                "limits": dict(self.limits),
                            },
                            now=timestamp,
                        )
                        denial = {
                            "resources": requested,
                            "available": available,
                            "shortfalls": shortfalls,
                        }
                    else:
                        proxy = connection.execute(
                            insert(_RESERVATIONS).values(
                                reservation_key=key,
                                job_id=job,
                                lease_token=None,
                                period_key=period,
                                status="committed",
                                reserved_resources=requested,
                                actual_resources=requested,
                                created_at=timestamp,
                                updated_at=timestamp,
                                expires_at=timestamp,
                                finalized_at=timestamp,
                                reason=None,
                            )
                        )
                        reservation_id = int(proxy.inserted_primary_key[0])
                        self._insert_event(
                            connection,
                            event_type="consumed",
                            reservation_key=key,
                            job_id=job,
                            period_key=period,
                            resources=requested,
                            details=None,
                            now=timestamp,
                        )
                        row = self._select_by_id(connection, reservation_id)
                        assert row is not None
                        result = {"created": True, "reservation": row}
        if denial is not None:
            raise BudgetExceeded(
                "budget exceeded: "
                + ", ".join(
                    f"{name} requested {item['requested']} > available {item['available']}"
                    for name, item in dict(denial["shortfalls"]).items()
                ),
                details=denial,
            )
        assert result is not None
        return result

    # ----------------------------------------------------------- diagnostics

    def expire_reservations(self, *, now: datetime | None = None) -> int:
        timestamp = self._now(now)
        with self._write_transaction() as connection:
            return self._expire_due(connection, timestamp)

    def status(
        self,
        *,
        now: datetime | None = None,
        period_key: str | None = None,
    ) -> dict[str, object]:
        timestamp = self._now(now)
        if period_key is not None:
            if not _PERIOD_RE.fullmatch(period_key):
                raise ValueError("period_key must be YYYY-MM-DD")
            period = period_key
        else:
            period = self.period_key(timestamp)
        with self._write_transaction() as connection:
            self._expire_due(connection, timestamp)
            usage = self._usage(connection, period)
        available = self._available(usage)
        return {
            "period_key": period,
            "limits": dict(self.limits),
            "consumed": usage["consumed"],
            "active_reserved": usage["active_reserved"],
            "expired_reserved": usage["expired_reserved"],
            "available": available,
            "reservation_counts": usage["counts"],
            "active_reservations": int(usage["counts"]["active"]),
            "expired_reservations": int(usage["counts"]["expired"]),
        }

    def get_reservation(self, reservation_key: str) -> dict[str, object] | None:
        key = _validate_key(reservation_key)
        with self.db.session() as session:
            row = session.scalar(
                select(Stage8BudgetReservation).where(
                    Stage8BudgetReservation.reservation_key == key
                )
            )
            if row is None:
                return None
            return {
                column.name: getattr(row, column.name)
                for column in row.__table__.columns
            }

    def list_reservations(
        self,
        *,
        period_key: str | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        if status is not None and status not in RESERVATION_STATUSES:
            raise ValueError("unsupported reservation status")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        statement = select(Stage8BudgetReservation)
        if period_key is not None:
            statement = statement.where(
                Stage8BudgetReservation.period_key == period_key
            )
        if status is not None:
            statement = statement.where(Stage8BudgetReservation.status == status)
        statement = statement.order_by(Stage8BudgetReservation.id.asc()).limit(limit)
        with self.db.session() as session:
            rows = session.scalars(statement).all()
            return [
                {column.name: getattr(row, column.name) for column in row.__table__.columns}
                for row in rows
            ]

    def list_events(
        self,
        *,
        event_type: str | None = None,
        reservation_key: str | None = None,
        period_key: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        if event_type is not None and event_type not in EVENT_TYPES:
            raise ValueError("unsupported budget event type")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        statement = select(Stage8BudgetEvent)
        if event_type is not None:
            statement = statement.where(Stage8BudgetEvent.event_type == event_type)
        if reservation_key is not None:
            statement = statement.where(
                Stage8BudgetEvent.reservation_key == reservation_key
            )
        if period_key is not None:
            statement = statement.where(Stage8BudgetEvent.period_key == period_key)
        statement = statement.order_by(Stage8BudgetEvent.id.asc()).limit(limit)
        with self.db.session() as session:
            rows = session.scalars(statement).all()
            return [
                {column.name: getattr(row, column.name) for column in row.__table__.columns}
                for row in rows
            ]


def release_recovered_lease_reservations(
    connection: Connection,
    *,
    now: datetime,
    stale_leases: Iterable[tuple[int, str]],
    reason: str = "lease expired; budget reservation recovered",
) -> dict[str, object]:
    """Release active reservations bound to the recovered stale leases.

    The caller must own the active ``BEGIN IMMEDIATE`` transaction on
    ``connection`` (normally ``AnalysisJobStore._recover_expired``). A
    reservation is matched by both its ``job_id`` and fencing ``lease_token``;
    live leases, other jobs/runs, unbound reservations and committed resources
    are never touched. Repeating the operation is idempotent.
    """

    timestamp = to_utc(now)
    text_reason = str(reason).strip()[:1000]
    seen: set[tuple[int, str]] = set()
    released_keys: list[str] = []
    expired_keys: list[str] = []

    for raw_job_id, raw_token in stale_leases:
        job_id = _validate_job_id(raw_job_id)
        token = _validate_token(raw_token)
        if job_id is None or token is None:
            continue
        lease = (job_id, token)
        if lease in seen:
            continue
        seen.add(lease)
        rows = (
            connection.execute(
                select(_RESERVATIONS)
                .where(
                    _RESERVATIONS.c.status == "active",
                    _RESERVATIONS.c.job_id == job_id,
                    _RESERVATIONS.c.lease_token == token,
                )
                .order_by(_RESERVATIONS.c.id.asc())
            )
            .mappings()
            .all()
        )
        for row in rows:
            reservation_key = str(row["reservation_key"])
            row_expires_at = to_utc(row["expires_at"])
            if row_expires_at <= timestamp:
                new_status = "expired"
                event_type = "expired"
                row_reason = "reservation expired"
                details: dict[str, object] = {
                    "expires_at": row_expires_at.isoformat(),
                    "expired_at": timestamp.isoformat(),
                    "recovery": "expired_lease",
                }
            else:
                new_status = "released"
                event_type = "released"
                row_reason = text_reason
                details = {
                    "reason": text_reason,
                    "recovery": "expired_lease",
                }
            updated = connection.execute(
                update(_RESERVATIONS)
                .where(
                    _RESERVATIONS.c.id == int(row["id"]),
                    _RESERVATIONS.c.status == "active",
                    _RESERVATIONS.c.job_id == job_id,
                    _RESERVATIONS.c.lease_token == token,
                )
                .values(
                    status=new_status,
                    updated_at=timestamp,
                    finalized_at=timestamp,
                    reason=row_reason,
                )
            )
            if int(updated.rowcount or 0) != 1:
                continue
            BudgetGuard._insert_event(
                connection,
                event_type=event_type,
                reservation_key=reservation_key,
                job_id=job_id,
                period_key=str(row["period_key"]),
                resources=dict(row["reserved_resources"] or {}),
                details=details,
                now=timestamp,
            )
            if new_status == "expired":
                expired_keys.append(reservation_key)
            else:
                released_keys.append(reservation_key)

    return {
        "released": released_keys,
        "expired": expired_keys,
        "recovered_count": len(released_keys) + len(expired_keys),
    }


__all__ = [
    "BudgetConflictError",
    "BudgetError",
    "BudgetExceeded",
    "BudgetGuard",
    "BudgetReservationError",
    "EVENT_TYPES",
    "RESERVATION_STATUSES",
    "RESOURCE_NAMES",
    "limits_from_config",
    "release_recovered_lease_reservations",
]
