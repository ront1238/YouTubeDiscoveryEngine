from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AI_PROVIDER_MODES = ("disabled", "openai_compatible", "local")
AI_LANGUAGE_MODES = ("ru", "en", "trend")
AI_CONCEPT_LANGUAGE_MODES = ("ru", "en", "trend", "same_as_analysis")
AI_TOKEN_RESERVATION_MODES = ("provider_tokenizer", "byte_upper_bound")
AI_PLACEHOLDER_KEYS = frozenset(
    {
        "",
        "PASTE_YOUR_API_KEY_HERE",
        "PASTE_YOUR_AI_API_KEY_HERE",
        "CHANGE_ME",
    }
)


class AIConfigurationError(RuntimeError):
    """Raised when an explicitly requested AI mode lacks required configuration."""


MONEY_LIMIT = Decimal("1000000000000")


def _optional_decimal_money(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        value = stripped
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("money values must be Decimal/int/string, not bool or float")
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("invalid decimal money value") from exc
    if not parsed.is_finite() or parsed < 0:
        raise ValueError("money value must be a finite non-negative Decimal")
    if parsed >= MONEY_LIMIT:
        raise ValueError("money value must fit Numeric(18,6): at most 12 integer digits")
    exponent = parsed.normalize().as_tuple().exponent
    if isinstance(exponent, int) and exponent < -6:
        raise ValueError("money value must have at most 6 decimal places")
    return Decimal("0") if parsed == 0 else parsed


@dataclass(frozen=True, slots=True)
class AIProviderConfig:
    """Provider-specific settings extracted from AIConfig without YouTube settings."""

    provider: Literal["disabled", "openai_compatible", "local"]
    base_url: str | None
    api_key: SecretStr | None
    model: str | None
    timeout_seconds: float
    max_retries: int
    max_output_tokens: int
    temperature: float

    @property
    def requires_api_key(self) -> bool:
        return self.provider == "openai_compatible"

    def require_api_key(self) -> str:
        if not self.requires_api_key:
            return ""
        if self.api_key is None:
            raise AIConfigurationError(
                "AI_API_KEY is required for provider 'openai_compatible'. "
                "Set it in environment variables; secrets are never stored in the repository."
            )
        return self.api_key.get_secret_value()


class AIConfig(BaseSettings):
    """Independent AI Analyst configuration.

    Secrets are read only from process environment variables (no .env file is
    loaded here) and are represented as ``SecretStr`` so they never appear in
    logs/repr. AI is disabled by default and deterministic mode is the default.
    """

    model_config = SettingsConfigDict(
        env_prefix="AI_",
        extra="ignore",
        case_sensitive=False,
    )

    enabled: bool = False
    provider: Literal["disabled", "openai_compatible", "local"] = "disabled"
    base_url: str | None = None
    api_key: SecretStr | None = None
    model: str | None = None

    timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    max_retries: int = Field(default=2, ge=0, le=10)
    max_output_tokens: int = Field(default=1024, ge=1, le=200_000)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)

    analysis_language: Literal["ru", "en", "trend"] = "ru"
    concept_language: Literal["ru", "en", "trend", "same_as_analysis"] = "ru"
    default_export_dir: Path = Path("reports")

    token_reservation_mode: Literal["provider_tokenizer", "byte_upper_bound"] = (
        "byte_upper_bound"
    )
    input_overhead_tokens: int = Field(default=128, ge=0, le=100_000)

    # Safe configurable budget limits. The guard itself is implemented later.
    daily_max_requests: int = Field(default=50, ge=1, le=100_000)
    daily_max_input_tokens: int = Field(default=200_000, ge=1, le=100_000_000)
    daily_max_output_tokens: int = Field(default=100_000, ge=1, le=100_000_000)
    run_max_requests: int = Field(default=10, ge=1, le=10_000)
    run_max_input_tokens: int = Field(default=50_000, ge=1, le=50_000_000)
    run_max_output_tokens: int = Field(default=25_000, ge=1, le=50_000_000)

    daily_max_cost: Decimal | None = None
    run_max_cost: Decimal | None = None
    price_input_per_million: Decimal | None = None
    price_output_per_million: Decimal | None = None
    cost_currency: str | None = None
    budget_timezone: str = "UTC"

    originality_similarity_threshold: float = Field(default=0.30, ge=0.0, le=1.0)
    originality_min_corpus: int = Field(default=5, ge=1, le=100_000)

    @field_validator("api_key", mode="before")
    @classmethod
    def _normalize_api_key(cls, value: object) -> SecretStr | None:
        if value is None:
            return None
        if isinstance(value, SecretStr):
            raw = value.get_secret_value()
        else:
            raw = str(value)
        cleaned = raw.strip()
        if not cleaned or cleaned.upper() in AI_PLACEHOLDER_KEYS:
            return None
        return SecretStr(cleaned)

    @field_validator("base_url", "model", mode="before")
    @classmethod
    def _clean_optional_string(cls, value: object) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError("AI_BASE_URL must be a valid http:// or https:// URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("AI_BASE_URL must not contain embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("AI_BASE_URL must not contain query or fragment")
        return value.rstrip("/")

    @field_validator("cost_currency", mode="before")
    @classmethod
    def _normalize_currency(cls, value: object) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip().upper()
        if not cleaned:
            return None
        if len(cleaned) != 3 or not cleaned.isalpha():
            raise ValueError("AI_COST_CURRENCY must be a 3-letter currency code")
        return cleaned

    @field_validator(
        "daily_max_cost",
        "run_max_cost",
        "price_input_per_million",
        "price_output_per_million",
        mode="before",
    )
    @classmethod
    def _validate_money(cls, value: object) -> Decimal | None:
        return _optional_decimal_money(value)

    @field_validator("budget_timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        cleaned = str(value).strip() or "UTC"
        try:
            ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("AI_BUDGET_TIMEZONE must be a valid IANA timezone") from exc
        return cleaned

    @model_validator(mode="after")
    def _validate_consistency(self) -> AIConfig:
        if self.run_max_requests > self.daily_max_requests:
            raise ValueError("AI_RUN_MAX_REQUESTS must not exceed AI_DAILY_MAX_REQUESTS")
        if self.run_max_input_tokens > self.daily_max_input_tokens:
            raise ValueError(
                "AI_RUN_MAX_INPUT_TOKENS must not exceed AI_DAILY_MAX_INPUT_TOKENS"
            )
        if self.run_max_output_tokens > self.daily_max_output_tokens:
            raise ValueError(
                "AI_RUN_MAX_OUTPUT_TOKENS must not exceed AI_DAILY_MAX_OUTPUT_TOKENS"
            )
        if self.max_output_tokens > self.run_max_output_tokens:
            raise ValueError(
                "AI_MAX_OUTPUT_TOKENS must not exceed AI_RUN_MAX_OUTPUT_TOKENS"
            )

        prices = (self.price_input_per_million, self.price_output_per_million)
        prices_configured = all(value is not None for value in prices)
        prices_partial = any(value is not None for value in prices) and not prices_configured
        if prices_partial:
            raise ValueError(
                "both AI_PRICE_INPUT_PER_MILLION and AI_PRICE_OUTPUT_PER_MILLION "
                "must be configured together"
            )
        if prices_configured and self.cost_currency is None:
            raise ValueError("AI_COST_CURRENCY is required when prices are configured")

        cost_limit_configured = (
            self.daily_max_cost is not None or self.run_max_cost is not None
        )
        if cost_limit_configured and not prices_configured:
            raise ValueError(
                "AI_DAILY_MAX_COST/AI_RUN_MAX_COST require both token prices and currency; "
                "unknown prices are never invented"
            )
        if (
            self.daily_max_cost is not None
            and self.run_max_cost is not None
            and self.run_max_cost > self.daily_max_cost
        ):
            raise ValueError("AI_RUN_MAX_COST must not exceed AI_DAILY_MAX_COST")

        effective_provider = self.provider if self.enabled else "disabled"
        if effective_provider in {"openai_compatible", "local"}:
            if self.model is None:
                raise ValueError(f"AI_MODEL is required when provider={effective_provider}")
            if self.base_url is None:
                raise ValueError(f"AI_BASE_URL is required when provider={effective_provider}")
            if effective_provider == "openai_compatible" and self.api_key is None:
                raise ValueError("AI_API_KEY is required when provider=openai_compatible")
        return self

    @property
    def effective_provider(self) -> Literal["disabled", "openai_compatible", "local"]:
        if not self.enabled:
            return "disabled"
        return self.provider

    @property
    def effective_mode(self) -> Literal["deterministic", "hybrid"]:
        if self.effective_provider == "disabled":
            return "deterministic"
        return "hybrid"

    @property
    def is_deterministic(self) -> bool:
        return self.effective_mode == "deterministic"

    @property
    def strict_token_bound(self) -> bool:
        return self.token_reservation_mode == "provider_tokenizer"

    @property
    def provider_config(self) -> AIProviderConfig:
        return AIProviderConfig(
            provider=self.effective_provider,
            base_url=self.base_url,
            api_key=self.api_key,
            model=self.model,
            timeout_seconds=self.timeout_seconds,
            max_retries=self.max_retries,
            max_output_tokens=self.max_output_tokens,
            temperature=self.temperature,
        )

    def require_api_key(self) -> str:
        return self.provider_config.require_api_key()

    def semantic_parameters(self) -> dict[str, object]:
        """Parameters that affect analytical results and therefore run/cache keys.

        Operational limits (timeouts, budgets, prices) are intentionally excluded.
        """

        return {
            "analysis_language": self.analysis_language,
            "concept_language": self.concept_language,
            "max_output_tokens": self.max_output_tokens,
            "temperature": self.temperature,
            "token_reservation_mode": self.token_reservation_mode,
            "input_overhead_tokens": self.input_overhead_tokens,
            "originality_similarity_threshold": self.originality_similarity_threshold,
            "originality_min_corpus": self.originality_min_corpus,
        }


def get_ai_config(**overrides: object) -> AIConfig:
    """Create AI configuration from environment variables and explicit overrides."""

    return AIConfig(**overrides)
