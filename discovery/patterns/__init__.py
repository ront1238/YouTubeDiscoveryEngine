"""Stage 8 pattern-intelligence data foundation (Stage 8.1 only)."""

from discovery.patterns.config import Stage8Config, get_stage8_config
from discovery.patterns.features import (
    FEATURE_SOURCE_KINDS,
    FeatureConflictError,
    FeatureStorageError,
    FeatureStore,
)
from discovery.patterns.jobs import (
    JOB_STATUSES,
    AnalysisJobError,
    AnalysisJobStore,
    JobLeaseError,
    JobStateError,
)

__all__ = [
    "AnalysisJobError",
    "AnalysisJobStore",
    "FEATURE_SOURCE_KINDS",
    "FeatureConflictError",
    "FeatureStorageError",
    "FeatureStore",
    "JOB_STATUSES",
    "JobLeaseError",
    "JobStateError",
    "Stage8Config",
    "get_stage8_config",
]
