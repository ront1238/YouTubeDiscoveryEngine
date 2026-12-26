from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime
from typing import Any

from sqlalchemy import select

from discovery.ai.confidence import compute_evidence_confidence
from discovery.ai.contracts import (
    AnalysisTarget,
    EvidenceBundle,
    EvidenceReference,
)
from discovery.database.models import (
    AnalyticsRun,
    ChannelMetadataSnapshot,
    ChannelSnapshot,
    Opportunity,
    OpportunityRun,
    Trend,
    TrendGroupVideo,
    TrendRun,
    VideoMetadataSnapshot,
    VideoMetric,
    VideoSnapshot,
)
from discovery.database.repository import Repository
from discovery.timeutils import to_utc

EVIDENCE_ALGORITHM_VERSION = "stage6-evidence-v1"

TREND_METRIC_FIELDS: tuple[tuple[str, str], ...] = (
    ("trend_score", "score"),
    ("content_growth_score", "score"),
    ("view_growth_score", "views_growth"),
    ("channel_spread_score", "score"),
    ("outlier_density_score", "score"),
    ("recency_score", "score"),
    ("data_confidence_score", "score"),
    ("videos_count", "count"),
    ("total_videos", "count"),
    ("channels_count", "count"),
    ("total_channels", "count"),
    ("new_channels_count", "count"),
    ("publication_rate_per_day", "publications_per_day"),
    ("publication_growth_ratio", "ratio"),
    ("median_views_per_day", "views_per_day"),
    ("median_views_per_day_change_ratio", "ratio"),
    ("median_velocity_per_hour", "velocity_per_hour"),
    ("outlier_density", "ratio"),
    ("high_velocity_count", "count"),
    ("high_acceleration_count", "count"),
    ("outlier_count", "count"),
)


def _json_safe(value: object) -> object:
    if isinstance(value, datetime):
        return to_utc(value).isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _canonical_json(value: object) -> str:
    return json.dumps(
        _json_safe(value),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def compute_evidence_fingerprint(
    *,
    target: AnalysisTarget,
    as_of: datetime,
    trend_id: int | None,
    trend_run_id: int | None,
    opportunity_id: int | None,
    opportunity_run_id: int | None,
    analytics_run_id: int | None,
    video_ids: list[str],
    video_snapshot_ids: list[int],
    metadata_snapshot_ids: list[int],
    channel_snapshot_ids: list[int],
    channel_metadata_snapshot_ids: list[int],
    evidence: list[EvidenceReference],
) -> str:
    payload = {
        "target": target.model_dump(),
        "as_of": to_utc(as_of).isoformat(),
        "trend_id": trend_id,
        "trend_run_id": trend_run_id,
        "opportunity_id": opportunity_id,
        "opportunity_run_id": opportunity_run_id,
        "analytics_run_id": analytics_run_id,
        "video_ids": sorted(video_ids),
        "video_snapshot_ids": sorted(set(video_snapshot_ids)),
        "metadata_snapshot_ids": sorted(set(metadata_snapshot_ids)),
        "channel_snapshot_ids": sorted(set(channel_snapshot_ids)),
        "channel_metadata_snapshot_ids": sorted(set(channel_metadata_snapshot_ids)),
        "evidence": [
            item.model_dump()
            for item in sorted(evidence, key=lambda ref: ref.evidence_id)
        ],
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _refresh_fingerprint(bundle: EvidenceBundle) -> EvidenceBundle:
    fingerprint = compute_evidence_fingerprint(
        target=bundle.target,
        as_of=bundle.as_of,
        trend_id=bundle.trend_id,
        trend_run_id=bundle.trend_run_id,
        opportunity_id=bundle.opportunity_id,
        opportunity_run_id=bundle.opportunity_run_id,
        analytics_run_id=bundle.analytics_run_id,
        video_ids=bundle.video_ids,
        video_snapshot_ids=bundle.video_snapshot_ids,
        metadata_snapshot_ids=bundle.metadata_snapshot_ids,
        channel_snapshot_ids=bundle.channel_snapshot_ids,
        channel_metadata_snapshot_ids=bundle.channel_metadata_snapshot_ids,
        evidence=bundle.evidence,
    )
    payload = bundle.model_dump()
    payload["evidence_fingerprint"] = fingerprint
    return EvidenceBundle.model_validate(payload)


def merge_evidence(
    bundle: EvidenceBundle, extra_evidence: list[EvidenceReference]
) -> EvidenceBundle:
    """Append unique derived evidence references and refresh the fingerprint."""

    existing_ids = {item.evidence_id for item in bundle.evidence}
    merged = list(bundle.evidence)
    for reference in extra_evidence:
        if reference.evidence_id in existing_ids:
            continue
        merged.append(reference)
        existing_ids.add(reference.evidence_id)
    payload = bundle.model_dump()
    payload["evidence"] = [item.model_dump() for item in merged]
    updated = EvidenceBundle.model_validate(payload)
    return _refresh_fingerprint(updated)


class EvidenceBuilder:
    """Build a deterministic, point-in-time EvidenceBundle for Stage 6."""

    def __init__(self, repository: Repository, *, clock=None) -> None:
        self.repository = repository
        self.db = repository.db
        self._clock = clock if clock is not None else repository.now

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def build(
        self,
        target_type: str,
        target_id: int | str,
        *,
        as_of: datetime | None = None,
    ) -> EvidenceBundle:
        if target_type == "trend":
            return self.build_trend(target_id, as_of=as_of)
        if target_type == "opportunity":
            return self.build_opportunity(target_id, as_of=as_of)
        raise ValueError("EvidenceBuilder supports target types: trend, opportunity")

    def build_trend(
        self, trend_id: int, *, as_of: datetime | None = None
    ) -> EvidenceBundle:
        if isinstance(trend_id, bool) or not isinstance(trend_id, int) or trend_id < 1:
            raise ValueError("trend_id must be a positive integer")
        calculated_at = self._now()
        requested_as_of = to_utc(as_of) if as_of is not None else calculated_at
        if requested_as_of > calculated_at:
            raise ValueError("as_of must not be in the future relative to calculation time")
        with self.db.session() as session:
            trend = session.get(Trend, trend_id)
            if trend is None:
                raise LookupError(f"Trend {trend_id} not found")
            trend_run = session.get(TrendRun, trend.trend_run_id)
            if trend_run is None:
                raise LookupError(f"Trend run {trend.trend_run_id} does not exist")
            if to_utc(trend_run.as_of) > requested_as_of:
                raise ValueError(
                    "requested as_of is earlier than the stored trend run as_of; "
                    "future trend data cannot be used"
                )
            opportunity = session.scalar(
                select(Opportunity)
                .join(OpportunityRun, Opportunity.opportunity_run_id == OpportunityRun.id)
                .where(
                    Opportunity.trend_id == trend_id,
                    OpportunityRun.as_of <= requested_as_of,
                )
                .order_by(OpportunityRun.as_of.desc(), Opportunity.id.desc())
                .limit(1)
            )
            return self._build_from_models(
                session,
                target=AnalysisTarget(
                    type="trend",
                    id=str(trend.id),
                    key=trend.trend_key,
                    label=trend.label,
                ),
                trend=trend,
                trend_run=trend_run,
                opportunity=opportunity,
                as_of=requested_as_of,
                calculated_at=calculated_at,
            )

    def build_opportunity(
        self, opportunity_id: int, *, as_of: datetime | None = None
    ) -> EvidenceBundle:
        if (
            isinstance(opportunity_id, bool)
            or not isinstance(opportunity_id, int)
            or opportunity_id < 1
        ):
            raise ValueError("opportunity_id must be a positive integer")
        calculated_at = self._now()
        requested_as_of = to_utc(as_of) if as_of is not None else calculated_at
        if requested_as_of > calculated_at:
            raise ValueError("as_of must not be in the future relative to calculation time")
        with self.db.session() as session:
            opportunity = session.get(Opportunity, opportunity_id)
            if opportunity is None:
                raise LookupError(f"Opportunity {opportunity_id} not found")
            opportunity_run = session.get(
                OpportunityRun, opportunity.opportunity_run_id
            )
            if opportunity_run is None:
                raise LookupError(
                    f"Opportunity run {opportunity.opportunity_run_id} does not exist"
                )
            if to_utc(opportunity_run.as_of) > requested_as_of:
                raise ValueError(
                    "requested as_of is earlier than the stored opportunity run as_of; "
                    "future opportunity data cannot be used"
                )
            trend = session.get(Trend, opportunity.trend_id)
            if trend is None:
                raise LookupError(f"Trend {opportunity.trend_id} does not exist")
            trend_run = session.get(TrendRun, trend.trend_run_id)
            if trend_run is None:
                raise LookupError(f"Trend run {trend.trend_run_id} does not exist")
            if to_utc(trend_run.as_of) > requested_as_of:
                raise ValueError(
                    "requested as_of is earlier than the associated trend run as_of; "
                    "future trend data cannot be used"
                )
            return self._build_from_models(
                session,
                target=AnalysisTarget(
                    type="opportunity",
                    id=str(opportunity.id),
                    key=f"opportunity:{opportunity.id}:{opportunity.trend_key}",
                    label=opportunity.label,
                ),
                trend=trend,
                trend_run=trend_run,
                opportunity=opportunity,
                as_of=requested_as_of,
                calculated_at=calculated_at,
            )

    def _build_from_models(
        self,
        session,
        *,
        target: AnalysisTarget,
        trend: Trend,
        trend_run: TrendRun,
        opportunity: Opportunity | None,
        as_of: datetime,
        calculated_at: datetime,
    ) -> EvidenceBundle:
        limitations: list[str] = [
            "Video descriptions are excluded from the Stage 6 MVP.",
            "Evidence is limited to stored YouTube metadata and statistics snapshots; "
            "plot, editing, visual mechanics, humor, script and production process "
            "cannot be inferred from metadata.",
            "All evidence is bounded by as_of; snapshots captured after as_of are excluded.",
            "Correlation and descriptive comparisons are not causal evidence or "
            "statistical significance tests unless explicitly computed.",
        ]
        opportunity_run: OpportunityRun | None = None
        if opportunity is not None:
            opportunity_run = session.get(
                OpportunityRun, opportunity.opportunity_run_id
            )
            if opportunity_run is not None and to_utc(opportunity_run.as_of) > as_of:
                opportunity = None
                opportunity_run = None
                limitations.append(
                    "Opportunity information was excluded because its run as_of is after "
                    "the requested as_of."
                )
        if opportunity is None:
            limitations.append(
                "No opportunity record available at as_of; evidence confidence uses fallback "
                "components."
            )

        members = list(
            session.scalars(
                select(TrendGroupVideo)
                .where(TrendGroupVideo.trend_id == trend.id)
                .order_by(TrendGroupVideo.video_id.asc())
            ).all()
        )
        member_by_video = {member.video_id: member for member in members}
        video_ids = sorted(member_by_video)

        metadata_by_video: dict[str, VideoMetadataSnapshot] = {}
        metadata_sources: dict[str, str] = {}
        if video_ids:
            for batch_start in range(0, len(video_ids), 500):
                batch = video_ids[batch_start:batch_start + 500]
                for snapshot in session.scalars(
                    select(VideoMetadataSnapshot)
                    .where(
                        VideoMetadataSnapshot.video_id.in_(batch),
                        VideoMetadataSnapshot.captured_at <= as_of,
                    )
                    .order_by(
                        VideoMetadataSnapshot.video_id.asc(),
                        VideoMetadataSnapshot.captured_at.asc(),
                        VideoMetadataSnapshot.id.asc(),
                    )
                ).all():
                    metadata_by_video[snapshot.video_id] = snapshot
                    metadata_sources[snapshot.video_id] = (
                        f"video_metadata_snapshots[{snapshot.id}]"
                    )

        video_snapshots_by_video: dict[str, list[VideoSnapshot]] = {}
        if video_ids:
            for batch_start in range(0, len(video_ids), 500):
                batch = video_ids[batch_start:batch_start + 500]
                for snapshot in session.scalars(
                    select(VideoSnapshot)
                    .where(
                        VideoSnapshot.video_id.in_(batch),
                        VideoSnapshot.captured_at <= as_of,
                    )
                    .order_by(
                        VideoSnapshot.video_id.asc(),
                        VideoSnapshot.captured_at.asc(),
                        VideoSnapshot.id.asc(),
                    )
                ).all():
                    video_snapshots_by_video.setdefault(snapshot.video_id, []).append(snapshot)

        metrics_by_video: dict[str, VideoMetric] = {}
        analytics_run_ids: set[int] = set()
        if video_ids:
            for batch_start in range(0, len(video_ids), 500):
                batch = video_ids[batch_start:batch_start + 500]
                rows = session.execute(
                    select(VideoMetric, AnalyticsRun)
                    .join(AnalyticsRun, VideoMetric.analytics_run_id == AnalyticsRun.id)
                    .where(
                        VideoMetric.video_id.in_(batch),
                        AnalyticsRun.as_of <= as_of,
                    )
                    .order_by(
                        AnalyticsRun.as_of.desc(),
                        AnalyticsRun.id.desc(),
                        VideoMetric.id.desc(),
                    )
                ).all()
                for metric, run in rows:
                    if metric.video_id not in metrics_by_video:
                        metrics_by_video[metric.video_id] = metric
                        analytics_run_ids.add(int(run.id))

        # Resolve historical metadata per video. Current `videos` table metadata is
        # never used for an explicit historical analysis without a snapshot.
        video_samples: list[dict[str, Any]] = []
        metadata_snapshot_ids_used: set[int] = set()
        video_snapshot_ids_used: set[int] = set()
        latest_video_snapshot_at: datetime | None = None
        for video_id in video_ids:
            member = member_by_video[video_id]
            metadata = metadata_by_video.get(video_id)
            metric = metrics_by_video.get(video_id)
            snapshots = video_snapshots_by_video.get(video_id, [])
            latest_snapshot = snapshots[-1] if snapshots else None
            if metadata is not None:
                metadata_snapshot_id = int(metadata.id)
                metadata_snapshot_ids_used.add(metadata_snapshot_id)
                title = metadata.title
                video_format = metadata.format or "unknown"
                format_is_estimate = bool(metadata.format_is_estimate)
                default_language = metadata.default_language
                default_audio_language = metadata.default_audio_language
                category_id = metadata.category_id
                duration_seconds = metadata.duration_seconds
                channel_id = metadata.channel_id or member.channel_id
                tags = list(metadata.tags) if isinstance(metadata.tags, list) else metadata.tags
                metadata_source = metadata_sources[video_id]
            elif member.metadata_snapshot_id is not None:
                # The member references a metadata version that is not visible
                # at/before as_of. Never leak its stored fields into the bundle.
                metadata_snapshot_id = None
                title = None
                video_format = "unknown"
                format_is_estimate = True
                default_language = None
                default_audio_language = None
                category_id = None
                duration_seconds = None
                channel_id = member.channel_id
                tags = None
                metadata_source = f"trend_group_videos[{member.id}]:missing_metadata_snapshot"
                limitations.append(
                    f"Historical metadata snapshot {member.metadata_snapshot_id} for video "
                    f"{video_id} is unavailable at as_of; metadata treated as unknown."
                )
            else:
                metadata_snapshot_id = None
                # TrendGroupVideo stores historical member metadata captured at
                # the trend run as_of <= requested as_of; use it as a clearly
                # marked historical fallback only when no snapshot id is claimed.
                title = member.title
                video_format = member.format or "unknown"
                format_is_estimate = True
                default_language = member.default_language
                default_audio_language = member.default_audio_language
                category_id = member.category_id
                duration_seconds = member.duration_seconds
                channel_id = member.channel_id
                tags = None
                metadata_source = f"trend_group_videos[{member.id}]"
                limitations.append(
                    f"Historical metadata snapshot missing for video {video_id}; "
                    "trend member historical fallback used."
                )
            language = default_language or default_audio_language
            snapshot_by_id = {int(snapshot.id): snapshot for snapshot in snapshots}
            # TrendGroupVideo is historical metadata, but its snapshot id list must
            # still be filtered against rows actually captured <= as_of.
            member_snapshot_ids = sorted(
                {
                    int(item)
                    for item in (member.video_snapshot_ids or [])
                    if isinstance(item, int) and int(item) in snapshot_by_id
                }
            )
            snapshot_ids = sorted(
                set(member_snapshot_ids)
                | {int(snapshot.id) for snapshot in snapshots}
            )
            for snapshot in snapshots:
                video_snapshot_ids_used.add(int(snapshot.id))
                captured = to_utc(snapshot.captured_at)
                if latest_video_snapshot_at is None or captured > latest_video_snapshot_at:
                    latest_video_snapshot_at = captured

            published_at = to_utc(member.published_at)
            latest_views = (
                int(latest_snapshot.view_count)
                if latest_snapshot is not None and latest_snapshot.view_count is not None
                else member.latest_views
            )
            views_per_day = member.views_per_day
            if latest_views is not None:
                age_days = (as_of - published_at).total_seconds() / 86400.0
                if age_days > 0:
                    views_per_day = latest_views / age_days
            outlier = (
                metric.outlier
                if metric is not None and metric.outlier is not None
                else member.outlier
            )
            rapid_growth = (
                metric.rapid_growth
                if metric is not None and metric.rapid_growth is not None
                else member.rapid_growth
            )
            accelerating = (
                metric.accelerating
                if metric is not None and metric.accelerating is not None
                else member.accelerating
            )
            outlier_score = (
                metric.outlier_score
                if metric is not None and metric.outlier_score is not None
                else member.outlier_score
            )
            data_confidence = (
                float(metric.data_confidence)
                if metric is not None
                else (
                    float(member.data_confidence)
                    if member.data_confidence is not None
                    else None
                )
            )
            velocity_per_hour = (
                metric.velocity_per_hour
                if metric is not None and metric.velocity_per_hour is not None
                else member.velocity_per_hour
            )
            acceleration_direction = (
                metric.acceleration_direction
                if metric is not None
                else (member.acceleration_direction or "unknown")
            )
            video_samples.append(
                {
                    "video_id": video_id,
                    "channel_id": channel_id,
                    "title": title,
                    "format": video_format,
                    "format_is_estimate": format_is_estimate,
                    "default_language": default_language,
                    "default_audio_language": default_audio_language,
                    "language": language,
                    "category_id": category_id,
                    "duration_seconds": duration_seconds,
                    "tags": tags,
                    "published_at": published_at,
                    "latest_views": latest_views,
                    "views_per_day": views_per_day,
                    "velocity_per_hour": velocity_per_hour,
                    "acceleration_direction": acceleration_direction,
                    "rapid_growth": rapid_growth,
                    "accelerating": accelerating,
                    "outlier": outlier,
                    "outlier_score": outlier_score,
                    "data_confidence": data_confidence,
                    "metadata_snapshot_id": metadata_snapshot_id,
                    "metadata_source": metadata_source,
                    "video_snapshot_ids": snapshot_ids,
                    "video_snapshot_count": len(snapshots),
                    "latest_snapshot_at": (
                        to_utc(latest_snapshot.captured_at)
                        if latest_snapshot is not None
                        else None
                    ),
                    "latest_like_count": (
                        latest_snapshot.like_count if latest_snapshot is not None else None
                    ),
                    "latest_comment_count": (
                        latest_snapshot.comment_count
                        if latest_snapshot is not None
                        else None
                    ),
                    "analytics_metric_available": metric is not None,
                    "analytics_metric_id": int(metric.id) if metric is not None else None,
                    "analytics_run_id": int(metric.analytics_run_id) if metric is not None else None,
                    "insufficient_data": (
                        bool(metric.insufficient_data) if metric is not None else None
                    ),
                    "success": None,
                }
            )
            # Per-video evidence references with unique, stable IDs.
            metadata_value = {
                "title": title,
                "format": video_format,
                "format_is_estimate": format_is_estimate,
                "default_language": default_language,
                "default_audio_language": default_audio_language,
                "category_id": category_id,
                "duration_seconds": duration_seconds,
                "channel_id": channel_id,
                "tags": tags,
                "published_at": published_at.isoformat(),
            }
            # Evidence references are added below after all aggregate metadata.
            video_samples[-1]["_metadata_value"] = metadata_value
            video_samples[-1]["_stats_value"] = {
                "latest_views": latest_views,
                "views_per_day": views_per_day,
                "velocity_per_hour": velocity_per_hour,
                "acceleration_direction": acceleration_direction,
                "rapid_growth": rapid_growth,
                "accelerating": accelerating,
                "outlier": outlier,
                "outlier_score": outlier_score,
                "data_confidence": data_confidence,
                "snapshot_count": len(snapshots),
                "latest_snapshot_at": (
                    latest_snapshot.captured_at.isoformat()
                    if latest_snapshot is not None and latest_snapshot.captured_at
                    else None
                ),
            }

        # Channel samples bounded by as_of (historical metadata/statistics only).
        channel_ids = sorted(
            {
                str(sample["channel_id"])
                for sample in video_samples
                if sample.get("channel_id")
            }
        )
        channel_snapshot_by_channel: dict[str, ChannelSnapshot] = {}
        channel_metadata_by_channel: dict[str, ChannelMetadataSnapshot] = {}
        channel_snapshot_ids_used: set[int] = set()
        channel_metadata_snapshot_ids_used: set[int] = set()
        if channel_ids:
            for batch_start in range(0, len(channel_ids), 500):
                batch = channel_ids[batch_start:batch_start + 500]
                for snapshot in session.scalars(
                    select(ChannelSnapshot)
                    .where(
                        ChannelSnapshot.channel_id.in_(batch),
                        ChannelSnapshot.captured_at <= as_of,
                    )
                    .order_by(
                        ChannelSnapshot.channel_id.asc(),
                        ChannelSnapshot.captured_at.asc(),
                        ChannelSnapshot.id.asc(),
                    )
                ).all():
                    channel_snapshot_by_channel[snapshot.channel_id] = snapshot
                    channel_snapshot_ids_used.add(int(snapshot.id))
                for snapshot in session.scalars(
                    select(ChannelMetadataSnapshot)
                    .where(
                        ChannelMetadataSnapshot.channel_id.in_(batch),
                        ChannelMetadataSnapshot.captured_at <= as_of,
                    )
                    .order_by(
                        ChannelMetadataSnapshot.channel_id.asc(),
                        ChannelMetadataSnapshot.captured_at.asc(),
                        ChannelMetadataSnapshot.id.asc(),
                    )
                ).all():
                    channel_metadata_by_channel[snapshot.channel_id] = snapshot
                    channel_metadata_snapshot_ids_used.add(int(snapshot.id))

        videos_per_channel = Counter(
            str(sample["channel_id"])
            for sample in video_samples
            if sample.get("channel_id")
        )
        successful_per_channel: Counter[str] = Counter()
        for sample in video_samples:
            channel_id = sample.get("channel_id")
            if channel_id and (sample.get("outlier") is True or sample.get("rapid_growth") is True):
                successful_per_channel[str(channel_id)] += 1
        channel_samples: list[dict[str, Any]] = []
        for channel_id in channel_ids:
            channel_snapshot = channel_snapshot_by_channel.get(channel_id)
            channel_metadata = channel_metadata_by_channel.get(channel_id)
            channel_samples.append(
                {
                    "channel_id": channel_id,
                    "title": channel_metadata.title if channel_metadata is not None else None,
                    "published_at": (
                        to_utc(channel_metadata.published_at)
                        if channel_metadata is not None and channel_metadata.published_at
                        else None
                    ),
                    "country": channel_metadata.country if channel_metadata is not None else None,
                    "metadata_snapshot_id": (
                        int(channel_metadata.id) if channel_metadata is not None else None
                    ),
                    "snapshot_id": (
                        int(channel_snapshot.id) if channel_snapshot is not None else None
                    ),
                    "subscriber_count": (
                        channel_snapshot.subscriber_count
                        if channel_snapshot is not None
                        else None
                    ),
                    "total_views": (
                        channel_snapshot.total_views
                        if channel_snapshot is not None
                        else None
                    ),
                    "video_count": (
                        channel_snapshot.video_count
                        if channel_snapshot is not None
                        else None
                    ),
                    "snapshot_captured_at": (
                        to_utc(channel_snapshot.captured_at)
                        if channel_snapshot is not None
                        else None
                    ),
                    "metadata_captured_at": (
                        to_utc(channel_metadata.captured_at)
                        if channel_metadata is not None
                        else None
                    ),
                    "sample_videos": videos_per_channel.get(channel_id, 0),
                    "successful_videos": successful_per_channel.get(channel_id, 0),
                }
            )

        evidence: list[EvidenceReference] = []

        def add_reference(
            evidence_id: str,
            evidence_type: str,
            source: str,
            value: object,
            *,
            unit: str | None = None,
            video_ids_ref: list[str] | None = None,
            snapshot_ids_ref: list[int] | None = None,
            metadata: dict[str, Any] | None = None,
        ) -> None:
            evidence.append(
                EvidenceReference(
                    evidence_id=evidence_id,
                    evidence_type=evidence_type,
                    source=source,
                    value=_json_safe(value),
                    unit=unit,
                    video_ids=list(video_ids_ref or []),
                    snapshot_ids=sorted(set(snapshot_ids_ref or [])),
                    metadata=_json_safe(metadata or {}) or {},
                )
            )

        trend_summary_value = {
            "trend_id": int(trend.id),
            "trend_key": trend.trend_key,
            "label": trend.label,
            "status": trend.status,
            "trend_score": trend.trend_score,
            "content_growth_score": trend.content_growth_score,
            "view_growth_score": trend.view_growth_score,
            "channel_spread_score": trend.channel_spread_score,
            "outlier_density_score": trend.outlier_density_score,
            "recency_score": trend.recency_score,
            "data_confidence_score": trend.data_confidence_score,
            "videos_count": trend.videos_count,
            "total_videos": trend.total_videos,
            "channels_count": trend.channels_count,
            "total_channels": trend.total_channels,
            "new_channels_count": trend.new_channels_count,
            "median_views_per_day": trend.median_views_per_day,
            "median_views_per_day_change_ratio": trend.median_views_per_day_change_ratio,
            "publication_growth_ratio": trend.publication_growth_ratio,
            "outlier_density": trend.outlier_density,
            "windows": trend.windows,
            "format_distribution": trend.format_distribution,
            "language_distribution": trend.language_distribution,
            "signature_terms": trend.signature_terms,
            "trend_run_id": int(trend_run.id),
            "trend_run_as_of": to_utc(trend_run.as_of).isoformat(),
            "trend_algorithm_version": trend_run.algorithm_version,
        }
        add_reference(
            "trend_summary",
            "trend_summary",
            f"trends[{trend.id}]",
            trend_summary_value,
            video_ids_ref=video_ids,
            snapshot_ids_ref=list(trend_run.snapshot_ids or []),
            metadata={"trend_run_id": int(trend_run.id)},
        )
        for field_name, unit in TREND_METRIC_FIELDS:
            value = getattr(trend, field_name)
            if value is None:
                continue
            add_reference(
                f"trend_metric_{field_name}",
                "trend_metric",
                f"Trend.{field_name}",
                value,
                unit=unit,
                video_ids_ref=video_ids,
            )
        if trend.windows is not None:
            add_reference(
                "trend_windows",
                "trend_window",
                "Trend.windows",
                trend.windows,
                video_ids_ref=video_ids,
            )

        if opportunity is not None and opportunity_run is not None:
            opportunity_value = {
                "opportunity_id": int(opportunity.id),
                "opportunity_run_id": int(opportunity_run.id),
                "trend_id": int(opportunity.trend_id),
                "trend_key": opportunity.trend_key,
                "label": opportunity.label,
                "category": opportunity.category,
                "opportunity_score": opportunity.opportunity_score,
                "potential_score": opportunity.potential_score,
                "evidence_confidence": opportunity.evidence_confidence,
                "trend_score": opportunity.trend_score,
                "components": opportunity.components,
                "weights": opportunity.weights,
                "explanation": opportunity.explanation,
                "limitations": opportunity.limitations,
                "as_of": to_utc(opportunity_run.as_of).isoformat(),
                "algorithm_version": opportunity_run.algorithm_version,
            }
            add_reference(
                "opportunity_summary",
                "opportunity_summary",
                f"opportunities[{opportunity.id}]",
                opportunity_value,
                video_ids_ref=video_ids,
            )

        for sample in video_samples:
            video_id = sample["video_id"]
            metadata_snapshot_id = sample.get("metadata_snapshot_id")
            add_reference(
                f"video_{video_id}_metadata",
                "video_metadata",
                str(sample.get("metadata_source")),
                sample.pop("_metadata_value"),
                unit=None,
                video_ids_ref=[video_id],
                snapshot_ids_ref=(
                    [int(metadata_snapshot_id)]
                    if isinstance(metadata_snapshot_id, int)
                    else []
                ),
            )
            add_reference(
                f"video_{video_id}_stat",
                "video_stat",
                f"trend_group_videos/[{video_id}]",
                sample.pop("_stats_value"),
                unit=None,
                video_ids_ref=[video_id],
                snapshot_ids_ref=list(sample.get("video_snapshot_ids") or []),
            )
            if sample.get("analytics_metric_available"):
                metric = metrics_by_video.get(video_id)
                if metric is not None:
                    add_reference(
                        f"video_{video_id}_analytics",
                        "analytics_metric",
                        f"video_metrics[{metric.id}]",
                        {
                            "video_id": video_id,
                            "analytics_run_id": int(metric.analytics_run_id),
                            "outlier": metric.outlier,
                            "rapid_growth": metric.rapid_growth,
                            "accelerating": metric.accelerating,
                            "outlier_score": metric.outlier_score,
                            "velocity_per_hour": metric.velocity_per_hour,
                            "views_per_day": metric.velocity_per_day,
                            "latest_views": metric.latest_views,
                            "data_confidence": float(metric.data_confidence),
                            "insufficient_data": bool(metric.insufficient_data),
                        },
                        unit=None,
                        video_ids_ref=[video_id],
                        snapshot_ids_ref=list(metric.source_snapshot_ids or []),
                    )

        for channel_sample in channel_samples:
            channel_id = channel_sample["channel_id"]
            snapshot_id = channel_sample.get("snapshot_id")
            if isinstance(snapshot_id, int):
                add_reference(
                    f"channel_{channel_id}_snapshot",
                    "channel_snapshot",
                    f"channel_snapshots[{snapshot_id}]",
                    {
                        "channel_id": channel_id,
                        "subscriber_count": channel_sample.get("subscriber_count"),
                        "total_views": channel_sample.get("total_views"),
                        "video_count": channel_sample.get("video_count"),
                        "captured_at": (
                            channel_sample["snapshot_captured_at"].isoformat()
                            if isinstance(channel_sample.get("snapshot_captured_at"), datetime)
                            else None
                        ),
                    },
                    unit=None,
                    snapshot_ids_ref=[snapshot_id],
                    metadata={"channel_id": channel_id},
                )
            metadata_snapshot_id = channel_sample.get("metadata_snapshot_id")
            if isinstance(metadata_snapshot_id, int):
                add_reference(
                    f"channel_{channel_id}_metadata",
                    "channel_metadata",
                    f"channel_metadata_snapshots[{metadata_snapshot_id}]",
                    {
                        "channel_id": channel_id,
                        "title": channel_sample.get("title"),
                        "published_at": (
                            channel_sample["published_at"].isoformat()
                            if isinstance(channel_sample.get("published_at"), datetime)
                            else None
                        ),
                        "country": channel_sample.get("country"),
                        "captured_at": (
                            channel_sample["metadata_captured_at"].isoformat()
                            if isinstance(channel_sample.get("metadata_captured_at"), datetime)
                            else None
                        ),
                    },
                    unit=None,
                    snapshot_ids_ref=[metadata_snapshot_id],
                    metadata={"channel_id": channel_id},
                )

        # Independent channel / diversification summary.
        total_channel_videos = sum(videos_per_channel.values())
        top_channel_share = (
            max(videos_per_channel.values()) / total_channel_videos
            if total_channel_videos
            else None
        )
        hhi = (
            sum((count / total_channel_videos) ** 2 for count in videos_per_channel.values())
            if total_channel_videos
            else None
        )
        repeat_success_channels = sorted(
            channel_id
            for channel_id, count in successful_per_channel.items()
            if count >= 2
        )
        independent_summary = {
            "unique_channels": len(channel_ids),
            "channel_ids": channel_ids,
            "videos_per_channel": dict(sorted(videos_per_channel.items())),
            "total_sample_videos": len(video_samples),
            "top_channel_share": top_channel_share,
            "hhi": hhi,
            "repeat_success_channels": repeat_success_channels,
            "repeat_success_channel_count": len(repeat_success_channels),
            "note": "Source diversification is a descriptive property, not a probability "
            "of success or proof of originality.",
        }
        add_reference(
            "independent_channels_summary",
            "independent_channels_summary",
            "trend_group_videos/channel_distribution",
            independent_summary,
            video_ids_ref=video_ids,
        )

        # Freshness metrics per evidence category, bounded by as_of.
        def freshness_entry(latest: datetime | None, count: int) -> dict[str, Any]:
            if latest is None:
                return {
                    "latest_at": None,
                    "age_hours": None,
                    "count": count,
                    "is_stale": True,
                    "stale_after_hours": 24.0,
                }
            age_hours = max(0.0, (as_of - latest).total_seconds() / 3600.0)
            return {
                "latest_at": latest.isoformat(),
                "age_hours": round(age_hours, 4),
                "count": count,
                "is_stale": age_hours > 24.0,
                "stale_after_hours": 24.0,
            }

        metadata_latest = max(
            (
                to_utc(snapshot.captured_at)
                for snapshot in metadata_by_video.values()
            ),
            default=None,
        )
        channel_snapshot_latest = max(
            (to_utc(item.captured_at) for item in channel_snapshot_by_channel.values()),
            default=None,
        )
        channel_metadata_latest = max(
            (
                to_utc(item.captured_at)
                for item in channel_metadata_by_channel.values()
            ),
            default=None,
        )
        analytics_run_objects: dict[int, AnalyticsRun] = {}
        for metric in metrics_by_video.values():
            if metric.analytics_run_id not in analytics_run_objects:
                run_obj = session.get(AnalyticsRun, metric.analytics_run_id)
                if run_obj is not None:
                    analytics_run_objects[int(metric.analytics_run_id)] = run_obj
        analytics_latest = max(
            (to_utc(run.as_of) for run in analytics_run_objects.values()),
            default=None,
        )
        data_freshness = {
            "as_of": as_of.isoformat(),
            "video_metadata_snapshots": freshness_entry(
                metadata_latest, len(metadata_by_video)
            ),
            "video_snapshots": freshness_entry(
                latest_video_snapshot_at, len(video_snapshot_ids_used)
            ),
            "channel_snapshots": freshness_entry(
                channel_snapshot_latest, len(channel_snapshot_ids_used)
            ),
            "channel_metadata_snapshots": freshness_entry(
                channel_metadata_latest, len(channel_metadata_snapshot_ids_used)
            ),
            "analytics_metrics": freshness_entry(
                analytics_latest, len(metrics_by_video)
            ),
            "trend_run": freshness_entry(to_utc(trend_run.as_of), 1),
        }

        metadata_present = sum(1 for sample in video_samples if sample.get("metadata_snapshot_id"))
        stats_present = sum(
            1 for sample in video_samples if sample.get("video_snapshot_ids")
        )
        analytics_present = sum(
            1 for sample in video_samples if sample.get("analytics_metric_available")
        )
        channel_snapshot_present = sum(
            1 for sample in channel_samples if sample.get("snapshot_id")
        )
        channel_metadata_present = sum(
            1 for sample in channel_samples if sample.get("metadata_snapshot_id")
        )
        total_videos = len(video_samples)
        total_channels = len(channel_samples)
        data_completeness = {
            "video_count": total_videos,
            "channel_count": total_channels,
            "metadata_snapshot_count": metadata_present,
            "metadata_coverage": (
                metadata_present / total_videos if total_videos else None
            ),
            "video_snapshot_count": stats_present,
            "video_stats_coverage": stats_present / total_videos if total_videos else None,
            "analytics_metric_count": analytics_present,
            "analytics_metric_coverage": (
                analytics_present / total_videos if total_videos else None
            ),
            "channel_snapshot_count": channel_snapshot_present,
            "channel_snapshot_coverage": (
                channel_snapshot_present / total_channels if total_channels else None
            ),
            "channel_metadata_snapshot_count": channel_metadata_present,
            "channel_metadata_coverage": (
                channel_metadata_present / total_channels if total_channels else None
            ),
            "opportunity_available": opportunity is not None,
            "missing": [],
        }
        missing: list[str] = []
        if total_videos == 0:
            missing.append("no_trend_member_videos")
        if total_videos and metadata_present < total_videos:
            missing.append("partial_video_metadata_snapshots")
        if total_videos and stats_present < total_videos:
            missing.append("partial_video_snapshots")
        if total_videos and analytics_present < total_videos:
            missing.append("partial_analytics_metrics")
        if total_channels and channel_snapshot_present < total_channels:
            missing.append("partial_channel_snapshots")
        if total_channels and channel_metadata_present < total_channels:
            missing.append("partial_channel_metadata_snapshots")
        if opportunity is None:
            missing.append("opportunity_record_unavailable")
        data_completeness["missing"] = missing

        add_reference(
            "data_completeness",
            "data_completeness",
            "evidence_builder/completeness",
            data_completeness,
            video_ids_ref=video_ids,
        )

        # Add clear limitations for missing evidence.
        if total_videos == 0:
            limitations.append("Trend has no member videos; analysis is insufficient_data.")
        if metadata_present < total_videos:
            limitations.append(
                f"Historical video metadata snapshots missing for "
                f"{total_videos - metadata_present} of {total_videos} member videos."
            )
        if stats_present < total_videos:
            limitations.append(
                f"Video statistics snapshots missing for "
                f"{total_videos - stats_present} of {total_videos} member videos."
            )
        if analytics_present < total_videos:
            limitations.append(
                f"Analytics metrics missing for "
                f"{total_videos - analytics_present} of {total_videos} member videos."
            )
        if total_channels < 2:
            limitations.append(
                "Fewer than two independent channels in the sample; cross-channel "
                "patterns cannot be confirmed."
            )

        # Filter any trend-run snapshot IDs against actual captured_at <= as_of so a
        # crafted/mixed run row cannot leak future snapshot identifiers.
        trend_video_snapshot_ids: set[int] = set()
        raw_trend_snapshot_ids = sorted(
            {
                int(item)
                for item in (trend_run.snapshot_ids or [])
                if isinstance(item, int)
            }
        )
        trend_metadata_snapshot_ids: set[int] = set()
        raw_trend_metadata_ids = sorted(
            {
                int(item)
                for item in (trend_run.metadata_snapshot_ids or [])
                if isinstance(item, int)
            }
        )
        if raw_trend_snapshot_ids:
            for batch_start in range(0, len(raw_trend_snapshot_ids), 500):
                batch = raw_trend_snapshot_ids[batch_start:batch_start + 500]
                trend_video_snapshot_ids.update(
                    int(item)
                    for item in session.scalars(
                        select(VideoSnapshot.id).where(
                            VideoSnapshot.id.in_(batch),
                            VideoSnapshot.captured_at <= as_of,
                        )
                    ).all()
                )
        if raw_trend_metadata_ids:
            for batch_start in range(0, len(raw_trend_metadata_ids), 500):
                batch = raw_trend_metadata_ids[batch_start:batch_start + 500]
                trend_metadata_snapshot_ids.update(
                    int(item)
                    for item in session.scalars(
                        select(VideoMetadataSnapshot.id).where(
                            VideoMetadataSnapshot.id.in_(batch),
                            VideoMetadataSnapshot.captured_at <= as_of,
                        )
                    ).all()
                )
        all_video_snapshot_ids = sorted(
            video_snapshot_ids_used | trend_video_snapshot_ids
        )
        all_metadata_snapshot_ids = sorted(
            metadata_snapshot_ids_used | trend_metadata_snapshot_ids
        )
        analytics_run_id: int | None = None
        if analytics_run_objects:
            analytics_run_id = max(
                analytics_run_objects,
                key=lambda run_id: (
                    to_utc(analytics_run_objects[run_id].as_of),
                    run_id,
                ),
            )
        elif trend_run.analytics_run_id is not None:
            analytics_run_id = int(trend_run.analytics_run_id)

        stats_sources = [
            "trends",
            "trend_runs",
            "trend_group_videos",
            "video_metadata_snapshots",
            "video_snapshots",
            "channel_snapshots",
            "channel_metadata_snapshots",
        ]
        if analytics_run_objects:
            stats_sources.append("video_metrics")
            stats_sources.append("analytics_runs")
        if opportunity is not None:
            stats_sources.extend(["opportunities", "opportunity_runs"])

        trend_information = {
            "id": int(trend.id),
            "trend_run_id": int(trend_run.id),
            "trend_key": trend.trend_key,
            "label": trend.label,
            "status": trend.status,
            "trend_score": trend.trend_score,
            "components": trend.components,
            "weights": trend.weights,
            "explanation": trend.explanation,
            "limitations": trend.limitations,
            "videos_count": trend.videos_count,
            "channels_count": trend.channels_count,
            "as_of": to_utc(trend_run.as_of).isoformat(),
        }
        opportunity_information = (
            {
                "id": int(opportunity.id),
                "opportunity_run_id": int(opportunity.opportunity_run_id),
                "trend_id": int(opportunity.trend_id),
                "trend_key": opportunity.trend_key,
                "label": opportunity.label,
                "category": opportunity.category,
                "opportunity_score": opportunity.opportunity_score,
                "potential_score": opportunity.potential_score,
                "evidence_confidence": opportunity.evidence_confidence,
                "components": opportunity.components,
                "limitations": opportunity.limitations,
                "as_of": (
                    to_utc(opportunity_run.as_of).isoformat()
                    if opportunity_run is not None
                    else None
                ),
            }
            if opportunity is not None
            else None
        )

        # Convert datetimes inside public sample dicts to JSON-safe ISO strings
        # while keeping model construction deterministic.
        def public_sample(sample: dict[str, Any]) -> dict[str, Any]:
            return _json_safe(sample)  # type: ignore[return-value]

        payload = {
            "target": target,
            "as_of": as_of,
            "calculated_at": calculated_at,
            "trend_id": int(trend.id),
            "trend_run_id": int(trend_run.id),
            "opportunity_id": int(opportunity.id) if opportunity is not None else None,
            "opportunity_run_id": (
                int(opportunity.opportunity_run_id)
                if opportunity is not None
                else None
            ),
            "analytics_run_id": analytics_run_id,
            "video_ids": video_ids,
            "video_snapshot_ids": all_video_snapshot_ids,
            "metadata_snapshot_ids": all_metadata_snapshot_ids,
            "channel_snapshot_ids": sorted(channel_snapshot_ids_used),
            "channel_metadata_snapshot_ids": sorted(
                channel_metadata_snapshot_ids_used
            ),
            "content_artifact_ids": [],
            "evidence": [reference.model_dump() for reference in evidence],
            "evidence_fingerprint": "pending",
            "evidence_confidence": None,
            "confidence_components": {},
            "confidence_caps": [],
            "confidence_reasons": [],
            "statistics_sources": stats_sources,
            "limitations": limitations,
            "trend": _json_safe(trend_information),  # type: ignore[arg-type]
            "opportunity": _json_safe(opportunity_information),  # type: ignore[arg-type]
            "video_samples": [public_sample(sample) for sample in video_samples],
            "channel_samples": [public_sample(sample) for sample in channel_samples],
            "historical_metadata": [
                public_sample(sample) for sample in video_samples
            ],
            "historical_statistics": [
                {
                    "video_id": sample["video_id"],
                    "video_snapshot_ids": sample["video_snapshot_ids"],
                    "latest_views": sample["latest_views"],
                    "views_per_day": sample["views_per_day"],
                    "velocity_per_hour": sample["velocity_per_hour"],
                    "data_confidence": sample["data_confidence"],
                    "latest_snapshot_at": sample["latest_snapshot_at"],
                }
                for sample in video_samples
            ],
            "analytics_metrics": [
                {
                    "video_id": sample["video_id"],
                    "analytics_metric_id": sample["analytics_metric_id"],
                    "analytics_run_id": sample["analytics_run_id"],
                    "outlier": sample["outlier"],
                    "rapid_growth": sample["rapid_growth"],
                    "accelerating": sample["accelerating"],
                    "outlier_score": sample["outlier_score"],
                    "data_confidence": sample["data_confidence"],
                }
                for sample in video_samples
            ],
            "independent_channels": [
                {
                    "channel_id": channel_sample["channel_id"],
                    "sample_videos": channel_sample["sample_videos"],
                    "successful_videos": channel_sample["successful_videos"],
                }
                for channel_sample in channel_samples
            ],
            "data_freshness": _json_safe(data_freshness),
            "data_completeness": _json_safe(data_completeness),
        }
        bundle = EvidenceBundle.model_validate(payload)
        fingerprint = compute_evidence_fingerprint(
            target=bundle.target,
            as_of=bundle.as_of,
            trend_id=bundle.trend_id,
            trend_run_id=bundle.trend_run_id,
            opportunity_id=bundle.opportunity_id,
            opportunity_run_id=bundle.opportunity_run_id,
            analytics_run_id=bundle.analytics_run_id,
            video_ids=bundle.video_ids,
            video_snapshot_ids=bundle.video_snapshot_ids,
            metadata_snapshot_ids=bundle.metadata_snapshot_ids,
            channel_snapshot_ids=bundle.channel_snapshot_ids,
            channel_metadata_snapshot_ids=bundle.channel_metadata_snapshot_ids,
            evidence=bundle.evidence,
        )
        confidence = compute_evidence_confidence(bundle)
        final_payload = bundle.model_dump()
        final_payload.update(
            {
                "evidence_fingerprint": fingerprint,
                "evidence_confidence": confidence.value,
                "confidence_components": confidence.components,
                "confidence_caps": confidence.caps,
                "confidence_reasons": confidence.reasons,
            }
        )
        return EvidenceBundle.model_validate(final_payload)


def build_evidence_bundle(
    repository: Repository,
    target_type: str,
    target_id: int,
    *,
    as_of: datetime | None = None,
    clock=None,
) -> EvidenceBundle:
    return EvidenceBuilder(repository, clock=clock).build(
        target_type, target_id, as_of=as_of
    )
