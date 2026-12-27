from __future__ import annotations

import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from discovery.database import Database, Stage8BudgetEvent, Stage8BudgetReservation
from discovery.patterns.budget import (
    BudgetConflictError,
    BudgetExceeded,
    BudgetGuard,
    BudgetReservationError,
)
from tests.stage81_helpers import stage8_config

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_SAFE_TMP = Path(tempfile.gettempdir()) / "stage82_budget_test"


def _limited_guard(database, clock, **limits_overrides) -> BudgetGuard:
    config = stage8_config(_SAFE_TMP, **limits_overrides)
    return BudgetGuard(database, config, clock=clock)


def test_reserve_status_commit_expire_separation_and_journal(database, clock):
    clock.set(T0)
    guard = _limited_guard(
        database,
        clock,
        budget_max_tasks_per_day=5,
        budget_max_image_fetches_per_day=2,
        budget_max_image_decodes_per_day=2,
    )
    first = guard.reserve(
        "job:1:token-a",
        {"tasks": 1, "image_fetches": 1},
        job_id=None,
        lease_token="token-a",
        ttl_seconds=60,
    )
    assert first["created"] is True
    assert first["reservation"]["status"] == "active"
    assert first["reservation"]["reserved_resources"] == {
        "tasks": 1,
        "image_fetches": 1,
    }
    second = guard.reserve(
        "job:2:token-b",
        {"tasks": 2},
        lease_token="token-b",
        ttl_seconds=10,
    )
    assert second["created"] is True
    status = guard.status(now=T0)
    assert status["consumed"]["tasks"] == 0
    assert status["active_reserved"]["tasks"] == 3
    assert status["active_reserved"]["image_fetches"] == 1
    assert status["expired_reserved"]["tasks"] == 0
    assert status["available"]["tasks"] == 2
    assert status["available"]["image_fetches"] == 1
    assert status["active_reservations"] == 2
    assert status["expired_reservations"] == 0

    clock.advance(seconds=11)
    status = guard.status(now=clock.current)
    # The expired reserve is reported separately and does not reduce available.
    assert status["active_reserved"]["tasks"] == 1
    assert status["expired_reserved"]["tasks"] == 2
    assert status["consumed"]["tasks"] == 0
    assert status["available"]["tasks"] == 4
    assert status["active_reservations"] == 1
    assert status["expired_reservations"] == 1
    expired_events = guard.list_events(event_type="expired")
    assert len(expired_events) == 1
    assert expired_events[0]["reservation_key"] == "job:2:token-b"
    assert expired_events[0]["resources"] == {"tasks": 2}

    committed = guard.commit(
        "job:1:token-a",
        lease_token="token-a",
        now=clock.current,
    )
    assert committed["created"] is True
    assert committed["reservation"]["status"] == "committed"
    assert committed["reservation"]["actual_resources"] == {
        "tasks": 1,
        "image_fetches": 1,
    }
    status = guard.status(now=clock.current)
    assert status["consumed"]["tasks"] == 1
    assert status["consumed"]["image_fetches"] == 1
    assert status["active_reserved"]["tasks"] == 0
    assert status["expired_reserved"]["tasks"] == 2
    assert status["available"]["tasks"] == 4
    assert status["available"]["image_fetches"] == 1
    assert status["reservation_counts"] == {
        "active": 0,
        "committed": 1,
        "released": 0,
        "expired": 1,
    }
    events = guard.list_events()
    assert [item["event_type"] for item in events] == [
        "reserved",
        "reserved",
        "expired",
        "committed",
    ]
    assert events[-1]["resources"] == {"tasks": 1, "image_fetches": 1}
    # Persisted rows exist in both tables and are queryable via API.
    with database.session() as session:
        assert session.query(Stage8BudgetReservation).count() == 2
        assert session.query(Stage8BudgetEvent).count() == 4


def test_commit_can_record_lower_actual_usage_and_releases_unused(database, clock):
    clock.set(T0)
    guard = _limited_guard(database, clock, budget_max_tasks_per_day=10)
    guard.reserve("k", {"tasks": 4}, ttl_seconds=60)
    result = guard.commit("k", actual_resources={"tasks": 2})
    assert result["created"] is True
    assert result["reservation"]["actual_resources"] == {"tasks": 2}
    status = guard.status(now=clock.current)
    assert status["consumed"]["tasks"] == 2
    assert status["active_reserved"]["tasks"] == 0
    assert status["available"]["tasks"] == 8
    event = guard.list_events(event_type="committed")[0]
    assert event["details"]["reserved"] == {"tasks": 4}
    assert event["details"]["released_unused"] == {"tasks": 2}
    # Committing more than reserved is rejected.
    guard.reserve("k2", {"tasks": 1}, ttl_seconds=60)
    with pytest.raises(BudgetConflictError, match="exceed reserved"):
        guard.commit("k2", actual_resources={"tasks": 2})
    with pytest.raises(BudgetConflictError, match="not reserved"):
        guard.commit("k2", actual_resources={"image_fetches": 1})


def test_default_paid_and_vision_limits_are_zero_and_denials_are_journaled(
    database, clock
):
    clock.set(T0)
    guard = _limited_guard(database, clock)
    assert guard.limits["vision_calls"] == 0
    assert guard.limits["paid_cost_micros"] == 0
    with pytest.raises(BudgetExceeded) as excinfo:
        guard.reserve("paid", {"paid_cost_micros": 1})
    assert excinfo.value.details["shortfalls"]["paid_cost_micros"]["available"] == 0
    with pytest.raises(BudgetExceeded):
        guard.reserve("vision", {"vision_calls": 1})
    with pytest.raises(BudgetExceeded):
        guard.consume("paid-direct", {"paid_cost_micros": 100})
    assert guard.status(now=clock.current)["consumed"]["paid_cost_micros"] == 0
    assert guard.list_reservations() == []
    denied = guard.list_events(event_type="denied")
    assert len(denied) == 3
    assert denied[0]["resources"] == {"paid_cost_micros": 1}
    assert denied[0]["details"]["operation"] == "reserve"
    assert denied[2]["details"]["operation"] == "consume"
    # Local safe resources still reserve normally.
    assert guard.reserve("local", {"tasks": 1})["created"] is True


def test_reserve_commit_consume_idempotency_and_conflicts(database, clock):
    clock.set(T0)
    guard = _limited_guard(database, clock, budget_max_tasks_per_day=5)
    first = guard.reserve("same", {"tasks": 2}, ttl_seconds=60)
    duplicate = guard.reserve("same", {"tasks": 2}, ttl_seconds=60)
    assert duplicate["created"] is False
    assert duplicate["reservation"]["id"] == first["reservation"]["id"]
    assert guard.status(now=clock.current)["active_reserved"]["tasks"] == 2
    with pytest.raises(BudgetConflictError):
        guard.reserve("same", {"tasks": 3}, ttl_seconds=60)
    with pytest.raises(BudgetConflictError):
        guard.reserve("same", {"tasks": 2}, lease_token="other", ttl_seconds=60)

    committed = guard.commit("same")
    assert committed["created"] is True
    again = guard.commit("same")
    assert again["created"] is False
    assert guard.status(now=clock.current)["consumed"]["tasks"] == 2
    with pytest.raises(BudgetConflictError, match="different actual"):
        guard.commit("same", actual_resources={"tasks": 1})
    with pytest.raises(BudgetConflictError, match="finalized"):
        guard.reserve("same", {"tasks": 2}, ttl_seconds=60)
    with pytest.raises(BudgetConflictError, match="cannot be released"):
        guard.release("same")

    consumed = guard.consume("direct", {"tasks": 1})
    assert consumed["created"] is True
    assert guard.consume("direct", {"tasks": 1})["created"] is False
    with pytest.raises(BudgetConflictError):
        guard.consume("direct", {"tasks": 2})
    assert guard.status(now=clock.current)["consumed"]["tasks"] == 3
    assert guard.status(now=clock.current)["available"]["tasks"] == 2
    with pytest.raises(BudgetExceeded):
        guard.consume("direct-too-much", {"tasks": 3})
    assert guard.status(now=clock.current)["consumed"]["tasks"] == 3


def test_expired_and_released_reservations_state_transitions(database, clock):
    clock.set(T0)
    guard = _limited_guard(database, clock, budget_max_tasks_per_day=5)
    guard.reserve("exp", {"tasks": 2}, ttl_seconds=10)
    clock.advance(seconds=11)
    with pytest.raises(BudgetReservationError):
        guard.commit("exp")
    with pytest.raises(BudgetReservationError):
        guard.renew("exp", ttl_seconds=30)
    released = guard.release("exp", reason="cleanup")
    assert released["created"] is False
    assert released["reservation"]["status"] == "expired"
    assert guard.status(now=clock.current)["available"]["tasks"] == 5

    guard.reserve("rel", {"tasks": 3}, ttl_seconds=60)
    assert guard.status(now=clock.current)["available"]["tasks"] == 2
    first_release = guard.release("rel", reason="not needed")
    assert first_release["created"] is True
    assert first_release["reservation"]["status"] == "released"
    assert guard.release("rel")["created"] is False
    assert guard.status(now=clock.current)["available"]["tasks"] == 5
    with pytest.raises(BudgetReservationError):
        guard.commit("rel")
    assert len(guard.list_events(event_type="released")) == 1
    assert guard.list_events(event_type="released")[0]["details"]["reason"] == "not needed"


def test_budget_lease_token_fencing_and_renew(database, clock):
    clock.set(T0)
    guard = _limited_guard(database, clock, budget_max_tasks_per_day=2)
    guard.reserve("leased", {"tasks": 1}, lease_token="token-1", ttl_seconds=10)
    with pytest.raises(BudgetConflictError):
        guard.commit("leased", lease_token="token-2")
    with pytest.raises(BudgetConflictError):
        guard.commit("leased")
    with pytest.raises(BudgetConflictError):
        guard.renew("leased", lease_token="token-2", ttl_seconds=10)
    with pytest.raises(BudgetConflictError):
        guard.release("leased", lease_token="token-2")
    clock.advance(seconds=5)
    renewed = guard.renew("leased", lease_token="token-1", ttl_seconds=60)
    assert renewed["reservation"]["expires_at"] == clock.current + timedelta(seconds=60)
    clock.advance(seconds=20)  # would be expired without renewal
    assert guard.status(now=clock.current)["active_reserved"]["tasks"] == 1
    committed = guard.commit("leased", lease_token="token-1")
    assert committed["reservation"]["status"] == "committed"
    with pytest.raises(BudgetConflictError):
        guard.release("leased", lease_token="token-1")


def test_concurrent_reservations_never_exceed_daily_limit(database, clock):
    clock.set(T0)
    config = stage8_config(_SAFE_TMP, budget_max_tasks_per_day=3)
    barrier = threading.Barrier(8)
    successes: list[str] = []
    denied: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        local_db = Database(database.url)
        try:
            guard = BudgetGuard(local_db, config, clock=clock)
            barrier.wait(timeout=10)
            try:
                guard.reserve(f"concurrent-{index}", {"tasks": 1}, ttl_seconds=60)
                with lock:
                    successes.append(f"concurrent-{index}")
            except BudgetExceeded:
                with lock:
                    denied.append(f"concurrent-{index}")
        except BaseException as exc:  # pragma: no cover - diagnostics
            with lock:
                errors.append(exc)
        finally:
            local_db.dispose()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))
    assert errors == []
    assert len(successes) == 3
    assert len(denied) == 5
    guard = BudgetGuard(database, config, clock=clock)
    status = guard.status(now=clock.current)
    assert status["active_reserved"]["tasks"] == 3
    assert status["available"]["tasks"] == 0
    assert len(guard.list_events(event_type="denied")) == 5
    assert len(guard.list_reservations(status="active")) == 3


def test_concurrent_commit_of_same_reservation_counts_once(database, clock):
    clock.set(T0)
    config = stage8_config(_SAFE_TMP, budget_max_tasks_per_day=5)
    guard = BudgetGuard(database, config, clock=clock)
    guard.reserve("race", {"tasks": 1}, ttl_seconds=60)
    barrier = threading.Barrier(4)
    created_flags: list[bool] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        local_db = Database(database.url)
        try:
            local_guard = BudgetGuard(local_db, config, clock=clock)
            barrier.wait(timeout=10)
            result = local_guard.commit("race")
            with lock:
                created_flags.append(bool(result["created"]))
        except BaseException as exc:  # pragma: no cover
            with lock:
                errors.append(exc)
        finally:
            local_db.dispose()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: worker(), range(4)))
    assert errors == []
    assert sorted(created_flags) == [False, False, False, True]
    status = guard.status(now=clock.current)
    assert status["consumed"]["tasks"] == 1
    assert len(guard.list_events(event_type="committed")) == 1


def test_budget_check_constraints_reject_invalid_states(database):
    from sqlalchemy.exc import IntegrityError

    from discovery.database import Stage8BudgetEvent, Stage8BudgetReservation

    with pytest.raises(IntegrityError):
        with database.session() as session:
            session.add(
                Stage8BudgetReservation(
                    reservation_key="invalid-active",
                    job_id=None,
                    lease_token=None,
                    period_key="2026-01-01",
                    status="active",
                    reserved_resources={"tasks": 1},
                    actual_resources=None,
                    created_at=T0,
                    updated_at=T0,
                    expires_at=T0 + timedelta(seconds=60),
                    finalized_at=T0,
                    reason=None,
                )
            )
            session.flush()
    with pytest.raises(IntegrityError):
        with database.session() as session:
            session.add(
                Stage8BudgetReservation(
                    reservation_key="invalid-committed",
                    job_id=None,
                    lease_token=None,
                    period_key="2026-01-01",
                    status="committed",
                    reserved_resources={"tasks": 1},
                    actual_resources=None,
                    created_at=T0,
                    updated_at=T0,
                    expires_at=T0 + timedelta(seconds=60),
                    finalized_at=T0,
                    reason=None,
                )
            )
            session.flush()
    with pytest.raises(IntegrityError):
        with database.session() as session:
            session.add(
                Stage8BudgetEvent(
                    event_type="invalid",
                    reservation_key=None,
                    job_id=None,
                    period_key="2026-01-01",
                    resources={"tasks": 1},
                    details=None,
                    created_at=T0,
                )
            )
            session.flush()


def test_validation_and_daily_period_boundaries(database, clock):
    clock.set(T0)
    guard = _limited_guard(database, clock, budget_max_tasks_per_day=1)
    with pytest.raises(ValueError):
        guard.reserve("", {"tasks": 1})
    with pytest.raises(ValueError):
        guard.reserve("bad key!", {"tasks": 1})
    with pytest.raises(ValueError):
        guard.reserve("x", {})
    with pytest.raises(ValueError):
        guard.reserve("x", {"tasks": 0})
    with pytest.raises(ValueError):
        guard.reserve("x", {"tasks": True})
    with pytest.raises(ValueError):
        guard.reserve("x", {"unknown": 1})
    with pytest.raises(BudgetExceeded):
        guard.reserve("day1", {"tasks": 2})
    guard.consume("day1-use", {"tasks": 1})
    clock.advance(days=1)
    next_day = guard.status(now=clock.current)
    assert next_day["period_key"] == "2026-01-02"
    assert next_day["consumed"]["tasks"] == 0
    assert next_day["available"]["tasks"] == 1
    assert guard.reserve("day2", {"tasks": 1})["created"] is True
    with pytest.raises(ValueError):
        guard.status(period_key="not-a-date")
    with pytest.raises(ValueError):
        _limited_guard(database, clock, budget_max_tasks_per_day=-1)
