"""Stage 3 analytics: reproducible calculated metrics separated from raw snapshots.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "analytics_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("algorithm_version", sa.String(length=32), nullable=False),
        sa.Column("period_days", sa.Integer(), nullable=False),
        sa.Column("min_confidence", sa.Float(), nullable=False),
        sa.Column("parameters", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="completed"),
        sa.Column("videos_analyzed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("videos_insufficient", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_analytics_runs_calculated_at", "analytics_runs", ["calculated_at"])

    op.create_table(
        "channel_baselines",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("analytics_run_id", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("format", sa.String(length=16), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sample_size", sa.Integer(), nullable=False),
        sa.Column("median_views", sa.Float(), nullable=True),
        sa.Column("median_views_per_day", sa.Float(), nullable=True),
        sa.Column("median_log10_views_per_day", sa.Float(), nullable=True),
        sa.Column("mad_views", sa.Float(), nullable=True),
        sa.Column("mad_views_per_day", sa.Float(), nullable=True),
        sa.Column("mad_log10_views_per_day", sa.Float(), nullable=True),
        sa.Column("median_age_days", sa.Float(), nullable=True),
        sa.Column("min_age_days", sa.Float(), nullable=True),
        sa.Column("max_age_days", sa.Float(), nullable=True),
        sa.Column("sample_video_ids", sa.JSON(), nullable=True),
        sa.Column("sample_snapshot_ids", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(
            ["analytics_run_id"],
            ["analytics_runs.id"],
            name="fk_channel_baselines_analytics_run_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.channel_id"],
            name="fk_channel_baselines_channel_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "analytics_run_id",
            "channel_id",
            "format",
            name="uq_channel_baselines_run_channel_format",
        ),
    )
    op.create_index(
        "ix_channel_baselines_channel_asof",
        "channel_baselines",
        ["channel_id", "as_of"],
    )

    op.create_table(
        "video_metrics",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("analytics_run_id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=True),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("algorithm_version", sa.String(length=32), nullable=False),
        sa.Column("source_snapshot_ids", sa.JSON(), nullable=True),
        sa.Column("peer_snapshot_ids", sa.JSON(), nullable=True),
        sa.Column("snapshot_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("view_snapshot_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("latest_snapshot_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("latest_views", sa.BigInteger(), nullable=True),
        sa.Column("age_days", sa.Float(), nullable=True),
        sa.Column("format", sa.String(length=16), nullable=True),
        sa.Column("views_delta", sa.BigInteger(), nullable=True),
        sa.Column("elapsed_hours", sa.Float(), nullable=True),
        sa.Column("velocity_per_hour", sa.Float(), nullable=True),
        sa.Column("velocity_per_day", sa.Float(), nullable=True),
        sa.Column("average_velocity_per_hour", sa.Float(), nullable=True),
        sa.Column("average_velocity_per_day", sa.Float(), nullable=True),
        sa.Column("latest_interval_hours", sa.Float(), nullable=True),
        sa.Column("latest_interval_views_delta", sa.BigInteger(), nullable=True),
        sa.Column("velocity_1h", sa.Float(), nullable=True),
        sa.Column("velocity_6h", sa.Float(), nullable=True),
        sa.Column("velocity_24h", sa.Float(), nullable=True),
        sa.Column("velocity_7d", sa.Float(), nullable=True),
        sa.Column("windows", sa.JSON(), nullable=True),
        sa.Column("acceleration_per_hour2", sa.Float(), nullable=True),
        sa.Column("velocity_change", sa.Float(), nullable=True),
        sa.Column("relative_velocity_change", sa.Float(), nullable=True),
        sa.Column(
            "acceleration_direction",
            sa.String(length=16),
            nullable=False,
            server_default="unknown",
        ),
        sa.Column("acceleration_interval_hours", sa.Float(), nullable=True),
        sa.Column("acceleration_reason", sa.String(length=64), nullable=True),
        sa.Column("outlier_score", sa.Float(), nullable=True),
        sa.Column("outlier_flag", sa.Boolean(), nullable=True),
        sa.Column("baseline_median_views", sa.Float(), nullable=True),
        sa.Column("baseline_median_views_per_day", sa.Float(), nullable=True),
        sa.Column("baseline_median_log10_views_per_day", sa.Float(), nullable=True),
        sa.Column("baseline_mad_log10_views_per_day", sa.Float(), nullable=True),
        sa.Column("baseline_sample_size", sa.Integer(), nullable=True),
        sa.Column("baseline_format", sa.String(length=16), nullable=True),
        sa.Column("outlier_reason", sa.String(length=64), nullable=True),
        sa.Column("data_confidence", sa.Float(), nullable=False, server_default=sa.text("0")),
        sa.Column("confidence_reasons", sa.JSON(), nullable=True),
        sa.Column("confidence_components", sa.JSON(), nullable=True),
        sa.Column(
            "insufficient_data",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("rapid_growth", sa.Boolean(), nullable=True),
        sa.Column("accelerating", sa.Boolean(), nullable=True),
        sa.Column("outlier", sa.Boolean(), nullable=True),
        sa.Column("viral_labels", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(
            ["analytics_run_id"],
            ["analytics_runs.id"],
            name="fk_video_metrics_analytics_run_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.video_id"],
            name="fk_video_metrics_video_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.channel_id"],
            name="fk_video_metrics_channel_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("analytics_run_id", "video_id", name="uq_video_metrics_run_video"),
    )
    op.create_index("ix_video_metrics_video_asof", "video_metrics", ["video_id", "as_of"])
    op.create_index("ix_video_metrics_channel_asof", "video_metrics", ["channel_id", "as_of"])


def downgrade() -> None:
    op.drop_index("ix_video_metrics_channel_asof", table_name="video_metrics")
    op.drop_index("ix_video_metrics_video_asof", table_name="video_metrics")
    op.drop_table("video_metrics")

    op.drop_index("ix_channel_baselines_channel_asof", table_name="channel_baselines")
    op.drop_table("channel_baselines")

    op.drop_index("ix_analytics_runs_calculated_at", table_name="analytics_runs")
    op.drop_table("analytics_runs")
