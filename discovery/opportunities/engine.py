from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select

from discovery.database.models import (
    Channel,
    ChannelMetadataSnapshot,
    ChannelSnapshot,
    Opportunity,
    OpportunityRun,
    OpportunityScoreHistory,
    TrendGroupVideo,
    VideoMetadataSnapshot,
    VideoSnapshot,
)
from discovery.database.repository import Repository
from discovery.opportunities.competition import CompetitionAnalyzer
from discovery.opportunities.components import (
    compute_data_confidence,
    compute_entry_accessibility,
    compute_market_stability,
    compute_newcomer_success,
    compute_trend_momentum,
)
from discovery.opportunities.config import (
    OPPORTUNITY_ALGORITHM_VERSION,
    OpportunityConfig,
)
from discovery.opportunities.newcomers import NewcomerAnalyzer
from discovery.opportunities.scoring import compute_opportunity_score
from discovery.opportunities.types import (
    ChannelObservation,
    OpportunityVideo,
    VideoSnapshotObservation,
)
from discovery.opportunities.utils import iso
from discovery.trends.config import TREND_ALGORITHM_VERSION, TrendConfig
from discovery.trends.engine import TrendEngine, TrendResult
from discovery.timeutils import parse_utc, to_utc


@dataclass(frozen=True, slots=True)
class OpportunityResult:
    run_id: int
    run_key: str
    calculated_at: datetime
    as_of: datetime
    algorithm_version: str
    parameters: dict[str, object]
    trend_run_id: int | None
    analytics_run_id: int | None
    trends_evaluated: int
    opportunities_count: int
    rows: list[dict[str, object]]
    trend_ids: list[int]
    snapshot_ids: list[int]
    metadata_snapshot_ids: list[int]
    channel_snapshot_ids: list[int]
    limitations: dict[str, object]
    reused_existing: bool = False
    channel_metadata_snapshot_ids: list[int] = field(default_factory=list)


def _sort_result_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    ordered = sorted(rows, key=lambda row: str(row.get("trend_key") or ""))

    def number(row: dict[str, object], field: str) -> float | None:
        value = row.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def key(row: dict[str, object]):
        score = number(row, "opportunity_score")
        potential = number(row, "potential_score")
        confidence = number(row, "evidence_confidence")
        return (
            score is not None,
            score if score is not None else 0.0,
            potential is not None,
            potential if potential is not None else 0.0,
            confidence if confidence is not None else 0.0,
        )

    ordered.sort(key=key, reverse=True)
    return ordered


class OpportunityEngine:
    """Reproducible Stage 5 Opportunity Engine.

    All inputs are bounded by ``as_of``: trend grouping/analytics come from the
    Trend Engine at the same cutoff, own video snapshots are filtered with
    ``captured_at <= as_of``, channel snapshots likewise, and channel metadata
    rows created after ``as_of`` are treated as unknown. Channel creation dates
    come from ``channels.published_at`` because no historical channel metadata
    snapshots exist yet (documented limitation).
    """

    def __init__(self, repository: Repository, *, clock=None) -> None:
        self.repository = repository
        self.db = repository.db
        self._clock = clock if clock is not None else repository.now

    def _now(self) -> datetime:
        return to_utc(self._clock())

    # ------------------------------------------------------------- fingerprint

    def _input_fingerprint(
        self,
        session,
        *,
        as_of_utc: datetime,
        explicit_as_of: bool,
        trend_result: TrendResult,
        config: OpportunityConfig,
    ) -> str:
        channel_ids = sorted(
            {
                str(channel_id)
                for row in trend_result.rows
                for channel_id in (row.get("channels") or [])
                if isinstance(channel_id, str) and channel_id
            }
        )
        channel_rows: list[tuple] = []
        channel_snapshots: list[tuple] = []
        channel_metadata_snapshots: list[tuple] = []
        for batch in range(0, len(channel_ids), 500):
            ids = channel_ids[batch:batch + 500]
            channel_rows.extend(
                session.execute(
                    select(Channel.channel_id, Channel.created_at)
                    .where(
                        Channel.channel_id.in_(ids),
                        Channel.created_at <= as_of_utc,
                    )
                    .order_by(Channel.channel_id.asc())
                ).all()
            )
            channel_snapshots.extend(
                session.execute(
                    select(
                        ChannelSnapshot.id,
                        ChannelSnapshot.channel_id,
                        ChannelSnapshot.captured_at,
                        ChannelSnapshot.subscriber_count,
                        ChannelSnapshot.total_views,
                        ChannelSnapshot.video_count,
                    )
                    .where(
                        ChannelSnapshot.channel_id.in_(ids),
                        ChannelSnapshot.captured_at <= as_of_utc,
                    )
                    .order_by(ChannelSnapshot.id.asc())
                ).all()
            )
            channel_metadata_snapshots.extend(
                session.execute(
                    select(
                        ChannelMetadataSnapshot.id,
                        ChannelMetadataSnapshot.channel_id,
                        ChannelMetadataSnapshot.run_id,
                        ChannelMetadataSnapshot.captured_at,
                        ChannelMetadataSnapshot.title,
                        ChannelMetadataSnapshot.published_at,
                        ChannelMetadataSnapshot.country,
                    )
                    .where(
                        ChannelMetadataSnapshot.channel_id.in_(ids),
                        ChannelMetadataSnapshot.captured_at <= as_of_utc,
                    )
                    .order_by(ChannelMetadataSnapshot.id.asc())
                ).all()
            )
        channel_rows.sort(key=lambda row: str(row[0]))
        channel_snapshots.sort(key=lambda row: int(row[0]))
        channel_metadata_snapshots.sort(key=lambda row: int(row[0]))
        payload = {
            "as_of": iso(as_of_utc),
            "explicit_as_of": explicit_as_of,
            "algorithm_version": OPPORTUNITY_ALGORITHM_VERSION,
            "trend_run_key": trend_result.run_key,
            "trend_algorithm_version": TREND_ALGORITHM_VERSION,
            "parameters": config.parameters(),
            "channels": [
                [channel_id, iso(created_at)]
                for channel_id, created_at in channel_rows
            ],
            "channel_metadata_snapshots": [
                [
                    int(snapshot_id),
                    channel_id,
                    run_id,
                    iso(captured_at),
                    title,
                    iso(published_at),
                    country,
                ]
                for (
                    snapshot_id,
                    channel_id,
                    run_id,
                    captured_at,
                    title,
                    published_at,
                    country,
                ) in channel_metadata_snapshots
            ],
            "channel_snapshots": [
                [
                    int(snapshot_id),
                    channel_id,
                    iso(captured_at),
                    subscriber_count,
                    total_views,
                    video_count,
                ]
                for (
                    snapshot_id,
                    channel_id,
                    captured_at,
                    subscriber_count,
                    total_views,
                    video_count,
                ) in channel_snapshots
            ],
        }
        encoded = json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _run_key(
        *,
        as_of_utc: datetime,
        config: OpportunityConfig,
        input_fingerprint: str,
    ) -> str:
        envelope = {
            "as_of": iso(as_of_utc),
            "algorithm_version": OPPORTUNITY_ALGORITHM_VERSION,
            "parameters": config.parameters(),
            "input_fingerprint": input_fingerprint,
        }
        encoded = json.dumps(
            envelope,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    # ----------------------------------------------------------- data loading

    def _load_channel_observations(
        self,
        session,
        channel_ids: list[str],
        *,
        as_of_utc: datetime,
        explicit_as_of: bool,
    ) -> tuple[dict[str, ChannelObservation], list[int], list[int]]:
        if not channel_ids:
            return {}, [], []
        channels: dict[str, Channel] = {}
        for batch in range(0, len(channel_ids), 500):
            ids = channel_ids[batch:batch + 500]
            for row in session.scalars(
                select(Channel).where(Channel.channel_id.in_(ids))
            ).all():
                channels[row.channel_id] = row

        snapshots_by_channel: dict[str, list[ChannelSnapshot]] = {}
        for batch in range(0, len(channel_ids), 500):
            ids = channel_ids[batch:batch + 500]
            for snapshot in session.scalars(
                select(ChannelSnapshot)
                .where(
                    ChannelSnapshot.channel_id.in_(ids),
                    ChannelSnapshot.captured_at <= as_of_utc,
                )
                .order_by(
                    ChannelSnapshot.channel_id.asc(),
                    ChannelSnapshot.captured_at.asc(),
                    ChannelSnapshot.id.asc(),
                )
            ).all():
                snapshots_by_channel.setdefault(snapshot.channel_id, []).append(snapshot)

        metadata_by_channel: dict[str, ChannelMetadataSnapshot] = {}
        first_channel_metadata_by_channel: dict[str, datetime] = {}
        for batch in range(0, len(channel_ids), 500):
            ids = channel_ids[batch:batch + 500]
            for snapshot in session.scalars(
                select(ChannelMetadataSnapshot)
                .where(
                    ChannelMetadataSnapshot.channel_id.in_(ids),
                    ChannelMetadataSnapshot.captured_at <= as_of_utc,
                )
                .order_by(
                    ChannelMetadataSnapshot.channel_id.asc(),
                    ChannelMetadataSnapshot.captured_at.asc(),
                    ChannelMetadataSnapshot.id.asc(),
                )
            ).all():
                metadata_by_channel[snapshot.channel_id] = snapshot
                captured_at = to_utc(snapshot.captured_at)
                existing = first_channel_metadata_by_channel.get(snapshot.channel_id)
                if existing is None or captured_at < existing:
                    first_channel_metadata_by_channel[snapshot.channel_id] = captured_at

        channels_with_metadata_history: set[str] = set()
        for batch in range(0, len(channel_ids), 500):
            ids = channel_ids[batch:batch + 500]
            channels_with_metadata_history.update(
                session.scalars(
                    select(ChannelMetadataSnapshot.channel_id)
                    .where(ChannelMetadataSnapshot.channel_id.in_(ids))
                    .distinct()
                ).all()
            )

        first_metadata_by_channel: dict[str, datetime] = {}
        for batch in range(0, len(channel_ids), 500):
            ids = channel_ids[batch:batch + 500]
            rows = session.execute(
                select(
                    VideoMetadataSnapshot.channel_id,
                    func.min(VideoMetadataSnapshot.captured_at),
                )
                .where(
                    VideoMetadataSnapshot.channel_id.in_(ids),
                    VideoMetadataSnapshot.captured_at <= as_of_utc,
                )
                .group_by(VideoMetadataSnapshot.channel_id)
            ).all()
            for channel_id, captured_at in rows:
                if channel_id is not None and captured_at is not None:
                    first_metadata_by_channel[str(channel_id)] = to_utc(captured_at)

        observations: dict[str, ChannelObservation] = {}
        used_snapshot_ids: set[int] = set()
        used_metadata_snapshot_ids: set[int] = set()
        for channel_id in channel_ids:
            channel = channels.get(channel_id)
            row_created_at = to_utc(channel.created_at) if channel is not None else None
            row_visible = row_created_at is not None and row_created_at <= as_of_utc

            metadata_snapshot = metadata_by_channel.get(channel_id)
            published_at: datetime | None = None
            metadata_snapshot_id: int | None = None
            metadata_snapshot_at: datetime | None = None
            if metadata_snapshot is not None:
                published_at = parse_utc(metadata_snapshot.published_at)
                metadata_snapshot_id = int(metadata_snapshot.id)
                metadata_snapshot_at = to_utc(metadata_snapshot.captured_at)
                used_metadata_snapshot_ids.add(metadata_snapshot_id)
            elif (
                not explicit_as_of
                and row_visible
                and channel is not None
                and channel_id not in channels_with_metadata_history
            ):
                # Legacy compatibility for ordinary (non-historical) calculations
                # on channels that existed before metadata history was introduced.
                published_at = parse_utc(channel.published_at)

            snapshots = snapshots_by_channel.get(channel_id, [])
            latest = snapshots[-1] if snapshots else None
            earliest = snapshots[0] if snapshots else None
            snapshot_ids: tuple[int, ...] = ()
            if latest is not None and earliest is not None:
                snapshot_ids = tuple(sorted({int(earliest.id), int(latest.id)}))
                used_snapshot_ids.update(snapshot_ids)

            first_candidates: list[datetime] = []
            if row_visible and row_created_at is not None:
                first_candidates.append(row_created_at)
            if earliest is not None:
                first_candidates.append(to_utc(earliest.captured_at))
            if channel_id in first_metadata_by_channel:
                first_candidates.append(first_metadata_by_channel[channel_id])
            if channel_id in first_channel_metadata_by_channel:
                first_candidates.append(first_channel_metadata_by_channel[channel_id])
            first_observed_at = min(first_candidates) if first_candidates else None

            observations[channel_id] = ChannelObservation(
                channel_id=channel_id,
                published_at=published_at,
                row_created_at=row_created_at,
                first_observed_at=first_observed_at,
                subscriber_count=latest.subscriber_count if latest is not None else None,
                total_views=latest.total_views if latest is not None else None,
                video_count=latest.video_count if latest is not None else None,
                latest_snapshot_id=int(latest.id) if latest is not None else None,
                latest_snapshot_at=to_utc(latest.captured_at) if latest is not None else None,
                earliest_snapshot_id=int(earliest.id) if earliest is not None else None,
                earliest_snapshot_at=to_utc(earliest.captured_at) if earliest is not None else None,
                earliest_subscriber_count=(
                    earliest.subscriber_count if earliest is not None else None
                ),
                earliest_total_views=earliest.total_views if earliest is not None else None,
                snapshot_ids=snapshot_ids,
                metadata_snapshot_id=metadata_snapshot_id,
                metadata_snapshot_at=metadata_snapshot_at,
            )
        return (
            observations,
            sorted(used_snapshot_ids),
            sorted(used_metadata_snapshot_ids),
        )

    def _load_video_snapshots(
        self, session, video_ids: list[str], *, as_of_utc: datetime
    ) -> dict[str, list[VideoSnapshotObservation]]:
        result: dict[str, list[VideoSnapshotObservation]] = {}
        for batch in range(0, len(video_ids), 500):
            ids = video_ids[batch:batch + 500]
            for snapshot in session.scalars(
                select(VideoSnapshot)
                .where(
                    VideoSnapshot.video_id.in_(ids),
                    VideoSnapshot.captured_at <= as_of_utc,
                )
                .order_by(
                    VideoSnapshot.video_id.asc(),
                    VideoSnapshot.captured_at.asc(),
                    VideoSnapshot.id.asc(),
                )
            ).all():
                result.setdefault(snapshot.video_id, []).append(
                    VideoSnapshotObservation(
                        snapshot_id=int(snapshot.id),
                        captured_at=to_utc(snapshot.captured_at),
                        view_count=snapshot.view_count,
                    )
                )
        return result

    @staticmethod
    def _opportunity_video(member: TrendGroupVideo) -> OpportunityVideo:
        snapshot_ids = member.video_snapshot_ids or []
        return OpportunityVideo(
            video_id=member.video_id,
            channel_id=member.channel_id,
            published_at=to_utc(member.published_at),
            format=member.format or "unknown",
            duration_seconds=member.duration_seconds,
            title=member.title,
            default_language=member.default_language,
            default_audio_language=member.default_audio_language,
            category_id=member.category_id,
            metadata_snapshot_id=member.metadata_snapshot_id,
            latest_views=member.latest_views,
            views_per_day=member.views_per_day,
            velocity_per_hour=member.velocity_per_hour,
            acceleration_direction=member.acceleration_direction or "unknown",
            rapid_growth=member.rapid_growth,
            accelerating=member.accelerating,
            outlier=member.outlier,
            outlier_score=member.outlier_score,
            data_confidence=member.data_confidence,
            video_snapshot_ids=tuple(
                int(item) for item in snapshot_ids if isinstance(item, int)
            ),
        )

    # --------------------------------------------------------------- calculate

    def calculate(
        self,
        *,
        as_of: datetime | None = None,
        config: OpportunityConfig | None = None,
        trend_config: TrendConfig | None = None,
    ) -> OpportunityResult:
        cfg = config or OpportunityConfig()
        tcfg = trend_config or TrendConfig()
        calculated_at = self._now()
        explicit_as_of = as_of is not None
        as_of_utc = to_utc(as_of) if as_of is not None else calculated_at
        if as_of_utc > calculated_at:
            raise ValueError("as_of must not be in the future relative to calculation time")

        trend_engine = TrendEngine(self.repository, clock=self._clock)
        trend_result = trend_engine.calculate(as_of=as_of_utc, config=tcfg)

        with self.db.session() as session:
            input_fingerprint = self._input_fingerprint(
                session,
                as_of_utc=as_of_utc,
                explicit_as_of=explicit_as_of,
                trend_result=trend_result,
                config=cfg,
            )
            run_key = self._run_key(
                as_of_utc=as_of_utc,
                config=cfg,
                input_fingerprint=input_fingerprint,
            )
            existing = session.scalar(
                select(OpportunityRun).where(OpportunityRun.run_key == run_key)
            )
            if existing is not None:
                return self._load_existing_result(session, existing, reused_existing=True)

        trend_rows = trend_result.rows
        primary_window_label = str(trend_result.parameters.get("primary_window") or "7d")
        primary_window_hours = float(
            trend_result.parameters.get("primary_window_hours") or 168.0
        )

        # Load trend members, own snapshots and channel observations at as_of.
        members_by_trend: dict[int, list[TrendGroupVideo]] = {}
        all_video_ids: set[str] = set()
        all_channel_ids: set[str] = set()
        with self.db.session() as session:
            for trend_row in trend_rows:
                trend_id = int(trend_row["id"])
                members = list(
                    session.scalars(
                        select(TrendGroupVideo)
                        .where(TrendGroupVideo.trend_id == trend_id)
                        .order_by(TrendGroupVideo.video_id.asc())
                    ).all()
                )
                members_by_trend[trend_id] = members
                for member in members:
                    all_video_ids.add(member.video_id)
                    if member.channel_id:
                        all_channel_ids.add(member.channel_id)

            snapshots_by_video = self._load_video_snapshots(
                session, sorted(all_video_ids), as_of_utc=as_of_utc
            )
            (
                channels,
                channel_snapshot_ids_used,
                channel_metadata_snapshot_ids_used,
            ) = self._load_channel_observations(
                session,
                sorted(all_channel_ids),
                as_of_utc=as_of_utc,
                explicit_as_of=explicit_as_of,
            )

            newcomer_analyzer = NewcomerAnalyzer(cfg)
            competition_analyzer = CompetitionAnalyzer(cfg)

            scored_rows: list[dict[str, object]] = []
            observed_video_snapshot_ids: set[int] = set()
            for trend_row in trend_rows:
                trend_id = int(trend_row["id"])
                members = members_by_trend.get(trend_id, [])
                videos = [self._opportunity_video(member) for member in members]
                windows = trend_row.get("windows")
                windows = windows if isinstance(windows, dict) else {}

                newcomer_stats = newcomer_analyzer.analyze(
                    videos,
                    channels,
                    as_of=as_of_utc,
                    window_hours=primary_window_hours,
                )
                primary_window = windows.get(primary_window_label)
                primary_window = primary_window if isinstance(primary_window, dict) else {}
                competition = competition_analyzer.analyze(
                    videos,
                    channels,
                    newcomer_stats,
                    as_of=as_of_utc,
                    primary_window=primary_window,
                    snapshots_by_video=snapshots_by_video,
                    publication_rate_per_day=(
                        float(trend_row["publication_rate_per_day"])
                        if isinstance(trend_row.get("publication_rate_per_day"), (int, float))
                        and not isinstance(trend_row.get("publication_rate_per_day"), bool)
                        else None
                    ),
                    publication_rate_change_ratio=(
                        float(trend_row["publication_rate_change_ratio"])
                        if isinstance(trend_row.get("publication_rate_change_ratio"), (int, float))
                        and not isinstance(trend_row.get("publication_rate_change_ratio"), bool)
                        else None
                    ),
                )
                momentum = compute_trend_momentum(
                    trend_row,
                    videos=videos,
                    windows=windows,
                    as_of=as_of_utc,
                    primary_window_label=primary_window_label,
                    primary_window_hours=primary_window_hours,
                    config=cfg,
                )
                newcomer_success = compute_newcomer_success(
                    videos,
                    newcomer_stats,
                    as_of=as_of_utc,
                    window_hours=primary_window_hours,
                    config=cfg,
                )
                entry = compute_entry_accessibility(
                    videos,
                    newcomer_stats,
                    windows=windows,
                    primary_window_label=primary_window_label,
                    config=cfg,
                )
                stability = compute_market_stability(
                    videos,
                    windows=windows,
                    as_of=as_of_utc,
                    primary_window_label=primary_window_label,
                    primary_window_hours=primary_window_hours,
                    config=cfg,
                )
                data_confidence = compute_data_confidence(
                    videos,
                    snapshots_by_video,
                    channels,
                    windows=windows,
                    as_of=as_of_utc,
                    config=cfg,
                )
                confidence_details = data_confidence.details.get("inputs") or {}
                if isinstance(confidence_details, dict):
                    for snapshot_id in confidence_details.get("observed_snapshot_ids") or []:
                        if isinstance(snapshot_id, int):
                            observed_video_snapshot_ids.add(snapshot_id)

                components = {
                    "trend_momentum": momentum,
                    "competition_level": competition,
                    "newcomer_success": newcomer_success,
                    "entry_accessibility": entry,
                    "market_stability": stability,
                    "data_confidence": data_confidence,
                }
                newcomer_limitations = [
                    str(item) for item in newcomer_stats.get("limitations") or []
                ]
                scored = compute_opportunity_score(
                    components,
                    config=cfg,
                    extra_limitations=newcomer_limitations,
                )
                raw_metrics = {
                    "components": {
                        name: {
                            "score": result.score,
                            "basis": result.basis,
                            "missing_reason": result.missing_reason,
                            "details": result.details,
                        }
                        for name, result in components.items()
                    },
                    "newcomer_analysis": newcomer_stats,
                    "competition_analysis": competition.details,
                    "entry_accessibility": entry.details,
                    "market_stability": stability.details,
                    "data_confidence": data_confidence.details,
                }
                scored_rows.append(
                    {
                        "trend_id": trend_id,
                        "trend_key": str(trend_row.get("trend_key") or ""),
                        "label": str(trend_row.get("label") or ""),
                        "trend_status": trend_row.get("status"),
                        "trend_score": trend_row.get("trend_score"),
                        "scored": scored,
                        "raw_metrics": raw_metrics,
                        "videos": videos,
                        "newcomer_stats": newcomer_stats,
                    }
                )

        trend_ids = sorted(int(row["id"]) for row in trend_rows)
        trend_video_snapshot_ids = {
            int(snapshot_id)
            for snapshot_id in trend_result.snapshot_ids
            if isinstance(snapshot_id, int)
        }
        snapshot_ids = sorted(trend_video_snapshot_ids | observed_video_snapshot_ids)
        metadata_snapshot_ids = sorted(
            {
                int(snapshot_id)
                for snapshot_id in trend_result.metadata_snapshot_ids
                if isinstance(snapshot_id, int)
            }
            | {
                int(video.metadata_snapshot_id)
                for item in scored_rows
                for video in item["videos"]
                if isinstance(video.metadata_snapshot_id, int)
            }
        )
        limitations = {
            "notes": [
                "Opportunity Score is an evidence-based ranking of opportunity attractiveness, "
                "not a forecast, virality guarantee or revenue prediction.",
                "Production complexity/cost cannot be established from available metadata "
                "and is explicitly marked unknown.",
                "Channel creation dates use historical channel_metadata_snapshots <= as_of; "
                "for legacy channels without metadata history explicit historical as_of treats "
                "them as unknown, and no backdated history is fabricated.",
                "Channel view concentration uses views gained inside one configurable window "
                "ending at as_of, not lifetime accumulated views.",
                "recently_observed means first seen in this database, not channel creation; "
                "newcomer categories are never merged into one metric.",
                "Missing components are excluded with weight renormalization; missing data is "
                "never replaced with zero.",
            ],
            "trend_run_limitations": trend_result.limitations,
            "eligible_video_count": len(all_video_ids),
            "eligible_channel_count": len(all_channel_ids),
        }

        with self.db.session() as session:
            existing = session.scalar(
                select(OpportunityRun).where(OpportunityRun.run_key == run_key)
            )
            if existing is not None:
                return self._load_existing_result(session, existing, reused_existing=True)

            run = OpportunityRun(
                run_key=run_key,
                calculated_at=calculated_at,
                as_of=as_of_utc,
                algorithm_version=OPPORTUNITY_ALGORITHM_VERSION,
                trend_run_id=trend_result.run_id,
                analytics_run_id=trend_result.analytics_run_id,
                parameters=cfg.parameters(),
                input_fingerprint=input_fingerprint,
                trend_ids=trend_ids,
                snapshot_ids=snapshot_ids,
                metadata_snapshot_ids=metadata_snapshot_ids,
                channel_snapshot_ids=channel_snapshot_ids_used,
                channel_metadata_snapshot_ids=channel_metadata_snapshot_ids_used,
                trends_evaluated=len(trend_rows),
                opportunities_count=len(scored_rows),
                status="completed",
                limitations=limitations,
            )
            session.add(run)
            session.flush()

            rows: list[dict[str, object]] = []
            for item in scored_rows:
                scored = item["scored"]
                trend_score = item.get("trend_score")
                opportunity = Opportunity(
                    opportunity_run_id=int(run.id),
                    trend_id=int(item["trend_id"]),
                    trend_key=str(item["trend_key"]),
                    label=str(item["label"]),
                    category=str(scored["category"]),
                    opportunity_score=scored["opportunity_score"],
                    potential_score=scored["potential_score"],
                    evidence_confidence=float(scored["evidence_confidence"]),
                    trend_score=(
                        float(trend_score)
                        if isinstance(trend_score, (int, float))
                        and not isinstance(trend_score, bool)
                        else None
                    ),
                    components=scored["component_scores"],
                    weights=scored["weights"],
                    explanation=scored["explanation"],
                    raw_metrics=item["raw_metrics"],
                    limitations=scored["limitations"],
                    created_at=calculated_at,
                )
                session.add(opportunity)
                session.flush()
                session.add(
                    OpportunityScoreHistory(
                        opportunity_id=int(opportunity.id),
                        opportunity_run_id=int(run.id),
                        trend_id=int(item["trend_id"]),
                        trend_key=str(item["trend_key"]),
                        trend_run_id=trend_result.run_id,
                        as_of=as_of_utc,
                        calculated_at=calculated_at,
                        algorithm_version=OPPORTUNITY_ALGORITHM_VERSION,
                        opportunity_score=scored["opportunity_score"],
                        potential_score=scored["potential_score"],
                        evidence_confidence=float(scored["evidence_confidence"]),
                        category=str(scored["category"]),
                        components=scored["component_scores"],
                        weights=scored["weights"],
                        explanation=scored["explanation"],
                        limitations=scored["limitations"],
                        created_at=calculated_at,
                    )
                )
                session.flush()
                rows.append(self._row_from_model(opportunity))

            rows = _sort_result_rows(rows)
            session.flush()

        return OpportunityResult(
            run_id=int(run.id),
            run_key=run_key,
            calculated_at=calculated_at,
            as_of=as_of_utc,
            algorithm_version=OPPORTUNITY_ALGORITHM_VERSION,
            parameters=cfg.parameters(),
            trend_run_id=trend_result.run_id,
            analytics_run_id=trend_result.analytics_run_id,
            trends_evaluated=len(trend_rows),
            opportunities_count=len(rows),
            rows=rows,
            trend_ids=trend_ids,
            snapshot_ids=snapshot_ids,
            metadata_snapshot_ids=metadata_snapshot_ids,
            channel_snapshot_ids=channel_snapshot_ids_used,
            limitations=limitations,
            reused_existing=False,
            channel_metadata_snapshot_ids=channel_metadata_snapshot_ids_used,
        )

    # ------------------------------------------------------------ read / detail

    @staticmethod
    def _row_from_model(opportunity: Opportunity) -> dict[str, object]:
        row = {
            column.name: getattr(opportunity, column.name)
            for column in Opportunity.__table__.columns
        }
        row["opportunity_id"] = int(opportunity.id)
        row["run_id"] = int(opportunity.opportunity_run_id)
        return row

    @staticmethod
    def _result_from_run(
        run: OpportunityRun, rows: list[dict[str, object]], *, reused_existing: bool
    ) -> OpportunityResult:
        return OpportunityResult(
            run_id=int(run.id),
            run_key=run.run_key,
            calculated_at=run.calculated_at,
            as_of=run.as_of,
            algorithm_version=run.algorithm_version,
            parameters=dict(run.parameters or {}),
            trend_run_id=run.trend_run_id,
            analytics_run_id=run.analytics_run_id,
            trends_evaluated=int(run.trends_evaluated),
            opportunities_count=int(run.opportunities_count),
            rows=_sort_result_rows(rows),
            trend_ids=list(run.trend_ids or []),
            snapshot_ids=list(run.snapshot_ids or []),
            metadata_snapshot_ids=list(run.metadata_snapshot_ids or []),
            channel_snapshot_ids=list(run.channel_snapshot_ids or []),
            limitations=dict(run.limitations or {}),
            reused_existing=reused_existing,
            channel_metadata_snapshot_ids=list(
                run.channel_metadata_snapshot_ids or []
            ),
        )

    def _load_existing_result(
        self, session, run: OpportunityRun, *, reused_existing: bool
    ) -> OpportunityResult:
        rows = [
            self._row_from_model(opportunity)
            for opportunity in session.scalars(
                select(Opportunity)
                .where(Opportunity.opportunity_run_id == run.id)
                .order_by(Opportunity.id.asc())
            ).all()
        ]
        return self._result_from_run(run, rows, reused_existing=reused_existing)

    def get_opportunity_detail(self, opportunity_id: int) -> dict[str, object] | None:
        """Return a stored opportunity with components, analysis and history."""

        with self.db.session() as session:
            opportunity = session.get(Opportunity, opportunity_id)
            if opportunity is None:
                return None
            run = session.get(OpportunityRun, opportunity.opportunity_run_id)
            row = self._row_from_model(opportunity)
            row["opportunity_id"] = int(opportunity.id)
            row["run_id"] = int(opportunity.opportunity_run_id)
            if run is not None:
                row["as_of"] = run.as_of
                row["calculated_at"] = run.calculated_at
                row["algorithm_version"] = run.algorithm_version
                row["parameters"] = run.parameters
                row["trend_run_id"] = run.trend_run_id
                row["analytics_run_id"] = run.analytics_run_id
                row["trend_ids"] = run.trend_ids
                row["snapshot_ids"] = run.snapshot_ids
                row["metadata_snapshot_ids"] = run.metadata_snapshot_ids
                row["channel_snapshot_ids"] = run.channel_snapshot_ids
                row["channel_metadata_snapshot_ids"] = (
                    run.channel_metadata_snapshot_ids
                )
                row["run_limitations"] = run.limitations
            row["score_history"] = [
                {
                    "opportunity_id": int(history.opportunity_id),
                    "opportunity_run_id": int(history.opportunity_run_id),
                    "trend_id": int(history.trend_id),
                    "trend_run_id": history.trend_run_id,
                    "as_of": history.as_of,
                    "calculated_at": history.calculated_at,
                    "opportunity_score": history.opportunity_score,
                    "potential_score": history.potential_score,
                    "evidence_confidence": history.evidence_confidence,
                    "category": history.category,
                }
                for history in session.scalars(
                    select(OpportunityScoreHistory)
                    .where(OpportunityScoreHistory.trend_key == opportunity.trend_key)
                    .order_by(
                        OpportunityScoreHistory.as_of.asc(),
                        OpportunityScoreHistory.id.asc(),
                    )
                ).all()
            ]
            return row
