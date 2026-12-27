"""Versioned, append-only feature storage foundation (Stage 8.1).

No OCR, perceptual hashing, embeddings or visual classifiers are implemented
here. The store only persists their future results with version, provenance,
source linkage and as-of visibility rules.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from datetime import datetime

from sqlalchemy import func, insert, select

from discovery.database.models import (
    ThumbnailAsset,
    Video,
    VideoFeatureRecord,
    VideoThumbnailObservation,
)
from discovery.timeutils import to_utc, utc_now

_THUMBNAIL_CONTENT_STATUSES = ("available", "not_modified")
_OBSERVATIONS = VideoThumbnailObservation.__table__

FEATURE_SOURCE_KINDS = (
    "thumbnail_asset",
    "metadata_snapshot",
    "video_snapshot",
    "content_artifact",
    "external",
    "manual",
)
FEATURE_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FEATURES = VideoFeatureRecord.__table__


class FeatureStorageError(ValueError):
    """Invalid feature metadata/result."""


class FeatureConflictError(FeatureStorageError):
    """Same feature version/source produced a different result."""


def _canonical_json_bytes(value: object, *, field_name: str) -> bytes:
    try:
        serialized = json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise FeatureStorageError(
            f"{field_name} must be a finite JSON-serializable value"
        ) from exc
    if serialized is None:  # pragma: no cover - defensive
        raise FeatureStorageError(f"{field_name} is not JSON-serializable")
    return serialized.encode("utf-8")


def _validate_result_hash(result: object) -> tuple[object, str]:
    encoded = _canonical_json_bytes(result, field_name="result")
    return result, hashlib.sha256(encoded).hexdigest()


class FeatureStore:
    """Persistence API for immutable video feature records."""

    def __init__(self, database, *, clock: Callable[[], datetime] = utc_now) -> None:
        self.db = database
        self._clock = clock

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def save_feature(
        self,
        *,
        video_id: str,
        feature_type: str,
        feature_version: str,
        algorithm_version: str,
        source_kind: str,
        source_hash: str,
        result: object,
        source_ref: str | None = None,
        thumbnail_asset_sha256: str | None = None,
        thumbnail_observation_id: int | None = None,
        extracted_at: datetime | None = None,
        input_as_of: datetime | None = None,
        confidence: float | None = None,
        provenance: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Persist one feature row or return the identical existing row.

        Historical-time rules:

        * ``extracted_at`` must not precede ``input_as_of``;
        * a ``thumbnail_asset`` feature must link a successful observation of
          the same video/asset;
        * ``input_as_of`` for a thumbnail feature cannot precede the asset's
          first successful observation and cannot follow ``extracted_at``;
        * for other sources an unknown ``input_as_of`` is stored with
          ``strict_as_of_eligible=False``: the row remains available for
          non-historical reads but is excluded from every ``as_of`` query.

        Uniqueness is ``(video_id, feature_type, feature_version,
        algorithm_version, source_hash)``. A changed algorithm/version or changed
        source creates a new row. Re-saving the same key with a different result
        raises :class:`FeatureConflictError` instead of silently overwriting.
        """

        if not isinstance(video_id, str) or not video_id.strip():
            raise FeatureStorageError("video_id must be a non-empty string")
        if not isinstance(feature_type, str) or not FEATURE_TYPE_RE.fullmatch(feature_type):
            raise FeatureStorageError(
                "feature_type must match ^[a-z][a-z0-9_]{1,63}$"
            )
        for name, value in (
            ("feature_version", feature_version),
            ("algorithm_version", algorithm_version),
        ):
            if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
                raise FeatureStorageError(
                    f"{name} must be 1-64 characters of letters, digits, '.', '_' or '-'"
                )
        if source_kind not in FEATURE_SOURCE_KINDS:
            raise FeatureStorageError(
                "source_kind must be one of: " + ", ".join(FEATURE_SOURCE_KINDS)
            )
        if not isinstance(source_hash, str) or not _SHA256_RE.fullmatch(source_hash):
            raise FeatureStorageError("source_hash must be a lowercase SHA-256 hex digest")
        if source_ref is not None:
            if not isinstance(source_ref, str) or not source_ref or len(source_ref) > 160:
                raise FeatureStorageError("source_ref must be a non-empty string up to 160 chars")
        if thumbnail_asset_sha256 is not None:
            if not isinstance(thumbnail_asset_sha256, str) or not _SHA256_RE.fullmatch(
                thumbnail_asset_sha256
            ):
                raise FeatureStorageError(
                    "thumbnail_asset_sha256 must be a lowercase SHA-256 hex digest"
                )
        if source_kind == "thumbnail_asset":
            if thumbnail_asset_sha256 is None:
                raise FeatureStorageError(
                    "thumbnail_asset source requires thumbnail_asset_sha256"
                )
            if source_hash != thumbnail_asset_sha256:
                raise FeatureStorageError(
                    "source_hash must equal thumbnail_asset_sha256 for thumbnail features"
                )
            if (
                isinstance(thumbnail_observation_id, bool)
                or not isinstance(thumbnail_observation_id, int)
                or thumbnail_observation_id < 1
            ):
                raise FeatureStorageError(
                    "thumbnail_asset source requires thumbnail_observation_id"
                )
            if source_ref is None:
                source_ref = thumbnail_asset_sha256
        elif thumbnail_asset_sha256 is not None:
            raise FeatureStorageError(
                "thumbnail_asset_sha256 is only allowed with source_kind='thumbnail_asset'"
            )
        elif thumbnail_observation_id is not None:
            raise FeatureStorageError(
                "thumbnail_observation_id is only allowed with source_kind='thumbnail_asset'"
            )
        if confidence is not None:
            if (
                isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not math.isfinite(float(confidence))
                or not 0.0 <= float(confidence) <= 1.0
            ):
                raise FeatureStorageError("confidence must be NULL or a number in [0, 1]")
            confidence = float(confidence)
        provenance_payload: dict[str, object] | None = None
        if provenance is not None:
            if not isinstance(provenance, Mapping):
                raise FeatureStorageError("provenance must be a JSON object or NULL")
            provenance_payload = dict(provenance)
            _canonical_json_bytes(provenance_payload, field_name="provenance")
        timestamp = to_utc(extracted_at) if extracted_at is not None else self._now()
        input_time = to_utc(input_as_of) if input_as_of is not None else None
        if input_time is not None and input_time > timestamp:
            raise FeatureStorageError("input_as_of must not be later than extracted_at")
        if source_kind != "thumbnail_asset":
            # Unknown source availability time is allowed for storage, but the
            # record is explicitly not eligible for strict as_of queries.
            strict_as_of_eligible = input_time is not None
        else:
            strict_as_of_eligible = True
        stored_result, result_hash = _validate_result_hash(result)

        connection = self.db.engine.connect()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                video_exists = connection.execute(
                    select(Video.__table__.c.video_id).where(
                        Video.__table__.c.video_id == video_id
                    )
                ).first()
                if video_exists is None:
                    raise LookupError(f"Video {video_id} does not exist")
                if thumbnail_asset_sha256 is not None:
                    asset_exists = connection.execute(
                        select(ThumbnailAsset.__table__.c.sha256).where(
                            ThumbnailAsset.__table__.c.sha256 == thumbnail_asset_sha256
                        )
                    ).first()
                    if asset_exists is None:
                        raise LookupError(
                            f"Thumbnail asset {thumbnail_asset_sha256} does not exist"
                        )
                    observation = (
                        connection.execute(
                            select(_OBSERVATIONS).where(
                                _OBSERVATIONS.c.id == int(thumbnail_observation_id),
                                _OBSERVATIONS.c.video_id == video_id,
                                _OBSERVATIONS.c.asset_sha256 == thumbnail_asset_sha256,
                                _OBSERVATIONS.c.status.in_(
                                    _THUMBNAIL_CONTENT_STATUSES
                                ),
                            )
                        )
                        .mappings()
                        .first()
                    )
                    if observation is None:
                        raise LookupError(
                            f"Thumbnail observation {thumbnail_observation_id} does not "
                            "confirm this video/asset with a successful content status"
                        )
                    observed_at = observation["observed_at"]
                    if not isinstance(observed_at, datetime):
                        raise FeatureStorageError(
                            "thumbnail observation has no valid observed_at"
                        )
                    observed_at = to_utc(observed_at)
                    if observed_at > timestamp:
                        raise FeatureStorageError(
                            "extracted_at must not precede the linked thumbnail observation"
                        )
                    first_observed = (
                        connection.execute(
                            select(_OBSERVATIONS.c.observed_at)
                            .where(
                                _OBSERVATIONS.c.video_id == video_id,
                                _OBSERVATIONS.c.asset_sha256 == thumbnail_asset_sha256,
                                _OBSERVATIONS.c.status.in_(
                                    _THUMBNAIL_CONTENT_STATUSES
                                ),
                            )
                            .order_by(
                                _OBSERVATIONS.c.observed_at.asc(),
                                _OBSERVATIONS.c.id.asc(),
                            )
                            .limit(1)
                        )
                        .scalars()
                        .first()
                    )
                    if first_observed is None:
                        raise FeatureStorageError(
                            "thumbnail asset has no successful content observation"
                        )
                    first_observed_at = to_utc(first_observed)
                    if input_time is None:
                        input_time = first_observed_at
                    if input_time < first_observed_at:
                        raise FeatureStorageError(
                            "input_as_of precedes the first observation of the thumbnail asset"
                        )
                    if input_time > timestamp:
                        raise FeatureStorageError(
                            "input_as_of must not be later than extracted_at"
                        )
                existing = (
                    connection.execute(
                        select(_FEATURES).where(
                            _FEATURES.c.video_id == video_id,
                            _FEATURES.c.feature_type == feature_type,
                            _FEATURES.c.feature_version == feature_version,
                            _FEATURES.c.algorithm_version == algorithm_version,
                            _FEATURES.c.source_hash == source_hash,
                        )
                    )
                    .mappings()
                    .first()
                )
                if existing is not None:
                    if existing["result_hash"] != result_hash:
                        raise FeatureConflictError(
                            "feature already exists with the same version/source "
                            "but a different result; bump feature_version or algorithm_version"
                        )
                    row = dict(existing)
                    connection.commit()
                    return {"created": False, **row}
                values = {
                    "video_id": video_id,
                    "feature_type": feature_type,
                    "feature_version": feature_version,
                    "algorithm_version": algorithm_version,
                    "source_kind": source_kind,
                    "source_ref": source_ref,
                    "source_hash": source_hash,
                    "thumbnail_asset_sha256": thumbnail_asset_sha256,
                    "thumbnail_observation_id": thumbnail_observation_id,
                    "extracted_at": timestamp,
                    "input_as_of": input_time,
                    "strict_as_of_eligible": strict_as_of_eligible,
                    "confidence": confidence,
                    "result": stored_result,
                    "result_hash": result_hash,
                    "provenance": provenance_payload,
                }
                result_proxy = connection.execute(insert(_FEATURES).values(**values))
                feature_id = result_proxy.inserted_primary_key[0]
                row = dict(
                    connection.execute(
                        select(_FEATURES).where(_FEATURES.c.id == int(feature_id))
                    )
                    .mappings()
                    .one()
                )
                connection.commit()
                return {"created": True, **row}
            except BaseException:
                connection.rollback()
                raise
        finally:
            connection.close()

    def get_feature(self, feature_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            row = session.get(VideoFeatureRecord, int(feature_id))
            if row is None:
                return None
            return {column.name: getattr(row, column.name) for column in row.__table__.columns}

    def get_latest_feature(
        self,
        video_id: str,
        feature_type: str,
        *,
        as_of: datetime | None = None,
        feature_version: str | None = None,
        algorithm_version: str | None = None,
    ) -> dict[str, object] | None:
        """Return the newest visible feature for a video/type.

        ``as_of`` filters both extraction time and source availability time, so
        a feature extracted in the future (or from future source data) is never
        returned for a historical cut.
        """

        statement = select(VideoFeatureRecord).where(
            VideoFeatureRecord.video_id == video_id,
            VideoFeatureRecord.feature_type == feature_type,
        )
        if feature_version is not None:
            statement = statement.where(
                VideoFeatureRecord.feature_version == feature_version
            )
        if algorithm_version is not None:
            statement = statement.where(
                VideoFeatureRecord.algorithm_version == algorithm_version
            )
        if as_of is not None:
            cutoff = to_utc(as_of)
            statement = statement.where(
                VideoFeatureRecord.strict_as_of_eligible.is_(True),
                VideoFeatureRecord.extracted_at <= cutoff,
                VideoFeatureRecord.input_as_of.is_not(None),
                VideoFeatureRecord.input_as_of <= cutoff,
            )
        statement = statement.order_by(
            VideoFeatureRecord.extracted_at.desc(),
            VideoFeatureRecord.id.desc(),
        ).limit(1)
        with self.db.session() as session:
            row = session.scalars(statement).first()
            if row is None:
                return None
            return {column.name: getattr(row, column.name) for column in row.__table__.columns}

    def list_features(
        self,
        *,
        video_id: str | None = None,
        feature_type: str | None = None,
        thumbnail_asset_sha256: str | None = None,
        as_of: datetime | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        statement = select(VideoFeatureRecord)
        if video_id is not None:
            statement = statement.where(VideoFeatureRecord.video_id == video_id)
        if feature_type is not None:
            statement = statement.where(
                VideoFeatureRecord.feature_type == feature_type
            )
        if thumbnail_asset_sha256 is not None:
            statement = statement.where(
                VideoFeatureRecord.thumbnail_asset_sha256 == thumbnail_asset_sha256
            )
        if as_of is not None:
            cutoff = to_utc(as_of)
            statement = statement.where(
                VideoFeatureRecord.strict_as_of_eligible.is_(True),
                VideoFeatureRecord.extracted_at <= cutoff,
                VideoFeatureRecord.input_as_of.is_not(None),
                VideoFeatureRecord.input_as_of <= cutoff,
            )
        statement = statement.order_by(
            VideoFeatureRecord.extracted_at.asc(),
            VideoFeatureRecord.id.asc(),
        ).limit(limit)
        with self.db.session() as session:
            rows = session.scalars(statement).all()
            return [
                {column.name: getattr(row, column.name) for column in row.__table__.columns}
                for row in rows
            ]

    def count_features(
        self,
        *,
        video_id: str | None = None,
        feature_type: str | None = None,
    ) -> int:
        statement = select(func.count()).select_from(VideoFeatureRecord)
        if video_id is not None:
            statement = statement.where(VideoFeatureRecord.video_id == video_id)
        if feature_type is not None:
            statement = statement.where(
                VideoFeatureRecord.feature_type == feature_type
            )
        with self.db.session() as session:
            return int(session.scalar(statement) or 0)


__all__ = [
    "FEATURE_SOURCE_KINDS",
    "FeatureConflictError",
    "FeatureStorageError",
    "FeatureStore",
]
