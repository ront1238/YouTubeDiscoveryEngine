"""Stage 4: Trend Discovery Engine storage and historical metadata tags.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Tags are needed for historical tag-overlap grouping; old metadata versions
    # keep NULL tags (no fabricated history).
    op.add_column("video_metadata_snapshots", sa.Column("tags", sa.JSON(), nullable=True))

    op.create_table(
        "trend_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_key", sa.String(length=64), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("algorithm_version", sa.String(length=32), nullable=False),
        sa.Column("analytics_run_id", sa.Integer(), nullable=True),
        sa.Column("parameters", sa.JSON(), nullable=True),
        sa.Column("input_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("videos_used", sa.JSON(), nullable=True),
        sa.Column("snapshot_ids", sa.JSON(), nullable=True),
        sa.Column("metadata_snapshot_ids", sa.JSON(), nullable=True),
        sa.Column("trends_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("videos_in_scope", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "videos_with_historical_metadata",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("videos_grouped", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="completed"),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(
            ["analytics_run_id"],
            ["analytics_runs.id"],
            name="fk_trend_runs_analytics_run_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_key", name="uq_trend_runs_run_key"),
    )
    op.create_index("ix_trend_runs_as_of", "trend_runs", ["as_of"])

    op.create_table(
        "trends",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("trend_run_id", sa.Integer(), nullable=False),
        sa.Column("trend_key", sa.String(length=64), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("signature_terms", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("trend_score", sa.Float(), nullable=True),
        sa.Column("content_growth_score", sa.Float(), nullable=True),
        sa.Column("view_growth_score", sa.Float(), nullable=True),
        sa.Column("channel_spread_score", sa.Float(), nullable=True),
        sa.Column("outlier_density_score", sa.Float(), nullable=True),
        sa.Column("recency_score", sa.Float(), nullable=True),
        sa.Column("data_confidence_score", sa.Float(), nullable=True),
        sa.Column("components", sa.JSON(), nullable=True),
        sa.Column("weights", sa.JSON(), nullable=True),
        sa.Column("explanation", sa.JSON(), nullable=True),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.Column("videos_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("total_videos", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("channels_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("total_channels", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("new_channels_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("publication_growth", sa.Integer(), nullable=True),
        sa.Column("publication_growth_ratio", sa.Float(), nullable=True),
        sa.Column("publication_rate_per_day", sa.Float(), nullable=True),
        sa.Column("publication_rate_change", sa.Float(), nullable=True),
        sa.Column("publication_rate_change_ratio", sa.Float(), nullable=True),
        sa.Column("channel_growth", sa.Integer(), nullable=True),
        sa.Column("channel_growth_ratio", sa.Float(), nullable=True),
        sa.Column("median_views_per_day", sa.Float(), nullable=True),
        sa.Column("median_views_per_day_change", sa.Float(), nullable=True),
        sa.Column("median_views_per_day_change_ratio", sa.Float(), nullable=True),
        sa.Column("median_velocity_per_hour", sa.Float(), nullable=True),
        sa.Column("median_velocity_change", sa.Float(), nullable=True),
        sa.Column("median_velocity_change_ratio", sa.Float(), nullable=True),
        sa.Column("high_velocity_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "high_acceleration_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("outlier_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("outlier_density", sa.Float(), nullable=True),
        sa.Column("format_distribution", sa.JSON(), nullable=True),
        sa.Column("language_distribution", sa.JSON(), nullable=True),
        sa.Column("windows", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["trend_run_id"],
            ["trend_runs.id"],
            name="fk_trends_trend_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("trend_run_id", "trend_key", name="uq_trends_run_key"),
    )
    op.create_index("ix_trends_trend_key", "trends", ["trend_key"])
    op.create_index("ix_trends_status", "trends", ["status"])

    op.create_table(
        "trend_group_videos",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("trend_id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("format", sa.String(length=16), nullable=True),
        sa.Column("default_language", sa.String(length=16), nullable=True),
        sa.Column("default_audio_language", sa.String(length=16), nullable=True),
        sa.Column("category_id", sa.String(length=16), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("metadata_snapshot_id", sa.Integer(), nullable=True),
        sa.Column("video_snapshot_ids", sa.JSON(), nullable=True),
        sa.Column("matched_keywords", sa.JSON(), nullable=True),
        sa.Column("matched_tags", sa.JSON(), nullable=True),
        sa.Column("matched_signals", sa.JSON(), nullable=True),
        sa.Column("similarity_score", sa.Float(), nullable=True),
        sa.Column("latest_views", sa.BigInteger(), nullable=True),
        sa.Column("views_per_day", sa.Float(), nullable=True),
        sa.Column("velocity_per_hour", sa.Float(), nullable=True),
        sa.Column("acceleration_per_hour2", sa.Float(), nullable=True),
        sa.Column("acceleration_direction", sa.String(length=16), nullable=True),
        sa.Column("rapid_growth", sa.Boolean(), nullable=True),
        sa.Column("accelerating", sa.Boolean(), nullable=True),
        sa.Column("outlier", sa.Boolean(), nullable=True),
        sa.Column("outlier_score", sa.Float(), nullable=True),
        sa.Column("data_confidence", sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(
            ["trend_id"],
            ["trends.id"],
            name="fk_trend_group_videos_trend_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.video_id"],
            name="fk_trend_group_videos_video_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("trend_id", "video_id", name="uq_trend_group_videos_trend_video"),
    )
    op.create_index("ix_trend_group_videos_video_id", "trend_group_videos", ["video_id"])
    op.create_index("ix_trend_group_videos_channel_id", "trend_group_videos", ["channel_id"])

    op.create_table(
        "trend_score_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("trend_id", sa.Integer(), nullable=False),
        sa.Column("trend_run_id", sa.Integer(), nullable=False),
        sa.Column("trend_key", sa.String(length=64), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("algorithm_version", sa.String(length=32), nullable=False),
        sa.Column("trend_score", sa.Float(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("components", sa.JSON(), nullable=True),
        sa.Column("weights", sa.JSON(), nullable=True),
        sa.Column("explanation", sa.JSON(), nullable=True),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["trend_id"],
            ["trends.id"],
            name="fk_trend_score_history_trend_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trend_run_id"],
            ["trend_runs.id"],
            name="fk_trend_score_history_trend_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("trend_id", name="uq_trend_score_history_trend_id"),
    )
    op.create_index(
        "ix_trend_score_history_trend_key_as_of",
        "trend_score_history",
        ["trend_key", "as_of"],
    )
    op.create_index("ix_trend_score_history_run_id", "trend_score_history", ["trend_run_id"])


def downgrade() -> None:
    op.drop_index("ix_trend_score_history_run_id", table_name="trend_score_history")
    op.drop_index(
        "ix_trend_score_history_trend_key_as_of", table_name="trend_score_history"
    )
    op.drop_table("trend_score_history")

    op.drop_index("ix_trend_group_videos_channel_id", table_name="trend_group_videos")
    op.drop_index("ix_trend_group_videos_video_id", table_name="trend_group_videos")
    op.drop_table("trend_group_videos")

    op.drop_index("ix_trends_status", table_name="trends")
    op.drop_index("ix_trends_trend_key", table_name="trends")
    op.drop_table("trends")

    op.drop_index("ix_trend_runs_as_of", table_name="trend_runs")
    op.drop_table("trend_runs")

    with op.batch_alter_table("video_metadata_snapshots", schema=None) as batch_op:
        batch_op.drop_column("tags")
