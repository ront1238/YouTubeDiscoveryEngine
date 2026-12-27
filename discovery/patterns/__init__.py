"""Stage 8 pattern-intelligence foundation (Stage 8.1–8.2)."""

from discovery.patterns.adapters import (
    DisabledVisionAdapter,
    VisionAdapter,
    VisionAdapterError,
    VisionAdapterUnavailable,
)
from discovery.patterns.budget import (
    BudgetConflictError,
    BudgetError,
    BudgetExceeded,
    BudgetGuard,
    BudgetReservationError,
    EVENT_TYPES,
    RESERVATION_STATUSES,
    RESOURCE_NAMES,
)
from discovery.patterns.config import Stage8Config, get_stage8_config
from discovery.patterns.extractors import (
    AssetIntegrityError,
    ExtractionOutcome,
    ExtractionVersions,
    FEATURE_IMAGE_COLOR_STATS,
    FEATURE_IMAGE_PERCEPTUAL_HASH,
    FEATURE_METADATA_TEXT_STATS,
    FeatureExtractionError,
    FeatureExtractionService,
)
from discovery.patterns.features import (
    FEATURE_SOURCE_KINDS,
    FeatureConflictError,
    FeatureStorageError,
    FeatureStore,
)
from discovery.patterns.handlers import (
    BUILTIN_JOB_TYPES,
    JOB_EXTRACT_METADATA_FEATURES,
    JOB_EXTRACT_THUMBNAIL_FEATURES,
    JOB_THUMBNAIL_FETCH,
    JobExecutionError,
    MetadataFeatureHandler,
    ThumbnailFeatureHandler,
    ThumbnailFetchHandler,
    build_default_handlers,
)
from discovery.patterns.jobs import (
    JOB_STATUSES,
    AnalysisJobError,
    AnalysisJobStore,
    JobLeaseError,
    JobStateError,
)
from discovery.patterns.pipeline import Stage8Scheduler
from discovery.patterns.worker import JobContext, ProcessResult, Stage8Worker

__all__ = [
    "AnalysisJobError",
    "AnalysisJobStore",
    "AssetIntegrityError",
    "BUILTIN_JOB_TYPES",
    "BudgetConflictError",
    "BudgetError",
    "BudgetExceeded",
    "BudgetGuard",
    "BudgetReservationError",
    "DisabledVisionAdapter",
    "EVENT_TYPES",
    "ExtractionOutcome",
    "ExtractionVersions",
    "FEATURE_IMAGE_COLOR_STATS",
    "FEATURE_IMAGE_PERCEPTUAL_HASH",
    "FEATURE_METADATA_TEXT_STATS",
    "FEATURE_SOURCE_KINDS",
    "FeatureConflictError",
    "FeatureExtractionError",
    "FeatureExtractionService",
    "FeatureStorageError",
    "FeatureStore",
    "JOB_EXTRACT_METADATA_FEATURES",
    "JOB_EXTRACT_THUMBNAIL_FEATURES",
    "JOB_STATUSES",
    "JOB_THUMBNAIL_FETCH",
    "JobContext",
    "JobExecutionError",
    "JobLeaseError",
    "JobStateError",
    "MetadataFeatureHandler",
    "ProcessResult",
    "RESERVATION_STATUSES",
    "RESOURCE_NAMES",
    "Stage8Config",
    "Stage8Scheduler",
    "Stage8Worker",
    "ThumbnailFeatureHandler",
    "ThumbnailFetchHandler",
    "VisionAdapter",
    "VisionAdapterError",
    "VisionAdapterUnavailable",
    "build_default_handlers",
    "get_stage8_config",
]
