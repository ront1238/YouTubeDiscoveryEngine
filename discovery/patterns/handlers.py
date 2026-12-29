"""Built-in Stage 8.2/8.3 job handlers and job-type constants.

Handlers are deliberately thin, idempotent orchestration around the Stage 8.1
stores. No paid or external vision/AI request is made. Thumbnail fetching uses
the bounded allowlisted ThumbnailStore; feature extraction uses deterministic
local extractors; pattern analysis uses the deterministic local
PatternAnalysisEngine.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import select

from discovery.database.models import (
    ChannelImageObservation,
    Video,
    VideoMetadataSnapshot,
    VideoThumbnailObservation,
)
from discovery.patterns.analysis import PatternAnalysisEngine
from discovery.patterns.channel_visuals import (
    CHANNEL_IMAGE_KINDS,
    ChannelImageFetcher,
    ChannelImageStore,
    ChannelVisualFeatureExtractor,
)
from discovery.patterns.config import Stage8Config
from discovery.patterns.dataset import PatternAnalysisConfig
from discovery.patterns.extractors import (
    AssetIntegrityError,
    ExtractionVersions,
    FeatureExtractionError,
    FeatureExtractionService,
)
from discovery.patterns.features import FeatureConflictError, FeatureStorageError
from discovery.patterns.jobs import AnalysisJobStore
from discovery.timeutils import parse_utc, to_utc, utc_now
from discovery.vision.thumbnails import (
    AVAILABLE,
    BLOCKED_URL,
    HTTP_ERROR,
    INVALID_IMAGE,
    MISSING,
    NETWORK_ERROR,
    NOT_MODIFIED,
    THUMBNAIL_STATUSES,
    TOO_LARGE,
    UNSUPPORTED_MIME,
    URL_OBSERVED,
    ThumbnailFetcher,
    ThumbnailStorageError,
    ThumbnailStore,
    ThumbnailURLValidationError,
)

JOB_THUMBNAIL_FETCH = "thumbnail_fetch"
JOB_EXTRACT_THUMBNAIL_FEATURES = "extract_thumbnail_features"
JOB_EXTRACT_METADATA_FEATURES = "extract_metadata_features"
JOB_PATTERN_ANALYSIS = "pattern_analysis"
JOB_CHANNEL_IMAGE_FETCH = "channel_image_fetch"
JOB_EXTRACT_CHANNEL_VISUAL_FEATURES = "extract_channel_visual_features"
BUILTIN_JOB_TYPES = (
    JOB_THUMBNAIL_FETCH,
    JOB_EXTRACT_THUMBNAIL_FEATURES,
    JOB_EXTRACT_METADATA_FEATURES,
    JOB_PATTERN_ANALYSIS,
    JOB_CHANNEL_IMAGE_FETCH,
    JOB_EXTRACT_CHANNEL_VISUAL_FEATURES,
)
_RETRYABLE_OBSERVATION_STATUSES = frozenset({MISSING, NETWORK_ERROR, HTTP_ERROR})
_VARIANT_RE = re.compile(r"^[a-z0-9_]{1,32}$")


class JobExecutionError(RuntimeError):
    """Expected classified job failure with explicit retry semantics."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        code: str = "job_failed",
    ) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)
        self.code = code


def _payload(job: Mapping[str, object]) -> dict[str, object]:
    raw = job.get("payload")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise JobExecutionError(
            "job payload must be a JSON object",
            retryable=False,
            code="invalid_payload",
        )
    return dict(raw)


def _required_video_id(payload: Mapping[str, object]) -> str:
    video_id = payload.get("video_id")
    if not isinstance(video_id, str) or not video_id.strip():
        raise JobExecutionError(
            "job payload requires a non-empty video_id",
            retryable=False,
            code="invalid_payload",
        )
    return video_id.strip()


def _optional_timestamp(payload: Mapping[str, object], name: str) -> datetime | None:
    value = payload.get(name)
    if value is None:
        return None
    if isinstance(value, datetime):
        return to_utc(value)
    if isinstance(value, str):
        parsed = parse_utc(value)
        if parsed is None:
            raise JobExecutionError(
                f"{name} must be an ISO-8601 timestamp",
                retryable=False,
                code="invalid_payload",
            )
        return parsed
    raise JobExecutionError(
        f"{name} must be an ISO-8601 string or null",
        retryable=False,
        code="invalid_payload",
    )


def _optional_positive_int(payload: Mapping[str, object], name: str) -> int | None:
    value = payload.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise JobExecutionError(
            f"{name} must be a positive integer or null",
            retryable=False,
            code="invalid_payload",
        )
    return value


def _make_job_store(db, config: Stage8Config, clock: Callable[[], datetime]) -> AnalysisJobStore:
    return AnalysisJobStore(
        db,
        clock=clock,
        lease_seconds=config.job_lease_seconds,
        max_attempts=config.job_max_attempts,
        retry_base_seconds=config.job_retry_base_seconds,
        retry_max_seconds=config.job_retry_max_seconds,
    )


class ThumbnailFetchHandler:
    """Fetch one thumbnail variant via ThumbnailStore and record its asset."""

    job_type = JOB_THUMBNAIL_FETCH

    def __init__(
        self,
        database,
        config: Stage8Config,
        *,
        job_store: AnalysisJobStore | None = None,
        store_factory: Callable[[], ThumbnailStore] | None = None,
        clock: Callable[[], datetime] = utc_now,
        feature_set_key: str | None = None,
    ) -> None:
        self.db = database
        self.config = config
        self.job_store = job_store or _make_job_store(database, config, clock)
        self._store_factory = store_factory
        self._clock = clock
        self.feature_set_key = feature_set_key or ExtractionVersions().feature_set_key()

    def reserve_resources(self, job: Mapping[str, object]) -> dict[str, int]:
        return {"tasks": 1, "image_fetches": 1}

    def _resolve_source_url(
        self, video_id: str, variant: str
    ) -> tuple[str, int | None]:
        now = to_utc(self._clock())
        with self.db.session() as session:
            if session.get(Video, video_id) is None:
                raise JobExecutionError(
                    f"video {video_id} does not exist",
                    retryable=False,
                    code="video_not_found",
                )
            rows = session.scalars(
                select(VideoThumbnailObservation)
                .where(
                    VideoThumbnailObservation.video_id == video_id,
                    VideoThumbnailObservation.variant == variant,
                    VideoThumbnailObservation.status == URL_OBSERVED,
                    VideoThumbnailObservation.observed_at <= now,
                )
                .order_by(
                    VideoThumbnailObservation.observed_at.desc(),
                    VideoThumbnailObservation.id.desc(),
                )
            ).all()
            for row in rows:
                try:
                    from discovery.vision.thumbnails import validate_thumbnail_url

                    validate_thumbnail_url(row.source_url, expected_video_id=video_id)
                except ThumbnailURLValidationError:
                    continue
                return row.source_url, int(row.id)
        raise JobExecutionError(
            f"no valid observed thumbnail URL metadata for {video_id}/{variant}",
            retryable=False,
            code="missing_thumbnail_url",
        )

    def handle(self, job: Mapping[str, object], context: object) -> dict[str, object]:
        payload = _payload(job)
        video_id = _required_video_id(payload)
        variant = str(payload.get("variant") or "maxres").strip().lower()
        if not _VARIANT_RE.fullmatch(variant):
            raise JobExecutionError(
                "thumbnail variant is invalid",
                retryable=False,
                code="invalid_payload",
            )
        source_url_value = payload.get("source_url")
        if source_url_value is not None and not isinstance(source_url_value, str):
            raise JobExecutionError(
                "source_url must be a string or null",
                retryable=False,
                code="invalid_payload",
            )
        observation_id_ref = _optional_positive_int(payload, "url_observation_id")
        if source_url_value:
            source_url = source_url_value
        else:
            source_url, observation_id_ref = self._resolve_source_url(video_id, variant)
        run_id = _optional_positive_int(payload, "run_id")
        observed_at = _optional_timestamp(payload, "observed_at")

        created_store = self._store_factory is None
        if self._store_factory is not None:
            store = self._store_factory()
        else:
            store = ThumbnailStore(self.db, self.config, clock=self._clock)
        try:
            observation = store.observe(
                video_id,
                source_url,
                variant=variant,
                run_id=run_id,
                observed_at=observed_at,
            )
        except LookupError as exc:
            raise JobExecutionError(
                str(exc), retryable=False, code="lookup_error"
            ) from exc
        except (ThumbnailStorageError, OSError) as exc:
            raise JobExecutionError(
                f"thumbnail storage error: {exc}",
                retryable=True,
                code="thumbnail_storage_error",
            ) from exc
        finally:
            if created_store:
                close = getattr(store, "fetcher", None)
                close_method = getattr(close, "close", None)
                if callable(close_method):
                    close_method()

        status = str(observation.get("status"))
        if status not in THUMBNAIL_STATUSES or status == URL_OBSERVED:
            raise JobExecutionError(
                f"unexpected thumbnail observation status: {status}",
                retryable=False,
                code="invalid_observation_status",
            )
        if status in (AVAILABLE, NOT_MODIFIED):
            result: dict[str, object] = {
                "status": status,
                "observation_id": int(observation["id"]),
                "asset_sha256": observation["asset_sha256"],
                "variant": variant,
                "source_url": source_url,
                "url_observation_id": observation_id_ref,
            }
            feature_job = None
            try:
                dedupe_key = f"featextract:thumb:{video_id}:{observation['id']}:{self.feature_set_key}"
                if len(dedupe_key) > 128:
                    dedupe_key = "featextract:thumb:" + hashlib.sha256(
                        dedupe_key.encode("utf-8")
                    ).hexdigest()[:64]
                feature_job = self.job_store.enqueue(
                    job_type=JOB_EXTRACT_THUMBNAIL_FEATURES,
                    dedupe_key=dedupe_key,
                    payload={
                        "video_id": video_id,
                        "observation_id": int(observation["id"]),
                    },
                    priority=int(job.get("priority") or 0),
                )
            except Exception as exc:  # pragma: no cover - defensive
                raise JobExecutionError(
                    f"thumbnail stored but feature job enqueue failed: {type(exc).__name__}",
                    retryable=True,
                    code="feature_enqueue_failed",
                ) from exc
            result["feature_job_id"] = int(feature_job["job"]["id"])
            result["feature_job_created"] = bool(feature_job["created"])
            return result
        retryable = status in _RETRYABLE_OBSERVATION_STATUSES
        raise JobExecutionError(
            f"thumbnail fetch recorded {status}"
            + (f" (HTTP {observation.get('http_status')})" if observation.get("http_status") else ""),
            retryable=retryable,
            code=f"thumbnail_{status}",
        )


class ThumbnailFeatureHandler:
    """Extract deterministic image features for a stored thumbnail observation."""

    job_type = JOB_EXTRACT_THUMBNAIL_FEATURES

    def __init__(
        self,
        database,
        config: Stage8Config,
        *,
        service_factory: Callable[[], FeatureExtractionService] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config
        self._service_factory = service_factory
        self._clock = clock

    def reserve_resources(self, job: Mapping[str, object]) -> dict[str, int]:
        return {"tasks": 1, "image_decodes": 1}

    def handle(self, job: Mapping[str, object], context: object) -> dict[str, object]:
        payload = _payload(job)
        video_id = _required_video_id(payload)
        observation_id = _optional_positive_int(payload, "observation_id")
        variant = str(payload.get("variant") or "maxres").strip().lower()
        if not _VARIANT_RE.fullmatch(variant):
            raise JobExecutionError(
                "thumbnail variant is invalid",
                retryable=False,
                code="invalid_payload",
            )
        extracted_at = _optional_timestamp(payload, "extracted_at")
        raise_if_lost = getattr(context, "raise_if_lease_lost", None)
        if callable(raise_if_lost):
            raise_if_lost()
        service = (
            self._service_factory()
            if self._service_factory is not None
            else FeatureExtractionService(self.db, self.config, clock=self._clock)
        )
        try:
            outcome = service.extract_thumbnail_features(
                video_id,
                observation_id=observation_id,
                variant=variant,
                extracted_at=extracted_at,
            )
        except (AssetIntegrityError, FeatureExtractionError) as exc:
            raise JobExecutionError(
                str(exc), retryable=exc.retryable, code=exc.code
            ) from exc
        except (FeatureConflictError, FeatureStorageError, ValueError, TypeError) as exc:
            raise JobExecutionError(
                f"feature storage/validation error: {exc}",
                retryable=False,
                code="feature_validation_error",
            ) from exc
        except LookupError as exc:
            raise JobExecutionError(
                str(exc), retryable=False, code="lookup_error"
            ) from exc
        return outcome.as_dict()


class MetadataFeatureHandler:
    """Extract factual metadata statistics for a stored metadata snapshot."""

    job_type = JOB_EXTRACT_METADATA_FEATURES

    def __init__(
        self,
        database,
        config: Stage8Config,
        *,
        service_factory: Callable[[], FeatureExtractionService] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config
        self._service_factory = service_factory
        self._clock = clock

    def reserve_resources(self, job: Mapping[str, object]) -> dict[str, int]:
        return {"tasks": 1}

    def handle(self, job: Mapping[str, object], context: object) -> dict[str, object]:
        payload = _payload(job)
        video_id = _required_video_id(payload)
        snapshot_id = _optional_positive_int(payload, "snapshot_id")
        extracted_at = _optional_timestamp(payload, "extracted_at")
        raise_if_lost = getattr(context, "raise_if_lease_lost", None)
        if callable(raise_if_lost):
            raise_if_lost()
        service = (
            self._service_factory()
            if self._service_factory is not None
            else FeatureExtractionService(self.db, self.config, clock=self._clock)
        )
        try:
            outcome = service.extract_metadata_features(
                video_id,
                snapshot_id=snapshot_id,
                extracted_at=extracted_at,
            )
        except FeatureExtractionError as exc:
            raise JobExecutionError(
                str(exc), retryable=exc.retryable, code=exc.code
            ) from exc
        except (FeatureConflictError, FeatureStorageError, ValueError, TypeError) as exc:
            raise JobExecutionError(
                f"feature storage/validation error: {exc}",
                retryable=False,
                code="feature_validation_error",
            ) from exc
        except LookupError as exc:
            raise JobExecutionError(
                str(exc), retryable=False, code="lookup_error"
            ) from exc
        return outcome.as_dict()


class ChannelImageFetchHandler:
    """Fetch and store a channel avatar or banner using Budget-guarded IO."""

    job_type = JOB_CHANNEL_IMAGE_FETCH

    def __init__(
        self,
        database,
        config: Stage8Config,
        *,
        job_store: AnalysisJobStore | None = None,
        store_factory: Callable[[], ChannelImageStore] | None = None,
        clock: Callable[[], datetime] = utc_now,
        feature_set_key: str | None = None,
    ) -> None:
        self.db = database
        self.config = config
        self.job_store = job_store or _make_job_store(database, config, clock)
        self._store_factory = store_factory
        self._clock = clock
        self.feature_set_key = feature_set_key or ExtractionVersions().feature_set_key()

    def reserve_resources(self, job: Mapping[str, object]) -> dict[str, int]:
        return {"tasks": 1, "image_fetches": 1}

    def handle(self, job: Mapping[str, object], context: object) -> dict[str, object]:
        payload = _payload(job)
        channel_id = payload.get("channel_id")
        if not isinstance(channel_id, str) or not channel_id.strip():
            raise JobExecutionError("job payload requires a non-empty channel_id", retryable=False, code="invalid_payload")
        channel_id = channel_id.strip()
        kind = str(payload.get("image_kind") or "avatar").strip().lower()
        if kind not in CHANNEL_IMAGE_KINDS:
            raise JobExecutionError("image_kind must be avatar or banner", retryable=False, code="invalid_payload")
        source_url = payload.get("source_url")
        if not isinstance(source_url, str) or not source_url.strip():
            raise JobExecutionError("source_url is required", retryable=False, code="invalid_payload")
        observed_at = _optional_timestamp(payload, "observed_at")
        store = (
            self._store_factory()
            if self._store_factory is not None
            else ChannelImageStore(self.db, self.config, clock=self._clock)
        )
        try:
            observation = store.observe(
                channel_id, source_url.strip(), kind=kind, observed_at=observed_at
            )
        except LookupError as exc:
            raise JobExecutionError(str(exc), retryable=False, code="lookup_error") from exc
        except (ThumbnailStorageError, OSError) as exc:
            raise JobExecutionError(f"channel image storage error: {exc}", retryable=True, code="channel_image_storage_error") from exc
        finally:
            close = getattr(getattr(store, "fetcher", None), "close", None)
            if callable(close) and self._store_factory is None:
                close()
        status = str(observation.get("status") or "")
        if status in {AVAILABLE, NOT_MODIFIED}:
            observation_id = int(observation["id"])
            feature_job = self.job_store.enqueue(
                job_type=JOB_EXTRACT_CHANNEL_VISUAL_FEATURES,
                dedupe_key=(
                    f"chfeat:{channel_id}:{kind}:{observation_id}:{self.feature_set_key}"
                )[:128],
                payload={
                    "channel_id": channel_id,
                    "observation_id": observation_id,
                    "image_kind": kind,
                },
                priority=int(job.get("priority") or 0),
            )
            return {
                "status": status,
                "observation_id": observation_id,
                "asset_sha256": observation.get("asset_sha256"),
                "image_kind": kind,
                "feature_job_id": int(feature_job["job"]["id"]),
            }
        retryable = status in _RETRYABLE_OBSERVATION_STATUSES
        raise JobExecutionError(
            f"channel image fetch recorded {status}" + (f" (HTTP {observation.get('http_status')})" if observation.get("http_status") else ""),
            retryable=retryable,
            code=f"channel_image_{status}",
        )


class ChannelVisualFeatureHandler:
    """Extract local visual descriptors for a stored channel image observation."""

    job_type = JOB_EXTRACT_CHANNEL_VISUAL_FEATURES

    def __init__(
        self,
        database,
        config: Stage8Config,
        *,
        extractor_factory: Callable[[], ChannelVisualFeatureExtractor] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config
        self._extractor_factory = extractor_factory
        self._clock = clock

    def reserve_resources(self, job: Mapping[str, object]) -> dict[str, int]:
        return {"tasks": 1, "image_decodes": 1}

    def handle(self, job: Mapping[str, object], context: object) -> dict[str, object]:
        payload = _payload(job)
        channel_id = payload.get("channel_id")
        if not isinstance(channel_id, str) or not channel_id.strip():
            raise JobExecutionError("channel_id is required", retryable=False, code="invalid_payload")
        observation_id = _optional_positive_int(payload, "observation_id")
        if observation_id is None:
            raise JobExecutionError("observation_id is required", retryable=False, code="invalid_payload")
        extracted_at = _optional_timestamp(payload, "extracted_at")
        raise_if_lost = getattr(context, "raise_if_lease_lost", None)
        if callable(raise_if_lost):
            raise_if_lost()
        extractor = (
            self._extractor_factory()
            if self._extractor_factory is not None
            else ChannelVisualFeatureExtractor(self.db, self.config, clock=self._clock)
        )
        try:
            return extractor.extract(
                channel_id.strip(), observation_id, extracted_at=extracted_at
            )
        except LookupError as exc:
            raise JobExecutionError(str(exc), retryable=False, code="lookup_error") from exc
        except ValueError as exc:
            raise JobExecutionError(str(exc), retryable=False, code="invalid_payload") from exc
        except OSError as exc:
            raise JobExecutionError(str(exc), retryable=True, code="channel_image_read_error") from exc


class PatternAnalysisHandler:
    """Run deterministic Stage 8.3 pattern analysis as a durable job."""

    job_type = JOB_PATTERN_ANALYSIS

    def __init__(
        self,
        database,
        config: Stage8Config,
        *,
        clock: Callable[[], datetime] = utc_now,
        engine_factory: Callable[[object, Stage8Config, Callable[[], datetime]], object]
        | None = None,
    ) -> None:
        self.db = database
        self.config = config
        self._clock = clock
        self._engine_factory = engine_factory

    def reserve_resources(self, job: Mapping[str, object]) -> dict[str, int]:
        return {"tasks": 1}

    def _analysis_config(
        self, payload: Mapping[str, object]
    ) -> PatternAnalysisConfig | None:
        raw = payload.get("parameters")
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise JobExecutionError(
                "parameters must be a JSON object",
                retryable=False,
                code="invalid_payload",
            )
        overrides = dict(raw)
        unknown = sorted(
            set(overrides) - set(PatternAnalysisConfig.__slots__)
        )
        if unknown:
            raise JobExecutionError(
                "unknown pattern analysis parameters: " + ", ".join(unknown),
                retryable=False,
                code="invalid_payload",
            )
        try:
            return PatternAnalysisConfig.from_stage8_config(
                self.config, **overrides
            )
        except (TypeError, ValueError) as exc:
            raise JobExecutionError(
                f"invalid pattern analysis parameters: {exc}",
                retryable=False,
                code="invalid_payload",
            ) from exc

    def handle(self, job: Mapping[str, object], context: object) -> dict[str, object]:
        payload = _payload(job)
        as_of = _optional_timestamp(payload, "as_of")
        analysis_config = self._analysis_config(payload)
        raise_if_lost = getattr(context, "raise_if_lease_lost", None)
        if callable(raise_if_lost):
            raise_if_lost()
        try:
            engine = (
                self._engine_factory(self.db, self.config, self._clock)
                if self._engine_factory is not None
                else PatternAnalysisEngine(
                    self.db, self.config, clock=self._clock
                )
            )
            result = engine.analyze(as_of=as_of, config=analysis_config)
        except JobExecutionError:
            raise
        except (ValueError, TypeError, LookupError, KeyError) as exc:
            raise JobExecutionError(
                f"pattern analysis validation error: {exc}",
                retryable=False,
                code="pattern_analysis_invalid",
            ) from exc
        except Exception as exc:
            raise JobExecutionError(
                f"pattern analysis failed: {type(exc).__name__}: {exc}",
                retryable=True,
                code="pattern_analysis_failed",
            ) from exc
        raise_if_lost = getattr(context, "raise_if_lease_lost", None)
        if callable(raise_if_lost):
            raise_if_lost()
        return {
            "run_id": int(result.run_id),
            "run_key": str(result.run_key),
            "status": str(result.status),
            "as_of": result.as_of.isoformat(),
            "calculated_at": result.calculated_at.isoformat(),
            "hypotheses_count": int(result.hypotheses_count),
            "counterexamples_count": int(result.counterexamples_count),
            "validations_count": int(result.validations_count),
            "reused_existing": bool(result.reused_existing),
            "limitations": list(result.limitations),
        }


def build_default_handlers(
    database,
    config: Stage8Config,
    *,
    job_store: AnalysisJobStore | None = None,
    clock: Callable[[], datetime] = utc_now,
    thumbnail_store_factory: Callable[[], ThumbnailStore] | None = None,
    channel_store_factory: Callable[[], ChannelImageStore] | None = None,
    extraction_service_factory: Callable[[], FeatureExtractionService] | None = None,
    pattern_engine_factory: Callable[
        [object, Stage8Config, Callable[[], datetime]], object
    ]
    | None = None,
    feature_set_key: str | None = None,
) -> dict[str, object]:
    store = job_store or _make_job_store(database, config, clock)
    return {
        JOB_THUMBNAIL_FETCH: ThumbnailFetchHandler(
            database,
            config,
            job_store=store,
            store_factory=thumbnail_store_factory,
            clock=clock,
            feature_set_key=feature_set_key,
        ),
        JOB_EXTRACT_THUMBNAIL_FEATURES: ThumbnailFeatureHandler(
            database,
            config,
            service_factory=extraction_service_factory,
            clock=clock,
        ),
        JOB_EXTRACT_METADATA_FEATURES: MetadataFeatureHandler(
            database,
            config,
            service_factory=extraction_service_factory,
            clock=clock,
        ),
        JOB_PATTERN_ANALYSIS: PatternAnalysisHandler(
            database,
            config,
            clock=clock,
            engine_factory=pattern_engine_factory,
        ),
        JOB_CHANNEL_IMAGE_FETCH: ChannelImageFetchHandler(
            database,
            config,
            job_store=store,
            store_factory=channel_store_factory,
            clock=clock,
            feature_set_key=feature_set_key,
        ),
        JOB_EXTRACT_CHANNEL_VISUAL_FEATURES: ChannelVisualFeatureHandler(
            database,
            config,
            clock=clock,
        ),
    }


__all__ = [
    "BUILTIN_JOB_TYPES",
    "ChannelImageFetchHandler",
    "ChannelVisualFeatureHandler",
    "JOB_CHANNEL_IMAGE_FETCH",
    "JOB_EXTRACT_CHANNEL_VISUAL_FEATURES",
    "JOB_EXTRACT_METADATA_FEATURES",
    "JOB_EXTRACT_THUMBNAIL_FEATURES",
    "JOB_PATTERN_ANALYSIS",
    "JOB_THUMBNAIL_FETCH",
    "JobExecutionError",
    "MetadataFeatureHandler",
    "PatternAnalysisHandler",
    "ThumbnailFeatureHandler",
    "ThumbnailFetchHandler",
    "build_default_handlers",
]
