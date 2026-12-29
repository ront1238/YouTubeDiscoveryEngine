from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import select

from discovery.analytics.baseline import (
    MAD_TO_SIGMA,
    OutlierResult,
    PublicationValue,
    compute_baseline,
    compute_outlier,
)
from discovery.analytics.metrics import (
    CONFIDENCE_WEIGHTS,
    VELOCITY_WINDOWS,
    SnapshotPoint,
    calculate_acceleration,
    calculate_data_confidence,
    calculate_velocity,
    classify_viral,
)
from discovery.database.models import (
    AnalyticsRun,
    Channel,
    ChannelBaseline,
    Video,
    VideoMetadataSnapshot,
    VideoMetric,
    VideoSnapshot,
)
from discovery.database.repository import Repository
from discovery.timeutils import parse_utc, to_utc

ALGORITHM_VERSION = "stage3-analytics-v1"

DEFAULT_VELOCITY_WINDOWS = VELOCITY_WINDOWS
DEFAULT_CONFIDENCE_WEIGHTS = dict(CONFIDENCE_WEIGHTS)
KNOWN_COMPARABLE_FORMATS = frozenset({"short_candidate", "long_form"})
_UNKNOWN_METADATA = {
    "title": None,
    "format": "unknown",
    "format_is_estimate": True,
    "default_language": None,
    "default_audio_language": None,
    "category_id": None,
    "duration_seconds": None,
    "channel_id": None,
}
_METADATA_KEYS = tuple(_UNKNOWN_METADATA.keys())


@dataclass(frozen=True, slots=True)
class AnalyticsConfig:
    """Parameters of one reproducible analytics calculation."""

    period_days: int = 30
    min_confidence: float = 0.5
    min_baseline_publications: int = 5
    baseline_window_days: int = 365
    outlier_threshold: float = 3.5
    rapid_velocity_per_hour: float = 100.0
    stale_after_hours: float = 24.0
    min_observation_span_hours: float = 1.0
    acceleration_stable_relative: float = 0.10

    def __post_init__(self) -> None:
        if isinstance(self.period_days, bool) or not isinstance(self.period_days, int) or not 1 <= self.period_days <= 3650:
            raise ValueError("period_days must be between 1 and 3650")
        if not isinstance(self.min_confidence, (int, float)) or isinstance(self.min_confidence, bool) or not 0.0 <= float(self.min_confidence) <= 1.0:
            raise ValueError("min_confidence must be between 0 and 1")
        if isinstance(self.min_baseline_publications, bool) or not isinstance(self.min_baseline_publications, int) or self.min_baseline_publications < 1:
            raise ValueError("min_baseline_publications must be a positive integer")
        if isinstance(self.baseline_window_days, bool) or not isinstance(self.baseline_window_days, int) or not 1 <= self.baseline_window_days <= 3650:
            raise ValueError("baseline_window_days must be between 1 and 3650")
        if self.outlier_threshold <= 0:
            raise ValueError("outlier_threshold must be positive")
        if self.rapid_velocity_per_hour < 0:
            raise ValueError("rapid_velocity_per_hour must not be negative")
        if self.stale_after_hours <= 0:
            raise ValueError("stale_after_hours must be positive")
        if self.min_observation_span_hours <= 0:
            raise ValueError("min_observation_span_hours must be positive")
        if not 0.0 <= self.acceleration_stable_relative <= 1.0:
            raise ValueError("acceleration_stable_relative must be between 0 and 1")

    def parameters(self) -> dict[str, object]:
        data = asdict(self)
        data.update(
            {
                "velocity_windows_hours": {label: hours for label, hours in DEFAULT_VELOCITY_WINDOWS},
                "confidence_weights": dict(DEFAULT_CONFIDENCE_WEIGHTS),
                "mad_to_sigma": MAD_TO_SIGMA,
            }
        )
        return data


@dataclass(frozen=True, slots=True)
class AnalyticsResult:
    run_id: int
    calculated_at: datetime
    as_of: datetime
    algorithm_version: str
    period_days: int
    min_confidence: float
    parameters: dict[str, object]
    rows: list[dict[str, object]]
    baseline_count: int

    @property
    def videos_analyzed(self) -> int:
        return len(self.rows)

    @property
    def videos_insufficient(self) -> int:
        return sum(1 for row in self.rows if row.get("insufficient_data"))


def _round_or_none(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(float(value), digits)


class AnalyticsEngine:
    """Calculates and persists reproducible analytics as of a point in time.

    Every query used for calculations is bounded by ``captured_at <= as_of``.
    Raw snapshots are only read; all calculated values are written to
    analytics_runs / video_metrics / channel_baselines in a single transaction.
    """

    def __init__(self, repository: Repository, *, clock=None) -> None:
        self.repository = repository
        self.db = repository.db
        self._clock = clock if clock is not None else repository.now

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def calculate(
        self,
        *,
        as_of: datetime | None = None,
        config: AnalyticsConfig | None = None,
    ) -> AnalyticsResult:
        cfg = config or AnalyticsConfig()
        calculated_at = self._now()
        explicit_as_of = as_of is not None
        as_of_utc = to_utc(as_of) if explicit_as_of else calculated_at
        if as_of_utc > calculated_at:
            raise ValueError("as_of must not be in the future relative to calculation time")

        period_start = as_of_utc - timedelta(days=cfg.period_days)
        baseline_window_start = as_of_utc - timedelta(days=cfg.baseline_window_days)

        with self.db.session() as session:
            video_rows = session.execute(
                select(Video, Channel.title)
                .outerjoin(Channel, Channel.channel_id == Video.channel_id)
                .order_by(Video.video_id.asc())
            ).all()

            snapshots_rows = session.scalars(
                select(VideoSnapshot)
                .where(VideoSnapshot.captured_at <= as_of_utc)
                .order_by(
                    VideoSnapshot.video_id.asc(),
                    VideoSnapshot.captured_at.asc(),
                    VideoSnapshot.id.asc(),
                )
            ).all()

            snapshots_by_video: dict[str, list[SnapshotPoint]] = {}
            for row in snapshots_rows:
                snapshots_by_video.setdefault(row.video_id, []).append(
                    SnapshotPoint(
                        snapshot_id=int(row.id),
                        captured_at=to_utc(row.captured_at),
                        view_count=row.view_count,
                    )
                )

            # Latest historical metadata version available at as_of.
            metadata_rows = session.scalars(
                select(VideoMetadataSnapshot)
                .where(VideoMetadataSnapshot.captured_at <= as_of_utc)
                .order_by(
                    VideoMetadataSnapshot.video_id.asc(),
                    VideoMetadataSnapshot.captured_at.asc(),
                    VideoMetadataSnapshot.id.asc(),
                )
            ).all()
            latest_metadata: dict[str, VideoMetadataSnapshot] = {}
            for metadata_row in metadata_rows:
                latest_metadata[metadata_row.video_id] = metadata_row
            videos_with_any_metadata = set(
                session.scalars(
                    select(VideoMetadataSnapshot.video_id).distinct()
                ).all()
            )

            video_meta_by_id: dict[str, dict[str, object]] = {}
            for video, channel_name in video_rows:
                metadata = self._effective_metadata(
                    video,
                    latest_metadata.get(video.video_id),
                    explicit_as_of=explicit_as_of,
                    has_any_metadata=video.video_id in videos_with_any_metadata,
                )
                metadata_known = bool(metadata["metadata_known"])
                video_meta_by_id[video.video_id] = {
                    "video_id": video.video_id,
                    "title": metadata["title"],
                    "channel_id": metadata["channel_id"],
                    "channel_title": (
                        (channel_name or video.channel_title) if metadata_known else None
                    ),
                    "video_url": video.video_url
                    or f"https://www.youtube.com/watch?v={video.video_id}",
                    "published_at": parse_utc(video.published_at),
                    "format": metadata["format"] or "unknown",
                    "format_is_estimate": bool(metadata["format_is_estimate"]),
                    "default_language": metadata["default_language"],
                    "default_audio_language": metadata["default_audio_language"],
                    "category_id": metadata["category_id"],
                    "duration_seconds": metadata["duration_seconds"],
                    "metadata_known": metadata_known,
                    "metadata_snapshot_id": metadata["metadata_snapshot_id"],
                }

            # Eligible publications as of as_of, used for channel baselines/outliers.
            # Videos without known metadata or with unknown format are excluded from
            # comparisons because their format cannot be reliably determined.
            eligible_publications: dict[str, PublicationValue] = {}
            for video_id, meta in video_meta_by_id.items():
                if not meta["metadata_known"]:
                    continue
                format_name = meta["format"]
                if format_name not in KNOWN_COMPARABLE_FORMATS:
                    continue
                points = snapshots_by_video.get(video_id, [])
                latest = points[-1] if points else None
                published_at = meta["published_at"]
                channel_id = meta["channel_id"]
                if (
                    channel_id is None
                    or not isinstance(channel_id, str)
                    or not isinstance(published_at, datetime)
                    or latest is None
                    or latest.view_count is None
                ):
                    continue
                age_days = (as_of_utc - published_at).total_seconds() / 86400.0
                if age_days <= 0 or age_days > cfg.baseline_window_days:
                    continue
                eligible_publications[video_id] = PublicationValue(
                    video_id=video_id,
                    channel_id=channel_id,
                    format=str(format_name),
                    published_at=published_at,
                    age_days=age_days,
                    views=int(latest.view_count),
                    views_per_day=int(latest.view_count) / age_days,
                    snapshot_id=latest.snapshot_id,
                    snapshot_at=latest.captured_at,
                )

            publications_by_group: dict[tuple[str, str], list[PublicationValue]] = {}
            for publication in eligible_publications.values():
                publications_by_group.setdefault(
                    (publication.channel_id, publication.format), []
                ).append(publication)

            run = AnalyticsRun(
                calculated_at=calculated_at,
                as_of=as_of_utc,
                algorithm_version=ALGORITHM_VERSION,
                period_days=cfg.period_days,
                min_confidence=float(cfg.min_confidence),
                parameters=cfg.parameters(),
                status="completed",
                videos_analyzed=0,
                videos_insufficient=0,
            )
            session.add(run)
            session.flush()
            run_id = int(run.id)

            baseline_count = 0
            for (channel_id, format_name), publications in sorted(publications_by_group.items()):
                if len(publications) < cfg.min_baseline_publications:
                    continue
                stats = compute_baseline(publications)
                session.add(
                    ChannelBaseline(
                        analytics_run_id=run_id,
                        channel_id=channel_id,
                        format=format_name,
                        calculated_at=calculated_at,
                        as_of=as_of_utc,
                        window_start=baseline_window_start,
                        sample_size=stats.sample_size,
                        median_views=_round_or_none(stats.median_views),
                        median_views_per_day=_round_or_none(stats.median_views_per_day),
                        median_log10_views_per_day=_round_or_none(
                            stats.median_log10_views_per_day, 6
                        ),
                        mad_views=_round_or_none(stats.mad_views),
                        mad_views_per_day=_round_or_none(stats.mad_views_per_day),
                        mad_log10_views_per_day=_round_or_none(
                            stats.mad_log10_views_per_day, 6
                        ),
                        median_age_days=_round_or_none(stats.median_age_days),
                        min_age_days=_round_or_none(stats.min_age_days),
                        max_age_days=_round_or_none(stats.max_age_days),
                        sample_video_ids=list(stats.sample_video_ids),
                        sample_snapshot_ids=list(stats.sample_snapshot_ids),
                    )
                )
                baseline_count += 1

            rows: list[dict[str, object]] = []
            for video_id, meta in video_meta_by_id.items():
                points = snapshots_by_video.get(video_id, [])
                latest = points[-1] if points else None
                published_at = meta["published_at"]
                age_days = (
                    (as_of_utc - published_at).total_seconds() / 86400.0
                    if isinstance(published_at, datetime)
                    else None
                )

                velocity = calculate_velocity(
                    points,
                    as_of=as_of_utc,
                    period_days=cfg.period_days,
                )
                acceleration = calculate_acceleration(
                    points,
                    as_of=as_of_utc,
                    period_days=cfg.period_days,
                    stable_relative_threshold=cfg.acceleration_stable_relative,
                )
                confidence = calculate_data_confidence(
                    points,
                    as_of=as_of_utc,
                    period_days=cfg.period_days,
                    stale_after_hours=cfg.stale_after_hours,
                    min_observation_span_hours=cfg.min_observation_span_hours,
                    metadata_known=bool(meta["metadata_known"]),
                )

                outlier = self._outlier_for_video(
                    video_id=video_id,
                    meta=meta,
                    latest=latest,
                    age_days=age_days,
                    eligible_publications=eligible_publications,
                    publications_by_group=publications_by_group,
                    cfg=cfg,
                )

                viral = classify_viral(
                    data_confidence=confidence.score,
                    velocity_per_hour=velocity.velocity_per_hour,
                    acceleration_direction=acceleration.direction,
                    outlier_score=outlier.score,
                    min_confidence=cfg.min_confidence,
                    rapid_velocity_per_hour=cfg.rapid_velocity_per_hour,
                    outlier_threshold=cfg.outlier_threshold,
                )

                period_points = [p for p in points if p.captured_at >= period_start]
                source_ids = {p.snapshot_id for p in period_points}
                if latest is not None:
                    source_ids.add(latest.snapshot_id)

                windows = {
                    label: {
                        "window_hours": result.window_hours,
                        "velocity_per_hour": _round_or_none(result.velocity_per_hour),
                        "velocity_per_day": _round_or_none(result.velocity_per_day),
                        "views_delta": result.views_delta,
                        "elapsed_hours": _round_or_none(result.elapsed_hours),
                        "snapshot_ids": list(result.snapshot_ids),
                        "reasons": list(result.reasons),
                    }
                    for label, result in velocity.windows.items()
                }

                window_labels = {label: window for label, window in velocity.windows.items()}
                baseline = outlier.baseline
                metric_values: dict[str, object] = {
                    "analytics_run_id": run_id,
                    "video_id": video_id,
                    "channel_id": meta["channel_id"] if isinstance(meta["channel_id"], str) else None,
                    "calculated_at": calculated_at,
                    "as_of": as_of_utc,
                    "algorithm_version": ALGORITHM_VERSION,
                    "metadata_snapshot_id": meta["metadata_snapshot_id"],
                    "metadata_known": bool(meta["metadata_known"]),
                    "source_snapshot_ids": sorted(source_ids),
                    "peer_snapshot_ids": list(outlier.peer_snapshot_ids),
                    "snapshot_count": confidence.snapshot_count,
                    "view_snapshot_count": confidence.view_snapshot_count,
                    "latest_snapshot_at": confidence.latest_snapshot_at,
                    "latest_views": confidence.latest_views,
                    "age_days": _round_or_none(age_days),
                    "format": meta["format"],
                    "views_delta": velocity.views_delta,
                    "elapsed_hours": _round_or_none(velocity.elapsed_hours),
                    "velocity_per_hour": _round_or_none(velocity.velocity_per_hour),
                    "velocity_per_day": _round_or_none(velocity.velocity_per_day),
                    "average_velocity_per_hour": _round_or_none(velocity.average_velocity_per_hour),
                    "average_velocity_per_day": _round_or_none(velocity.average_velocity_per_day),
                    "latest_interval_hours": _round_or_none(velocity.latest_interval_hours),
                    "latest_interval_views_delta": velocity.latest_interval_views_delta,
                    "velocity_1h": _round_or_none(window_labels["1h"].velocity_per_hour),
                    "velocity_6h": _round_or_none(window_labels["6h"].velocity_per_hour),
                    "velocity_24h": _round_or_none(window_labels["24h"].velocity_per_hour),
                    "velocity_7d": _round_or_none(window_labels["7d"].velocity_per_hour),
                    "windows": windows,
                    "acceleration_per_hour2": _round_or_none(acceleration.acceleration_per_hour2),
                    "velocity_change": _round_or_none(acceleration.velocity_change),
                    "relative_velocity_change": _round_or_none(acceleration.relative_velocity_change),
                    "acceleration_direction": acceleration.direction,
                    "acceleration_interval_hours": _round_or_none(acceleration.interval_hours),
                    "acceleration_reason": acceleration.reason,
                    "outlier_score": _round_or_none(outlier.score),
                    "outlier_flag": viral.outlier,
                    "baseline_median_views": _round_or_none(baseline.median_views) if baseline else None,
                    "baseline_median_views_per_day": _round_or_none(baseline.median_views_per_day) if baseline else None,
                    "baseline_median_log10_views_per_day": _round_or_none(baseline.median_log10_views_per_day, 6) if baseline else None,
                    "baseline_mad_log10_views_per_day": _round_or_none(baseline.mad_log10_views_per_day, 6) if baseline else None,
                    "baseline_sample_size": outlier.sample_size if outlier.score is not None or (outlier.baseline is not None) or outlier.reason == "insufficient_baseline_sample" else None,
                    "baseline_format": meta["format"] if baseline is not None or outlier.reason == "insufficient_baseline_sample" else None,
                    "outlier_reason": outlier.reason,
                    "data_confidence": confidence.score,
                    "confidence_reasons": list(confidence.reasons),
                    "confidence_components": confidence.components,
                    "insufficient_data": viral.insufficient_data,
                    "rapid_growth": viral.rapid_growth,
                    "accelerating": viral.accelerating,
                    "outlier": viral.outlier,
                    "viral_labels": list(viral.labels),
                }

                session.add(VideoMetric(**metric_values))
                row = {
                    **meta,
                    **metric_values,
                    "latest_two_intervals_views_delta": (
                        velocity.latest_two_intervals_views_delta
                    ),
                    "age_days": _round_or_none(age_days),
                }
                rows.append(row)

            insufficient_count = sum(1 for row in rows if row["insufficient_data"])
            run.videos_analyzed = len(rows)
            run.videos_insufficient = insufficient_count
            session.flush()

        return AnalyticsResult(
            run_id=run_id,
            calculated_at=calculated_at,
            as_of=as_of_utc,
            algorithm_version=ALGORITHM_VERSION,
            period_days=cfg.period_days,
            min_confidence=float(cfg.min_confidence),
            parameters=cfg.parameters(),
            rows=rows,
            baseline_count=baseline_count,
        )

    @staticmethod
    def _effective_metadata(
        video: Video,
        latest_snapshot: VideoMetadataSnapshot | None,
        *,
        explicit_as_of: bool,
        has_any_metadata: bool,
    ) -> dict[str, object]:
        """Resolve metadata as of the calculation cutoff.

        - a version with captured_at <= as_of exists -> use it;
        - explicit historical as_of without such a version -> metadata is unknown
          (current values are never substituted);
        - ordinary calculation (no explicit as_of) for a legacy video that has no
          metadata versions at all -> use current entity values for compatibility;
        - ordinary calculation with metadata history but nothing at/before the
          cutoff -> unknown (never fall back to current).
        """

        if latest_snapshot is not None:
            resolved = {key: getattr(latest_snapshot, key) for key in _METADATA_KEYS}
            resolved["metadata_known"] = True
            resolved["metadata_snapshot_id"] = int(latest_snapshot.id)
            return resolved
        if explicit_as_of or has_any_metadata:
            resolved = dict(_UNKNOWN_METADATA)
            resolved["metadata_known"] = False
            resolved["metadata_snapshot_id"] = None
            return resolved
        return {
            "title": video.title,
            "format": video.format or "unknown",
            "format_is_estimate": bool(video.format_is_estimate),
            "default_language": video.default_language,
            "default_audio_language": video.default_audio_language,
            "category_id": video.category_id,
            "duration_seconds": video.duration_seconds,
            "channel_id": video.channel_id,
            "metadata_known": True,
            "metadata_snapshot_id": None,
        }

    @staticmethod
    def _outlier_for_video(
        *,
        video_id: str,
        meta: dict[str, object],
        latest: SnapshotPoint | None,
        age_days: float | None,
        eligible_publications: dict[str, PublicationValue],
        publications_by_group: dict[tuple[str, str], list[PublicationValue]],
        cfg: AnalyticsConfig,
    ) -> OutlierResult:
        def unavailable(reason: str) -> OutlierResult:
            return OutlierResult(
                score=None,
                threshold=cfg.outlier_threshold,
                above_threshold=None,
                reason=reason,
                baseline=None,
                sample_size=0,
                peer_snapshot_ids=(),
            )

        if not meta.get("metadata_known"):
            return unavailable("missing_metadata_at_as_of")
        format_name = meta.get("format")
        if format_name not in KNOWN_COMPARABLE_FORMATS:
            return unavailable("unknown_format")
        channel_id = meta.get("channel_id")
        if not isinstance(channel_id, str) or not channel_id:
            return unavailable("missing_channel")
        if meta.get("published_at") is None:
            return unavailable("missing_publication_date")
        if latest is None:
            return unavailable("no_snapshots")
        if latest.view_count is None:
            return unavailable("missing_views")
        if age_days is None or age_days <= 0:
            return unavailable("non_positive_age")
        if age_days > cfg.baseline_window_days:
            return unavailable("outside_baseline_window")
        target = eligible_publications.get(video_id)
        if target is None:
            return unavailable("not_eligible")
        peers = publications_by_group.get((target.channel_id, target.format), [])
        return compute_outlier(
            target,
            peers,
            threshold=cfg.outlier_threshold,
            min_peers=cfg.min_baseline_publications,
        )
