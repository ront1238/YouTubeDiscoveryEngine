from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import requests
from pydantic import SecretStr
from sqlalchemy import select

from discovery.ai import (
    AIConfig,
    AIProviderConfig,
    AIRequest,
    AIResponse,
    BudgetGuard,
    BudgetLimitExceeded,
    DisabledProvider,
    FakeProvider,
    LocalProvider,
    OpenAICompatibleProvider,
    build_provider,
    compute_run_key,
    execute_with_budget,
    provider_readiness,
)
from discovery.ai.budget import (
    BudgetConfigurationError,
    estimate_input_tokens_byte_upper_bound,
)
from discovery.ai.providers import (
    AIProviderConfigurationError,
    ProviderKnownError,
    ProviderMalformedResponseError,
    ProviderPreSendError,
    ProviderRateLimitedError,
    ProviderUncertainError,
    compute_request_hash,
    parse_json_object,
)
from discovery.database import AIRun, Repository
from tests.ai_helpers import AS_OF


class FakeHTTPResponse:
    def __init__(self, status_code=200, json_body=None, text=None):
        self.status_code = status_code
        self._json_body = json_body
        self.text = text if text is not None else (
            "" if json_body is None else str(json_body)
        )

    def json(self):
        if self._json_body is None:
            raise ValueError("no json")
        if isinstance(self._json_body, Exception):
            raise self._json_body
        return self._json_body


class FakeSession:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        item = self.results.pop(0) if self.results else FakeHTTPResponse(200, {})
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


def _ok_body(content: str | dict, *, usage=True):
    if isinstance(content, dict):
        import json

        content = json.dumps(content)
    body = {
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}]
    }
    if usage:
        body["usage"] = {"prompt_tokens": 12, "completion_tokens": 7}
    return FakeHTTPResponse(200, body)


def test_fake_provider_structured_output_malformed_and_disabled():
    request = AIRequest(task="x", system_prompt="s", input_payload={"a": 1}, max_output_tokens=20)
    fake = FakeProvider([
        {"parsed": {"summary": "ok"}, "input_tokens": 5, "output_tokens": 3},
        "not json",
        {"error_kind": "uncertain", "error": "timeout", "http_status": 504},
    ])
    response = fake.complete(request)
    assert response.provider == "fake"
    assert response.model == "fake-model"
    assert response.parsed == {"summary": "ok"}
    assert response.input_tokens == 5 and response.output_tokens == 3
    assert response.request_hash == compute_request_hash(request)
    assert response.response_hash
    assert len(fake.calls) == 1
    with pytest.raises(ProviderMalformedResponseError):
        fake.complete(request)
    with pytest.raises(ProviderUncertainError):
        fake.complete(request)
    assert fake.readiness()["ready"] is True
    assert "network requests" in fake.readiness()["note"]
    from discovery.ai.providers import AIProviderConfigurationError
    from discovery.ai.config import get_ai_config
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        get_ai_config(
            enabled=True,
            provider="local",
            base_url="http://user:secret@localhost:11434/v1",
            model="m",
        )
    with pytest.raises(AIProviderConfigurationError):
        LocalProvider(
            base_url="http://user:secret@localhost:11434/v1",
            model="m",
        )
    disabled = DisabledProvider()
    with pytest.raises(Exception):
        disabled.complete(request)
    assert disabled.readiness()["mode"] == "deterministic"
    assert "secret" not in repr(disabled)
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(ValueError):
        parse_json_object("[1,2]")


def test_openai_provider_configurable_http_structured_output_and_sanitized_errors():
    secret = "sk-secret-never-log-123"
    request = AIRequest(
        task="trend_explanation",
        system_prompt="system",
        input_payload={"x": 1},
        max_output_tokens=50,
        temperature=0.1,
    )
    session = FakeSession([_ok_body({"summary": "ok", "hypotheses": []})])
    provider = OpenAICompatibleProvider(
        base_url="https://example.invalid/v1/",
        model="custom-model",
        api_key=SecretStr(secret),
        timeout_seconds=5.0,
        max_retries=2,
        session=session,
        clock=lambda: AS_OF,
    )
    assert "custom-model" in repr(provider)
    assert secret not in repr(provider)
    response = provider.complete(request)
    assert response.parsed == {"summary": "ok", "hypotheses": []}
    assert response.input_tokens == 12 and response.output_tokens == 7
    assert response.received_at == AS_OF
    assert session.calls[0]["url"] == "https://example.invalid/v1/chat/completions"
    assert session.calls[0]["headers"]["Authorization"] == f"Bearer {secret}"
    assert session.calls[0]["json"]["model"] == "custom-model"
    assert session.calls[0]["json"]["max_tokens"] == 50
    assert session.calls[0]["timeout"] == 5.0
    assert compute_request_hash(request) == response.request_hash
    assert secret not in response.request_hash

    def expect_error(result, error_type):
        sess = FakeSession([result])
        prov = OpenAICompatibleProvider(
            base_url="https://example.invalid/v1",
            model="m",
            api_key=SecretStr(secret),
            max_retries=0,
            session=sess,
        )
        with pytest.raises(error_type) as info:
            prov.complete(request)
        assert secret not in str(info.value)
        assert secret not in info.value.sanitized_message
        return info.value

    expect_error(FakeHTTPResponse(429, text=f"rate {secret}"), ProviderRateLimitedError)
    expect_error(FakeHTTPResponse(400, text=f"bad {secret}"), ProviderKnownError)
    expect_error(FakeHTTPResponse(503, text=f"down {secret}"), ProviderUncertainError)
    expect_error(requests.exceptions.Timeout(f"timeout {secret}"), ProviderUncertainError)
    expect_error(
        requests.exceptions.InvalidURL(f"url {secret}"), ProviderPreSendError
    )
    expect_error(_ok_body("not json", usage=False), ProviderMalformedResponseError)
    expect_error(FakeHTTPResponse(200, json_body=ValueError("bad")), ProviderMalformedResponseError)
    for status in (200, 400, 500):
        # Unknown usage is preserved as NULL, never invented by the provider.
        body = _ok_body({"summary": "ok"}, usage=False)
        body.status_code = status if status == 200 else status
        if status != 200:
            resp = expect_error(
                FakeHTTPResponse(status, text="err"),
                ProviderRateLimitedError if status == 429 else (
                    ProviderKnownError if status == 400 else ProviderUncertainError
                ),
            )
            continue
        prov = OpenAICompatibleProvider(
            base_url="https://example.invalid/v1",
            model="m",
            api_key=SecretStr(secret),
            session=FakeSession([body]),
        )
        parsed = prov.complete(request)
        assert parsed.input_tokens is None and parsed.output_tokens is None

    local = LocalProvider(
        base_url="http://127.0.0.1:11434/v1",
        model="local-model",
        session=FakeSession([_ok_body({"summary": "ok"})]),
    )
    assert not local.requires_api_key
    assert secret not in repr(local)
    assert local.readiness()["ready"] is True
    assert local.complete(request).parsed == {"summary": "ok"}


def test_provider_factory_readiness_and_retry_helper_without_network():
    disabled_config = AIConfig(enabled=False)
    disabled = build_provider(disabled_config)
    assert isinstance(disabled, DisabledProvider)
    readiness = provider_readiness(disabled_config)
    assert readiness["provider"] == "disabled"
    assert readiness["enabled"] is False
    assert readiness["ready"] is False
    assert readiness["mode"] == "deterministic"
    assert readiness["network_probe"] == "not_performed"

    local_config = AIConfig(
        enabled=True,
        provider="local",
        base_url="http://127.0.0.1:11434/v1",
        model="local-model",
    )
    local = build_provider(local_config)
    assert isinstance(local, LocalProvider)
    local_ready = provider_readiness(local_config)
    assert local_ready["ready"] is True
    assert local_ready["mode"] == "hybrid"
    assert local_ready["api_key_configured"] is False

    openai_config = AIConfig(
        enabled=True,
        provider="openai_compatible",
        base_url="https://example.invalid/v1",
        model="m",
        api_key=SecretStr("key-123"),
    )
    ready_config = provider_readiness(openai_config)
    assert ready_config["ready"] is True
    assert "key-123" not in str(ready_config)

    missing_key = AIProviderConfig(
        provider="openai_compatible",
        base_url="https://example.invalid/v1",
        api_key=None,
        model="m",
        timeout_seconds=10,
        max_retries=1,
        max_output_tokens=10,
        temperature=0.0,
    )
    with pytest.raises(AIProviderConfigurationError):
        build_provider(missing_key)
    request = AIRequest(task="x", max_output_tokens=10)
    retry_provider = FakeProvider(
        [
            {"error_kind": "rate_limited", "error": "429", "http_status": 429},
            {"parsed": {"ok": True}},
        ],
        max_retries=1,
    )
    answer = retry_provider.complete_with_retries(request)
    assert answer.parsed == {"ok": True}
    assert len(retry_provider.calls) == 2


def _budget_config(**overrides):
    defaults = dict(
        daily_max_requests=50,
        run_max_requests=10,
        daily_max_input_tokens=200000,
        run_max_input_tokens=50000,
        daily_max_output_tokens=100000,
        run_max_output_tokens=25000,
        max_output_tokens=1024,
    )
    defaults.update(overrides)
    return AIConfig(**defaults)


def _request(max_output=10, payload=None):
    return AIRequest(
        task="test",
        system_prompt="sys",
        input_payload=payload or {"a": 1},
        max_output_tokens=max_output,
    )


def test_budget_guard_defaults_byte_bound_tokenizer_and_reservation_usage(repository, clock):
    clock.set(AS_OF)
    config = AIConfig()
    assert config.daily_max_requests == 50
    assert config.daily_max_input_tokens == 200000
    assert config.daily_max_output_tokens == 100000
    assert config.run_max_requests == 10
    assert config.run_max_input_tokens == 50000
    assert config.run_max_output_tokens == 25000
    assert config.budget_timezone == "UTC"

    guard = BudgetGuard(repository, config, clock=clock)
    request = _request(max_output=20)
    expected_input = estimate_input_tokens_byte_upper_bound(
        request, overhead_tokens=config.input_overhead_tokens
    )
    reservation = guard.reserve(request, provider="fake", model="m", task="test")
    assert reservation.id is not None
    assert reservation.status == "reserved"
    assert reservation.budget_day == "2026-01-01"
    assert reservation.reserved_requests == 1
    assert reservation.reserved_input_tokens == expected_input
    assert reservation.reserved_output_tokens == 20
    assert reservation.input_bound_mode == "byte_upper_bound"
    assert reservation.strict_token_bound is False
    assert reservation.reserved_cost is None
    usage = guard.usage()
    assert usage.requests_used == 1
    assert usage.input_tokens_used == expected_input
    assert usage.output_tokens_used == 20
    assert usage.active_reserved_entries == 1
    assert usage.cost_used is None
    assert usage.cost_status == "not_configured"
    assert usage.unknown_cost_entries == 0

    # provider_tokenizer must only use a real provided tokenizer, never approximate.
    tokenizer_config = _budget_config(token_reservation_mode="provider_tokenizer")
    no_tokenizer_guard = BudgetGuard(repository, tokenizer_config, clock=clock)
    with pytest.raises(BudgetConfigurationError):
        no_tokenizer_guard.reserve(request, provider="fake", model="m")
    tokenizer_guard = BudgetGuard(
        repository,
        tokenizer_config,
        clock=clock,
        tokenizer=lambda req: 7,
    )
    token_reservation = tokenizer_guard.reserve(request, provider="fake", model="m")
    assert token_reservation.reserved_input_tokens == 7
    assert token_reservation.input_bound_mode == "provider_tokenizer"
    assert token_reservation.strict_token_bound is True


def test_budget_guard_limits_parallel_reservation_and_race_conditions(repository, clock):
    clock.set(AS_OF)
    config = _budget_config(
        daily_max_requests=5,
        run_max_requests=5,
        daily_max_input_tokens=100000,
        run_max_input_tokens=100000,
        daily_max_output_tokens=1000,
        run_max_output_tokens=1000,
        max_output_tokens=10,
    )
    guard = BudgetGuard(repository, config, clock=clock)
    request = _request(max_output=10)
    results = []
    errors = []
    lock = threading.Lock()

    def worker():
        try:
            reservation = guard.reserve(request, provider="fake", model="m")
            with lock:
                results.append(reservation.id)
        except BudgetLimitExceeded as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 5
    assert len(errors) == 15
    assert guard.usage().requests_used == 5
    with pytest.raises(BudgetLimitExceeded) as limit_error:
        guard.reserve(request, provider="fake", model="m")
    assert limit_error.value.reason == "daily_requests_limit_exceeded"

    # Per-run limit enforced independently from daily limit.
    run_id = repository.create_ai_run(
        run_key="run-1",
        calculated_at=AS_OF,
        as_of=AS_OF,
        analysis_type="trend_explanation",
        target_type="trend",
        target_id="1",
        target_key="k",
        algorithm_version="v1",
        schema_version="v1",
        evidence_fingerprint="f" * 64,
    )
    clock.set(AS_OF + timedelta(days=1))
    run_guard = BudgetGuard(
        repository,
        _budget_config(run_max_requests=1, daily_max_requests=5),
        clock=clock,
    )
    run_guard.reserve(request, provider="fake", model="m", ai_run_id=run_id)
    with pytest.raises(BudgetLimitExceeded) as run_error:
        run_guard.reserve(request, provider="fake", model="m", ai_run_id=run_id)
    assert run_error.value.scope == "run"
    assert run_error.value.reason == "run_requests_limit_exceeded"

    # Request max_output_tokens above per-run limit is rejected before ledger insert.
    small_guard = BudgetGuard(
        repository,
        _budget_config(
            max_output_tokens=10,
            run_max_output_tokens=10,
            daily_max_output_tokens=10,
        ),
        clock=clock,
    )
    with pytest.raises(BudgetLimitExceeded):
        small_guard.reserve(_request(max_output=11), provider="fake", model="m")


def test_budget_guard_expiry_late_response_overrun_idempotency_and_accounting(
    repository, clock
):
    clock.set(AS_OF)
    config = AIConfig(
        daily_max_requests=10,
        run_max_requests=10,
        daily_max_input_tokens=100000,
        run_max_input_tokens=100000,
        daily_max_output_tokens=100000,
        run_max_output_tokens=100000,
        max_output_tokens=100,
        run_max_cost=None,
        daily_max_cost=None,
    )
    guard = BudgetGuard(repository, config, clock=clock, ttl_seconds=60)
    request = _request(max_output=20)
    reservation = guard.reserve(request, provider="fake", model="m")
    before = guard.usage()
    clock.advance(seconds=120)
    # Sweep transitions reserved -> expired_consumed without changing totals.
    assert guard.expire_due() == 1
    expired_row = repository.get_ai_llm_call(reservation.id)
    assert expired_row["status"] == "expired_consumed"
    assert expired_row["outcome_unknown"] is True
    assert expired_row["outcome_was_unknown"] is True
    assert expired_row["reconciliation_pending"] is True
    assert expired_row["late_response_received"] is False
    assert expired_row["actual_requests"] == expired_row["reserved_requests"]
    assert expired_row["actual_input_tokens"] == expired_row["reserved_input_tokens"]
    assert expired_row["actual_output_tokens"] == expired_row["reserved_output_tokens"]
    after_expiry = guard.usage()
    assert after_expiry.requests_used == before.requests_used
    assert after_expiry.input_tokens_used == before.input_tokens_used
    assert after_expiry.output_tokens_used == before.output_tokens_used
    assert after_expiry.expired_consumed_entries == 1
    assert after_expiry.active_reserved_entries == 0

    # Late response updates the same row, records exact overrun, same budget day.
    late_input = expired_row["reserved_input_tokens"] + 50
    late_output = expired_row["reserved_output_tokens"] + 10
    late = guard.record_late_response(
        reservation.id,
        input_tokens=late_input,
        output_tokens=late_output,
        response_hash="r" * 64,
    )
    assert late.id == reservation.id
    assert late.status == "completed"
    assert late.late_response_received is True
    assert late.outcome_was_unknown is True
    assert late.outcome_unknown is False
    assert late.reconciliation_pending is False
    assert late.reconciled_at is not None
    assert late.actual_input_tokens == late_input
    assert late.actual_output_tokens == late_output
    assert late.reservation_overrun is True
    assert late.overrun_input_tokens == 50
    assert late.overrun_output_tokens == 10
    assert late.budget_day == "2026-01-01"
    assert len(repository.list_ai_llm_calls()) == 1
    usage_after_late = guard.usage(budget_day="2026-01-01")
    assert usage_after_late.input_tokens_used == late_input
    assert usage_after_late.output_tokens_used == late_output
    # Duplicate callback is idempotent except for audit duplicate counter.
    duplicate = guard.record_late_response(
        reservation.id,
        input_tokens=late_input + 999,
        output_tokens=late_output + 999,
    )
    assert duplicate.id == reservation.id
    assert duplicate.actual_input_tokens == late_input
    assert duplicate.actual_output_tokens == late_output
    assert duplicate.duplicate_late_response_count == 1
    assert len(repository.list_ai_llm_calls()) == 1
    assert guard.usage(budget_day="2026-01-01").input_tokens_used == late_input

    # A late response with usage below reservation never refunds the consumed budget.
    second = guard.reserve(request, provider="fake", model="m")
    clock.advance(seconds=120)
    guard.expire_due()
    no_refund = guard.record_late_response(second.id, input_tokens=1, output_tokens=1)
    assert no_refund.actual_input_tokens == second.reserved_input_tokens
    assert no_refund.actual_output_tokens == second.reserved_output_tokens
    assert no_refund.reservation_overrun is False


def test_budget_guard_uncertain_presend_retry_rollover_and_ledger_after_run_delete(
    repository, clock
):
    clock.set(AS_OF)
    config = _budget_config(daily_max_requests=10, run_max_requests=10)
    guard = BudgetGuard(repository, config, clock=clock)
    request = _request(max_output=10)
    run_id = repository.create_ai_run(
        run_key="delete-me",
        calculated_at=AS_OF,
        as_of=AS_OF,
        analysis_type="trend_explanation",
        target_type="trend",
        target_id="1",
        target_key="k",
        algorithm_version="v1",
        schema_version="v1",
        evidence_fingerprint="f" * 64,
    )
    # Timeout/network/5xx -> expired_consumed outcome unknown, budget consumed.
    uncertain_provider = FakeProvider(
        [{"error_kind": "uncertain", "error": "timeout", "http_status": 504}]
    )
    with pytest.raises(ProviderUncertainError):
        execute_with_budget(
            guard,
            uncertain_provider,
            request,
            ai_run_id=run_id,
            max_retries=0,
        )
    calls = repository.list_ai_llm_calls(ai_run_id=run_id)
    assert len(calls) == 1
    assert calls[0]["status"] == "expired_consumed"
    assert calls[0]["outcome_unknown"] is True
    assert calls[0]["reconciliation_pending"] is True
    assert calls[0]["outcome_was_unknown"] is True
    assert calls[0]["actual_input_tokens"] == calls[0]["reserved_input_tokens"]
    assert calls[0]["actual_output_tokens"] == calls[0]["reserved_output_tokens"]

    # Request attempts include pre-send errors: actual_requests=1, tokens/cost=0.
    presend_provider = FakeProvider(
        [{"error_kind": "pre_send", "error": "connection refused"}]
    )
    with pytest.raises(ProviderPreSendError):
        execute_with_budget(guard, presend_provider, request, max_retries=0)
    presend_call = repository.list_ai_llm_calls()[-1]
    assert presend_call["status"] == "failed"
    assert presend_call["actual_requests"] == 1
    assert presend_call["actual_input_tokens"] == 0
    assert presend_call["actual_output_tokens"] == 0
    assert presend_call["actual_cost"] is None
    assert presend_call["reserved_input_tokens"] == 0
    assert presend_call["reserved_output_tokens"] == 0

    # Malformed HTTP 200 response is invalid_response with conservative usage.
    malformed_provider = FakeProvider(["not json"])
    with pytest.raises(ProviderMalformedResponseError):
        execute_with_budget(guard, malformed_provider, request, max_retries=0)
    invalid_call = repository.list_ai_llm_calls()[-1]
    assert invalid_call["status"] == "invalid_response"
    assert invalid_call["actual_requests"] == 1
    assert invalid_call["actual_input_tokens"] == invalid_call["reserved_input_tokens"]
    assert invalid_call["usage_estimated"] is True

    # Retry creates separate ledger attempts; rate limit releases tokens but counts request.
    retry_provider = FakeProvider(
        [
            {"error_kind": "rate_limited", "error": "429", "http_status": 429},
            {"parsed": {"summary": "ok"}, "input_tokens": 100000, "output_tokens": 100000},
        ],
        max_retries=1,
    )
    response = execute_with_budget(guard, retry_provider, request)
    assert response.parsed == {"summary": "ok"}
    recent = repository.list_ai_llm_calls()
    rate_call = recent[-2]
    success_call = recent[-1]
    assert rate_call["status"] == "rate_limited"
    assert rate_call["actual_requests"] == 1
    assert rate_call["actual_input_tokens"] == 0
    assert success_call["status"] == "completed"
    assert success_call["actual_requests"] == 1

    # UTC day rollover uses a new budget day; late overrun stays on original day.
    clock.set(datetime(2026, 1, 5, 23, 59, 59, tzinfo=timezone.utc))
    day1_guard = BudgetGuard(
        repository, _budget_config(daily_max_requests=1, run_max_requests=1), clock=clock
    )
    day1_reservation = day1_guard.reserve(request, provider="fake", model="m")
    day1_before = day1_guard.usage(budget_day="2026-01-05")
    assert day1_before.requests_used == 1
    clock.set(datetime(2026, 1, 6, 0, 0, 1, tzinfo=timezone.utc))
    day2_reservation = day1_guard.reserve(request, provider="fake", model="m")
    assert day2_reservation.budget_day == "2026-01-06"
    assert day1_guard.usage(budget_day="2026-01-06").requests_used == 1
    # Expire day1 reservation and record late overrun; still charged to 2026-01-05.
    clock.set(datetime(2026, 1, 6, 0, 10, 0, tzinfo=timezone.utc))
    day1_guard.expire_reservation(day1_reservation.id)
    late = day1_guard.record_late_response(
        day1_reservation.id,
        input_tokens=day1_reservation.reserved_input_tokens + 25,
        output_tokens=day1_reservation.reserved_output_tokens,
    )
    assert late.budget_day == "2026-01-05"
    assert day1_guard.usage(budget_day="2026-01-05").input_tokens_used == (
        day1_reservation.reserved_input_tokens + 25
    )
    assert day1_guard.usage(budget_day="2026-01-06").input_tokens_used == (
        day2_reservation.reserved_input_tokens
    )

    # Ledger survives run deletion; run_id becomes NULL but accounting remains.
    with repository.db.session() as session:
        run = session.get(AIRun, run_id)
        assert run is not None
        session.delete(run)
    assert repository.get_ai_run(run_id) is None
    preserved = repository.get_ai_llm_call(calls[0]["id"])
    assert preserved is not None
    assert preserved["ai_run_id"] is None
    assert preserved["status"] == "expired_consumed"
    total_today = guard.usage(budget_day="2026-01-01").requests_used
    assert total_today >= 3


def test_budget_cost_pricing_overrun_and_cost_limit(repository, clock):
    clock.set(AS_OF)
    config = _budget_config(
        daily_max_requests=10,
        run_max_requests=10,
        daily_max_input_tokens=100000,
        run_max_input_tokens=100000,
        daily_max_output_tokens=100000,
        run_max_output_tokens=100000,
        max_output_tokens=100,
        price_input_per_million="1.0",
        price_output_per_million="2.0",
        cost_currency="USD",
        daily_max_cost="1.0",
        run_max_cost="0.5",
    )
    guard = BudgetGuard(repository, config, clock=clock)
    request = _request(max_output=100)
    reservation = guard.reserve(request, provider="fake", model="m")
    expected_reserved_cost = (
        Decimal(reservation.reserved_input_tokens)
        + Decimal(reservation.reserved_output_tokens) * 2
    ) / Decimal(1_000_000)
    assert reservation.reserved_cost == expected_reserved_cost.quantize(
        Decimal("0.000001")
    )
    completed = guard.complete(
        reservation.id,
        input_tokens=reservation.reserved_input_tokens + 1000,
        output_tokens=reservation.reserved_output_tokens + 500,
    )
    assert completed.reservation_overrun is True
    assert completed.overrun_input_tokens == 1000
    assert completed.overrun_output_tokens == 500
    assert completed.overrun_cost == Decimal("0.002000")
    usage = guard.usage()
    assert usage.cost_used == completed.actual_cost
    assert usage.cost_status == "known"
    assert usage.cost_currency == "USD"
    # Unknown-cost ledger entries block a cost-limited reservation instead of
    # being silently treated as zero-cost.
    repository.create_ai_llm_call(
        budget_day="2026-01-01",
        provider="local",
        model="legacy",
        request_hash="legacy" * 8,
        reserved_at=AS_OF,
        expires_at=AS_OF + timedelta(minutes=5),
        reserved_requests=1,
        reserved_input_tokens=10,
        reserved_output_tokens=10,
        reserved_cost=None,
    )
    with pytest.raises(BudgetLimitExceeded) as unknown_cost_error:
        guard.reserve(request, provider="fake", model="m")
    assert unknown_cost_error.value.reason == "daily_unknown_cost_entries"
