from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT_ROOT / ".env"
API_KEY_PLACEHOLDER = "PASTE_YOUR_API_KEY_HERE"


class ConfigurationError(RuntimeError):
    """Raised when a command requires configuration that is not available."""


class Settings(BaseSettings):
    """Application settings loaded from environment variables and the project .env file."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    youtube_api_key: str | None = None
    max_search_queries: int = Field(default=12, ge=1, le=100)
    max_results_per_query: int = Field(default=25, ge=1, le=50)
    max_pages_per_query: int = Field(default=2, ge=1, le=50)
    lookback_days: int = Field(default=14, ge=1, le=3650)
    refresh_video_limit: int = Field(default=500, ge=1, le=100000)
    channel_refresh_limit: int = Field(default=500, ge=1, le=100000)
    database_path: Path = Path("data/discovery.db")
    snapshot_dedup_minutes: int = Field(default=15, ge=0)

    request_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    max_retries: int = Field(default=3, ge=0, le=10)
    retry_base_delay_seconds: float = Field(default=1.0, ge=0, le=60)
    retry_max_delay_seconds: float = Field(default=30.0, ge=0, le=300)

    search_daily_limit: int = Field(default=100, ge=0, le=100000)
    general_daily_limit: int = Field(default=10000, ge=0, le=10000000)
    short_max_seconds: int = Field(default=180, ge=1, le=14400)

    @field_validator("youtube_api_key", mode="before")
    @classmethod
    def _normalize_api_key(cls, value: object) -> str | None:
        if value is None:
            return None
        key = str(value).strip()
        if not key or key.upper() == API_KEY_PLACEHOLDER:
            return None
        return key

    @field_validator("database_path", mode="before")
    @classmethod
    def _normalize_database_path(cls, value: object) -> Path:
        if value is None or not str(value).strip():
            raise ValueError("DATABASE_PATH must not be empty")
        return Path(str(value).strip())

    @model_validator(mode="after")
    def _validate_retry_delays(self) -> Settings:
        if self.retry_max_delay_seconds < self.retry_base_delay_seconds:
            raise ValueError(
                "RETRY_MAX_DELAY_SECONDS must be greater than or equal to "
                "RETRY_BASE_DELAY_SECONDS"
            )
        return self

    @property
    def database_url(self) -> URL:
        """Return an absolute SQLite URL for the configured database file."""

        raw_path = str(self.database_path).strip()
        if raw_path == ":memory:":
            return URL.create("sqlite", database=":memory:")
        resolved = Path(raw_path).expanduser().resolve()
        return URL.create("sqlite", database=str(resolved))

    def require_youtube_api_key(self) -> str:
        if not self.youtube_api_key:
            raise ConfigurationError(
                "YouTube API key is missing. Copy .env.example to .env and set "
                "YOUTUBE_API_KEY, or define the YOUTUBE_API_KEY environment variable."
            )
        return self.youtube_api_key


def get_settings(**overrides: object) -> Settings:
    """Create settings; overrides are primarily useful for tests and embedding."""

    return Settings(**overrides)
