"""Deterministic, factual Stage 8.2 feature extraction.

Only resource-light, reproducible and fully testable local algorithms are
implemented in Stage 8.2:

* ``image_perceptual_hash`` - 64-bit difference hash (dHash 8x8) over a fully
  validated decoded thumbnail;
* ``image_color_stats`` - exact basic RGB/HSV/luma pixel statistics;
* ``metadata_text_stats`` - factual observable text/metadata counters.

The results are computed facts about the available input. They are not
analytical interpretations, virality labels or hypotheses. Each stored feature
records feature/algorithm versions, the concrete thumbnail observation or
metadata snapshot, extraction time, source availability time and provenance so
it can be reproduced or re-extracted after a version bump.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from typing import Any

from PIL import Image, ImageStat
from sqlalchemy import select

import PIL
from discovery.database.models import (
    ThumbnailAsset,
    Video,
    VideoMetadataSnapshot,
    VideoThumbnailObservation,
    VideoTranscript,
)
from discovery.patterns.content import content_metadata_signals, transcript_signals
from discovery.patterns.visual import analyze_image
from discovery.patterns.adapters import (
    DisabledVisionAdapter,
    VisionAdapter,
    VisionAdapterUnavailable,
)
from discovery.patterns.config import Stage8Config
from discovery.patterns.features import FeatureStore
from discovery.timeutils import to_utc, utc_now
from discovery.vision.images import ImageInspectionError, inspect_image
from discovery.vision.thumbnails import (
    AVAILABLE,
    NOT_MODIFIED,
    ThumbnailFileStore,
    ThumbnailStorageError,
)

FEATURE_IMAGE_PERCEPTUAL_HASH = "image_perceptual_hash"
FEATURE_IMAGE_COLOR_STATS = "image_color_stats"
FEATURE_METADATA_TEXT_STATS = "metadata_text_stats"
FEATURE_TRANSCRIPT_NARRATIVE_SIGNALS = "transcript_narrative_signals"

CONTENT_OBSERVATION_STATUSES = (AVAILABLE, NOT_MODIFIED)
_MAX_ASSET_READ_BYTES = 20 * 1024 * 1024


class FeatureExtractionError(RuntimeError):
    """Feature extraction could not process its source."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "extraction_error",
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class AssetIntegrityError(FeatureExtractionError):
    """Stored thumbnail bytes are missing, corrupted or inconsistent."""


@dataclass(frozen=True)
class ExtractionVersions:
    image_hash_feature_version: str = "dhash64-v1"
    image_hash_algorithm_version: str = "pillow-dhash-8x8-1.0"
    image_color_feature_version: str = "color-stats-v1"
    image_color_algorithm_version: str = "pillow-colorstats-1.0"
    metadata_text_feature_version: str = "text-stats-v1"
    metadata_text_algorithm_version: str = "unicode-text-stats-1.0"

    def feature_set_key(self) -> str:
        payload = {
            "image_hash_feature_version": self.image_hash_feature_version,
            "image_hash_algorithm_version": self.image_hash_algorithm_version,
            "image_color_feature_version": self.image_color_feature_version,
            "image_color_algorithm_version": self.image_color_algorithm_version,
            "metadata_text_feature_version": self.metadata_text_feature_version,
            "metadata_text_algorithm_version": self.metadata_text_algorithm_version,
        }
        encoded = json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:12]


@dataclass(frozen=True)
class ExtractionOutcome:
    video_id: str
    status: str
    source_kind: str
    reason: str | None = None
    source_hash: str | None = None
    source_ref: str | None = None
    observation_id: int | None = None
    snapshot_id: int | None = None
    features: tuple[dict[str, object], ...] = ()
    vision_adapter_status: str = "disabled"

    def as_dict(self) -> dict[str, object]:
        return {
            "video_id": self.video_id,
            "status": self.status,
            "source_kind": self.source_kind,
            "reason": self.reason,
            "source_hash": self.source_hash,
            "source_ref": self.source_ref,
            "observation_id": self.observation_id,
            "snapshot_id": self.snapshot_id,
            "feature_ids": [int(item["id"]) for item in self.features],
            "feature_types": [str(item["feature_type"]) for item in self.features],
            "vision_adapter_status": self.vision_adapter_status,
        }


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _rounded(value: object) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise FeatureExtractionError(
            "non-finite pixel statistic", code="non_finite_statistic", retryable=False
        )
    return round(number, 6)


def compute_dhash(image: Image.Image) -> str:
    """Return a deterministic 64-bit dHash (8x8 gradient bits) as 16 hex chars."""

    gray = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = gray.tobytes()
    bits = 0
    for row in range(8):
        offset = row * 9
        for column in range(8):
            left = pixels[offset + column]
            right = pixels[offset + column + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return f"{bits:016x}"


def compute_color_stats(image: Image.Image) -> dict[str, object]:
    """Compute exact basic RGB, luma and HSV statistics on decoded pixels."""

    rgb = image.convert("RGB")
    width, height = rgb.size
    rgb_stat = ImageStat.Stat(rgb)
    luma_stat = ImageStat.Stat(rgb.convert("L"))
    hsv_stat = ImageStat.Stat(rgb.convert("HSV"))
    return {
        "width": width,
        "height": height,
        "aspect_ratio": _rounded(width / height),
        "mean_rgb": [_rounded(item) for item in rgb_stat.mean],
        "std_rgb": [_rounded(item) for item in rgb_stat.stddev],
        "mean_luma": _rounded(luma_stat.mean[0]),
        "std_luma": _rounded(luma_stat.stddev[0]),
        "mean_saturation": _rounded(hsv_stat.mean[1]),
        "std_saturation": _rounded(hsv_stat.stddev[1]),
    }


def compute_text_stats(text: str | None) -> dict[str, int | None]:
    if text is None:
        return {"char_count": None, "word_count": None, "line_count": None}
    return {
        "char_count": len(text),
        "word_count": len(text.split()),
        "line_count": len(text.splitlines()) if text else 0,
    }


def _metadata_snapshot_content(snapshot: VideoMetadataSnapshot) -> dict[str, object]:
    return {
        "title": snapshot.title,
        "description": snapshot.description,
        "tags": snapshot.tags,
        "topic_categories": snapshot.topic_categories,
        "category_id": snapshot.category_id,
        "default_language": snapshot.default_language,
        "default_audio_language": snapshot.default_audio_language,
        "duration_seconds": snapshot.duration_seconds,
        "format": snapshot.format,
        "format_is_estimate": snapshot.format_is_estimate,
        "channel_id": snapshot.channel_id,
    }


class FeatureExtractionService:
    """Extract and persist versioned factual features for one video."""

    def __init__(
        self,
        database,
        config: Stage8Config | None = None,
        *,
        feature_store: FeatureStore | None = None,
        file_store: ThumbnailFileStore | None = None,
        versions: ExtractionVersions | None = None,
        vision_adapter: VisionAdapter | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config or Stage8Config()
        self._clock = clock
        self.versions = versions or ExtractionVersions()
        self.features = feature_store or FeatureStore(database, clock=clock)
        self.file_store = file_store or ThumbnailFileStore(
            self.config.thumbnail_storage_dir
        )
        self.vision_adapter: VisionAdapter = vision_adapter or DisabledVisionAdapter()

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def _resolve_thumbnail_observation(
        self,
        video_id: str,
        *,
        observation_id: int | None,
        variant: str,
        timestamp: datetime,
    ) -> dict[str, object] | None:
        with self.db.session() as session:
            if session.get(Video, video_id) is None:
                raise LookupError(f"Video {video_id} does not exist")
            statement = select(VideoThumbnailObservation).where(
                VideoThumbnailObservation.video_id == video_id,
                VideoThumbnailObservation.status.in_(CONTENT_OBSERVATION_STATUSES),
                VideoThumbnailObservation.observed_at <= timestamp,
            )
            if observation_id is not None:
                statement = statement.where(
                    VideoThumbnailObservation.id == int(observation_id)
                )
            else:
                statement = statement.where(
                    VideoThumbnailObservation.variant == str(variant).strip().lower()
                )
            row = session.scalars(
                statement.order_by(
                    VideoThumbnailObservation.observed_at.desc(),
                    VideoThumbnailObservation.id.desc(),
                ).limit(1)
            ).first()
            if row is None:
                if observation_id is not None:
                    raise FeatureExtractionError(
                        f"thumbnail observation {observation_id} is not an available "
                        "content observation for this video at or before extracted_at",
                        code="thumbnail_observation_not_found",
                        retryable=False,
                    )
                return None
            return {
                "id": int(row.id),
                "video_id": row.video_id,
                "variant": row.variant,
                "observed_at": to_utc(row.observed_at),
                "status": row.status,
                "source_url": row.source_url,
                "asset_sha256": row.asset_sha256,
            }

    def _load_verified_asset(
        self, asset_sha256: str
    ) -> tuple[dict[str, object], bytes, Image.Image]:
        with self.db.session() as session:
            asset = session.get(ThumbnailAsset, asset_sha256)
            if asset is None:
                raise AssetIntegrityError(
                    f"thumbnail asset {asset_sha256} does not exist",
                    code="thumbnail_asset_missing",
                    retryable=True,
                )
            asset_payload = {
                "sha256": asset.sha256,
                "relative_path": asset.relative_path,
                "byte_size": int(asset.byte_size),
                "mime_type": asset.mime_type,
                "image_format": asset.image_format,
                "width": int(asset.width),
                "height": int(asset.height),
            }
        try:
            path = self.file_store.resolve(str(asset_payload["relative_path"]))
        except ThumbnailStorageError as exc:
            raise AssetIntegrityError(
                f"thumbnail asset path is invalid: {exc}",
                code="thumbnail_asset_path_invalid",
                retryable=True,
            ) from exc
        if not path.is_file():
            raise AssetIntegrityError(
                f"thumbnail asset file is missing: {asset_payload['relative_path']}",
                code="thumbnail_asset_file_missing",
                retryable=True,
            )
        try:
            size_on_disk = path.stat().st_size
        except OSError as exc:
            raise AssetIntegrityError(
                f"thumbnail asset stat failed: {type(exc).__name__}",
                code="thumbnail_asset_io_error",
                retryable=True,
            ) from exc
        if size_on_disk > _MAX_ASSET_READ_BYTES:
            raise AssetIntegrityError(
                "thumbnail asset exceeds the safe extraction size limit",
                code="thumbnail_asset_too_large",
                retryable=True,
            )
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise AssetIntegrityError(
                f"thumbnail asset could not be read: {type(exc).__name__}",
                code="thumbnail_asset_io_error",
                retryable=True,
            ) from exc
        if len(data) > _MAX_ASSET_READ_BYTES:
            raise AssetIntegrityError(
                "thumbnail asset exceeds the safe extraction size limit",
                code="thumbnail_asset_too_large",
                retryable=True,
            )
        if hashlib.sha256(data).hexdigest() != asset_sha256:
            raise AssetIntegrityError(
                f"thumbnail asset {asset_sha256} failed SHA-256 verification",
                code="thumbnail_asset_corrupt",
                retryable=True,
            )
        if len(data) != int(asset_payload["byte_size"]):
            raise AssetIntegrityError(
                "thumbnail asset byte size does not match its DB metadata",
                code="thumbnail_asset_metadata_mismatch",
                retryable=True,
            )
        try:
            info = inspect_image(
                data,
                declared_mime=str(asset_payload["mime_type"]),
                max_width=self.config.thumbnail_max_width,
                max_height=self.config.thumbnail_max_height,
                max_pixels=self.config.thumbnail_max_pixels,
            )
        except ImageInspectionError as exc:
            raise AssetIntegrityError(
                f"stored thumbnail is not a valid image: {exc}",
                code="thumbnail_asset_invalid_image",
                retryable=True,
            ) from exc
        if (
            info.mime_type != asset_payload["mime_type"]
            or info.image_format != asset_payload["image_format"]
            or info.width != asset_payload["width"]
            or info.height != asset_payload["height"]
        ):
            raise AssetIntegrityError(
                "decoded image metadata does not match the thumbnail asset row",
                code="thumbnail_asset_metadata_mismatch",
                retryable=True,
            )
        try:
            image = Image.open(BytesIO(data))
            image.load()
        except Exception as exc:
            raise AssetIntegrityError(
                f"thumbnail decode failed: {type(exc).__name__}",
                code="thumbnail_decode_failed",
                retryable=True,
            ) from exc
        return asset_payload, data, image

    def _vision_adapter_status(self, image: Image.Image) -> str:
        if not self.config.vision_adapter_enabled:
            return "disabled"
        try:
            if not bool(self.vision_adapter.enabled):
                return "disabled_fallback"
            self.vision_adapter.extract(image)
            return "called"
        except VisionAdapterUnavailable:
            return "unavailable_fallback"
        except Exception:
            return "error_fallback"

    def extract_thumbnail_features(
        self,
        video_id: str,
        *,
        observation_id: int | None = None,
        variant: str = "maxres",
        extracted_at: datetime | None = None,
    ) -> ExtractionOutcome:
        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        timestamp = to_utc(extracted_at) if extracted_at is not None else self._now()
        if observation_id is not None:
            if isinstance(observation_id, bool) or not isinstance(observation_id, int) or observation_id < 1:
                raise ValueError("observation_id must be a positive integer")
        observation = self._resolve_thumbnail_observation(
            video_id,
            observation_id=observation_id,
            variant=variant,
            timestamp=timestamp,
        )
        if observation is None:
            return ExtractionOutcome(
                video_id=video_id,
                status="skipped_missing_source",
                source_kind="thumbnail_asset",
                reason="no available thumbnail observation at or before extracted_at",
            )
        asset_sha = observation.get("asset_sha256")
        if not isinstance(asset_sha, str):
            raise AssetIntegrityError(
                "content observation has no thumbnail asset reference",
                code="thumbnail_asset_missing",
                retryable=True,
            )
        asset, _data, image = self._load_verified_asset(asset_sha)
        adapter_status = self._vision_adapter_status(image)
        try:
            hash_result = {
                "hash_hex": compute_dhash(image),
                "bits": 64,
                "method": "dhash-8x8-row-major",
            }
            color_result = compute_color_stats(image)
            color_result.update(analyze_image(image))
        finally:
            image.close()
        observation_observed_at = to_utc(observation["observed_at"])
        base_provenance: dict[str, object] = {
            "feature_class": "factual",
            "interpretation": None,
            "pillow_version": PIL.__version__,
            "thumbnail_observation_id": int(observation["id"]),
            "observation_observed_at": observation_observed_at.isoformat(),
            "asset_sha256": asset_sha,
            "asset_relative_path": asset["relative_path"],
            "asset_mime_type": asset["mime_type"],
            "vision_adapter_status": adapter_status,
        }
        hash_feature = self.features.save_feature(
            video_id=video_id,
            feature_type=FEATURE_IMAGE_PERCEPTUAL_HASH,
            feature_version=self.versions.image_hash_feature_version,
            algorithm_version=self.versions.image_hash_algorithm_version,
            source_kind="thumbnail_asset",
            source_hash=asset_sha,
            source_ref=asset_sha,
            thumbnail_asset_sha256=asset_sha,
            thumbnail_observation_id=int(observation["id"]),
            result=hash_result,
            extracted_at=timestamp,
            confidence=None,
            provenance={
                **base_provenance,
                "algorithm": "dhash",
                "parameters": {"grid_width": 9, "grid_height": 8, "resample": "LANCZOS"},
            },
        )
        color_feature = self.features.save_feature(
            video_id=video_id,
            feature_type=FEATURE_IMAGE_COLOR_STATS,
            feature_version=self.versions.image_color_feature_version,
            algorithm_version=self.versions.image_color_algorithm_version,
            source_kind="thumbnail_asset",
            source_hash=asset_sha,
            source_ref=asset_sha,
            thumbnail_asset_sha256=asset_sha,
            thumbnail_observation_id=int(observation["id"]),
            result=color_result,
            extracted_at=timestamp,
            confidence=None,
            provenance={
                **base_provenance,
                "algorithm": "pillow_image_stat",
                "parameters": {
                    "rgb_conversion": "PIL convert('RGB')",
                    "hsv_conversion": "PIL convert('HSV')",
                    "luma_conversion": "PIL convert('L')",
                    "rounding_decimals": 6,
                },
            },
        )
        return ExtractionOutcome(
            video_id=video_id,
            status="extracted",
            source_kind="thumbnail_asset",
            source_hash=asset_sha,
            source_ref=asset_sha,
            observation_id=int(observation["id"]),
            features=(hash_feature, color_feature),
            vision_adapter_status=adapter_status,
        )

    def _resolve_metadata_snapshot(
        self,
        video_id: str,
        *,
        snapshot_id: int | None,
        timestamp: datetime,
    ) -> VideoMetadataSnapshot | None:
        with self.db.session() as session:
            if session.get(Video, video_id) is None:
                raise LookupError(f"Video {video_id} does not exist")
            statement = select(
                VideoMetadataSnapshot
            ).where(
                VideoMetadataSnapshot.video_id == video_id,
                VideoMetadataSnapshot.captured_at <= timestamp,
            )
            if snapshot_id is not None:
                statement = statement.where(VideoMetadataSnapshot.id == int(snapshot_id))
            row = session.scalars(
                statement.order_by(
                    VideoMetadataSnapshot.captured_at.desc(),
                    VideoMetadataSnapshot.id.desc(),
                ).limit(1)
            ).first()
            if row is None:
                if snapshot_id is not None:
                    raise FeatureExtractionError(
                        f"metadata snapshot {snapshot_id} is not available for this "
                        "video at or before extracted_at",
                        code="metadata_snapshot_not_found",
                        retryable=False,
                    )
                return None
            # Detach the factual fields needed by extraction before closing.
            return VideoMetadataSnapshot(
                id=row.id,
                video_id=row.video_id,
                run_id=row.run_id,
                captured_at=row.captured_at,
                format=row.format,
                format_is_estimate=row.format_is_estimate,
                default_language=row.default_language,
                default_audio_language=row.default_audio_language,
                category_id=row.category_id,
                duration_seconds=row.duration_seconds,
                title=row.title,
                tags=list(row.tags) if row.tags is not None else None,
                description=row.description,
                topic_categories=(
                    list(row.topic_categories)
                    if row.topic_categories is not None
                    else None
                ),
                channel_id=row.channel_id,
            )

    def extract_metadata_features(
        self,
        video_id: str,
        *,
        snapshot_id: int | None = None,
        extracted_at: datetime | None = None,
    ) -> ExtractionOutcome:
        if not isinstance(video_id, str) or not video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        timestamp = to_utc(extracted_at) if extracted_at is not None else self._now()
        if snapshot_id is not None:
            if isinstance(snapshot_id, bool) or not isinstance(snapshot_id, int) or snapshot_id < 1:
                raise ValueError("snapshot_id must be a positive integer")
        snapshot = self._resolve_metadata_snapshot(
            video_id, snapshot_id=snapshot_id, timestamp=timestamp
        )
        if snapshot is None:
            return ExtractionOutcome(
                video_id=video_id,
                status="skipped_missing_source",
                source_kind="metadata_snapshot",
                reason="no metadata snapshot at or before extracted_at",
            )
        content = _metadata_snapshot_content(snapshot)
        source_hash = hashlib.sha256(_canonical_json(content)).hexdigest()
        title_stats = compute_text_stats(snapshot.title)
        description_stats = compute_text_stats(snapshot.description)
        result = {
            "title_char_count": title_stats["char_count"],
            "title_word_count": title_stats["word_count"],
            "title_line_count": title_stats["line_count"],
            "description_char_count": description_stats["char_count"],
            "description_word_count": description_stats["word_count"],
            "description_line_count": description_stats["line_count"],
            "tags_count": None if snapshot.tags is None else len(snapshot.tags),
            "topic_categories_count": (
                None
                if snapshot.topic_categories is None
                else len(snapshot.topic_categories)
            ),
        }
        result.update(
            content_metadata_signals(
                snapshot.title,
                snapshot.description,
                snapshot.tags,
                snapshot.category_id,
            )
        )
        captured_at = to_utc(snapshot.captured_at)
        saved = self.features.save_feature(
            video_id=video_id,
            feature_type=FEATURE_METADATA_TEXT_STATS,
            feature_version=self.versions.metadata_text_feature_version,
            algorithm_version=self.versions.metadata_text_algorithm_version,
            source_kind="metadata_snapshot",
            source_hash=source_hash,
            source_ref=str(snapshot.id),
            result=result,
            extracted_at=timestamp,
            input_as_of=captured_at,
            confidence=None,
            provenance={
                "feature_class": "factual",
                "interpretation": None,
                "algorithm": "unicode_text_stats",
                "parameters": {
                    "word_split": "str.split() whitespace tokens",
                    "line_split": "str.splitlines()",
                    "unknown_metadata": "NULL preserved as null, never fabricated as 0",
                },
                "metadata_snapshot_id": int(snapshot.id),
                "snapshot_captured_at": captured_at.isoformat(),
                "fields_used": sorted(content.keys()),
            },
        )
        saved_features = [saved]
        with self.db.session() as session:
            transcript = session.scalars(
                select(VideoTranscript)
                .where(
                    VideoTranscript.video_id == video_id,
                    VideoTranscript.captured_at <= timestamp,
                )
                .order_by(VideoTranscript.captured_at.desc(), VideoTranscript.id.desc())
                .limit(1)
            ).first()
        if transcript is not None and transcript.text:
            narrative = transcript_signals(transcript.text, transcript.segments)
            if narrative:
                transcript_captured = to_utc(transcript.captured_at)
                transcript_hash = hashlib.sha256(
                    transcript.text.encode("utf-8")
                ).hexdigest()
                transcript_feature = self.features.save_feature(
                    video_id=video_id,
                    feature_type=FEATURE_TRANSCRIPT_NARRATIVE_SIGNALS,
                    feature_version="narrative-v1",
                    algorithm_version="lexical-narrative-1.0",
                    source_kind="content_artifact",
                    source_hash=transcript_hash,
                    source_ref=str(transcript.id),
                    result=narrative,
                    extracted_at=timestamp,
                    input_as_of=transcript_captured,
                    confidence=None,
                    provenance={
                        "feature_class": "factual",
                        "interpretation": None,
                        "analysis_method": "lexical_structural_heuristics",
                        "limitations": [
                            "no_semantic_model",
                            "language_dependent_lexicons",
                            "transcript_source_must_be_authorized",
                        ],
                        "transcript_id": int(transcript.id),
                        "transcript_source": transcript.source,
                        "transcript_language": transcript.language,
                        "transcript_captured_at": transcript_captured.isoformat(),
                    },
                )
                saved_features.append(transcript_feature)
        return ExtractionOutcome(
            video_id=video_id,
            status="extracted",
            source_kind="metadata_snapshot",
            source_hash=source_hash,
            source_ref=str(snapshot.id),
            snapshot_id=int(snapshot.id),
            features=tuple(saved_features),
            vision_adapter_status="not_applicable",
        )


__all__ = [
    "AssetIntegrityError",
    "CONTENT_OBSERVATION_STATUSES",
    "ExtractionOutcome",
    "ExtractionVersions",
    "FEATURE_IMAGE_COLOR_STATS",
    "FEATURE_IMAGE_PERCEPTUAL_HASH",
    "FEATURE_METADATA_TEXT_STATS",
    "FEATURE_TRANSCRIPT_NARRATIVE_SIGNALS",
    "FeatureExtractionError",
    "FeatureExtractionService",
    "compute_color_stats",
    "compute_dhash",
    "compute_text_stats",
]
