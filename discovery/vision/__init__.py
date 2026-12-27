"""Stage 8.1 vision storage infrastructure (no AI models, no mass fetching)."""

from discovery.vision.thumbnails import (
    ALLOWED_THUMBNAIL_HOSTS,
    THUMBNAIL_STATUSES,
    FetchResult,
    ThumbnailFetcher,
    ThumbnailFileStore,
    ThumbnailStorageError,
    ThumbnailStore,
    ThumbnailURLValidationError,
    validate_thumbnail_url,
)

__all__ = [
    "ALLOWED_THUMBNAIL_HOSTS",
    "FetchResult",
    "THUMBNAIL_STATUSES",
    "ThumbnailFetcher",
    "ThumbnailFileStore",
    "ThumbnailStorageError",
    "ThumbnailStore",
    "ThumbnailURLValidationError",
    "validate_thumbnail_url",
]
