from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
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
    metadata_snapshots: Mapped[list[ChannelMetadataSnapshot]] = relationship(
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


class ChannelMetadataSnapshot(Base):
    """Historical version of channel metadata used by point-in-time opportunity analysis."""

    __tablename__ = "channel_metadata_snapshots"
    __table_args__ = (
        Index(
            "ix_channel_metadata_snapshots_channel_captured",
            "channel_id",
            "captured_at",
        ),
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
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    country: Mapped[str | None] = mapped_column(String(2), nullable=True)

    channel: Mapped[Channel] = relationship(back_populates="metadata_snapshots")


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
    # Stage 8.1: nullable historical fields. Rows created before 0012 keep NULL
    # ("unknown"), never fabricated empty values.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    topic_categories: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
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


class OpportunityRun(Base):
    """One reproducible Opportunity Engine calculation batch."""

    __tablename__ = "opportunity_runs"
    __table_args__ = (
        UniqueConstraint("run_key", name="uq_opportunity_runs_run_key"),
        Index("ix_opportunity_runs_as_of", "as_of"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_key: Mapped[str] = mapped_column(String(64), nullable=False)
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    trend_run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "trend_runs.id",
            ondelete="SET NULL",
            name="fk_opportunity_runs_trend_run_id",
        ),
        nullable=True,
    )
    analytics_run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "analytics_runs.id",
            ondelete="SET NULL",
            name="fk_opportunity_runs_analytics_run_id",
        ),
        nullable=True,
    )
    parameters: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    trend_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    metadata_snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    channel_snapshot_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    channel_metadata_snapshot_ids: Mapped[list[int] | None] = mapped_column(
        JSON, nullable=True
    )
    trends_evaluated: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    opportunities_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="completed", server_default="completed"
    )
    limitations: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    opportunities: Mapped[list[Opportunity]] = relationship(
        back_populates="opportunity_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Opportunity(Base):
    """One scored opportunity for a detected trend inside an opportunity run."""

    __tablename__ = "opportunities"
    __table_args__ = (
        UniqueConstraint(
            "opportunity_run_id", "trend_id", name="uq_opportunities_run_trend"
        ),
        Index("ix_opportunities_trend_key", "trend_key"),
        Index("ix_opportunities_category", "category"),
        Index("ix_opportunities_score", "opportunity_score"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    opportunity_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "opportunity_runs.id",
            ondelete="CASCADE",
            name="fk_opportunities_opportunity_run_id",
        ),
        nullable=False,
    )
    trend_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("trends.id", ondelete="CASCADE", name="fk_opportunities_trend_id"),
        nullable=False,
    )
    trend_key: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    opportunity_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    potential_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence_confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0")
    )
    trend_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    components: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    weights: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    explanation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    raw_metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    limitations: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )

    opportunity_run: Mapped[OpportunityRun] = relationship(back_populates="opportunities")
    trend: Mapped[Trend] = relationship()
    score_history: Mapped[OpportunityScoreHistory | None] = relationship(
        back_populates="opportunity",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )


class OpportunityScoreHistory(Base):
    """Immutable Opportunity Score observation for one opportunity."""

    __tablename__ = "opportunity_score_history"
    __table_args__ = (
        UniqueConstraint("opportunity_id", name="uq_opportunity_score_history_opportunity_id"),
        Index(
            "ix_opportunity_score_history_trend_key_as_of",
            "trend_key",
            "as_of",
        ),
        Index("ix_opportunity_score_history_run_id", "opportunity_run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    opportunity_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "opportunities.id",
            ondelete="CASCADE",
            name="fk_opportunity_score_history_opportunity_id",
        ),
        nullable=False,
    )
    opportunity_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "opportunity_runs.id",
            ondelete="CASCADE",
            name="fk_opportunity_score_history_opportunity_run_id",
        ),
        nullable=False,
    )
    trend_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "trends.id",
            ondelete="CASCADE",
            name="fk_opportunity_score_history_trend_id",
        ),
        nullable=False,
    )
    trend_key: Mapped[str] = mapped_column(String(64), nullable=False)
    trend_run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "trend_runs.id",
            ondelete="SET NULL",
            name="fk_opportunity_score_history_trend_run_id",
        ),
        nullable=True,
    )
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    opportunity_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    potential_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence_confidence: Mapped[float] = mapped_column(Float, nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    components: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    weights: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    explanation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    limitations: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )

    opportunity: Mapped[Opportunity] = relationship(back_populates="score_history")
    opportunity_run: Mapped[OpportunityRun] = relationship()
    trend: Mapped[Trend] = relationship()
    trend_run: Mapped[TrendRun | None] = relationship()


class AIRun(Base):
    """One Stage 6 AI Analyst execution for exactly one target."""

    __tablename__ = "ai_runs"
    __table_args__ = (
        UniqueConstraint(
            "run_key", "attempt", name="uq_ai_runs_run_key_attempt"
        ),
        Index("ix_ai_runs_run_key", "run_key"),
        Index("ix_ai_runs_as_of", "as_of"),
        Index("ix_ai_runs_status", "status"),
        Index("ix_ai_runs_batch_id", "batch_id"),
        CheckConstraint(
            "estimated_cost IS NULL OR (estimated_cost >= 0 AND estimated_cost < 1000000000000)",
            name="ck_ai_runs_estimated_cost_range",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_key: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    analysis_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False)
    target_key: Mapped[str] = mapped_column(String(128), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="deterministic", server_default="deterministic"
    )
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    analysis_language: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ru", server_default="ru"
    )
    concept_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="running", server_default="running"
    )
    parameters: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_scope: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    analyses_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    ai_calls_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    estimated_cost: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6), nullable=True
    )
    cost_currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    cost_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    limitations: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )

    analyses: Mapped[list[AIAnalysis]] = relationship(
        back_populates="ai_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AIAnalysis(Base):
    """Stored result of one ai_run."""

    __tablename__ = "ai_analyses"
    __table_args__ = (
        UniqueConstraint("ai_run_id", name="uq_ai_analyses_ai_run_id"),
        Index("ix_ai_analyses_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ai_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "ai_runs.id",
            ondelete="CASCADE",
            name="fk_ai_analyses_ai_run_id",
        ),
        nullable=False,
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    provenance: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    limitations: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )

    ai_run: Mapped[AIRun] = relationship(back_populates="analyses")
    concept_links: Mapped[list[AIAnalysisConcept]] = relationship(
        back_populates="analysis",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AIConcept(Base):
    """Canonical language-dependent generated concept."""

    __tablename__ = "ai_concepts"
    __table_args__ = (
        UniqueConstraint("concept_key", name="uq_ai_concepts_concept_key"),
        Index("ix_ai_concepts_priority_score", "priority_score"),
        Index("ix_ai_concepts_priority_category", "priority_category"),
        Index("ix_ai_concepts_manual_review_status", "manual_review_status"),
        Index("ix_ai_concepts_concept_key_version", "concept_key_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    concept_key: Mapped[str] = mapped_column(String(64), nullable=False)
    concept_key_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="concept-key-v1", server_default="concept-key-v1"
    )
    concept_language: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    target_audience: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    format_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    core_mechanic: Mapped[str | None] = mapped_column(Text, nullable=True)
    estimated_duration: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    production_method: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    differentiation: Mapped[str | None] = mapped_column(Text, nullable=True)
    differentiation_axes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    elements_from_observed_patterns: Mapped[list | None] = mapped_column(
        JSON, nullable=True
    )
    hypothesis_elements: Mapped[list | None] = mapped_column(JSON, nullable=True)
    supporting_evidence: Mapped[list | None] = mapped_column(JSON, nullable=True)
    risks: Mapped[list | None] = mapped_column(JSON, nullable=True)
    content_dependencies: Mapped[list | None] = mapped_column(JSON, nullable=True)
    priority_analysis_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "ai_analyses.id",
            ondelete="SET NULL",
            name="fk_ai_concepts_priority_analysis_id",
        ),
        nullable=True,
    )
    priority_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    priority_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    priority_qualitative_confidence: Mapped[str | None] = mapped_column(
        String(16), nullable=True
    )
    priority_components: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    priority_weights: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    priority_category: Mapped[str | None] = mapped_column(String(24), nullable=True)
    priority_history: Mapped[list | None] = mapped_column(JSON, nullable=True)
    similarity_warning: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    similarity_warning_history: Mapped[list | None] = mapped_column(JSON, nullable=True)
    manual_review_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="unreviewed", server_default="unreviewed"
    )
    manual_review_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    differentiation_review: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    priority_analysis: Mapped[AIAnalysis | None] = relationship(
        foreign_keys=[priority_analysis_id]
    )
    analysis_links: Mapped[list[AIAnalysisConcept]] = relationship(
        back_populates="concept",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AIAnalysisConcept(Base):
    """Many-to-many link between an analysis and a canonical concept."""

    __tablename__ = "ai_analysis_concepts"
    __table_args__ = (
        Index("ix_ai_analysis_concepts_analysis_id", "analysis_id"),
    )

    concept_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "ai_concepts.id",
            ondelete="CASCADE",
            name="fk_ai_analysis_concepts_concept_id",
        ),
        primary_key=True,
    )
    analysis_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "ai_analyses.id",
            ondelete="CASCADE",
            name="fk_ai_analysis_concepts_analysis_id",
        ),
        primary_key=True,
    )
    linked_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, default="generated", server_default="generated"
    )
    analysis_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    concept: Mapped[AIConcept] = relationship(back_populates="analysis_links")
    analysis: Mapped[AIAnalysis] = relationship(back_populates="concept_links")


class AILLMCall(Base):
    """AI provider call audit row and daily budget ledger reservation."""

    __tablename__ = "ai_llm_calls"
    __table_args__ = (
        Index("ix_ai_llm_calls_budget_day_status", "budget_day", "status"),
        Index("ix_ai_llm_calls_expires_at", "expires_at"),
        Index("ix_ai_llm_calls_request_hash", "request_hash"),
        Index("ix_ai_llm_calls_ai_run_id", "ai_run_id"),
        CheckConstraint(
            "status IN ('reserved','expired_consumed','completed','failed','rate_limited','invalid_response')",
            name="ck_ai_llm_calls_status",
        ),
        CheckConstraint(
            "reserved_requests >= 1 AND reserved_input_tokens >= 0 AND reserved_output_tokens >= 0 "
            "AND overrun_input_tokens >= 0 AND overrun_output_tokens >= 0 "
            "AND duplicate_late_response_count >= 0 "
            "AND (actual_requests IS NULL OR actual_requests >= 0) "
            "AND (actual_input_tokens IS NULL OR actual_input_tokens >= 0) "
            "AND (actual_output_tokens IS NULL OR actual_output_tokens >= 0) "
            "AND (duration_ms IS NULL OR duration_ms >= 0) "
            "AND (http_status IS NULL OR http_status >= 0)",
            name="ck_ai_llm_calls_non_negative",
        ),
        CheckConstraint(
            "(reserved_cost IS NULL OR (reserved_cost >= 0 AND reserved_cost < 1000000000000)) "
            "AND (actual_cost IS NULL OR (actual_cost >= 0 AND actual_cost < 1000000000000)) "
            "AND (overrun_cost IS NULL OR (overrun_cost >= 0 AND overrun_cost < 1000000000000))",
            name="ck_ai_llm_calls_money_range",
        ),
        CheckConstraint(
            "(actual_requests IS NULL OR actual_requests >= reserved_requests) "
            "AND (actual_input_tokens IS NULL OR actual_input_tokens >= reserved_input_tokens) "
            "AND (actual_output_tokens IS NULL OR actual_output_tokens >= reserved_output_tokens) "
            "AND (actual_cost IS NULL OR reserved_cost IS NULL OR actual_cost >= reserved_cost)",
            name="ck_ai_llm_calls_actual_ge_reserved",
        ),
        CheckConstraint(
            "(reservation_overrun = 1 AND actual_input_tokens IS NOT NULL AND actual_output_tokens IS NOT NULL "
            "AND overrun_input_tokens = actual_input_tokens - reserved_input_tokens "
            "AND overrun_output_tokens = actual_output_tokens - reserved_output_tokens "
            "AND ((reserved_cost IS NULL AND actual_cost IS NULL AND (overrun_cost IS NULL OR overrun_cost = 0)) "
            "OR (reserved_cost IS NOT NULL AND actual_cost IS NOT NULL AND overrun_cost = actual_cost - reserved_cost))) "
            "OR (reservation_overrun = 0 AND overrun_input_tokens = 0 AND overrun_output_tokens = 0 "
            "AND (overrun_cost IS NULL OR overrun_cost = 0))",
            name="ck_ai_llm_calls_overrun_consistency",
        ),
        CheckConstraint(
            "(status = 'reserved' AND outcome_unknown = 0 AND outcome_was_unknown = 0 "
            "AND reconciliation_pending = 0 AND late_response_received = 0 AND reconciled_at IS NULL "
            "AND finished_at IS NULL AND actual_requests IS NULL AND actual_input_tokens IS NULL "
            "AND actual_output_tokens IS NULL AND actual_cost IS NULL AND reservation_overrun = 0) "
            "OR (status = 'expired_consumed' AND outcome_unknown = 1 AND reconciliation_pending = 1 "
            "AND late_response_received = 0 AND reconciled_at IS NULL "
            "AND actual_requests = reserved_requests AND actual_input_tokens = reserved_input_tokens "
            "AND actual_output_tokens = reserved_output_tokens "
            "AND ((actual_cost IS NULL AND reserved_cost IS NULL) OR actual_cost = reserved_cost) "
            "AND reservation_overrun = 0) "
            "OR (status IN ('completed','failed','rate_limited','invalid_response') "
            "AND reconciliation_pending = 0 AND outcome_unknown = 0 "
            "AND actual_requests IS NOT NULL AND actual_input_tokens IS NOT NULL "
            "AND actual_output_tokens IS NOT NULL "
            "AND (late_response_received = 0 OR (outcome_was_unknown = 1 AND reconciled_at IS NOT NULL)) "
            "AND (reconciled_at IS NULL OR (late_response_received = 1 AND outcome_was_unknown = 1)))",
            name="ck_ai_llm_calls_state_consistency",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ai_run_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "ai_runs.id",
            ondelete="SET NULL",
            name="fk_ai_llm_calls_ai_run_id",
        ),
        nullable=True,
    )
    ai_analysis_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "ai_analyses.id",
            ondelete="SET NULL",
            name="fk_ai_llm_calls_ai_analysis_id",
        ),
        nullable=True,
    )
    budget_day: Mapped[str] = mapped_column(String(10), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    task: Mapped[str | None] = mapped_column(String(32), nullable=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="reserved", server_default="reserved"
    )
    reserved_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    reserved_requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    reserved_input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    reserved_output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    reserved_cost: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6), nullable=True
    )
    actual_requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_cost: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6), nullable=True
    )
    usage_estimated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    input_bound_mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="byte_upper_bound",
        server_default="byte_upper_bound",
    )
    strict_token_bound: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    outcome_unknown: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    outcome_was_unknown: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    reconciliation_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    late_response_received: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    reconciled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    unknown_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    terminal_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reservation_overrun: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    overrun_input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    overrun_output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    overrun_cost: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6), nullable=True
    )
    budget_limit_exceeded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    duplicate_late_response_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    reported_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    finish_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_sanitized: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(
        "metadata", JSON, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )

class MonitorState(Base):
    """Persistent singleton state of the local continuous monitoring runtime."""

    __tablename__ = "monitor_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    monitoring_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    last_command: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_command_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    last_cycle_started_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    last_cycle_finished_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    last_cycle_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    last_successful_collection_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    next_cycle_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_telegram_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_telegram_error_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    quota_blocked_until: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    quota_blocked_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_quota_notice_day: Mapped[str | None] = mapped_column(
        String(10), nullable=True
    )
    last_quota_notice_kind: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    last_alert_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_common_denominator_digest: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    cycles_total: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cycles_failed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    alerts_sent_total: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    alerts_failed_total: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    settings_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )


class MonitorCycle(Base):
    """One monitoring cycle log (collection, offline calculations, alerts)."""

    __tablename__ = "monitor_cycles"
    __table_args__ = (
        Index("ix_monitor_cycles_started_at", "started_at"),
        Index("ix_monitor_cycles_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="running", server_default="running"
    )
    trigger: Mapped[str] = mapped_column(
        String(24), nullable=False, default="scheduled", server_default="scheduled"
    )
    as_of: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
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
    alerts_created: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    alerts_sent: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    alerts_failed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    quota_exhausted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    youtube_errors: Mapped[list | None] = mapped_column(JSON, nullable=True)
    telegram_errors: Mapped[list | None] = mapped_column(JSON, nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )


class MonitorAlert(Base):
    """Persistent alert delivery history/queue (one row per alert event and chat)."""

    __tablename__ = "monitor_alerts"
    __table_args__ = (
        Index("ix_monitor_alerts_alert_key", "alert_key"),
        Index("ix_monitor_alerts_status", "status"),
        Index("ix_monitor_alerts_next_attempt_at", "next_attempt_at"),
        Index("ix_monitor_alerts_created_at", "created_at"),
        UniqueConstraint(
            "event_key", "chat_id", name="uq_monitor_alerts_event_chat"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(64), nullable=False)
    alert_key: Mapped[str] = mapped_column(String(160), nullable=False)
    alert_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(160), nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_text: Mapped[str] = mapped_column(Text, nullable=False)
    metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cycle_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "monitor_cycles.id",
            ondelete="SET NULL",
            name="fk_monitor_alerts_cycle_id",
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    telegram_message_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class MonitorAlertState(Base):
    """Deduplication state: last successfully sent event for each alert key."""

    __tablename__ = "monitor_alert_state"
    __table_args__ = (
        Index("ix_monitor_alert_state_last_sent_at", "last_sent_at"),
    )

    alert_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    alert_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(160), nullable=False)
    last_sent_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    last_metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    total_sent: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )


class TelegramProcessedUpdate(Base):
    """Processed Telegram update IDs, persisted to avoid duplicate command handling."""

    __tablename__ = "telegram_updates"
    __table_args__ = (
        Index("ix_telegram_updates_processed_at", "processed_at"),
    )

    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    command: Mapped[str | None] = mapped_column(String(32), nullable=True)
    processed_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class ThumbnailAsset(Base):
    """Content-addressed thumbnail image stored on the local filesystem.

    The SQLite row stores metadata only; binary image data lives under the
    configured thumbnail directory and is addressed by its SHA-256 digest.
    """

    __tablename__ = "thumbnail_assets"
    __table_args__ = (
        CheckConstraint(
            "byte_size > 0 AND width > 0 AND height > 0",
            name="ck_thumbnail_assets_positive_dimensions",
        ),
        CheckConstraint(
            "mime_type IN ('image/jpeg','image/png','image/webp')",
            name="ck_thumbnail_assets_mime_type",
        ),
    )

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(64), nullable=False)
    image_format: Mapped[str] = mapped_column(String(16), nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )


class VideoThumbnailObservation(Base):
    """Immutable history of thumbnail metadata and content observations.

    ``url_observed`` rows come from Collector metadata (URL/width/height only).
    Fetch rows record the actual content hash (``available``/``not_modified``)
    or the classified failure. The image bytes are never stored in SQLite.
    """

    __tablename__ = "video_thumbnail_observations"
    __table_args__ = (
        Index(
            "ix_video_thumbnail_observations_video_observed",
            "video_id",
            "observed_at",
        ),
        Index(
            "ix_video_thumbnail_observations_video_variant_observed",
            "video_id",
            "variant",
            "observed_at",
        ),
        Index("ix_video_thumbnail_observations_asset_sha256", "asset_sha256"),
        CheckConstraint(
            "status IN ("
            "'url_observed','available','not_modified','missing','blocked_url',"
            "'too_large','unsupported_mime','invalid_image','network_error','http_error'"
            ")",
            name="ck_video_thumbnail_observations_status",
        ),
        CheckConstraint(
            "(status = 'url_observed' AND fetched_at IS NULL AND asset_sha256 IS NULL) "
            "OR (status IN ('available','not_modified') AND fetched_at IS NOT NULL "
            "AND asset_sha256 IS NOT NULL) "
            "OR (status IN ('missing','blocked_url','too_large','unsupported_mime',"
            "'invalid_image','network_error','http_error') AND fetched_at IS NOT NULL "
            "AND asset_sha256 IS NULL)",
            name="ck_video_thumbnail_observations_state",
        ),
        CheckConstraint(
            "http_status IS NULL OR (http_status >= 100 AND http_status <= 599)",
            name="ck_video_thumbnail_observations_http_status",
        ),
        CheckConstraint(
            "byte_size IS NULL OR byte_size > 0",
            name="ck_video_thumbnail_observations_byte_size",
        ),
        CheckConstraint(
            "width IS NULL OR width > 0",
            name="ck_video_thumbnail_observations_width",
        ),
        CheckConstraint(
            "height IS NULL OR height > 0",
            name="ck_video_thumbnail_observations_height",
        ),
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
    variant: Mapped[str] = mapped_column(String(32), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    # Final URL after validated redirects (None when no fetch happened).
    final_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    fetched_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    asset_sha256: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("thumbnail_assets.sha256", ondelete="RESTRICT"),
        nullable=True,
    )
    byte_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    etag: Mapped[str | None] = mapped_column(String(256), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class VideoFeatureRecord(Base):
    """Immutable versioned feature extraction result for one video.

    Feature rows are append-only: a new algorithm/feature version or a changed
    source produces a new row; a retry with the same versions and source is
    idempotent. OCR/embeddings/visual classifiers can be added later without
    schema changes.
    """

    __tablename__ = "video_feature_records"
    __table_args__ = (
        UniqueConstraint(
            "video_id",
            "feature_type",
            "feature_version",
            "algorithm_version",
            "source_hash",
            name="uq_video_feature_records_version_source",
        ),
        Index(
            "ix_video_feature_records_video_type_extracted",
            "video_id",
            "feature_type",
            "extracted_at",
        ),
        Index(
            "ix_video_feature_records_thumbnail_asset",
            "thumbnail_asset_sha256",
        ),
        Index(
            "ix_video_feature_records_thumbnail_observation",
            "thumbnail_observation_id",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)",
            name="ck_video_feature_records_confidence",
        ),
        CheckConstraint(
            "source_kind IN ("
            "'thumbnail_asset','metadata_snapshot','video_snapshot',"
            "'content_artifact','external','manual'"
            ")",
            name="ck_video_feature_records_source_kind",
        ),
        CheckConstraint(
            "(source_kind = 'thumbnail_asset' AND thumbnail_asset_sha256 IS NOT NULL "
            "AND thumbnail_observation_id IS NOT NULL AND strict_as_of_eligible = 1) "
            "OR (source_kind <> 'thumbnail_asset' AND thumbnail_asset_sha256 IS NULL "
            "AND thumbnail_observation_id IS NULL)",
            name="ck_video_feature_records_source_asset",
        ),
        CheckConstraint(
            "strict_as_of_eligible = 0 OR "
            "(input_as_of IS NOT NULL AND input_as_of <= extracted_at)",
            name="ck_video_feature_records_strict_as_of",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("videos.video_id", ondelete="CASCADE"),
        nullable=False,
    )
    feature_type: Mapped[str] = mapped_column(String(64), nullable=False)
    feature_version: Mapped[str] = mapped_column(String(32), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    thumbnail_asset_sha256: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("thumbnail_assets.sha256", ondelete="RESTRICT"),
        nullable=True,
    )
    # Concrete observation that proves when the source image/content became
    # available to the system. Required for thumbnail_asset features.
    thumbnail_observation_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "video_thumbnail_observations.id",
            ondelete="CASCADE",
            name="fk_video_feature_records_thumbnail_observation_id",
        ),
        nullable=True,
    )
    extracted_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    input_as_of: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # True only when the source availability time is known and consistent with
    # extraction time. as_of queries exclude non-eligible records.
    strict_as_of_eligible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    result: Mapped[object] = mapped_column(JSON, nullable=False)
    result_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    provenance: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class AnalysisJob(Base):
    """Durable analysis job queue row with lease-based single-worker claiming."""

    __tablename__ = "analysis_jobs"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_analysis_jobs_dedupe_key"),
        Index(
            "ix_analysis_jobs_status_priority_created",
            "status",
            "priority",
            "created_at",
        ),
        Index("ix_analysis_jobs_job_type_status", "job_type", "status"),
        Index("ix_analysis_jobs_lease_expires_at", "lease_expires_at"),
        Index("ix_analysis_jobs_next_attempt_at", "next_attempt_at"),
        CheckConstraint(
            "status IN ('pending','leased','completed','failed','cancelled')",
            name="ck_analysis_jobs_status",
        ),
        CheckConstraint(
            "attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts",
            name="ck_analysis_jobs_attempts",
        ),
        CheckConstraint(
            "(status = 'leased' AND lease_owner IS NOT NULL "
            "AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND finished_at IS NULL) "
            "OR (status = 'pending' AND lease_owner IS NULL AND lease_token IS NULL "
            "AND lease_expires_at IS NULL AND finished_at IS NULL) "
            "OR (status = 'completed' AND lease_owner IS NULL AND lease_token IS NULL "
            "AND lease_expires_at IS NULL AND finished_at IS NOT NULL) "
            "OR (status = 'failed' AND lease_owner IS NULL AND lease_token IS NULL "
            "AND lease_expires_at IS NULL AND finished_at IS NOT NULL) "
            "OR (status = 'cancelled' AND lease_owner IS NULL AND lease_token IS NULL "
            "AND lease_expires_at IS NULL AND finished_at IS NOT NULL)",
            name="ck_analysis_jobs_lease_state",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=3, server_default=text("3")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Unique fencing token for each individual lease issuance. Owner ID alone
    # is not sufficient: the same worker_id may reclaim a job after restart.
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

class Stage8BudgetReservation(Base):
    """Persistent reservation/usage record of the Stage 8 Budget Guard.

    Statuses are disjoint:
    * ``active``    -> resources are reserved but not yet spent;
    * ``committed`` -> ``actual_resources`` are actual consumption;
    * ``released``  -> reservation was explicitly returned before work;
    * ``expired``   -> reservation TTL elapsed and it was released lazily.
    """

    __tablename__ = "stage8_budget_reservations"
    __table_args__ = (
        UniqueConstraint(
            "reservation_key",
            name="uq_stage8_budget_reservations_key",
        ),
        CheckConstraint(
            "status IN ('active','committed','released','expired')",
            name="ck_stage8_budget_reservations_status",
        ),
        CheckConstraint(
            "(status = 'active' AND finalized_at IS NULL "
            "AND actual_resources IS NULL AND expires_at > created_at) "
            "OR (status = 'committed' AND finalized_at IS NOT NULL "
            "AND actual_resources IS NOT NULL) "
            "OR (status IN ('released','expired') AND finalized_at IS NOT NULL "
            "AND actual_resources IS NULL)",
            name="ck_stage8_budget_reservations_state",
        ),
        Index(
            "ix_stage8_budget_reservations_period_status",
            "period_key",
            "status",
        ),
        Index("ix_stage8_budget_reservations_job_id", "job_id"),
        Index("ix_stage8_budget_reservations_expires_at", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reservation_key: Mapped[str] = mapped_column(String(128), nullable=False)
    job_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "analysis_jobs.id",
            ondelete="SET NULL",
            name="fk_stage8_budget_reservations_job_id",
        ),
        nullable=True,
    )
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    period_key: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reserved_resources: Mapped[dict] = mapped_column(JSON, nullable=False)
    actual_resources: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    finalized_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Stage8BudgetEvent(Base):
    """Append-only transparent journal of Budget Guard decisions."""

    __tablename__ = "stage8_budget_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ("
            "'reserved','denied','committed','released','expired','renewed','consumed'"
            ")",
            name="ck_stage8_budget_events_event_type",
        ),
        Index(
            "ix_stage8_budget_events_period_type",
            "period_key",
            "event_type",
        ),
        Index("ix_stage8_budget_events_reservation_key", "reservation_key"),
        Index("ix_stage8_budget_events_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    reservation_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    job_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "analysis_jobs.id",
            ondelete="SET NULL",
            name="fk_stage8_budget_events_job_id",
        ),
        nullable=True,
    )
    period_key: Mapped[str] = mapped_column(String(10), nullable=False)
    resources: Mapped[dict] = mapped_column(JSON, nullable=False)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

class PatternRun(Base):
    """One reproducible Stage 8.3 pattern-detection calculation run."""

    __tablename__ = "pattern_runs"
    __table_args__ = (
        UniqueConstraint("run_key", name="uq_pattern_runs_run_key"),
        CheckConstraint(
            "status IN ('completed','partial','failed','insufficient_data')",
            name="ck_pattern_runs_status",
        ),
        Index("ix_pattern_runs_as_of", "as_of"),
        Index("ix_pattern_runs_calculated_at", "calculated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_key: Mapped[str] = mapped_column(String(64), nullable=False)
    calculated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(32), nullable=False)
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    parameters: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    dataset_summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    limitations: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class PatternHypothesis(Base):
    """Versioned hypothesis row; history and lineage are append-only."""

    __tablename__ = "pattern_hypotheses"
    __table_args__ = (
        UniqueConstraint(
            "hypothesis_key",
            "version",
            name="uq_pattern_hypotheses_key_version",
        ),
        CheckConstraint(
            "status IN ('preliminary','emerging','supported','weakened','rejected','insufficient_data')",
            name="ck_pattern_hypotheses_status",
        ),
        CheckConstraint("version >= 1", name="ck_pattern_hypotheses_version"),
        CheckConstraint(
            "data_confidence IS NULL OR (data_confidence >= 0.0 AND data_confidence <= 1.0)",
            name="ck_pattern_hypotheses_data_confidence",
        ),
        CheckConstraint(
            "evidence_confidence IS NULL OR (evidence_confidence >= 0.0 AND evidence_confidence <= 1.0)",
            name="ck_pattern_hypotheses_evidence_confidence",
        ),
        CheckConstraint(
            "replication_confidence IS NULL OR (replication_confidence >= 0.0 AND replication_confidence <= 1.0)",
            name="ck_pattern_hypotheses_replication_confidence",
        ),
        CheckConstraint(
            "sample_videos >= 0 AND sample_channels >= 0 AND supporting_videos >= 0 "
            "AND supporting_channels >= 0 AND control_videos >= 0 AND control_channels >= 0",
            name="ck_pattern_hypotheses_counts",
        ),
        Index("ix_pattern_hypotheses_key_version", "hypothesis_key", "version"),
        Index("ix_pattern_hypotheses_status", "status"),
        Index("ix_pattern_hypotheses_run_id", "pattern_run_id"),
        Index("ix_pattern_hypotheses_parent_id", "parent_hypothesis_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hypothesis_key: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_hypothesis_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_hypotheses.id",
            ondelete="SET NULL",
            name="fk_pattern_hypotheses_parent_id",
        ),
        nullable=True,
    )
    pattern_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_runs.id",
            ondelete="CASCADE",
            name="fk_pattern_hypotheses_run_id",
        ),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    mechanic_type: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    definition: Mapped[dict] = mapped_column(JSON, nullable=False)
    observed_facts: Mapped[dict] = mapped_column(JSON, nullable=False)
    association: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    validation_status: Mapped[str] = mapped_column(String(32), nullable=False)
    data_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    association_strength: Mapped[float | None] = mapped_column(Float, nullable=True)
    replication_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    sample_videos: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sample_channels: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    supporting_videos: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    supporting_channels: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    control_videos: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    control_channels: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    niche_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    language_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    is_cross_niche: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    evidence_tier: Mapped[str | None] = mapped_column(String(24), nullable=True)
    early_signal: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    early_signal_reasons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    limitations: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class PatternObservation(Base):
    """Feature distribution/comparison statistics for one hypothesis/split."""

    __tablename__ = "pattern_observations"
    __table_args__ = (
        CheckConstraint(
            "split IN ('discovery','holdout','all')",
            name="ck_pattern_observations_split",
        ),
        CheckConstraint(
            "feature_kind IN ('boolean','numeric','categorical')",
            name="ck_pattern_observations_feature_kind",
        ),
        Index("ix_pattern_observations_hypothesis", "hypothesis_id"),
        Index("ix_pattern_observations_run_id", "pattern_run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hypothesis_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_hypotheses.id",
            ondelete="CASCADE",
            name="fk_pattern_observations_hypothesis_id",
        ),
        nullable=False,
    )
    pattern_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_runs.id",
            ondelete="CASCADE",
            name="fk_pattern_observations_run_id",
        ),
        nullable=False,
    )
    feature_name: Mapped[str] = mapped_column(String(64), nullable=False)
    feature_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    split: Mapped[str] = mapped_column(String(16), nullable=False)
    success_n: Mapped[int] = mapped_column(Integer, nullable=False)
    success_channels: Mapped[int] = mapped_column(Integer, nullable=False)
    success_support: Mapped[int] = mapped_column(Integer, nullable=False)
    success_prevalence: Mapped[float | None] = mapped_column(Float, nullable=True)
    control_n: Mapped[int] = mapped_column(Integer, nullable=False)
    control_channels: Mapped[int] = mapped_column(Integer, nullable=False)
    control_support: Mapped[int] = mapped_column(Integer, nullable=False)
    control_prevalence: Mapped[float | None] = mapped_column(Float, nullable=True)
    prevalence_difference: Mapped[float | None] = mapped_column(Float, nullable=True)
    effect_size: Mapped[float | None] = mapped_column(Float, nullable=True)
    ci_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    ci_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    adjusted_p_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    robustness: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    data_quality: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class PatternEvidence(Base):
    """Video-level supporting evidence linked to a hypothesis version."""

    __tablename__ = "pattern_evidence"
    __table_args__ = (
        CheckConstraint(
            "role IN ('supporting','contradicting')",
            name="ck_pattern_evidence_role",
        ),
        CheckConstraint(
            "group_name IN ('fast_growing','control')",
            name="ck_pattern_evidence_group_name",
        ),
        Index("ix_pattern_evidence_hypothesis", "hypothesis_id"),
        Index("ix_pattern_evidence_run_id", "pattern_run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hypothesis_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_hypotheses.id",
            ondelete="CASCADE",
            name="fk_pattern_evidence_hypothesis_id",
        ),
        nullable=False,
    )
    pattern_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_runs.id",
            ondelete="CASCADE",
            name="fk_pattern_evidence_run_id",
        ),
        nullable=False,
    )
    video_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey(
            "videos.video_id",
            ondelete="CASCADE",
            name="fk_pattern_evidence_video_id",
        ),
        nullable=False,
    )
    channel_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    group_name: Mapped[str] = mapped_column(String(16), nullable=False)
    feature_name: Mapped[str] = mapped_column(String(64), nullable=False)
    has_feature: Mapped[bool] = mapped_column(Boolean, nullable=False)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class PatternCounterexample(Base):
    """Counterexample or alternative-explanation row for a hypothesis."""

    __tablename__ = "pattern_counterexamples"
    __table_args__ = (
        CheckConstraint(
            "category IN ("
            "'control_with_feature','success_without_feature','dominant_channel',"
            "'topic_dependence','period_dependence','alternative_explanation'"
            ")",
            name="ck_pattern_counterexamples_category",
        ),
        Index("ix_pattern_counterexamples_hypothesis", "hypothesis_id"),
        Index("ix_pattern_counterexamples_run_id", "pattern_run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hypothesis_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_hypotheses.id",
            ondelete="CASCADE",
            name="fk_pattern_counterexamples_hypothesis_id",
        ),
        nullable=False,
    )
    pattern_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_runs.id",
            ondelete="CASCADE",
            name="fk_pattern_counterexamples_run_id",
        ),
        nullable=False,
    )
    video_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey(
            "videos.video_id",
            ondelete="SET NULL",
            name="fk_pattern_counterexamples_video_id",
        ),
        nullable=True,
    )
    channel_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    category: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    metrics: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class PatternValidation(Base):
    """One statistical validation result for a hypothesis version."""

    __tablename__ = "pattern_validations"
    __table_args__ = (
        CheckConstraint(
            "method IN ('matched_controls','exact_test','welch_t','bootstrap',"
            "'multiple_testing','holdout','sensitivity','channel_independence',"
            "'early_signal')",
            name="ck_pattern_validations_method",
        ),
        CheckConstraint(
            "split IN ('discovery','holdout','all')",
            name="ck_pattern_validations_split",
        ),
        Index("ix_pattern_validations_hypothesis", "hypothesis_id"),
        Index("ix_pattern_validations_run_id", "pattern_run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hypothesis_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_hypotheses.id",
            ondelete="CASCADE",
            name="fk_pattern_validations_hypothesis_id",
        ),
        nullable=False,
    )
    pattern_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_runs.id",
            ondelete="CASCADE",
            name="fk_pattern_validations_run_id",
        ),
        nullable=False,
    )
    method: Mapped[str] = mapped_column(String(32), nullable=False)
    split: Mapped[str] = mapped_column(String(16), nullable=False)
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    statistic_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    statistic_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    p_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    adjusted_p_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    ci_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    ci_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class PatternSnapshot(Base):
    """Immutable per-run snapshot of hypothesis state for history/lineage."""

    __tablename__ = "pattern_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "pattern_run_id",
            "hypothesis_key",
            name="uq_pattern_snapshots_run_key",
        ),
        Index("ix_pattern_snapshots_key_asof", "hypothesis_key", "as_of"),
        Index("ix_pattern_snapshots_run_id", "pattern_run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pattern_run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_runs.id",
            ondelete="CASCADE",
            name="fk_pattern_snapshots_run_id",
        ),
        nullable=False,
    )
    hypothesis_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "pattern_hypotheses.id",
            ondelete="SET NULL",
            name="fk_pattern_snapshots_hypothesis_id",
        ),
        nullable=True,
    )
    hypothesis_key: Mapped[str] = mapped_column(String(128), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    data_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)

class ChannelImageObservation(Base):
    """Content-addressed observation of a channel avatar or banner image."""

    __tablename__ = "channel_image_observations"
    __table_args__ = (
        Index(
            "ix_channel_image_observations_channel_kind_observed",
            "channel_id",
            "image_kind",
            "observed_at",
        ),
        CheckConstraint(
            "image_kind IN ('avatar','banner')",
            name="ck_channel_image_observations_kind",
        ),
        CheckConstraint(
            "status IN ('available','not_modified','missing','blocked_url','too_large',"
            "'unsupported_mime','invalid_image','network_error','http_error')",
            name="ck_channel_image_observations_status",
        ),
        CheckConstraint(
            "status IN ('available','not_modified') AND fetched_at IS NOT NULL "
            "AND asset_sha256 IS NOT NULL OR "
            "status NOT IN ('available','not_modified') AND fetched_at IS NOT NULL "
            "AND asset_sha256 IS NULL",
            name="ck_channel_image_observations_state",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("channels.channel_id", ondelete="CASCADE"),
        nullable=False,
    )
    image_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    final_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    fetched_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    asset_sha256: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("thumbnail_assets.sha256", ondelete="RESTRICT"),
        nullable=True,
    )
    byte_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class ChannelFeatureRecord(Base):
    """Versioned local visual feature record for a channel avatar/banner."""

    __tablename__ = "channel_feature_records"
    __table_args__ = (
        UniqueConstraint(
            "channel_id",
            "image_kind",
            "feature_type",
            "feature_version",
            "algorithm_version",
            "source_hash",
            name="uq_channel_feature_records_version_source",
        ),
        Index(
            "ix_channel_feature_records_channel_kind_time",
            "channel_id",
            "image_kind",
            "extracted_at",
        ),
        CheckConstraint(
            "image_kind IN ('avatar','banner')",
            name="ck_channel_feature_records_kind",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("channels.channel_id", ondelete="CASCADE"),
        nullable=False,
    )
    image_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    feature_type: Mapped[str] = mapped_column(String(64), nullable=False)
    feature_version: Mapped[str] = mapped_column(String(32), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False)
    source_asset_sha256: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("thumbnail_assets.sha256", ondelete="RESTRICT"),
        nullable=False,
    )
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    input_as_of: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    extracted_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    strict_as_of_eligible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    result: Mapped[object] = mapped_column(JSON, nullable=False)
    result_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    provenance: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class VideoTranscript(Base):
    """Optional transcript artifact for a video, when supplied by an authorized source."""

    __tablename__ = "video_transcripts"
    __table_args__ = (
        Index("ix_video_transcripts_video_captured", "video_id", "captured_at"),
        UniqueConstraint(
            "video_id",
            "language",
            "source",
            "captured_at",
            name="uq_video_transcripts_source_version",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("videos.video_id", ondelete="CASCADE"),
        nullable=False,
    )
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    segments: Mapped[list | None] = mapped_column(JSON, nullable=True)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )

class ChannelVisualMetadata(Base):
    """Historical channel branding URLs (avatar variants and banner external URL)."""

    __tablename__ = "channel_visual_metadata"
    __table_args__ = (
        Index(
            "ix_channel_visual_metadata_channel_captured",
            "channel_id",
            "captured_at",
        ),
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
    avatar_urls: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    banner_url: Mapped[str | None] = mapped_column(Text, nullable=True)
