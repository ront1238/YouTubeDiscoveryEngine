from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sqlalchemy import insert, select, update
from sqlalchemy.engine import Connection

from discovery.ai.config import AIConfig, AIConfigurationError, AIProviderConfig
from discovery.ai.contracts import (
    AIRequest,
    AIResponse,
    BudgetReservation,
    BudgetUsage,
)
from discovery.ai.providers import (
    AIProvider,
    AIProviderDisabledError,
    AIProviderError,
    DisabledProvider,
    ProviderKnownError,
    ProviderMalformedResponseError,
    ProviderPreSendError,
    ProviderRateLimitedError,
    ProviderUncertainError,
    compute_request_hash,
)
from discovery.database.models import AILLMCall
from discovery.database.repository import Repository
from discovery.redaction import redact_text
from discovery.timeutils import to_utc, utc_now

MONEY_QUANT = Decimal("0.000001")
MONEY_LIMIT = Decimal("1000000000000")
CALLS_TABLE = AILLMCall.__table__
IMMUTABLE_UPDATE_COLUMNS = {"id", "created_at", "budget_day", "request_hash"}


class BudgetError(RuntimeError):
    pass


class BudgetConfigurationError(BudgetError, AIConfigurationError):
    pass


class BudgetLimitExceeded(BudgetError):
    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        scope: str = "daily",
        limit_type: str | None = None,
        limit_value: object = None,
        used: object = None,
        pending: object = None,
        budget_day: str | None = None,
        run_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason or limit_type or "budget_limit_exceeded"
        self.scope = scope
        self.limit_type = limit_type
        self.limit_value = limit_value
        self.used = used
        self.pending = pending
        self.budget_day = budget_day
        self.run_id = run_id


@dataclass(slots=True)
class _Totals:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal = field(default_factory=lambda: Decimal("0"))
    missing_cost_entries: int = 0
    active_reserved_entries: int = 0
    expired_consumed_entries: int = 0
    terminal_entries: int = 0

    def add_row(self, row: dict[str, Any]) -> None:
        status = row.get("status")
        if status == "reserved":
            self.active_reserved_entries += 1
            self.requests += int(row.get("reserved_requests") or 0)
            self.input_tokens += int(row.get("reserved_input_tokens") or 0)
            self.output_tokens += int(row.get("reserved_output_tokens") or 0)
            cost = row.get("reserved_cost")
        else:
            if status == "expired_consumed":
                self.expired_consumed_entries += 1
            else:
                self.terminal_entries += 1
            self.requests += int(row.get("actual_requests") or 0)
            self.input_tokens += int(row.get("actual_input_tokens") or 0)
            self.output_tokens += int(row.get("actual_output_tokens") or 0)
            cost = row.get("actual_cost")
        if cost is None:
            self.missing_cost_entries += 1
        else:
            self.cost += Decimal(cost)


def _prices_configured(config: AIConfig) -> bool:
    return (
        config.price_input_per_million is not None
        and config.price_output_per_million is not None
        and config.cost_currency is not None
    )


def calculate_cost(
    input_tokens: int, output_tokens: int, config: AIConfig
) -> Decimal | None:
    if not _prices_configured(config):
        return None
    cost = (
        Decimal(int(input_tokens)) * config.price_input_per_million
        + Decimal(int(output_tokens)) * config.price_output_per_million
    ) / Decimal(1_000_000)
    quantized = cost.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if quantized >= MONEY_LIMIT:
        raise BudgetConfigurationError(
            "calculated cost exceeds Numeric(18,6) money bounds"
        )
    return quantized if quantized != 0 else Decimal("0")


def estimate_input_tokens_byte_upper_bound(
    request: AIRequest, *, overhead_tokens: int = 128
) -> int:
    payload = {
        "system_prompt": request.system_prompt,
        "input_payload": request.input_payload,
        "response_schema": request.response_schema,
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return max(0, len(encoded) + max(0, int(overhead_tokens)))


def _reservation_from_row(row: dict[str, Any]) -> BudgetReservation:
    payload = dict(row)
    if payload.get("metadata") is None:
        payload["metadata"] = {}
    return BudgetReservation.model_validate(payload)


class BudgetGuard:
    """Persistent, cross-process safe SQLite budget guard backed by ai_llm_calls.

    Daily limits are counted by UTC budget day (or configured timezone):
      * active ``reserved`` rows count by reserved values regardless of expiry;
      * ``expired_consumed`` and terminal rows count by actual values;
      * reserved -> expired_consumed keeps total consumption unchanged;
      * requests count attempts, including failed/pre-send attempts.
    """

    def __init__(
        self,
        repository: Repository,
        config: AIConfig | AIProviderConfig | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        tokenizer: Callable[[AIRequest], int] | None = None,
        ttl_seconds: int | None = None,
        budget_timezone: str | None = None,
    ) -> None:
        self.repository = repository
        self.db = repository.db
        if config is None:
            self.config = AIConfig()
        elif isinstance(config, AIConfig):
            self.config = config
        else:
            raise BudgetConfigurationError(
                "BudgetGuard requires AIConfig for limits/prices"
            )
        self._clock = clock if clock is not None else repository.now
        self._tokenizer = tokenizer
        self.ttl_seconds = (
            int(ttl_seconds)
            if ttl_seconds is not None
            else max(120, int(self.config.timeout_seconds * 2))
        )
        if self.ttl_seconds < 1:
            raise ValueError("ttl_seconds must be positive")
        self.budget_timezone = budget_timezone or self.config.budget_timezone
        try:
            self._timezone = ZoneInfo(self.budget_timezone)
        except Exception as exc:
            raise BudgetConfigurationError("invalid budget timezone") from exc

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def _budget_day(self, now: datetime) -> str:
        return to_utc(now).astimezone(self._timezone).date().isoformat()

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
    def _select_call_row(connection: Connection, call_id: int) -> dict[str, Any] | None:
        row = connection.execute(
            select(CALLS_TABLE).where(CALLS_TABLE.c.id == call_id)
        ).mappings().first()
        return dict(row) if row is not None else None

    @staticmethod
    def _insert_call_row(connection: Connection, reservation: BudgetReservation) -> int:
        values = reservation.model_dump()
        values.pop("id", None)
        result = connection.execute(insert(CALLS_TABLE).values(**values))
        call_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
        if call_id is None:
            row = connection.execute(
                select(CALLS_TABLE.c.id)
                .where(
                    CALLS_TABLE.c.request_hash == reservation.request_hash,
                    CALLS_TABLE.c.reserved_at == reservation.reserved_at,
                )
                .order_by(CALLS_TABLE.c.id.desc())
                .limit(1)
            ).scalar_one()
            call_id = row
        return int(call_id)

    @staticmethod
    def _update_call_row(
        connection: Connection, call_id: int, changes: dict[str, Any]
    ) -> dict[str, Any]:
        existing = BudgetGuard._select_call_row(connection, call_id)
        if existing is None:
            raise LookupError(f"AI LLM call {call_id} does not exist")
        forbidden = IMMUTABLE_UPDATE_COLUMNS.intersection(changes)
        if forbidden:
            raise ValueError(
                "Cannot change immutable ledger columns: " + ", ".join(sorted(forbidden))
            )
        merged = dict(existing)
        if merged.get("metadata") is None:
            merged["metadata"] = {}
        merged.update(changes)
        if "metadata" in changes and changes["metadata"] is None:
            merged["metadata"] = {}
        # Normalize timezone-aware datetimes from SQLAlchemy rows if needed.
        reservation = BudgetReservation.model_validate(merged)
        values = reservation.model_dump()
        values.pop("id", None)
        values.pop("created_at", None)
        connection.execute(
            update(CALLS_TABLE)
            .where(CALLS_TABLE.c.id == call_id)
            .values(**values)
        )
        updated = BudgetGuard._select_call_row(connection, call_id)
        if updated is None:
            raise LookupError(f"AI LLM call {call_id} disappeared")
        return updated

    def _expire_due_conn(
        self, connection: Connection, now: datetime, *, exclude_id: int | None = None
    ) -> int:
        rows = connection.execute(
            select(CALLS_TABLE).where(
                CALLS_TABLE.c.status == "reserved",
                CALLS_TABLE.c.expires_at <= now,
            )
        ).mappings().all()
        expired = 0
        for row_mapping in rows:
            row = dict(row_mapping)
            call_id = int(row["id"])
            if exclude_id is not None and call_id == exclude_id:
                continue
            reservation = _reservation_from_row(row)
            payload = reservation.model_dump()
            payload.update(
                {
                    "status": "expired_consumed",
                    "actual_requests": reservation.reserved_requests,
                    "actual_input_tokens": reservation.reserved_input_tokens,
                    "actual_output_tokens": reservation.reserved_output_tokens,
                    "actual_cost": reservation.reserved_cost,
                    "outcome_unknown": True,
                    "outcome_was_unknown": True,
                    "reconciliation_pending": True,
                    "late_response_received": False,
                    "reconciled_at": None,
                    "unknown_reason": reservation.unknown_reason or "reservation_expired",
                    "terminal_reason": None,
                    "reservation_overrun": False,
                    "overrun_input_tokens": 0,
                    "overrun_output_tokens": 0,
                    "overrun_cost": None,
                    "finished_at": None,
                }
            )
            validated = BudgetReservation.model_validate(payload)
            values = validated.model_dump()
            values.pop("id", None)
            values.pop("created_at", None)
            connection.execute(
                update(CALLS_TABLE)
                .where(CALLS_TABLE.c.id == call_id)
                .values(**values)
            )
            expired += 1
        return expired

    def _day_rows(self, connection: Connection, budget_day: str) -> list[dict[str, Any]]:
        rows = connection.execute(
            select(CALLS_TABLE)
            .where(CALLS_TABLE.c.budget_day == budget_day)
            .order_by(CALLS_TABLE.c.id.asc())
        ).mappings().all()
        return [dict(row) for row in rows]

    @staticmethod
    def _run_rows(connection: Connection, run_id: int) -> list[dict[str, Any]]:
        rows = connection.execute(
            select(CALLS_TABLE)
            .where(CALLS_TABLE.c.ai_run_id == run_id)
            .order_by(CALLS_TABLE.c.id.asc())
        ).mappings().all()
        return [dict(row) for row in rows]

    @staticmethod
    def _totals(rows: list[dict[str, Any]], *, run_id: int | None = None) -> _Totals:
        totals = _Totals()
        for row in rows:
            if run_id is not None and row.get("ai_run_id") != run_id:
                continue
            totals.add_row(row)
        return totals

    def _check_limits(
        self,
        *,
        day_totals: _Totals,
        run_totals: _Totals,
        budget_day: str,
        run_id: int | None,
        add_requests: int,
        add_input: int,
        add_output: int,
        add_cost: Decimal | None,
    ) -> None:
        cfg = self.config
        prices = _prices_configured(cfg)

        def check(
            *,
            scope: str,
            limit_type: str,
            used: object,
            pending: object,
            limit_value: object,
            exceeds: bool,
        ) -> None:
            if exceeds:
                raise BudgetLimitExceeded(
                    f"{scope} budget limit exceeded for {limit_type}: "
                    f"used={used}, pending={pending}, limit={limit_value}",
                    reason=f"{scope}_{limit_type}_limit_exceeded",
                    scope=scope,
                    limit_type=limit_type,
                    limit_value=limit_value,
                    used=used,
                    pending=pending,
                    budget_day=budget_day,
                    run_id=run_id,
                )

        check(
            scope="daily",
            limit_type="requests",
            used=day_totals.requests,
            pending=add_requests,
            limit_value=cfg.daily_max_requests,
            exceeds=day_totals.requests + add_requests > cfg.daily_max_requests,
        )
        check(
            scope="daily",
            limit_type="input_tokens",
            used=day_totals.input_tokens,
            pending=add_input,
            limit_value=cfg.daily_max_input_tokens,
            exceeds=day_totals.input_tokens + add_input > cfg.daily_max_input_tokens,
        )
        check(
            scope="daily",
            limit_type="output_tokens",
            used=day_totals.output_tokens,
            pending=add_output,
            limit_value=cfg.daily_max_output_tokens,
            exceeds=day_totals.output_tokens + add_output > cfg.daily_max_output_tokens,
        )
        if run_id is not None:
            check(
                scope="run",
                limit_type="requests",
                used=run_totals.requests,
                pending=add_requests,
                limit_value=cfg.run_max_requests,
                exceeds=run_totals.requests + add_requests > cfg.run_max_requests,
            )
            check(
                scope="run",
                limit_type="input_tokens",
                used=run_totals.input_tokens,
                pending=add_input,
                limit_value=cfg.run_max_input_tokens,
                exceeds=run_totals.input_tokens + add_input > cfg.run_max_input_tokens,
            )
            check(
                scope="run",
                limit_type="output_tokens",
                used=run_totals.output_tokens,
                pending=add_output,
                limit_value=cfg.run_max_output_tokens,
                exceeds=run_totals.output_tokens + add_output > cfg.run_max_output_tokens,
            )
        if cfg.daily_max_cost is not None:
            if not prices or day_totals.missing_cost_entries > 0:
                raise BudgetLimitExceeded(
                    "Daily cost limit cannot be evaluated because some entries have "
                    "unknown cost",
                    reason="daily_unknown_cost_entries",
                    scope="daily",
                    limit_type="cost",
                    limit_value=cfg.daily_max_cost,
                    used=None,
                    pending=add_cost,
                    budget_day=budget_day,
                    run_id=run_id,
                )
            cost_pending = add_cost if add_cost is not None else Decimal("0")
            check(
                scope="daily",
                limit_type="cost",
                used=day_totals.cost,
                pending=cost_pending,
                limit_value=cfg.daily_max_cost,
                exceeds=day_totals.cost + cost_pending > cfg.daily_max_cost,
            )
        if cfg.run_max_cost is not None and run_id is not None:
            if not prices or run_totals.missing_cost_entries > 0:
                raise BudgetLimitExceeded(
                    "Run cost limit cannot be evaluated because some entries have "
                    "unknown cost",
                    reason="run_unknown_cost_entries",
                    scope="run",
                    limit_type="cost",
                    limit_value=cfg.run_max_cost,
                    used=None,
                    pending=add_cost,
                    budget_day=budget_day,
                    run_id=run_id,
                )
            cost_pending = add_cost if add_cost is not None else Decimal("0")
            check(
                scope="run",
                limit_type="cost",
                used=run_totals.cost,
                pending=cost_pending,
                limit_value=cfg.run_max_cost,
                exceeds=run_totals.cost + cost_pending > cfg.run_max_cost,
            )

    def _reserved_input_tokens(self, request: AIRequest) -> tuple[int, bool, bool]:
        mode = self.config.token_reservation_mode
        if mode == "provider_tokenizer":
            if self._tokenizer is None:
                raise BudgetConfigurationError(
                    "AI_TOKEN_RESERVATION_MODE=provider_tokenizer requires a real "
                    "available tokenizer; no approximate fallback is allowed."
                )
            try:
                value = self._tokenizer(request)
            except Exception as exc:
                raise BudgetConfigurationError(
                    f"provider tokenizer failed: {redact_text(str(exc))}"
                ) from exc
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise BudgetConfigurationError(
                    "provider tokenizer must return a non-negative integer token count"
                )
            return value, True, True
        return (
            estimate_input_tokens_byte_upper_bound(
                request, overhead_tokens=self.config.input_overhead_tokens
            ),
            False,
            False,
        )

    def reserve(
        self,
        request: AIRequest,
        *,
        provider: str,
        model: str,
        ai_run_id: int | None = None,
        run_id: int | None = None,
        ai_analysis_id: int | None = None,
        prompt_version: str | None = None,
        task: str | None = None,
        now: datetime | None = None,
        ttl_seconds: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> BudgetReservation:
        if ai_run_id is None and run_id is not None:
            ai_run_id = run_id
        if not isinstance(request, AIRequest):
            raise TypeError("request must be AIRequest")
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("provider must be a non-empty string")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        if isinstance(request.max_output_tokens, bool) or request.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be positive")
        if request.max_output_tokens > self.config.run_max_output_tokens:
            raise BudgetLimitExceeded(
                "request max_output_tokens exceeds per-run output token limit",
                reason="run_output_tokens_limit_exceeded",
                scope="run",
                limit_type="output_tokens",
                limit_value=self.config.run_max_output_tokens,
                used=0,
                pending=request.max_output_tokens,
                run_id=ai_run_id,
            )
        input_tokens, strict_bound, _ = self._reserved_input_tokens(request)
        output_tokens = int(request.max_output_tokens)
        reserved_cost = calculate_cost(input_tokens, output_tokens, self.config)
        now_utc = to_utc(now) if now is not None else self._now()
        budget_day = self._budget_day(now_utc)
        expires_at = now_utc + timedelta(seconds=ttl_seconds or self.ttl_seconds)
        request_hash = compute_request_hash(request)
        payload = {
            "ai_run_id": ai_run_id,
            "ai_analysis_id": ai_analysis_id,
            "budget_day": budget_day,
            "provider": provider.strip(),
            "model": model.strip(),
            "prompt_version": prompt_version,
            "task": task or request.task,
            "request_hash": request_hash,
            "status": "reserved",
            "reserved_at": now_utc,
            "expires_at": expires_at,
            "reserved_requests": 1,
            "reserved_input_tokens": input_tokens,
            "reserved_output_tokens": output_tokens,
            "reserved_cost": reserved_cost,
            "input_bound_mode": self.config.token_reservation_mode,
            "strict_token_bound": strict_bound,
            "metadata": metadata if metadata is not None else {},
            "created_at": now_utc,
        }
        candidate = BudgetReservation.model_validate(payload)
        with self._write_transaction() as connection:
            self._expire_due_conn(connection, now_utc)
            rows = self._day_rows(connection, budget_day)
            day_totals = self._totals(rows)
            run_totals = (
                self._totals(self._run_rows(connection, ai_run_id))
                if ai_run_id is not None
                else _Totals()
            )
            self._check_limits(
                day_totals=day_totals,
                run_totals=run_totals,
                budget_day=budget_day,
                run_id=ai_run_id,
                add_requests=1,
                add_input=input_tokens,
                add_output=output_tokens,
                add_cost=reserved_cost,
            )
            call_id = self._insert_call_row(connection, candidate)
            row = self._select_call_row(connection, call_id)
            if row is None:
                raise RuntimeError("failed to read inserted budget reservation")
            return _reservation_from_row(row)

    def _terminal_changes(
        self,
        *,
        existing: BudgetReservation,
        status: str,
        now: datetime,
        input_tokens: int | None,
        output_tokens: int | None,
        reported_usage: dict[str, Any] | None,
        usage_estimated: bool,
        response_hash: str | None,
        finish_reason: str | None,
        duration_ms: int | None,
        http_status: int | None,
        error_sanitized: str | None,
        terminal_reason: str | None,
        unknown_reason: str | None,
        late: bool,
        release_tokens: bool,
    ) -> dict[str, Any]:
        if status not in {
            "completed",
            "failed",
            "rate_limited",
            "invalid_response",
        }:
            raise ValueError(f"terminal status required, got {status}")
        was_expired = existing.status == "expired_consumed"
        late_response = late or was_expired
        if release_tokens and not late_response:
            reserved_input = 0
            reserved_output = 0
            reserved_cost = Decimal("0") if existing.reserved_cost is not None else None
            actual_input = 0
            actual_output = 0
            actual_cost = Decimal("0") if reserved_cost is not None else None
            estimated = usage_estimated
        else:
            reserved_input = existing.reserved_input_tokens
            reserved_output = existing.reserved_output_tokens
            reserved_cost = existing.reserved_cost
            input_reported = (
                input_tokens
                if isinstance(input_tokens, int) and not isinstance(input_tokens, bool)
                else None
            )
            output_reported = (
                output_tokens
                if isinstance(output_tokens, int) and not isinstance(output_tokens, bool)
                else None
            )
            if input_reported is None or output_reported is None:
                estimated = True
            else:
                estimated = usage_estimated
            actual_input = max(
                reserved_input, input_reported if input_reported is not None else reserved_input
            )
            actual_output = max(
                reserved_output,
                output_reported if output_reported is not None else reserved_output,
            )
            if input_reported is not None and actual_input != input_reported:
                estimated = True
            if output_reported is not None and actual_output != output_reported:
                estimated = True
            actual_cost = calculate_cost(actual_input, actual_output, self.config)
            if reserved_cost is None and actual_cost is not None:
                reserved_cost = Decimal("0")
            if reserved_cost is not None and actual_cost is None:
                actual_cost = Decimal("0")
        overrun_input = max(0, actual_input - reserved_input)
        overrun_output = max(0, actual_output - reserved_output)
        if reserved_cost is not None and actual_cost is not None:
            cost_diff = actual_cost - reserved_cost
            overrun_cost = cost_diff if cost_diff > 0 else Decimal("0")
        else:
            cost_diff = Decimal("0")
            overrun_cost = None
            if reserved_cost is not None and actual_cost is None:
                actual_cost = reserved_cost
            elif actual_cost is not None and reserved_cost is None:
                reserved_cost = Decimal("0")
        if actual_cost is not None and reserved_cost is not None:
            if actual_cost > reserved_cost:
                overrun_cost = actual_cost - reserved_cost
            else:
                overrun_cost = Decimal("0")
        reservation_overrun = (
            overrun_input > 0
            or overrun_output > 0
            or (overrun_cost is not None and overrun_cost > 0)
        )
        if not reservation_overrun:
            overrun_input = 0
            overrun_output = 0
            overrun_cost = None if reserved_cost is None else Decimal("0")
        reconciled_at = now if late_response else existing.reconciled_at
        outcome_was_unknown = existing.outcome_was_unknown or late_response
        changes: dict[str, Any] = {
            "status": status,
            "reserved_input_tokens": reserved_input,
            "reserved_output_tokens": reserved_output,
            "reserved_cost": reserved_cost,
            "actual_requests": max(1, existing.reserved_requests),
            "actual_input_tokens": actual_input,
            "actual_output_tokens": actual_output,
            "actual_cost": actual_cost,
            "usage_estimated": bool(estimated),
            "outcome_unknown": False,
            "outcome_was_unknown": outcome_was_unknown,
            "reconciliation_pending": False,
            "late_response_received": late_response,
            "reconciled_at": reconciled_at,
            "finished_at": existing.finished_at or now,
            "response_hash": response_hash or existing.response_hash,
            "finish_reason": finish_reason if finish_reason is not None else existing.finish_reason,
            "duration_ms": duration_ms if duration_ms is not None else existing.duration_ms,
            "http_status": http_status if http_status is not None else existing.http_status,
            "error_sanitized": error_sanitized if error_sanitized is not None else existing.error_sanitized,
            "terminal_reason": terminal_reason or existing.terminal_reason,
            "unknown_reason": unknown_reason if unknown_reason is not None else existing.unknown_reason,
            "reservation_overrun": reservation_overrun,
            "overrun_input_tokens": overrun_input,
            "overrun_output_tokens": overrun_output,
            "overrun_cost": overrun_cost,
            "reported_usage": reported_usage if reported_usage is not None else existing.reported_usage,
        }
        return changes

    def complete(
        self,
        call_id: int,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        response_hash: str | None = None,
        finish_reason: str | None = None,
        duration_ms: int | None = None,
        http_status: int | None = 200,
        reported_usage: dict[str, Any] | None = None,
        usage: dict[str, Any] | None = None,
        usage_estimated: bool = False,
        terminal_reason: str | None = None,
        now: datetime | None = None,
        late: bool = False,
        response: AIResponse | None = None,
    ) -> BudgetReservation:
        if usage is not None:
            if reported_usage is None:
                reported_usage = dict(usage)
            if input_tokens is None:
                input_tokens = usage.get("input_tokens", usage.get("prompt_tokens"))
            if output_tokens is None:
                output_tokens = usage.get("output_tokens", usage.get("completion_tokens"))
            if isinstance(input_tokens, bool) or not isinstance(input_tokens, int):
                input_tokens = None
            if isinstance(output_tokens, bool) or not isinstance(output_tokens, int):
                output_tokens = None
        if response is not None:
            input_tokens = response.input_tokens
            output_tokens = response.output_tokens
            response_hash = response.response_hash
            finish_reason = response.finish_reason
            duration_ms = response.latency_ms
            usage_estimated = response.usage_estimated
        now_utc = to_utc(now) if now is not None else self._now()
        with self._write_transaction() as connection:
            # Expire any reservations past due (including this call if overdue).
            self._expire_due_conn(connection, now_utc)
            row = self._select_call_row(connection, call_id)
            if row is None:
                raise LookupError(f"AI LLM call {call_id} does not exist")
            existing = _reservation_from_row(row)
            if existing.status in {
                "completed",
                "failed",
                "rate_limited",
                "invalid_response",
            }:
                if existing.late_response_received or existing.outcome_was_unknown:
                    changes = {
                        "duplicate_late_response_count": existing.duplicate_late_response_count + 1
                    }
                    updated = self._update_call_row(connection, call_id, changes)
                    return _reservation_from_row(updated)
                return existing
            effective_late = late or existing.status == "expired_consumed"
            changes = self._terminal_changes(
                existing=existing,
                status="completed",
                now=now_utc,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                reported_usage=reported_usage,
                usage_estimated=usage_estimated,
                response_hash=response_hash,
                finish_reason=finish_reason,
                duration_ms=duration_ms,
                http_status=http_status,
                error_sanitized=None,
                terminal_reason=terminal_reason,
                unknown_reason=None,
                late=effective_late,
                release_tokens=False,
            )
            self._apply_limit_exceeded_flag(connection, call_id, row, changes, now_utc)
            updated = self._update_call_row(connection, call_id, changes)
            return _reservation_from_row(updated)

    def record_late_response(
        self,
        call_id: int,
        **kwargs: Any,
    ) -> BudgetReservation:
        kwargs["late"] = True
        return self.complete(call_id, **kwargs)

    late_response = record_late_response

    def _apply_limit_exceeded_flag(
        self,
        connection: Connection,
        call_id: int,
        old_row: dict[str, Any],
        changes: dict[str, Any],
        now: datetime,
    ) -> None:
        # Determine whether the settled usage pushes the original budget day or
        # run over configured limits.
        budget_day = str(old_row["budget_day"])
        rows = self._day_rows(connection, budget_day)
        # Replace old row with prospective row values for totals.
        prospective: list[dict[str, Any]] = []
        for row in rows:
            if int(row["id"]) == call_id:
                merged = dict(row)
                merged.update(changes)
                prospective.append(merged)
            else:
                prospective.append(row)
        day_totals = self._totals(prospective)
        exceeded = (
            day_totals.requests > self.config.daily_max_requests
            or day_totals.input_tokens > self.config.daily_max_input_tokens
            or day_totals.output_tokens > self.config.daily_max_output_tokens
        )
        if self.config.daily_max_cost is not None and _prices_configured(self.config):
            if day_totals.missing_cost_entries == 0:
                exceeded = exceeded or day_totals.cost > self.config.daily_max_cost
        run_id = old_row.get("ai_run_id")
        if run_id is not None:
            run_rows = self._run_rows(connection, int(run_id))
            prospective_run: list[dict[str, Any]] = []
            for row in run_rows:
                if int(row["id"]) == call_id:
                    merged = dict(row)
                    merged.update(changes)
                    prospective_run.append(merged)
                else:
                    prospective_run.append(row)
            run_totals = self._totals(prospective_run)
            exceeded = (
                exceeded
                or run_totals.requests > self.config.run_max_requests
                or run_totals.input_tokens > self.config.run_max_input_tokens
                or run_totals.output_tokens > self.config.run_max_output_tokens
            )
            if self.config.run_max_cost is not None and _prices_configured(self.config):
                if run_totals.missing_cost_entries == 0:
                    exceeded = exceeded or run_totals.cost > self.config.run_max_cost
        if exceeded:
            changes["budget_limit_exceeded"] = True

    def record_failure(
        self,
        call_id: int,
        *,
        status: str = "failed",
        reason: str | None = None,
        error_sanitized: str | None = None,
        http_status: int | None = None,
        duration_ms: int | None = None,
        response_hash: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        reported_usage: dict[str, Any] | None = None,
        release_tokens: bool | None = None,
        now: datetime | None = None,
        late: bool = False,
    ) -> BudgetReservation:
        if status not in {"failed", "rate_limited", "invalid_response"}:
            raise ValueError("record_failure supports failed/rate_limited/invalid_response")
        if release_tokens is None:
            release_tokens = status in {"failed", "rate_limited"}
        now_utc = to_utc(now) if now is not None else self._now()
        with self._write_transaction() as connection:
            self._expire_due_conn(connection, now_utc)
            row = self._select_call_row(connection, call_id)
            if row is None:
                raise LookupError(f"AI LLM call {call_id} does not exist")
            existing = _reservation_from_row(row)
            if existing.status in {
                "completed",
                "failed",
                "rate_limited",
                "invalid_response",
            }:
                if existing.late_response_received or existing.outcome_was_unknown:
                    changes = {
                        "duplicate_late_response_count": existing.duplicate_late_response_count + 1
                    }
                    updated = self._update_call_row(connection, call_id, changes)
                    return _reservation_from_row(updated)
                return existing
            effective_late = late or existing.status == "expired_consumed"
            changes = self._terminal_changes(
                existing=existing,
                status=status,
                now=now_utc,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                reported_usage=reported_usage,
                usage_estimated=input_tokens is None or output_tokens is None,
                response_hash=response_hash,
                finish_reason=None,
                duration_ms=duration_ms,
                http_status=http_status,
                error_sanitized=redact_text(error_sanitized) if error_sanitized else None,
                terminal_reason=reason,
                unknown_reason=reason if status == "invalid_response" else None,
                late=effective_late,
                release_tokens=release_tokens,
            )
            self._apply_limit_exceeded_flag(connection, call_id, row, changes, now_utc)
            updated = self._update_call_row(connection, call_id, changes)
            return _reservation_from_row(updated)

    def record_pre_send_failure(
        self,
        call_id: int,
        *,
        reason: str = "pre_send_error",
        error_sanitized: str | None = None,
        now: datetime | None = None,
    ) -> BudgetReservation:
        return self.record_failure(
            call_id,
            status="failed",
            reason=reason,
            error_sanitized=error_sanitized,
            release_tokens=True,
            now=now,
        )

    def mark_uncertain(
        self,
        call_id: int,
        *,
        reason: str = "outcome_unknown",
        http_status: int | None = None,
        error_sanitized: str | None = None,
        duration_ms: int | None = None,
        now: datetime | None = None,
    ) -> BudgetReservation:
        now_utc = to_utc(now) if now is not None else self._now()
        with self._write_transaction() as connection:
            self._expire_due_conn(connection, now_utc)
            row = self._select_call_row(connection, call_id)
            if row is None:
                raise LookupError(f"AI LLM call {call_id} does not exist")
            existing = _reservation_from_row(row)
            if existing.status == "expired_consumed":
                return existing
            if existing.status != "reserved":
                return existing
            payload = existing.model_dump()
            payload.update(
                {
                    "status": "expired_consumed",
                    "actual_requests": existing.reserved_requests,
                    "actual_input_tokens": existing.reserved_input_tokens,
                    "actual_output_tokens": existing.reserved_output_tokens,
                    "actual_cost": existing.reserved_cost,
                    "outcome_unknown": True,
                    "outcome_was_unknown": True,
                    "reconciliation_pending": True,
                    "late_response_received": False,
                    "reconciled_at": None,
                    "unknown_reason": reason,
                    "http_status": http_status if http_status is not None else existing.http_status,
                    "duration_ms": duration_ms if duration_ms is not None else existing.duration_ms,
                    "error_sanitized": (
                        redact_text(error_sanitized)
                        if error_sanitized is not None
                        else existing.error_sanitized
                    ),
                    "finished_at": None,
                }
            )
            validated = BudgetReservation.model_validate(payload)
            changes = validated.model_dump()
            for immutable in ("id", "created_at", "budget_day", "request_hash"):
                changes.pop(immutable, None)
            updated = self._update_call_row(connection, call_id, changes)
            return _reservation_from_row(updated)

    def expire_due(self, now: datetime | None = None) -> int:
        now_utc = to_utc(now) if now is not None else self._now()
        with self._write_transaction() as connection:
            return self._expire_due_conn(connection, now_utc)

    def expire_reservation(self, call_id: int, *, now: datetime | None = None) -> BudgetReservation:
        now_utc = to_utc(now) if now is not None else self._now()
        with self._write_transaction() as connection:
            row = self._select_call_row(connection, call_id)
            if row is None:
                raise LookupError(f"AI LLM call {call_id} does not exist")
            existing = _reservation_from_row(row)
            if existing.status == "expired_consumed":
                return existing
            if existing.status != "reserved":
                return existing
            payload = existing.model_dump()
            payload.update(
                {
                    "status": "expired_consumed",
                    "actual_requests": existing.reserved_requests,
                    "actual_input_tokens": existing.reserved_input_tokens,
                    "actual_output_tokens": existing.reserved_output_tokens,
                    "actual_cost": existing.reserved_cost,
                    "outcome_unknown": True,
                    "outcome_was_unknown": True,
                    "reconciliation_pending": True,
                    "late_response_received": False,
                    "reconciled_at": None,
                    "unknown_reason": existing.unknown_reason or "reservation_expired",
                    "finished_at": None,
                }
            )
            validated = BudgetReservation.model_validate(payload)
            changes = validated.model_dump()
            for immutable in ("id", "created_at", "budget_day", "request_hash"):
                changes.pop(immutable, None)
            updated = self._update_call_row(connection, call_id, changes)
            return _reservation_from_row(updated)

    def usage(
        self,
        *,
        budget_day: str | None = None,
        run_id: int | None = None,
        now: datetime | None = None,
    ) -> BudgetUsage:
        now_utc = to_utc(now) if now is not None else self._now()
        day = budget_day or self._budget_day(now_utc)
        with self._write_transaction() as connection:
            self._expire_due_conn(connection, now_utc)
            rows = self._day_rows(connection, day)
            totals = self._totals(rows, run_id=run_id)
        prices = _prices_configured(self.config)
        if prices:
            cost_used = totals.cost
            unknown_cost = totals.missing_cost_entries
            cost_status = "unknown_entries_present" if unknown_cost else "known"
            cost_currency = self.config.cost_currency
        else:
            cost_used = None
            unknown_cost = 0
            cost_status = "not_configured"
            cost_currency = None
        return BudgetUsage(
            budget_day=day,
            requests_used=totals.requests,
            input_tokens_used=totals.input_tokens,
            output_tokens_used=totals.output_tokens,
            cost_used=cost_used,
            cost_currency=cost_currency,
            active_reserved_entries=totals.active_reserved_entries,
            expired_consumed_entries=totals.expired_consumed_entries,
            terminal_entries=totals.terminal_entries,
            unknown_cost_entries=unknown_cost,
            cost_status=cost_status,
            computed_at=now_utc,
        )

    def run_usage(self, run_id: int, *, now: datetime | None = None) -> BudgetUsage:
        now_utc = to_utc(now) if now is not None else self._now()
        return self.usage(now=now_utc, run_id=run_id)

    # Convenience aliases used by callers/tests with descriptive names.
    record_completion = complete
    complete_call = complete
    reconcile_late_response = record_late_response
    complete_late_response = record_late_response
    record_unknown_outcome = mark_uncertain
    fail = record_failure
    get_usage = usage
    get_budget_usage = usage


def _retryable(error: AIProviderError) -> bool:
    return bool(error.retryable) and isinstance(
        error, (ProviderRateLimitedError, ProviderUncertainError)
    )


def execute_with_budget(
    guard: BudgetGuard,
    provider: AIProvider,
    request: AIRequest,
    *,
    ai_run_id: int | None = None,
    ai_analysis_id: int | None = None,
    prompt_version: str | None = None,
    max_retries: int | None = None,
) -> AIResponse:
    """Execute one logical AI request with per-attempt persistent reservations."""

    if isinstance(provider, DisabledProvider) or provider.provider_name == "disabled":
        raise AIProviderDisabledError(
            "AI provider is disabled; deterministic analysis remains available."
        )
    retries = (
        int(max_retries)
        if max_retries is not None
        else int(getattr(provider, "max_retries", 0))
    )
    if retries < 0:
        retries = 0
    last_error: AIProviderError | None = None
    for attempt_index in range(retries + 1):
        reservation = guard.reserve(
            request,
            provider=provider.provider_name,
            model=provider.model,
            ai_run_id=ai_run_id,
            ai_analysis_id=ai_analysis_id,
            prompt_version=prompt_version,
        )
        call_id = int(reservation.id)  # type: ignore[arg-type]
        try:
            complete_once = getattr(provider, "complete_once", None)
            response = (
                complete_once(request) if callable(complete_once) else provider.complete(request)
            )
        except ProviderUncertainError as exc:
            guard.mark_uncertain(
                call_id,
                reason="provider_uncertain_after_send",
                http_status=exc.http_status,
                error_sanitized=exc.sanitized_message,
            )
            last_error = exc
            if attempt_index < retries:
                continue
            raise
        except ProviderMalformedResponseError as exc:
            guard.record_failure(
                call_id,
                status="invalid_response",
                reason="malformed_provider_response",
                error_sanitized=exc.sanitized_message,
                http_status=exc.http_status or 200,
                response_hash=exc.response_hash,
                input_tokens=exc.input_tokens,
                output_tokens=exc.output_tokens,
                release_tokens=False,
            )
            raise
        except ProviderRateLimitedError as exc:
            guard.record_failure(
                call_id,
                status="rate_limited",
                reason="provider_rate_limited",
                error_sanitized=exc.sanitized_message,
                http_status=exc.http_status or 429,
                release_tokens=True,
            )
            last_error = exc
            if attempt_index < retries:
                continue
            raise
        except ProviderKnownError as exc:
            guard.record_failure(
                call_id,
                status="failed",
                reason="provider_known_error",
                error_sanitized=exc.sanitized_message,
                http_status=exc.http_status,
                release_tokens=True,
            )
            raise
        except ProviderPreSendError as exc:
            guard.record_pre_send_failure(
                call_id,
                reason="provider_pre_send_error",
                error_sanitized=exc.sanitized_message,
            )
            raise
        except AIProviderError as exc:
            # Unknown provider errors are conservative: keep reserved consumed
            # and mark outcome unknown.
            guard.mark_uncertain(
                call_id,
                reason="provider_unknown_error",
                http_status=exc.http_status,
                error_sanitized=exc.sanitized_message,
            )
            last_error = exc
            raise
        else:
            guard.complete(call_id, response=response)
            return response
    if last_error is not None:
        raise last_error
    raise BudgetError("AI execution failed without a recorded error")
