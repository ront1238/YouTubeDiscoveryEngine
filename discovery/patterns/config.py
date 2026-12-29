from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from discovery.config import ENV_FILE, PROJECT_ROOT


class Stage8Config(BaseSettings):
    """Stage 8.1 configuration (non-secret storage and queue limits).

    All values can be overridden through ``S8_*`` environment variables or
    explicit constructor arguments. Defaults are safe for local use: thumbnail
    files stay under the ignored ``data/`` directory, are size-limited and are
    never fetched by this stage automatically.
    """

    model_config = SettingsConfigDict(
        env_prefix="S8_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    thumbnail_storage_dir: Path = Path("data/thumbnails")
    thumbnail_max_bytes: int = Field(
        default=2 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024
    )
    thumbnail_max_width: int = Field(default=4096, ge=16, le=8192)
    thumbnail_max_height: int = Field(default=4096, ge=16, le=8192)
    thumbnail_max_pixels: int = Field(default=4_000_000, ge=256, le=16_000_000)
    thumbnail_timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    thumbnail_max_redirects: int = Field(default=3, ge=0, le=5)

    job_lease_seconds: int = Field(default=300, ge=1, le=86_400)
    job_max_attempts: int = Field(default=3, ge=1, le=100)
    job_retry_base_seconds: float = Field(default=60.0, ge=0.0, le=86_400.0)
    job_retry_max_seconds: float = Field(default=3600.0, ge=0.0, le=604_800.0)

    # Stage 8.2 worker: disabled for automatic/production startup by default;
    # the CLI worker command requires S8_WORKER_ENABLED=true explicitly.
    auto_enqueue_enabled: bool = True
    worker_enabled: bool = False
    worker_poll_interval_seconds: float = Field(default=1.0, ge=0.05, le=300.0)
    worker_max_concurrency: int = Field(default=1, ge=1, le=16)
    worker_heartbeat_seconds: float | None = Field(
        default=None, gt=0.0, le=3600.0
    )

    # Stage 8.2 persistent Budget Guard (daily UTC limits, integer units).
    # Defaults allow only local thumbnail/metadata processing: paid AI/vision
    # calls and paid cost are zero and therefore denied until explicitly raised.
    budget_max_tasks_per_day: int = Field(default=1000, ge=0, le=10_000_000)
    budget_max_image_fetches_per_day: int = Field(default=500, ge=0, le=10_000_000)
    budget_max_image_decodes_per_day: int = Field(default=1000, ge=0, le=10_000_000)
    budget_max_vision_calls_per_day: int = Field(default=0, ge=0, le=10_000_000)
    budget_max_paid_cost_micros_per_day: int = Field(
        default=0, ge=0, le=10**15
    )
    budget_reservation_ttl_seconds: int = Field(default=600, ge=1, le=86_400)
    # Heavy/GPU/external-vision adapters are not implemented in Stage 8.2 and
    # stay disabled; deterministic local extractors are the safe fallback.
    vision_adapter_enabled: bool = False

    # Stage 8.3 pattern detection performance/statistics limits.
    pattern_max_videos: int = Field(default=1000, ge=1, le=100_000)
    pattern_max_analysis_seconds: float = Field(default=30.0, gt=0.0, le=600.0)
    pattern_bootstrap_iterations: int = Field(default=300, ge=20, le=5000)
    pattern_random_seed: int = Field(default=42, ge=0, le=2_147_483_647)
    pattern_min_group_videos: int = Field(default=4, ge=1, le=5000)
    pattern_min_group_channels: int = Field(default=3, ge=1, le=5000)
    pattern_min_niche_count: int = Field(default=2, ge=1, le=100)
    pattern_success_min_views_per_day: float = Field(default=1000.0, gt=0.0)

    @field_validator("thumbnail_storage_dir", mode="before")
    @classmethod
    def _normalize_storage_dir(cls, value: object) -> Path:
        if value is None or not str(value).strip():
            raise ValueError("S8_THUMBNAIL_STORAGE_DIR must not be empty")
        return Path(str(value).strip())

    @model_validator(mode="after")
    def _validate_consistency(self) -> Stage8Config:
        if self.job_retry_max_seconds < self.job_retry_base_seconds:
            raise ValueError(
                "S8_JOB_RETRY_MAX_SECONDS must be greater than or equal to "
                "S8_JOB_RETRY_BASE_SECONDS"
            )
        if self.thumbnail_max_pixels > self.thumbnail_max_width * self.thumbnail_max_height:
            raise ValueError(
                "S8_THUMBNAIL_MAX_PIXELS must not exceed max width * max height"
            )
        self._validate_storage_location()
        return self

    def _validate_storage_location(self) -> None:
        """Reject custom storage directories inside the repository but outside ignored data.

        Default ``data/thumbnails`` (and ``media/...``) are already ignored by
        Git. An arbitrary in-repository directory such as ``thumbnails/`` could
        otherwise be staged by ``git add -A``. Paths outside the project (for
        example another local disk directory) remain allowed. Committed test
        fixture images elsewhere in the repository are unaffected.
        """

        project_root = PROJECT_ROOT.resolve()
        resolved = self.thumbnail_storage_dir.expanduser().resolve()
        try:
            resolved.relative_to(project_root)
        except ValueError:
            return  # outside the repository: no Git leakage risk
        allowed_roots = (
            (project_root / "data").resolve(),
            (project_root / "media").resolve(),
        )
        if not any(
            resolved == allowed or allowed in resolved.parents
            for allowed in allowed_roots
        ):
            raise ValueError(
                "S8_THUMBNAIL_STORAGE_DIR inside the repository must be under "
                "the ignored data/ or media/ directory (default: data/thumbnails)"
            )


def get_stage8_config(**overrides: object) -> Stage8Config:
    return Stage8Config(**overrides)


__all__ = ["Stage8Config", "get_stage8_config"]
