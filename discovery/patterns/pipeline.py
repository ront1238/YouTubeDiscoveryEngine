"""Stage 8.2 scheduler helpers bridging Collector data to analysis jobs.

Collector writes historical metadata snapshots and ``url_observed`` thumbnail
metadata. These helpers enqueue durable jobs; they never perform network/API
calls themselves. Workers process the jobs later and record results in the
thumbnail/feature stores under Budget Guard reservations.
"""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime

from sqlalchemy import select

from discovery.database.models import (
    ChannelVisualMetadata,
    Video,
    VideoMetadataSnapshot,
    VideoThumbnailObservation,
)
from discovery.patterns.config import Stage8Config
from discovery.patterns.dataset import PatternAnalysisConfig, canonical_json
from discovery.patterns.extractors import ExtractionVersions
from discovery.patterns.handlers import (
    JOB_CHANNEL_IMAGE_FETCH,
    JOB_EXTRACT_CHANNEL_VISUAL_FEATURES,
    JOB_EXTRACT_METADATA_FEATURES,
    JOB_EXTRACT_THUMBNAIL_FEATURES,
    JOB_PATTERN_ANALYSIS,
    JOB_THUMBNAIL_FETCH,
)
from discovery.patterns.jobs import AnalysisJobStore
from discovery.timeutils import to_utc, utc_now
from discovery.vision.thumbnails import URL_OBSERVED


def _fit_key(raw: str) -> str:
    if len(raw) <= 128:
        return raw
    return raw[:56] + ":" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def _iso(value: datetime | None) -> str | None:
    return to_utc(value).isoformat() if value is not None else None


class Stage8Scheduler:
    """Enqueue Stage 8 analysis jobs from existing stored video history."""

    def __init__(
        self,
        database,
        config: Stage8Config | None = None,
        *,
        job_store: AnalysisJobStore | None = None,
        versions: ExtractionVersions | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config or Stage8Config()
        self._clock = clock
        self.versions = versions or ExtractionVersions()
        self.job_store = job_store or AnalysisJobStore(
            database,
            clock=clock,
            lease_seconds=self.config.job_lease_seconds,
            max_attempts=self.config.job_max_attempts,
            retry_base_seconds=self.config.job_retry_base_seconds,
            retry_max_seconds=self.config.job_retry_max_seconds,
        )

    def enqueue_thumbnail_fetch(
        self,
        video_id: str,
        *,
        variant: str = "maxres",
        source_url: str | None = None,
        url_observation_id: int | None = None,
        run_id: int | None = None,
        observed_at: datetime | None = None,
        priority: int = 0,
    ) -> dict[str, object]:
        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        video_id = video_id.strip()
        variant = str(variant).strip().lower()
        if not variant or len(variant) > 32:
            raise ValueError("variant must be a non-empty string up to 32 chars")
        now = to_utc(self._clock())
        with self.db.session() as session:
            if session.get(Video, video_id) is None:
                raise LookupError(f"Video {video_id} does not exist")
            if source_url is None:
                statement = (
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
                    .limit(1)
                )
                if url_observation_id is not None:
                    statement = statement.where(
                        VideoThumbnailObservation.id == int(url_observation_id)
                    )
                row = session.scalars(statement).first()
                if row is None:
                    raise LookupError(
                        f"No observed thumbnail URL metadata for {video_id}/{variant}; "
                        "pass source_url explicitly"
                    )
                source_url = row.source_url
                if url_observation_id is None:
                    url_observation_id = int(row.id)
        token = (
            f"obs{url_observation_id}"
            if url_observation_id is not None
            else "url"
            + hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:16]
        )
        payload: dict[str, object] = {
            "video_id": video_id,
            "variant": variant,
            "source_url": source_url,
        }
        if url_observation_id is not None:
            payload["url_observation_id"] = int(url_observation_id)
        if run_id is not None:
            payload["run_id"] = int(run_id)
        if observed_at is not None:
            payload["observed_at"] = _iso(observed_at)
        result = self.job_store.enqueue(
            job_type=JOB_THUMBNAIL_FETCH,
            dedupe_key=_fit_key(f"thumbfetch:{video_id}:{variant}:{token}"),
            payload=payload,
            priority=priority,
        )
        return {"kind": "thumbnail_fetch", **result}

    def enqueue_thumbnail_feature_extraction(
        self,
        video_id: str,
        observation_id: int,
        *,
        priority: int = 0,
        extracted_at: datetime | None = None,
        feature_set_key: str | None = None,
    ) -> dict[str, object]:
        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        if isinstance(observation_id, bool) or not isinstance(observation_id, int) or observation_id < 1:
            raise ValueError("observation_id must be a positive integer")
        key_version = feature_set_key or self.versions.feature_set_key()
        payload: dict[str, object] = {
            "video_id": video_id.strip(),
            "observation_id": int(observation_id),
        }
        if extracted_at is not None:
            payload["extracted_at"] = _iso(extracted_at)
        result = self.job_store.enqueue(
            job_type=JOB_EXTRACT_THUMBNAIL_FEATURES,
            dedupe_key=_fit_key(
                f"featextract:thumb:{video_id.strip()}:{observation_id}:{key_version}"
            ),
            payload=payload,
            priority=priority,
        )
        return {"kind": "extract_thumbnail_features", **result}

    def enqueue_metadata_feature_extraction(
        self,
        video_id: str,
        *,
        snapshot_id: int | None = None,
        priority: int = 0,
        extracted_at: datetime | None = None,
        feature_set_key: str | None = None,
    ) -> dict[str, object]:
        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        video_id = video_id.strip()
        if snapshot_id is not None and (
            isinstance(snapshot_id, bool) or not isinstance(snapshot_id, int) or snapshot_id < 1
        ):
            raise ValueError("snapshot_id must be a positive integer")
        if snapshot_id is None:
            now = to_utc(self._clock())
            with self.db.session() as session:
                if session.get(Video, video_id) is None:
                    raise LookupError(f"Video {video_id} does not exist")
                row = session.scalars(
                    select(VideoMetadataSnapshot)
                    .where(
                        VideoMetadataSnapshot.video_id == video_id,
                        VideoMetadataSnapshot.captured_at <= now,
                    )
                    .order_by(
                        VideoMetadataSnapshot.captured_at.desc(),
                        VideoMetadataSnapshot.id.desc(),
                    )
                    .limit(1)
                ).first()
                if row is None:
                    raise LookupError(
                        f"No metadata snapshot exists for video {video_id}"
                    )
                snapshot_id = int(row.id)
        key_version = feature_set_key or self.versions.feature_set_key()
        payload: dict[str, object] = {
            "video_id": video_id,
            "snapshot_id": int(snapshot_id),
        }
        if extracted_at is not None:
            payload["extracted_at"] = _iso(extracted_at)
        result = self.job_store.enqueue(
            job_type=JOB_EXTRACT_METADATA_FEATURES,
            dedupe_key=_fit_key(
                f"featextract:meta:{video_id}:{snapshot_id}:{key_version}"
            ),
            payload=payload,
            priority=priority,
        )
        return {"kind": "extract_metadata_features", **result}

    def enqueue_collected_video(
        self, video_id: str, *, priority: int = 0
    ) -> dict[str, object]:
        """Auto-enqueue jobs after Collector upserted a video.

        Chooses the best observed thumbnail variant (maxres → standard → high →
        medium → default) and the latest visible metadata snapshot. Unchanged
        data maps to the same dedupe keys, so repeated refreshes are idempotent.
        """

        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        video_id = video_id.strip()
        now = to_utc(self._clock())
        preferred_variants = ("maxres", "standard", "high", "medium", "default")
        with self.db.session() as session:
            if session.get(Video, video_id) is None:
                raise LookupError(f"Video {video_id} does not exist")
            chosen_variant: str | None = None
            chosen_row: VideoThumbnailObservation | None = None
            for variant in preferred_variants:
                row = session.scalars(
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
                    .limit(1)
                ).first()
                if row is not None:
                    chosen_variant = variant
                    chosen_row = row
                    break
            snapshot = session.scalars(
                select(VideoMetadataSnapshot)
                .where(
                    VideoMetadataSnapshot.video_id == video_id,
                    VideoMetadataSnapshot.captured_at <= now,
                )
                .order_by(
                    VideoMetadataSnapshot.captured_at.desc(),
                    VideoMetadataSnapshot.id.desc(),
                )
                .limit(1)
            ).first()
            snapshot_id = int(snapshot.id) if snapshot is not None else None
        thumbnail_job = None
        if chosen_row is not None and chosen_variant is not None:
            thumbnail_job = self.enqueue_thumbnail_fetch(
                video_id,
                variant=chosen_variant,
                source_url=chosen_row.source_url,
                url_observation_id=int(chosen_row.id),
                run_id=chosen_row.run_id,
                priority=priority,
            )
        metadata_job = None
        if snapshot_id is not None:
            metadata_job = self.enqueue_metadata_feature_extraction(
                video_id, snapshot_id=snapshot_id, priority=priority
            )
        return {
            "video_id": video_id,
            "thumbnail_job": thumbnail_job,
            "metadata_job": metadata_job,
            "chosen_variant": chosen_variant,
            "snapshot_id": snapshot_id,
        }

    def enqueue_for_video(
        self,
        video_id: str,
        *,
        variants: Iterable[str] = ("maxres",),
        priority: int = 0,
    ) -> dict[str, object]:
        """Enqueue thumbnail fetches for observed variants and metadata extraction."""

        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        video_id = video_id.strip()
        chosen_variants = [str(item).strip().lower() for item in variants]
        if not chosen_variants:
            raise ValueError("variants must not be empty")
        now = to_utc(self._clock())
        with self.db.session() as session:
            if session.get(Video, video_id) is None:
                raise LookupError(f"Video {video_id} does not exist")
            latest_urls: dict[str, VideoThumbnailObservation] = {}
            for variant in chosen_variants:
                row = session.scalars(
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
                    .limit(1)
                ).first()
                if row is not None:
                    latest_urls[variant] = row
            metadata_snapshot = session.scalars(
                select(VideoMetadataSnapshot)
                .where(
                    VideoMetadataSnapshot.video_id == video_id,
                    VideoMetadataSnapshot.captured_at <= now,
                )
                .order_by(
                    VideoMetadataSnapshot.captured_at.desc(),
                    VideoMetadataSnapshot.id.desc(),
                )
                .limit(1)
            ).first()
            snapshot_id = int(metadata_snapshot.id) if metadata_snapshot is not None else None
        thumbnail_jobs: list[dict[str, object]] = []
        missing_variants: list[str] = []
        for variant in chosen_variants:
            row = latest_urls.get(variant)
            if row is None:
                missing_variants.append(variant)
                continue
            thumbnail_jobs.append(
                self.enqueue_thumbnail_fetch(
                    video_id,
                    variant=variant,
                    source_url=row.source_url,
                    url_observation_id=int(row.id),
                    run_id=row.run_id,
                    priority=priority,
                )
            )
        metadata_job = None
        if snapshot_id is not None:
            metadata_job = self.enqueue_metadata_feature_extraction(
                video_id, snapshot_id=snapshot_id, priority=priority
            )
        return {
            "video_id": video_id,
            "thumbnail_jobs": thumbnail_jobs,
            "metadata_job": metadata_job,
            "missing_variants": missing_variants,
        }

    def enqueue_channel_image_fetch(
        self,
        channel_id: str,
        *,
        image_kind: str,
        source_url: str,
        observed_at: datetime | None = None,
        priority: int = 0,
    ) -> dict[str, object]:
        if not isinstance(channel_id, str) or not channel_id.strip():
            raise ValueError("channel_id must be a non-empty string")
        kind = str(image_kind).strip().lower()
        if kind not in {"avatar", "banner"}:
            raise ValueError("image_kind must be 'avatar' or 'banner'")
        if not isinstance(source_url, str) or not source_url.strip():
            raise ValueError("source_url must be a non-empty string")
        token = hashlib.sha256(source_url.strip().encode("utf-8")).hexdigest()[:16]
        payload: dict[str, object] = {
            "channel_id": channel_id.strip(),
            "image_kind": kind,
            "source_url": source_url.strip(),
        }
        if observed_at is not None:
            payload["observed_at"] = _iso(observed_at)
        result = self.job_store.enqueue(
            job_type=JOB_CHANNEL_IMAGE_FETCH,
            dedupe_key=_fit_key(f"channelfetch:{channel_id.strip()}:{kind}:{token}"),
            payload=payload,
            priority=priority,
        )
        return {"kind": "channel_image_fetch", **result}

    def enqueue_collected_channel(
        self, channel_id: str, *, priority: int = 0
    ) -> dict[str, object]:
        if not isinstance(channel_id, str) or not channel_id.strip():
            raise ValueError("channel_id must be a non-empty string")
        channel_id = channel_id.strip()
        now = to_utc(self._clock())
        with self.db.session() as session:
            snapshot = session.scalars(
                select(ChannelVisualMetadata)
                .where(
                    ChannelVisualMetadata.channel_id == channel_id,
                    ChannelVisualMetadata.captured_at <= now,
                )
                .order_by(
                    ChannelVisualMetadata.captured_at.desc(),
                    ChannelVisualMetadata.id.desc(),
                )
                .limit(1)
            ).first()
            if snapshot is None:
                return {"channel_id": channel_id, "avatar_job": None, "banner_job": None}
            thumbnails = snapshot.avatar_urls if isinstance(snapshot.avatar_urls, dict) else {}
            avatar_url = None
            for variant in ("high", "medium", "default"):
                entry = thumbnails.get(variant)
                if isinstance(entry, dict) and isinstance(entry.get("url"), str):
                    avatar_url = entry["url"]
                    break
            banner_url = snapshot.banner_url if isinstance(snapshot.banner_url, str) else None
            observed_at = to_utc(snapshot.captured_at)
        avatar_job = None
        banner_job = None
        if avatar_url:
            avatar_job = self.enqueue_channel_image_fetch(
                channel_id, image_kind="avatar", source_url=avatar_url,
                observed_at=observed_at, priority=priority,
            )
        if banner_url:
            banner_job = self.enqueue_channel_image_fetch(
                channel_id, image_kind="banner", source_url=banner_url,
                observed_at=observed_at, priority=priority,
            )
        return {
            "channel_id": channel_id,
            "avatar_job": avatar_job,
            "banner_job": banner_job,
        }

    def enqueue_pattern_analysis(
        self,
        *,
        as_of: datetime | None = None,
        parameters: Mapping[str, object] | None = None,
        priority: int = 0,
    ) -> dict[str, object]:
        """Enqueue a reproducible Stage 8.3 pattern-analysis run.

        An explicit ``as_of`` is normalized to UTC and participates in the
        dedupe key, so the same cutoff/parameters resolves to one task while
        different cutoffs create distinct historical-period tasks.

        ``as_of=None`` means "latest available" and is deduplicated by
        algorithm version and effective parameters only, independent of the
        scheduler clock. The first request captures its resolved clock in the
        job payload for reproducibility; later implicit requests return that
        existing task instead of creating duplicates as time advances.

        The optional ``parameters`` mapping overrides PatternAnalysisConfig
        fields for this launch without mutating the shared Stage8Config.
        """

        raw_parameters = {} if parameters is None else parameters
        if not isinstance(raw_parameters, Mapping):
            raise ValueError("parameters must be a mapping")
        overrides = dict(raw_parameters)
        unknown = sorted(
            set(overrides) - set(PatternAnalysisConfig.__slots__)
        )
        if unknown:
            raise ValueError(
                "unknown pattern analysis parameters: " + ", ".join(unknown)
            )
        try:
            effective = PatternAnalysisConfig.from_stage8_config(
                self.config, **overrides
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"invalid pattern analysis parameters: {exc}"
            ) from exc
        explicit_as_of = to_utc(as_of) if as_of is not None else None
        resolved_as_of = (
            explicit_as_of if explicit_as_of is not None else to_utc(self._clock())
        )
        payload: dict[str, object] = {
            "as_of": resolved_as_of.isoformat(),
        }
        if overrides:
            payload["parameters"] = overrides
        token = hashlib.sha256(
            canonical_json(
                {
                    "as_of": (
                        explicit_as_of.isoformat()
                        if explicit_as_of is not None
                        else None
                    ),
                    "algorithm_version": effective.algorithm_version,
                    "parameters": effective.parameters(),
                }
            )
        ).hexdigest()
        result = self.job_store.enqueue(
            job_type=JOB_PATTERN_ANALYSIS,
            dedupe_key=_fit_key(f"pattern_analysis:{token}"),
            payload=payload,
            priority=priority,
        )
        job_payload = result["job"].get("payload")
        result_as_of = (
            str(job_payload["as_of"])
            if isinstance(job_payload, Mapping)
            and isinstance(job_payload.get("as_of"), str)
            else resolved_as_of.isoformat()
        )
        return {
            "kind": "pattern_analysis",
            "as_of": result_as_of,
            **result,
        }


__all__ = ["Stage8Scheduler"]
