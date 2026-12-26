from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from discovery.ai.config import (
    AIConfig,
    AIConfigurationError,
    get_ai_config,
)


def _clear_ai_env(monkeypatch) -> None:
    for key in list(__import__("os").environ):
        if key.upper().startswith("AI_"):
            monkeypatch.delenv(key, raising=False)


def test_ai_config_defaults_are_safe_and_deterministic(monkeypatch):
    _clear_ai_env(monkeypatch)
    assert AIConfig.model_config.get("env_file") is None
    config = get_ai_config()
    assert config.enabled is False
    assert config.provider == "disabled"
    assert config.effective_provider == "disabled"
    assert config.effective_mode == "deterministic"
    assert config.is_deterministic is True
    assert config.analysis_language == "ru"
    assert config.concept_language == "ru"
    assert config.default_export_dir.as_posix() == "reports"
    assert config.budget_timezone == "UTC"
    assert config.daily_max_cost is None
    assert config.run_max_cost is None
    assert config.price_input_per_million is None
    assert config.price_output_per_million is None
    assert config.cost_currency is None
    assert config.daily_max_requests > 0
    assert config.daily_max_input_tokens > 0
    assert config.daily_max_output_tokens > 0
    assert config.run_max_requests <= config.daily_max_requests
    assert config.run_max_input_tokens <= config.daily_max_input_tokens
    assert config.run_max_output_tokens <= config.daily_max_output_tokens
    assert config.strict_token_bound is False
    assert config.provider_config.provider == "disabled"
    assert config.provider_config.requires_api_key is False


def test_ai_config_reads_provider_settings_from_environment_and_hides_secret(monkeypatch):
    _clear_ai_env(monkeypatch)
    secret = "sk-test-secret-value-never-logged"
    monkeypatch.setenv("AI_ENABLED", "true")
    monkeypatch.setenv("AI_PROVIDER", "openai_compatible")
    monkeypatch.setenv("AI_BASE_URL", "https://example.invalid/v1/")
    monkeypatch.setenv("AI_API_KEY", secret)
    monkeypatch.setenv("AI_MODEL", "test-model")
    monkeypatch.setenv("AI_ANALYSIS_LANGUAGE", "en")
    monkeypatch.setenv("AI_CONCEPT_LANGUAGE", "trend")
    monkeypatch.setenv("AI_DAILY_MAX_REQUESTS", "7")
    monkeypatch.setenv("AI_RUN_MAX_REQUESTS", "3")
    monkeypatch.setenv("AI_DAILY_MAX_INPUT_TOKENS", "1000")
    monkeypatch.setenv("AI_RUN_MAX_INPUT_TOKENS", "400")
    monkeypatch.setenv("AI_DAILY_MAX_OUTPUT_TOKENS", "500")
    monkeypatch.setenv("AI_RUN_MAX_OUTPUT_TOKENS", "200")
    monkeypatch.setenv("AI_MAX_OUTPUT_TOKENS", "200")
    monkeypatch.setenv("AI_PRICE_INPUT_PER_MILLION", "2.500000")
    monkeypatch.setenv("AI_PRICE_OUTPUT_PER_MILLION", "10.000000")
    monkeypatch.setenv("AI_COST_CURRENCY", "usd")
    monkeypatch.setenv("AI_DAILY_MAX_COST", "3.50")
    monkeypatch.setenv("AI_RUN_MAX_COST", "0.75")
    monkeypatch.setenv("AI_TOKEN_RESERVATION_MODE", "provider_tokenizer")

    config = get_ai_config()
    assert config.enabled is True
    assert config.effective_provider == "openai_compatible"
    assert config.effective_mode == "hybrid"
    assert config.is_deterministic is False
    assert config.base_url == "https://example.invalid/v1"
    assert config.model == "test-model"
    assert config.api_key is not None
    assert config.api_key.get_secret_value() == secret
    assert config.require_api_key() == secret
    assert config.analysis_language == "en"
    assert config.concept_language == "trend"
    assert config.daily_max_requests == 7
    assert config.run_max_requests == 3
    assert config.daily_max_input_tokens == 1000
    assert config.run_max_input_tokens == 400
    assert config.daily_max_output_tokens == 500
    assert config.run_max_output_tokens == 200
    assert config.price_input_per_million == Decimal("2.5")
    assert config.price_output_per_million == Decimal("10")
    assert config.cost_currency == "USD"
    assert config.daily_max_cost == Decimal("3.5")
    assert config.run_max_cost == Decimal("0.75")
    assert config.strict_token_bound is True

    provider_config = config.provider_config
    assert provider_config.provider == "openai_compatible"
    assert provider_config.model == "test-model"
    assert provider_config.base_url == "https://example.invalid/v1"
    assert provider_config.requires_api_key is True
    assert provider_config.require_api_key() == secret

    # Secrets must not appear in repr/str/dumped representations.
    assert secret not in repr(config)
    assert secret not in str(config)
    assert secret not in repr(provider_config)
    assert secret not in str(provider_config)
    dumped = config.model_dump()
    assert secret not in str(dumped)
    assert secret not in config.model_dump_json()
    semantic = config.semantic_parameters()
    assert "daily_max_cost" not in semantic
    assert "timeout_seconds" not in semantic
    assert "api_key" not in semantic
    assert secret not in str(semantic)


def test_ai_config_placeholder_and_missing_keys(monkeypatch):
    _clear_ai_env(monkeypatch)
    for placeholder in ("", "PASTE_YOUR_API_KEY_HERE", "PASTE_YOUR_AI_API_KEY_HERE", "change_me"):
        config = get_ai_config(api_key=placeholder)
        assert config.api_key is None

    # Disabled provider does not need a key/url/model.
    disabled = get_ai_config(enabled=False, provider="openai_compatible")
    assert disabled.effective_provider == "disabled"
    assert disabled.effective_mode == "deterministic"

    with pytest.raises(ValidationError):
        get_ai_config(
            enabled=True,
            provider="openai_compatible",
            base_url="https://example.invalid/v1",
            model="m",
        )
    with pytest.raises(ValidationError):
        get_ai_config(
            enabled=True,
            provider="openai_compatible",
            api_key="key",
            model="m",
        )
    with pytest.raises(ValidationError):
        get_ai_config(
            enabled=True,
            provider="openai_compatible",
            api_key="key",
            base_url="https://example.invalid/v1",
        )


def test_local_provider_requires_explicit_enable_but_no_key(monkeypatch):
    _clear_ai_env(monkeypatch)
    local = get_ai_config(
        enabled=True,
        provider="local",
        base_url="http://127.0.0.1:11434/v1",
        model="local-model",
    )
    assert local.effective_provider == "local"
    assert local.effective_mode == "hybrid"
    assert local.api_key is None
    assert local.provider_config.requires_api_key is False
    assert local.require_api_key() == ""

    disabled_local = get_ai_config(
        enabled=False,
        provider="local",
        base_url="http://127.0.0.1:11434/v1",
        model="local-model",
    )
    assert disabled_local.effective_provider == "disabled"
    assert disabled_local.effective_mode == "deterministic"


def test_ai_config_budget_and_money_validation(monkeypatch):
    _clear_ai_env(monkeypatch)
    # Money limits require explicit prices and currency; unknown prices are never invented.
    with pytest.raises(ValidationError):
        get_ai_config(daily_max_cost="1.00")
    with pytest.raises(ValidationError):
        get_ai_config(
            daily_max_cost="1.00",
            price_input_per_million="1",
            cost_currency="USD",
        )
    with pytest.raises(ValidationError):
        get_ai_config(
            price_input_per_million="1",
            price_output_per_million="2",
        )
    with pytest.raises(ValidationError):
        get_ai_config(
            price_input_per_million="1",
            price_output_per_million="2",
            cost_currency="US",
        )
    with pytest.raises(ValidationError):
        get_ai_config(run_max_requests=11, daily_max_requests=10)
    with pytest.raises(ValidationError):
        get_ai_config(run_max_input_tokens=101, daily_max_input_tokens=100)
    with pytest.raises(ValidationError):
        get_ai_config(run_max_output_tokens=101, daily_max_output_tokens=100)
    with pytest.raises(ValidationError):
        get_ai_config(
            daily_max_cost="1",
            run_max_cost="2",
            price_input_per_million="1",
            price_output_per_million="1",
            cost_currency="USD",
        )
    with pytest.raises(ValidationError):
        get_ai_config(daily_max_cost="-1")
    with pytest.raises(ValidationError):
        get_ai_config(price_input_per_million=1.5)
    with pytest.raises(ValidationError):
        get_ai_config(budget_timezone="Mars/Olympus")
    with pytest.raises(ValidationError):
        get_ai_config(provider="unknown-provider")
    with pytest.raises(ValidationError):
        get_ai_config(analysis_language="de")
    with pytest.raises(ValidationError):
        get_ai_config(
            enabled=True,
            provider="local",
            base_url="ftp://localhost",
            model="m",
        )

    priced = get_ai_config(
        price_input_per_million=Decimal("0.50"),
        price_output_per_million=Decimal("1.50"),
        cost_currency="eur",
    )
    assert priced.price_input_per_million == Decimal("0.5")
    assert priced.price_output_per_million == Decimal("1.5")
    assert priced.cost_currency == "EUR"
    assert priced.daily_max_cost is None


def test_provider_config_requires_key_error_when_constructed_directly():
    from pydantic import SecretStr

    from discovery.ai.config import AIProviderConfig

    provider = AIProviderConfig(
        provider="openai_compatible",
        base_url="https://example.invalid/v1",
        api_key=None,
        model="m",
        timeout_seconds=30.0,
        max_retries=2,
        max_output_tokens=100,
        temperature=0.0,
    )
    with pytest.raises(AIConfigurationError):
        provider.require_api_key()
    secured = AIProviderConfig(
        provider="openai_compatible",
        base_url="https://example.invalid/v1",
        api_key=SecretStr("super-secret-value-xyz"),
        model="m",
        timeout_seconds=30.0,
        max_retries=2,
        max_output_tokens=100,
        temperature=0.0,
    )
    assert secured.require_api_key() == "super-secret-value-xyz"
    assert "super-secret-value-xyz" not in repr(secured)
