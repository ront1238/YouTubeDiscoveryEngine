from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select

from discovery.analytics.engine import AnalyticsConfig, AnalyticsEngine
from discovery.database.models import (
    Trend,
    TrendGroupVideo,
    TrendRun,
    TrendScoreHistory,
    Video,
    VideoMetadataSnapshot,
    VideoSnapshot,
)
from discovery.database.repository import Repository
from discovery.trends.config import TREND_ALGORITHM_VERSION, TrendConfig
from discovery.trends.grouping import build_groups
from discovery.trends.scoring import compute_group_metrics
from discovery.trends.text import (
    effective_language,
    extract_title_features,
    normalize_language,
    normalize_tags,
)
from discovery.trends.types import TrendVideo
from discovery.timeutils import parse_utc, to_utc

CORE_COMPONENTS = ("content_growth", "channel_spread", "recency", "data_confidence")


@dataclass(frozen=True, slots=True)
class TrendResult:
    run_id: int
    run_key: str
    calculated_at: datetime
    as_of: datetime
    algorithm_version: str
    parameters: dict[str, object]
    analytics_run_id: int | None
    trends_count: int
    rows: list[dict[str, object]]
    videos_used: list[str]
    snapshot_ids: list[int]
    metadata_snapshot_ids: list[int]
    videos_in_scope: int
    videos_with_historical_metadata: int
    videos_grouped: int
    limitations: dict[str, object]
    reused_existing: bool = False


def _iso(value: datetime | None) -> str | None:
    return to_utc(value).isoformat() if value is not None else None


def _round_or_none(value: float | None, digits: int = 4) -> float | None:
    if value is None or not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return round(float(value), digits)


def _sort_result_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    ordered = sorted(rows, key=lambda row: str(row.get("trend_key") or ""))
    ordered.sort(
        key=lambda row: (
            row.get("trend_score") is not None,
            float(row["trend_score"]) if isinstance(row.get("trend_score"), (int, float)) else 0.0,
            float(row["content_growth_score"])
            if isinstance(row.get("content_growth_score"), (int, float))
            else 0.0,
        ),
        reverse=True,
    )
    return ordered


class TrendEngine:
    """Reproducible Trend Discovery Engine.

    Calculation is strictly bounded by ``as_of`` for videos, video snapshots and
    metadata snapshots. A deterministic input fingerprint + parameters hash makes
    repeated calculations with the same as_of and unchanged inputs idempotent.
    """

    def __init__(self, repository: Repository, *, clock=None) -> None:
        self.repository = repository
        self.db = repository.db
        self._clock = clock if clock is not None else repository.now

    def _now(self) -> datetime:
        return to_utc(self._clock())

    @staticmethod
    def _analytics_config(config: TrendConfig) -> AnalyticsConfig:
        return AnalyticsConfig(
            period_days=config.lookback_days,
            min_confidence=config.min_video_confidence,
            outlier_threshold=config.outlier_threshold,
            rapid_velocity_per_hour=config.rapid_velocity_per_hour,
        )

    # ------------------------------------------------------------- fingerprint

    def _input_fingerprint(self, session, as_of_utc: datetime) -> str:
        video_rows = session.execute(
            select(Video.video_id, Video.published_at)
            .where(Video.published_at <= as_of_utc)
            .order_by(Video.video_id.asc())
        ).all()
        snapshot_rows = session.execute(
            select(
                VideoSnapshot.id,
                VideoSnapshot.video_id,
                VideoSnapshot.captured_at,
                VideoSnapshot.view_count,
            )
            .where(VideoSnapshot.captured_at <= as_of_utc)
            .order_by(VideoSnapshot.id.asc())
        ).all()
        metadata_rows = session.scalars(
            select(VideoMetadataSnapshot)
            .where(VideoMetadataSnapshot.captured_at <= as_of_utc)
            .order_by(VideoMetadataSnapshot.id.asc())
        ).all()

        payload = {
            "videos": [[video_id, _iso(published_at)] for video_id, published_at in video_rows],
            "video_snapshots": [
                [int(snapshot_id), video_id, _iso(captured_at), view_count]
                for snapshot_id, video_id, captured_at, view_count in snapshot_rows
            ],
            "metadata_snapshots": [
                [
                    int(row.id),
                    row.video_id,
                    row.run_id,
                    _iso(row.captured_at),
                    row.format,
                    bool(row.format_is_estimate),
                    row.default_language,
                    row.default_audio_language,
                    row.category_id,
                    row.duration_seconds,
                    row.title,
                    row.channel_id,
                    list(row.tags) if isinstance(row.tags, list) else row.tags,
                ]
                for row in metadata_rows
            ],
        }
        encoded = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _run_key(
        *, as_of_utc: datetime, config: TrendConfig, input_fingerprint: str
    ) -> str:
        envelope = {
            "as_of": _iso(as_of_utc),
            "algorithm_version": TREND_ALGORITHM_VERSION,
            "parameters": config.parameters(),
            "input_fingerprint": input_fingerprint,
        }
        encoded = json.dumps(
            envelope, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    # --------------------------------------------------------------- calculate

    def calculate(
        self,
        *,
        as_of: datetime | None = None,
        config: TrendConfig | None = None,
    ) -> TrendResult:
        cfg = config or TrendConfig()
        calculated_at = self._now()
        as_of_utc = to_utc(as_of) if as_of is not None else calculated_at
        if as_of_utc > calculated_at:
            raise ValueError("as_of must not be in the future relative to calculation time")

        with self.db.session() as session:
            input_fingerprint = self._input_fingerprint(session, as_of_utc)
            run_key = self._run_key(
                as_of_utc=as_of_utc, config=cfg, input_fingerprint=input_fingerprint
            )
            existing = session.scalar(select(TrendRun).where(TrendRun.run_key == run_key))
            if existing is not None:
                return self._load_existing_result(session, existing, reused_existing=True)

        # Reuse the existing Analytics Engine (formulas untouched). Passing an
        # explicit cutoff makes its metadata lookup strict for both modes.
        analytics_result = AnalyticsEngine(self.repository, clock=self._clock).calculate(
            as_of=as_of_utc,
            config=self._analytics_config(cfg),
        )

        lookback_start = as_of_utc - timedelta(days=cfg.lookback_days)
        excluded_missing_published = 0
        excluded_future = 0
        excluded_outside_lookback = 0
        videos_in_scope = 0
        in_scope_rows: list[dict[str, object]] = []
        for row in analytics_result.rows:
            published_at = parse_utc(row.get("published_at"))
            if published_at is None:
                excluded_missing_published += 1
                continue
            if published_at > as_of_utc:
                excluded_future += 1
                continue
            if published_at < lookback_start:
                excluded_outside_lookback += 1
                continue
            videos_in_scope += 1
            in_scope_rows.append(row)

        metadata_ids = {
            int(row["metadata_snapshot_id"])
            for row in in_scope_rows
            if row.get("metadata_known") is True
            and isinstance(row.get("metadata_snapshot_id"), int)
        }
        metadata_by_id: dict[int, VideoMetadataSnapshot] = {}
        if metadata_ids:
            ordered_metadata_ids = sorted(metadata_ids)
            with self.db.session() as session:
                for start in range(0, len(ordered_metadata_ids), 500):
                    batch = ordered_metadata_ids[start:start + 500]
                    for metadata in session.scalars(
                        select(VideoMetadataSnapshot).where(
                            VideoMetadataSnapshot.id.in_(batch)
                        )
                    ).all():
                        metadata_by_id[int(metadata.id)] = metadata

        excluded_missing_metadata = 0
        excluded_missing_channel = 0
        excluded_no_signals = 0
        videos_with_historical_metadata = 0
        trend_videos: list[TrendVideo] = []
        for row in in_scope_rows:
            metadata_snapshot_id = row.get("metadata_snapshot_id")
            metadata = (
                metadata_by_id.get(int(metadata_snapshot_id))
                if row.get("metadata_known") is True
                and isinstance(metadata_snapshot_id, int)
                else None
            )
            if metadata is None or metadata.video_id != row.get("video_id"):
                excluded_missing_metadata += 1
                continue
            videos_with_historical_metadata += 1

            channel_id = metadata.channel_id or row.get("channel_id")
            if not isinstance(channel_id, str) or not channel_id:
                excluded_missing_channel += 1
                continue
            published_at = parse_utc(row.get("published_at"))
            if not isinstance(published_at, datetime):  # pragma: no cover - filtered above
                excluded_missing_published += 1
                continue

            title = metadata.title
            title_features = extract_title_features(title, cfg)
            tags = normalize_tags(metadata.tags, cfg)
            category_id = metadata.category_id
            if not (title_features.unigrams or title_features.phrases or tags or category_id):
                excluded_no_signals += 1
                continue

            latest_views = row.get("latest_views")
            if isinstance(latest_views, bool) or not isinstance(latest_views, int):
                latest_views = None
            age_days = (as_of_utc - published_at).total_seconds() / 86400.0
            views_per_day = (
                latest_views / age_days
                if latest_views is not None and age_days > 0
                else None
            )
            snapshot_ids = tuple(
                sorted(
                    {
                        int(snapshot_id)
                        for snapshot_id in (
                            list(row.get("source_snapshot_ids") or [])
                            + list(row.get("peer_snapshot_ids") or [])
                        )
                        if isinstance(snapshot_id, int)
                    }
                )
            )
            default_language = normalize_language(metadata.default_language)
            default_audio_language = normalize_language(metadata.default_audio_language)
            data_confidence = row.get("data_confidence")
            trend_videos.append(
                TrendVideo(
                    video_id=str(row["video_id"]),
                    title=title,
                    channel_id=channel_id,
                    published_at=published_at,
                    format=metadata.format or "unknown",
                    default_language=default_language,
                    default_audio_language=default_audio_language,
                    language=effective_language(
                        metadata.default_language, metadata.default_audio_language
                    ),
                    category_id=category_id,
                    duration_seconds=metadata.duration_seconds,
                    tags=tags,
                    title_features=title_features,
                    metadata_snapshot_id=int(metadata.id),
                    video_snapshot_ids=snapshot_ids,
                    latest_views=latest_views,
                    age_days=round(age_days, 4),
                    views_per_day=views_per_day,
                    velocity_per_hour=row.get("velocity_per_hour")
                    if isinstance(row.get("velocity_per_hour"), (int, float))
                    else None,
                    acceleration_per_hour2=row.get("acceleration_per_hour2")
                    if isinstance(row.get("acceleration_per_hour2"), (int, float))
                    else None,
                    acceleration_direction=str(row.get("acceleration_direction") or "unknown"),
                    rapid_growth=row.get("rapid_growth")
                    if isinstance(row.get("rapid_growth"), bool)
                    else None,
                    accelerating=row.get("accelerating")
                    if isinstance(row.get("accelerating"), bool)
                    else None,
                    outlier=row.get("outlier")
                    if isinstance(row.get("outlier"), bool)
                    else None,
                    outlier_score=row.get("outlier_score")
                    if isinstance(row.get("outlier_score"), (int, float))
                    else None,
                    data_confidence=float(data_confidence)
                    if isinstance(data_confidence, (int, float))
                    else 0.0,
                )
            )

        groups = build_groups(trend_videos, cfg)
        grouped_videos = [video for group in groups for video in group.members]
        videos_used = sorted({video.video_id for video in grouped_videos})
        snapshot_ids_used = sorted(
            {snapshot_id for video in grouped_videos for snapshot_id in video.video_snapshot_ids}
        )
        metadata_snapshot_ids_used = sorted(
            {video.metadata_snapshot_id for video in grouped_videos}
        )
        limitations: dict[str, object] = {
            "excluded_missing_published_at": excluded_missing_published,
            "excluded_future_videos": excluded_future,
            "excluded_outside_lookback": excluded_outside_lookback,
            "excluded_missing_metadata": excluded_missing_metadata,
            "excluded_missing_channel": excluded_missing_channel,
            "excluded_no_grouping_signals": excluded_no_signals,
            "eligible_videos_for_grouping": len(trend_videos),
            "ungrouped_videos": len(trend_videos) - len(grouped_videos),
            "notes": [
                "Groups are formed only from videos with historical metadata at as_of.",
                "Similarity is based on title/tag/category/format/language/duration metadata, "
                "not on video content.",
                "Groups below min_videos_per_trend or min_channels_per_trend are omitted.",
            ],
        }

        with self.db.session() as session:
            # Guard against a concurrent identical calculation.
            existing = session.scalar(select(TrendRun).where(TrendRun.run_key == run_key))
            if existing is not None:
                return self._load_existing_result(session, existing, reused_existing=True)

            run = TrendRun(
                run_key=run_key,
                calculated_at=calculated_at,
                as_of=as_of_utc,
                algorithm_version=TREND_ALGORITHM_VERSION,
                analytics_run_id=analytics_result.run_id,
                parameters=cfg.parameters(),
                input_fingerprint=input_fingerprint,
                videos_used=videos_used,
                snapshot_ids=snapshot_ids_used,
                metadata_snapshot_ids=metadata_snapshot_ids_used,
                trends_count=len(groups),
                videos_in_scope=videos_in_scope,
                videos_with_historical_metadata=videos_with_historical_metadata,
                videos_grouped=len(grouped_videos),
                status="completed",
                limitations=limitations,
            )
            session.add(run)
            session.flush()

            rows: list[dict[str, object]] = []
            for group in groups:
                members = list(group.members)
                metrics = compute_group_metrics(members, as_of=as_of_utc, config=cfg)
                trend = Trend(
                    trend_run_id=int(run.id),
                    trend_key=group.trend_key,
                    label=group.label,
                    signature_terms=list(group.signature_terms),
                    created_at=calculated_at,
                    **metrics,
                )
                session.add(trend)
                session.flush()

                member_models: list[TrendGroupVideo] = []
                for video in members:
                    evidence = group.evidence[video.video_id]
                    member = TrendGroupVideo(
                        trend_id=int(trend.id),
                        video_id=video.video_id,
                        channel_id=video.channel_id,
                        title=video.title,
                        published_at=video.published_at,
                        format=video.format,
                        default_language=video.default_language,
                        default_audio_language=video.default_audio_language,
                        category_id=video.category_id,
                        duration_seconds=video.duration_seconds,
                        metadata_snapshot_id=video.metadata_snapshot_id,
                        video_snapshot_ids=list(video.video_snapshot_ids),
                        matched_keywords=list(evidence.matched_keywords),
                        matched_tags=list(evidence.matched_tags),
                        matched_signals=list(evidence.matched_signals),
                        similarity_score=evidence.similarity_score,
                        latest_views=video.latest_views,
                        views_per_day=_round_or_none(video.views_per_day),
                        velocity_per_hour=_round_or_none(video.velocity_per_hour),
                        acceleration_per_hour2=_round_or_none(video.acceleration_per_hour2),
                        acceleration_direction=video.acceleration_direction,
                        rapid_growth=video.rapid_growth,
                        accelerating=video.accelerating,
                        outlier=video.outlier,
                        outlier_score=_round_or_none(video.outlier_score),
                        data_confidence=round(float(video.data_confidence), 4),
                    )
                    session.add(member)
                    member_models.append(member)

                session.add(
                    TrendScoreHistory(
                        trend_id=int(trend.id),
                        trend_run_id=int(run.id),
                        trend_key=group.trend_key,
                        as_of=as_of_utc,
                        calculated_at=calculated_at,
                        algorithm_version=TREND_ALGORITHM_VERSION,
                        trend_score=metrics["trend_score"],
                        status=str(metrics["status"]),
                        components=metrics["components"],
                        weights=metrics["weights"],
                        explanation=metrics["explanation"],
                        limitations=metrics["limitations"],
                        created_at=calculated_at,
                    )
                )
                session.flush()
                rows.append(self._trend_row_from_model(trend, member_models))

            rows = _sort_result_rows(rows)
        return TrendResult(
            run_id=int(run.id),
            run_key=run_key,
            calculated_at=calculated_at,
            as_of=as_of_utc,
            algorithm_version=TREND_ALGORITHM_VERSION,
            parameters=cfg.parameters(),
            analytics_run_id=analytics_result.run_id,
            trends_count=len(rows),
            rows=rows,
            videos_used=videos_used,
            snapshot_ids=snapshot_ids_used,
            metadata_snapshot_ids=metadata_snapshot_ids_used,
            videos_in_scope=videos_in_scope,
            videos_with_historical_metadata=videos_with_historical_metadata,
            videos_grouped=len(grouped_videos),
            limitations=limitations,
            reused_existing=False,
        )

    # ------------------------------------------------------------ read / detail

    @staticmethod
    def _trend_row_from_model(trend: Trend, members: list[TrendGroupVideo]) -> dict[str, object]:
        row = {column.name: getattr(trend, column.name) for column in Trend.__table__.columns}
        row["video_ids"] = sorted({member.video_id for member in members})
        row["channels"] = sorted(
            {member.channel_id for member in members if member.channel_id}
        )
        return row

    @staticmethod
    def _result_from_run(
        run: TrendRun, rows: list[dict[str, object]], *, reused_existing: bool
    ) -> TrendResult:
        return TrendResult(
            run_id=int(run.id),
            run_key=run.run_key,
            calculated_at=run.calculated_at,
            as_of=run.as_of,
            algorithm_version=run.algorithm_version,
            parameters=dict(run.parameters or {}),
            analytics_run_id=run.analytics_run_id,
            trends_count=len(rows),
            rows=_sort_result_rows(rows),
            videos_used=list(run.videos_used or []),
            snapshot_ids=list(run.snapshot_ids or []),
            metadata_snapshot_ids=list(run.metadata_snapshot_ids or []),
            videos_in_scope=int(run.videos_in_scope),
            videos_with_historical_metadata=int(run.videos_with_historical_metadata),
            videos_grouped=int(run.videos_grouped),
            limitations=dict(run.limitations or {}),
            reused_existing=reused_existing,
        )

    def _load_existing_result(
        self, session, run: TrendRun, *, reused_existing: bool
    ) -> TrendResult:
        rows: list[dict[str, object]] = []
        for trend in session.scalars(
            select(Trend).where(Trend.trend_run_id == run.id).order_by(Trend.id.asc())
        ).all():
            members = list(
                session.scalars(
                    select(TrendGroupVideo)
                    .where(TrendGroupVideo.trend_id == trend.id)
                    .order_by(TrendGroupVideo.video_id.asc())
                ).all()
            )
            rows.append(self._trend_row_from_model(trend, members))
        return self._result_from_run(run, rows, reused_existing=reused_existing)

    def get_trend_detail(self, trend_id: int) -> dict[str, object] | None:
        """Return a stored trend with members, channels, explanation and score history."""

        with self.db.session() as session:
            trend = session.get(Trend, trend_id)
            if trend is None:
                return None
            run = session.get(TrendRun, trend.trend_run_id)
            if run is None:  # pragma: no cover - FK guarantees this
                return None
            members = list(
                session.scalars(
                    select(TrendGroupVideo)
                    .where(TrendGroupVideo.trend_id == trend.id)
                    .order_by(
                        TrendGroupVideo.published_at.desc(),
                        TrendGroupVideo.video_id.asc(),
                    )
                ).all()
            )
            row = self._trend_row_from_model(trend, members)
            row["trend_id"] = int(trend.id)
            row["run_id"] = int(run.id)
            row["as_of"] = run.as_of
            row["calculated_at"] = run.calculated_at
            row["algorithm_version"] = run.algorithm_version
            row["run_limitations"] = run.limitations
            row["videos"] = [
                {column.name: getattr(member, column.name) for column in TrendGroupVideo.__table__.columns}
                for member in members
            ]
            primary_hours = float(
                (run.parameters or {}).get("primary_window_hours", 168.0)
            )
            current_start = run.as_of - timedelta(hours=primary_hours)
            channel_stats: dict[str, dict[str, int]] = {}
            for member in members:
                if not member.channel_id:
                    continue
                stats = channel_stats.setdefault(
                    member.channel_id, {"total_videos": 0, "current_window_videos": 0}
                )
                stats["total_videos"] += 1
                if member.published_at > current_start:
                    stats["current_window_videos"] += 1
            row["channel_list"] = [
                {"channel_id": channel_id, **stats}
                for channel_id, stats in sorted(
                    channel_stats.items(),
                    key=lambda item: (-item[1]["total_videos"], item[0]),
                )
            ]
            row["score_history"] = [
                {
                    "trend_id": int(history.trend_id),
                    "run_id": int(history.trend_run_id),
                    "as_of": history.as_of,
                    "calculated_at": history.calculated_at,
                    "trend_score": history.trend_score,
                    "status": history.status,
                }
                for history in session.scalars(
                    select(TrendScoreHistory)
                    .where(TrendScoreHistory.trend_key == trend.trend_key)
                    .order_by(TrendScoreHistory.as_of.asc(), TrendScoreHistory.id.asc())
                ).all()
            ]
            return row
