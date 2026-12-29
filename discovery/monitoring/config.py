from __future__ import annotations

import re
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from discovery.config import ENV_FILE
from discovery.opportunities.config import OPPORTUNITY_CATEGORIES
from discovery.trends.config import TREND_STATUSES

TELEGRAM_TOKEN_PLACEHOLDERS = frozenset(
    {
        "",
        "PASTE_YOUR_TELEGRAM_BOT_TOKEN_HERE",
        "PASTE_YOUR_BOT_TOKEN_HERE",
        "CHANGE_ME",
    }
)
TELEGRAM_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")


class MonitoringConfigurationError(RuntimeError):
    """Raised when the monitor command lacks required Telegram configuration."""


def normalize_telegram_proxy_url(value: object) -> str | None:
    """Validate and normalize TELEGRAM_PROXY_URL without echoing secrets.

    Empty values disable the proxy (direct connection). Supported schemes are
    HTTP/HTTPS and SOCKS5/SOCKS5h; credentials may be embedded in the URL.
    Validation errors intentionally never include the original URL.
    """

    if value is None:
        return None
    raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
    raw = raw.strip()
    if not raw:
        return None
    if any(character.isspace() for character in raw):
        raise ValueError(
            "TELEGRAM_PROXY_URL is invalid: proxy URL must not contain whitespace"
        )
    prefix, separator, rest = raw.partition("://")
    if not separator or not prefix or not rest:
        raise ValueError(
            "TELEGRAM_PROXY_URL is invalid: expected a full URL such as "
            "http://127.0.0.1:8080 or socks5://127.0.0.1:1080"
        )
    scheme = prefix.lower()
    if scheme not in TELEGRAM_PROXY_SCHEMES:
        raise ValueError(
            "TELEGRAM_PROXY_URL uses an unsupported scheme; supported schemes are "
            "http://, https://, socks5:// and socks5h://"
        )
    normalized = f"{scheme}://{rest}"
    try:
        parsed = urlsplit(normalized)
        port = parsed.port
    except ValueError:
        raise ValueError("TELEGRAM_PROXY_URL is invalid: invalid proxy port") from None
    if parsed.username == "" or parsed.password == "":
        raise ValueError(
            "TELEGRAM_PROXY_URL is invalid: proxy username/password must not be empty"
        )
    if not parsed.hostname:
        raise ValueError("TELEGRAM_PROXY_URL is invalid: proxy host is missing")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("TELEGRAM_PROXY_URL is invalid: proxy port is out of range")
    if parsed.query or parsed.fragment:
        raise ValueError(
            "TELEGRAM_PROXY_URL is invalid: query and fragment are not supported"
        )
    if parsed.path not in {"", "/"}:
        raise ValueError(
            "TELEGRAM_PROXY_URL is invalid: proxy URL must not contain a path"
        )
    return normalized


def _split_csv(value: object, *, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ()
        return tuple(part.strip() for part in re.split(r"[\s,;]+", text) if part.strip())
    if isinstance(value, (list, tuple, set, frozenset)):
        result: list[str] = []
        for item in value:
            text = str(item).strip()
            if text:
                result.append(text)
        return tuple(result)
    if isinstance(value, int) and not isinstance(value, bool):
        return (str(value),)
    raise ValueError(f"{field_name} must be a comma-separated string or list")


class MonitoringSettings(BaseSettings):
    """Local continuous monitoring and Telegram settings.

    Loaded from process environment and the project .env file. Bot token is a
    SecretStr and is never printed or stored in monitoring state snapshots.
    """

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        enable_decoding=False,
        hide_input_in_errors=True,
    )

    telegram_bot_token: SecretStr | None = None
    telegram_proxy_url: SecretStr | None = None
    telegram_allowed_chat_ids: tuple[int, ...] = ()
    telegram_poll_timeout_seconds: int = Field(default=25, ge=0, le=60)
    telegram_request_timeout_seconds: float = Field(default=20.0, gt=0, le=120)

    monitor_interval_minutes: int = Field(default=30, ge=1, le=1440)
    monitor_enabled_by_default: bool = False
    monitor_max_alerts_per_cycle: int = Field(default=10, ge=1, le=100)
    monitor_message_max_chars: int = Field(default=3900, ge=500, le=4096)

    alert_viral_enabled: bool = True
    alert_viral_min_confidence: float = Field(default=0.60, ge=0.0, le=1.0)
    alert_viral_min_velocity_per_hour: float = Field(default=100.0, ge=0.0)
    alert_viral_max_age_days: float = Field(default=14.0, gt=0.0, le=365.0)
    alert_viral_small_channel_max_subscribers: int = Field(
        default=50_000, ge=0
    )

    alert_trend_enabled: bool = True
    alert_trend_statuses: tuple[str, ...] = ("emerging", "growing")
    alert_trend_min_score: float = Field(default=55.0, ge=0.0, le=100.0)
    alert_trend_min_confidence: float = Field(default=0.50, ge=0.0, le=1.0)

    alert_opportunity_enabled: bool = True
    alert_opportunity_categories: tuple[str, ...] = ("high", "exceptional")
    alert_opportunity_min_score: float = Field(default=65.0, ge=0.0, le=100.0)
    alert_opportunity_min_confidence: float = Field(default=0.55, ge=0.0, le=1.0)

    alert_examples_limit: int = Field(default=3, ge=1, le=5)
    alert_repeat_cooldown_minutes: int = Field(default=360, ge=0, le=525600)
    alert_repeat_min_views_growth_pct: float = Field(default=50.0, ge=0.0)
    alert_repeat_min_velocity_change_pct: float = Field(default=50.0, ge=0.0)
    alert_trend_repeat_score_delta: float = Field(default=10.0, ge=0.0)
    alert_opportunity_repeat_score_delta: float = Field(default=10.0, ge=0.0)
    alert_retry_base_seconds: float = Field(default=60.0, ge=0.0, le=3600.0)
    alert_retry_max_seconds: float = Field(default=3600.0, ge=0.0, le=86400.0)

    @field_validator("telegram_bot_token", mode="before")
    @classmethod
    def _normalize_token(cls, value: object) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        raw = raw.strip()
        if not raw or raw.upper() in TELEGRAM_TOKEN_PLACEHOLDERS:
            return None
        return SecretStr(raw)

    @field_validator("telegram_proxy_url", mode="before")
    @classmethod
    def _normalize_proxy(cls, value: object) -> SecretStr | None:
        normalized = normalize_telegram_proxy_url(value)
        return SecretStr(normalized) if normalized is not None else None

    @field_validator("telegram_allowed_chat_ids", mode="before")
    @classmethod
    def _parse_allowed_chat_ids(cls, value: object) -> tuple[int, ...]:
        parts = _split_csv(value, field_name="TELEGRAM_ALLOWED_CHAT_IDS")
        parsed: list[int] = []
        for part in parts:
            try:
                chat_id = int(part)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "TELEGRAM_ALLOWED_CHAT_IDS must contain integer Telegram chat IDs"
                ) from exc
            if chat_id == 0:
                raise ValueError("Telegram chat ID must not be zero")
            if chat_id not in parsed:
                parsed.append(chat_id)
        return tuple(parsed)

    @field_validator("alert_trend_statuses", mode="before")
    @classmethod
    def _parse_trend_statuses(cls, value: object) -> tuple[str, ...]:
        parts = tuple(
            item.lower() for item in _split_csv(value, field_name="ALERT_TREND_STATUSES")
        )
        if not parts:
            raise ValueError("ALERT_TREND_STATUSES must not be empty")
        unknown = sorted(set(parts) - set(TREND_STATUSES))
        if unknown:
            raise ValueError(
                "ALERT_TREND_STATUSES contains unknown statuses: " + ", ".join(unknown)
            )
        return tuple(dict.fromkeys(parts))

    @field_validator("alert_opportunity_categories", mode="before")
    @classmethod
    def _parse_opportunity_categories(cls, value: object) -> tuple[str, ...]:
        parts = tuple(
            item.lower()
            for item in _split_csv(value, field_name="ALERT_OPPORTUNITY_CATEGORIES")
        )
        if not parts:
            raise ValueError("ALERT_OPPORTUNITY_CATEGORIES must not be empty")
        unknown = sorted(set(parts) - set(OPPORTUNITY_CATEGORIES))
        if unknown:
            raise ValueError(
                "ALERT_OPPORTUNITY_CATEGORIES contains unknown categories: "
                + ", ".join(unknown)
            )
        return tuple(dict.fromkeys(parts))

    @model_validator(mode="after")
    def _validate_retry_delays(self) -> MonitoringSettings:
        if self.alert_retry_max_seconds < self.alert_retry_base_seconds:
            raise ValueError(
                "ALERT_RETRY_MAX_SECONDS must be greater than or equal to "
                "ALERT_RETRY_BASE_SECONDS"
            )
        return self

    def require_telegram_token(self) -> str:
        if self.telegram_bot_token is None:
            raise MonitoringConfigurationError(
                "TELEGRAM_BOT_TOKEN is missing. Create a bot via @BotFather and set "
                "TELEGRAM_BOT_TOKEN in .env or the process environment."
            )
        token = self.telegram_bot_token.get_secret_value().strip()
        if not token:
            raise MonitoringConfigurationError("TELEGRAM_BOT_TOKEN is empty")
        return token

    def require_allowed_chat_ids(self) -> tuple[int, ...]:
        if not self.telegram_allowed_chat_ids:
            raise MonitoringConfigurationError(
                "TELEGRAM_ALLOWED_CHAT_IDS is empty. Set at least one integer chat ID; "
                "public users must never be allowed to control monitoring."
            )
        return self.telegram_allowed_chat_ids

    @property
    def telegram_proxy_configured(self) -> bool:
        return self.telegram_proxy_url is not None

    def get_telegram_proxy_url(self) -> str | None:
        """Return the secret proxy URL for Telegram transport only."""
        if self.telegram_proxy_url is None:
            return None
        return self.telegram_proxy_url.get_secret_value()

    def public_settings(self) -> dict[str, object]:
        """Return a non-secret settings snapshot suitable for state/CLI logs."""

        return {
            "telegram_token_configured": self.telegram_bot_token is not None,
            "telegram_allowed_chat_ids": list(self.telegram_allowed_chat_ids),
            "telegram_poll_timeout_seconds": self.telegram_poll_timeout_seconds,
            "telegram_request_timeout_seconds": self.telegram_request_timeout_seconds,
            "monitor_interval_minutes": self.monitor_interval_minutes,
            "monitor_enabled_by_default": self.monitor_enabled_by_default,
            "monitor_max_alerts_per_cycle": self.monitor_max_alerts_per_cycle,
            "monitor_message_max_chars": self.monitor_message_max_chars,
            "alert_viral_enabled": self.alert_viral_enabled,
            "alert_viral_min_confidence": self.alert_viral_min_confidence,
            "alert_viral_min_velocity_per_hour": self.alert_viral_min_velocity_per_hour,
            "alert_viral_max_age_days": self.alert_viral_max_age_days,
            "alert_viral_small_channel_max_subscribers": (
                self.alert_viral_small_channel_max_subscribers
            ),
            "alert_trend_enabled": self.alert_trend_enabled,
            "alert_trend_statuses": list(self.alert_trend_statuses),
            "alert_trend_min_score": self.alert_trend_min_score,
            "alert_trend_min_confidence": self.alert_trend_min_confidence,
            "alert_opportunity_enabled": self.alert_opportunity_enabled,
            "alert_opportunity_categories": list(self.alert_opportunity_categories),
            "alert_opportunity_min_score": self.alert_opportunity_min_score,
            "alert_opportunity_min_confidence": self.alert_opportunity_min_confidence,
            "alert_examples_limit": self.alert_examples_limit,
            "alert_repeat_cooldown_minutes": self.alert_repeat_cooldown_minutes,
            "alert_repeat_min_views_growth_pct": self.alert_repeat_min_views_growth_pct,
            "alert_repeat_min_velocity_change_pct": self.alert_repeat_min_velocity_change_pct,
            "alert_trend_repeat_score_delta": self.alert_trend_repeat_score_delta,
            "alert_opportunity_repeat_score_delta": self.alert_opportunity_repeat_score_delta,
            "alert_retry_base_seconds": self.alert_retry_base_seconds,
            "alert_retry_max_seconds": self.alert_retry_max_seconds,
        }


def get_monitoring_config(**overrides: object) -> MonitoringSettings:
    return MonitoringSettings(**overrides)
