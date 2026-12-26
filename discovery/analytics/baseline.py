from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime

MAD_TO_SIGMA = 0.6745


@dataclass(frozen=True, slots=True)
class PublicationValue:
    """Latest point-in-time value of one channel publication used for baselines."""

    video_id: str
    channel_id: str
    format: str
    published_at: datetime
    age_days: float
    views: int
    views_per_day: float
    snapshot_id: int
    snapshot_at: datetime


@dataclass(frozen=True, slots=True)
class BaselineStats:
    sample_size: int
    median_views: float
    median_views_per_day: float
    median_log10_views_per_day: float
    mad_views: float
    mad_views_per_day: float
    mad_log10_views_per_day: float
    median_age_days: float
    min_age_days: float
    max_age_days: float
    sample_video_ids: tuple[str, ...]
    sample_snapshot_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class OutlierResult:
    score: float | None
    threshold: float
    above_threshold: bool | None
    reason: str | None
    baseline: BaselineStats | None
    sample_size: int
    peer_snapshot_ids: tuple[int, ...]


def median(values) -> float:
    return float(statistics.median(values))


def median_absolute_deviation(values, center: float | None = None) -> float:
    values = list(values)
    if not values:
        raise ValueError("MAD requires at least one value")
    if center is None:
        center = median(values)
    return median([abs(float(value) - center) for value in values])


def _log10_views_per_day(views_per_day: float) -> float:
    return math.log10(max(0.0, float(views_per_day)) + 1.0)


def compute_baseline(publications) -> BaselineStats:
    """Compute robust baseline statistics for a non-empty set of publications."""

    ordered = sorted(
        publications,
        key=lambda p: (p.channel_id, p.format, p.video_id, p.snapshot_id),
    )
    if not ordered:
        raise ValueError("Cannot compute a baseline without publications")

    views = [float(p.views) for p in ordered]
    views_per_day = [max(0.0, float(p.views_per_day)) for p in ordered]
    ages = [float(p.age_days) for p in ordered]
    logs = [_log10_views_per_day(value) for value in views_per_day]

    median_views = median(views)
    median_views_per_day = median(views_per_day)
    median_log = median(logs)
    mad_log = median_absolute_deviation(logs, median_log)

    return BaselineStats(
        sample_size=len(ordered),
        median_views=median_views,
        median_views_per_day=median_views_per_day,
        median_log10_views_per_day=median_log,
        mad_views=median_absolute_deviation(views, median_views),
        mad_views_per_day=median_absolute_deviation(views_per_day, median_views_per_day),
        mad_log10_views_per_day=mad_log,
        median_age_days=median(ages),
        min_age_days=min(ages),
        max_age_days=max(ages),
        sample_video_ids=tuple(p.video_id for p in ordered),
        sample_snapshot_ids=tuple(p.snapshot_id for p in ordered),
    )


def compute_outlier(
    target: PublicationValue,
    peers,
    *,
    threshold: float = 3.5,
    min_peers: int = 5,
) -> OutlierResult:
    """Leave-one-out robust outlier score against same-channel same-format peers.

    score = 0.6745 * (log10(target_vpd + 1) - median_peer_log10) / MAD_peer_log10.
    Only peers with the same channel and same format are used; the target video is
    always excluded. A zero MAD is treated as insufficient variance (score NULL),
    not as an infinitely strong outlier.
    """

    if threshold <= 0:
        raise ValueError("outlier threshold must be positive")
    if isinstance(min_peers, bool) or not isinstance(min_peers, int) or min_peers < 1:
        raise ValueError("min_peers must be a positive integer")

    eligible_peers = sorted(
        (
            peer
            for peer in peers
            if peer.video_id != target.video_id
            and peer.channel_id == target.channel_id
            and peer.format == target.format
        ),
        key=lambda p: (p.video_id, p.snapshot_id),
    )
    peer_snapshot_ids = tuple(p.snapshot_id for p in eligible_peers)
    if len(eligible_peers) < min_peers:
        return OutlierResult(
            score=None,
            threshold=threshold,
            above_threshold=None,
            reason="insufficient_baseline_sample",
            baseline=None,
            sample_size=len(eligible_peers),
            peer_snapshot_ids=peer_snapshot_ids,
        )

    baseline = compute_baseline(eligible_peers)
    if baseline.mad_log10_views_per_day == 0.0:
        return OutlierResult(
            score=None,
            threshold=threshold,
            above_threshold=None,
            reason="zero_mad",
            baseline=baseline,
            sample_size=baseline.sample_size,
            peer_snapshot_ids=baseline.sample_snapshot_ids,
        )

    target_log = _log10_views_per_day(target.views_per_day)
    score = (
        MAD_TO_SIGMA
        * (target_log - baseline.median_log10_views_per_day)
        / baseline.mad_log10_views_per_day
    )
    return OutlierResult(
        score=score,
        threshold=threshold,
        above_threshold=score >= threshold,
        reason=None,
        baseline=baseline,
        sample_size=baseline.sample_size,
        peer_snapshot_ids=baseline.sample_snapshot_ids,
    )
