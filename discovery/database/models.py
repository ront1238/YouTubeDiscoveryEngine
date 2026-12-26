from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from discovery.database.base import Base
from discovery.database.types import UTCDateTime
from discovery.timeutils import utc_now


class Channel(Base):
    """Channel metadata only. All measurements live in channel_snapshots."""

    __tablename__ = "channels"

    channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    tracked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    videos: Mapped[list[Video]] = relationship(back_populates="channel")
    snapshots: Mapped[list[ChannelSnapshot]] = relationship(
        back_populates="channel",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Video(Base):
    """Video metadata only. No statistics are stored on this entity."""

    __tablename__ = "videos"
    __table_args__ = (Index("ix_videos_channel_id", "channel_id"),)

    video_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    channel_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("channels.channel_id", ondelete="SET NULL"),
        nullable=True,
    )
    channel_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    duration: Mapped[str | None] = mapped_column(String(32), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    video_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    default_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    default_audio_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    category_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    live_broadcast_content: Mapped[str | None] = mapped_column(String(16), nullable=True)
    definition: Mapped[str | None] = mapped_column(String(8), nullable=True)
    has_captions: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    licensed_content: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    embeddable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    tags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    topic_categories: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    format: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown", server_default="unknown"
    )
    format_is_estimate: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    channel: Mapped[Channel | None] = relationship(back_populates="videos")
    snapshots: Mapped[list[VideoSnapshot]] = relationship(
        back_populates="video",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    search_hits: Mapped[list[VideoSearchHit]] = relationship(
        back_populates="video",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class SearchQuery(Base):
    """Configurable YouTube search profile. Managed via CLI/DB without code edits."""

    __tablename__ = "search_queries"
    __table_args__ = (Index("ix_search_queries_active", "active"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    phrase: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    region: Mapped[str | None] = mapped_column(String(2), nullable=True)
    published_within_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    order: Mapped[str] = mapped_column(
        String(16), nullable=False, default="date", server_default="date"
    )
    category_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    content_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="any", server_default="any"
    )
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    runs: Mapped[list[SearchRun]] = relationship(back_populates="search_query")


class CollectionRun(Base):
    """One logical collector execution (discover, refresh, channels, etc.)."""

    __tablename__ = "collection_runs"
    __table_args__ = (Index("ix_collection_runs_started_at", "started_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    command: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    search_list_calls: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    videos_list_calls: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    channels_list_calls: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    search_queries_processed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    search_pages_fetched: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    videos_found: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    videos_new: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    videos_updated: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    channels_processed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    items_skipped: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    video_snapshots: Mapped[list[VideoSnapshot]] = relationship(back_populates="run")
    channel_snapshots: Mapped[list[ChannelSnapshot]] = relationship(back_populates="run")
    search_runs: Mapped[list[SearchRun]] = relationship(back_populates="collection_run")


class VideoSnapshot(Base):
    """One raw observation of video statistics at a point in time."""

    __tablename__ = "video_snapshots"
    __table_args__ = (
        UniqueConstraint("video_id", "run_id", name="uq_video_snapshots_video_run"),
        Index("ix_video_snapshots_video_captured", "video_id", "captured_at"),
        Index("ix_video_snapshots_run_id", "run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("videos.video_id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("collection_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    view_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    like_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    comment_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    video: Mapped[Video] = relationship(back_populates="snapshots")
    run: Mapped[CollectionRun | None] = relationship(back_populates="video_snapshots")


class ChannelSnapshot(Base):
    """One raw observation of channel statistics at a point in time."""

    __tablename__ = "channel_snapshots"
    __table_args__ = (
        UniqueConstraint("channel_id", "run_id", name="uq_channel_snapshots_channel_run"),
        Index("ix_channel_snapshots_channel_captured", "channel_id", "captured_at"),
        Index("ix_channel_snapshots_run_id", "run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("channels.channel_id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("collection_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    subscriber_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_views: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    video_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    channel: Mapped[Channel] = relationship(back_populates="snapshots")
    run: Mapped[CollectionRun | None] = relationship(back_populates="channel_snapshots")


class SearchRun(Base):
    """History of one search query execution (across pages) within a collection run."""

    __tablename__ = "search_runs"
    __table_args__ = (
        Index("ix_search_runs_collection_run_id", "collection_run_id"),
        Index("ix_search_runs_search_query_id", "search_query_id"),
        Index("ix_search_runs_searched_at", "searched_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    query: Mapped[str] = mapped_column(Text, nullable=False)
    searched_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    results_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    collection_run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("collection_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    search_query_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "search_queries.id",
            ondelete="SET NULL",
            name="fk_search_runs_search_query_id",
        ),
        nullable=True,
    )
    pages_fetched: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="completed", server_default="completed"
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    collection_run: Mapped[CollectionRun | None] = relationship(back_populates="search_runs")
    search_query: Mapped[SearchQuery | None] = relationship(back_populates="runs")
    hits: Mapped[list[VideoSearchHit]] = relationship(
        back_populates="search_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class VideoSearchHit(Base):
    """Associates a video with the search query execution that found it."""

    __tablename__ = "video_search_hits"
    __table_args__ = (
        UniqueConstraint("search_run_id", "video_id", name="uq_video_search_hits_run_video"),
        Index("ix_video_search_hits_video_id", "video_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    search_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "search_runs.id",
            ondelete="CASCADE",
            name="fk_video_search_hits_search_run_id",
        ),
        nullable=False,
    )
    video_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey(
            "videos.video_id",
            ondelete="CASCADE",
            name="fk_video_search_hits_video_id",
        ),
        nullable=False,
    )
    position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    search_run: Mapped[SearchRun] = relationship(back_populates="hits")
    video: Mapped[Video] = relationship(back_populates="search_hits")


class VideoMetadataSnapshot(Base):
    """Historical version of video metadata used by point-in-time analytics."""

    __tablename__ = "video_metadata_snapshots"
    __table_args__ = (
        Index("ix_video_metadata_snapshots_video_captured", "video_id", "captured_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("videos.video_id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("collection_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    format: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown", server_default="unknown"
    )
    format_is_estimate: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    default_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    default_audio_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    category_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    # Intentionally not a FK: the historical channel attribution must survive
    # later channel deletion/merge.
    channel_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    video: Mapped[Video] = relationship()


class AnalyticsRun(Base):
    """One reproducible analytics calculation batch. Raw snapshots are never modified."""

    __tablename__ = "analytics_runs"
    __table_args__ = (Index("ix_analytics_runs_calculated_at", "calculated_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    period_days: Mapped[int] = mapped_column(Integer, nullable=False)
    min_confidence: Mapped[float] = mapped_column(Float, nullable=False)
    parameters: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="completed", server_default="completed"
    )
    videos_analyzed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    videos_insufficient: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    metrics: Mapped[list[VideoMetric]] = relationship(
        back_populates="analytics_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    baselines: Mapped[list[ChannelBaseline]] = relationship(
        back_populates="analytics_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class ChannelBaseline(Base):
    """Robust channel baseline for one format, computed at a point in time."""

    __tablename__ = "channel_baselines"
    __table_args__ = (
        UniqueConstraint(
            "analytics_run_id",
            "channel_id",
            "format",
            name="uq_channel_baselines_run_channel_format",
        ),
        Index("ix_channel_baselines_channel_asof", "channel_id", "as_of"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    analytics_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "analytics_runs.id",
            ondelete="CASCADE",
            name="fk_channel_baselines_analytics_run_id",
        ),
        nullable=False,
    )
    channel_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey(
            "channels.channel_id",
            ondelete="CASCADE",
            name="fk_channel_baselines_channel_id",
        ),
        nullable=False,
    )
    format: Mapped[str] = mapped_column(String(16), nullable=False)
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    window_start: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False)
    median_views: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_log10_views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    mad_views: Mapped[float | None] = mapped_column(Float, nullable=True)
    mad_views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    mad_log10_views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_age_days: Mapped[float | None] = mapped_column(Float, nullable=True)
    min_age_days: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_age_days: Mapped[float | None] = mapped_column(Float, nullable=True)
    sample_video_ids: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    sample_snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)

    analytics_run: Mapped[AnalyticsRun] = relationship(back_populates="baselines")
    channel: Mapped[Channel] = relationship()


class VideoMetric(Base):
    """Calculated analytics for one video. Never overwrites raw snapshots."""

    __tablename__ = "video_metrics"
    __table_args__ = (
        UniqueConstraint("analytics_run_id", "video_id", name="uq_video_metrics_run_video"),
        Index("ix_video_metrics_video_asof", "video_id", "as_of"),
        Index("ix_video_metrics_channel_asof", "channel_id", "as_of"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    analytics_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "analytics_runs.id",
            ondelete="CASCADE",
            name="fk_video_metrics_analytics_run_id",
        ),
        nullable=False,
    )
    video_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey(
            "videos.video_id",
            ondelete="CASCADE",
            name="fk_video_metrics_video_id",
        ),
        nullable=False,
    )
    channel_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey(
            "channels.channel_id",
            ondelete="SET NULL",
            name="fk_video_metrics_channel_id",
        ),
        nullable=True,
    )
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    metadata_snapshot_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_known: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    source_snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    peer_snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    snapshot_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    view_snapshot_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    latest_snapshot_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    latest_views: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    age_days: Mapped[float | None] = mapped_column(Float, nullable=True)
    format: Mapped[str | None] = mapped_column(String(16), nullable=True)

    views_delta: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    elapsed_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    velocity_per_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    velocity_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    average_velocity_per_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    average_velocity_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    latest_interval_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    latest_interval_views_delta: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    velocity_1h: Mapped[float | None] = mapped_column(Float, nullable=True)
    velocity_6h: Mapped[float | None] = mapped_column(Float, nullable=True)
    velocity_24h: Mapped[float | None] = mapped_column(Float, nullable=True)
    velocity_7d: Mapped[float | None] = mapped_column(Float, nullable=True)
    windows: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    acceleration_per_hour2: Mapped[float | None] = mapped_column(Float, nullable=True)
    velocity_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    relative_velocity_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    acceleration_direction: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unknown", server_default="unknown"
    )
    acceleration_interval_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    acceleration_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    outlier_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    outlier_flag: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    baseline_median_views: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_median_views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_median_log10_views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_mad_log10_views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_sample_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    baseline_format: Mapped[str | None] = mapped_column(String(16), nullable=True)
    outlier_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    data_confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0")
    )
    confidence_reasons: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    confidence_components: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    insufficient_data: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )

    rapid_growth: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    accelerating: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    outlier: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    viral_labels: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)

    analytics_run: Mapped[AnalyticsRun] = relationship(back_populates="metrics")
    video: Mapped[Video] = relationship()
    channel: Mapped[Channel | None] = relationship()


class TrendRun(Base):
    """One reproducible trend-detection calculation batch."""

    __tablename__ = "trend_runs"
    __table_args__ = (
        UniqueConstraint("run_key", name="uq_trend_runs_run_key"),
        Index("ix_trend_runs_as_of", "as_of"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_key: Mapped[str] = mapped_column(String(64), nullable=False)
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    analytics_run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "analytics_runs.id",
            ondelete="SET NULL",
            name="fk_trend_runs_analytics_run_id",
        ),
        nullable=True,
    )
    parameters: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    videos_used: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    metadata_snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    trends_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    videos_in_scope: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    videos_with_historical_metadata: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    videos_grouped: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="completed", server_default="completed"
    )
    limitations: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    trends: Mapped[list[Trend]] = relationship(
        back_populates="trend_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Trend(Base):
    """One thematic group detected inside a trend run."""

    __tablename__ = "trends"
    __table_args__ = (
        UniqueConstraint("trend_run_id", "trend_key", name="uq_trends_run_key"),
        Index("ix_trends_trend_key", "trend_key"),
        Index("ix_trends_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trend_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "trend_runs.id",
            ondelete="CASCADE",
            name="fk_trends_trend_run_id",
        ),
        nullable=False,
    )
    trend_key: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    signature_terms: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    trend_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    content_growth_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    view_growth_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    channel_spread_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    outlier_density_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    recency_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    data_confidence_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    components: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    weights: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    explanation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    limitations: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    videos_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    total_videos: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    channels_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    total_channels: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    new_channels_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    publication_growth: Mapped[int | None] = mapped_column(Integer, nullable=True)
    publication_growth_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    publication_rate_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    publication_rate_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    publication_rate_change_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    channel_growth: Mapped[int | None] = mapped_column(Integer, nullable=True)
    channel_growth_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_views_per_day_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_views_per_day_change_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_velocity_per_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_velocity_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    median_velocity_change_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_velocity_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    high_acceleration_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    outlier_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    outlier_density: Mapped[float | None] = mapped_column(Float, nullable=True)
    format_distribution: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    language_distribution: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    windows: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )

    trend_run: Mapped[TrendRun] = relationship(back_populates="trends")
    group_videos: Mapped[list[TrendGroupVideo]] = relationship(
        back_populates="trend",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    score_history: Mapped[TrendScoreHistory | None] = relationship(
        back_populates="trend",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )


class TrendGroupVideo(Base):
    """Video membership and historical evidence for one detected trend."""

    __tablename__ = "trend_group_videos"
    __table_args__ = (
        UniqueConstraint("trend_id", "video_id", name="uq_trend_group_videos_trend_video"),
        Index("ix_trend_group_videos_video_id", "video_id"),
        Index("ix_trend_group_videos_channel_id", "channel_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trend_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "trends.id",
            ondelete="CASCADE",
            name="fk_trend_group_videos_trend_id",
        ),
        nullable=False,
    )
    video_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey(
            "videos.video_id",
            ondelete="CASCADE",
            name="fk_trend_group_videos_video_id",
        ),
        nullable=False,
    )
    channel_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    format: Mapped[str | None] = mapped_column(String(16), nullable=True)
    default_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    default_audio_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    category_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_snapshot_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    video_snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    matched_keywords: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    matched_tags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    matched_signals: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    similarity_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    latest_views: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    views_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    velocity_per_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    acceleration_per_hour2: Mapped[float | None] = mapped_column(Float, nullable=True)
    acceleration_direction: Mapped[str | None] = mapped_column(String(16), nullable=True)
    rapid_growth: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    accelerating: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    outlier: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    outlier_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    data_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)

    trend: Mapped[Trend] = relationship(back_populates="group_videos")
    video: Mapped[Video] = relationship()


class TrendScoreHistory(Base):
    """Immutable Trend Score observation for one detected trend."""

    __tablename__ = "trend_score_history"
    __table_args__ = (
        UniqueConstraint("trend_id", name="uq_trend_score_history_trend_id"),
        Index("ix_trend_score_history_trend_key_as_of", "trend_key", "as_of"),
        Index("ix_trend_score_history_run_id", "trend_run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trend_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "trends.id",
            ondelete="CASCADE",
            name="fk_trend_score_history_trend_id",
        ),
        nullable=False,
    )
    trend_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "trend_runs.id",
            ondelete="CASCADE",
            name="fk_trend_score_history_trend_run_id",
        ),
        nullable=False,
    )
    trend_key: Mapped[str] = mapped_column(String(64), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    trend_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    components: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    weights: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    explanation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    limitations: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )

    trend: Mapped[Trend] = relationship(back_populates="score_history")
    trend_run: Mapped[TrendRun] = relationship()
