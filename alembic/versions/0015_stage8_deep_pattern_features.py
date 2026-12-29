"""Deeper local pattern discovery: channel branding, visual/content features, transcripts.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-29
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("monitor_state", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("last_common_denominator_digest", sa.String(length=64), nullable=True)
        )

    with op.batch_alter_table("pattern_hypotheses", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("niche_count", sa.Integer(), nullable=False, server_default=sa.text("0"))
        )
        batch_op.add_column(
            sa.Column("language_count", sa.Integer(), nullable=False, server_default=sa.text("0"))
        )
        batch_op.add_column(
            sa.Column("is_cross_niche", sa.Boolean(), nullable=False, server_default=sa.text("0"))
        )
        batch_op.add_column(sa.Column("evidence_tier", sa.String(length=24), nullable=True))

    op.create_table(
        "channel_visual_metadata",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("avatar_urls", sa.JSON(), nullable=True),
        sa.Column("banner_url", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.channel_id"],
            name="fk_channel_visual_metadata_channel_id", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["collection_runs.id"],
            name="fk_channel_visual_metadata_run_id", ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_channel_visual_metadata_channel_captured",
        "channel_visual_metadata",
        ["channel_id", "captured_at"],
    )

    op.create_table(
        "channel_image_observations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("image_kind", sa.String(length=16), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("final_url", sa.Text(), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("asset_sha256", sa.String(length=64), nullable=True),
        sa.Column("byte_size", sa.Integer(), nullable=True),
        sa.Column("mime_type", sa.String(length=64), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "image_kind IN ('avatar','banner')",
            name="ck_channel_image_observations_kind",
        ),
        sa.CheckConstraint(
            "status IN ('available','not_modified','missing','blocked_url','too_large',"
            "'unsupported_mime','invalid_image','network_error','http_error')",
            name="ck_channel_image_observations_status",
        ),
        sa.CheckConstraint(
            "status IN ('available','not_modified') AND fetched_at IS NOT NULL "
            "AND asset_sha256 IS NOT NULL OR "
            "status NOT IN ('available','not_modified') AND fetched_at IS NOT NULL "
            "AND asset_sha256 IS NULL",
            name="ck_channel_image_observations_state",
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.channel_id"],
            name="fk_channel_image_observations_channel_id", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["asset_sha256"], ["thumbnail_assets.sha256"],
            name="fk_channel_image_observations_asset_sha256", ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_channel_image_observations_channel_kind_observed",
        "channel_image_observations",
        ["channel_id", "image_kind", "observed_at"],
    )

    op.create_table(
        "channel_feature_records",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("image_kind", sa.String(length=16), nullable=False),
        sa.Column("feature_type", sa.String(length=64), nullable=False),
        sa.Column("feature_version", sa.String(length=32), nullable=False),
        sa.Column("algorithm_version", sa.String(length=64), nullable=False),
        sa.Column("source_asset_sha256", sa.String(length=64), nullable=False),
        sa.Column("source_hash", sa.String(length=64), nullable=False),
        sa.Column("input_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("strict_as_of_eligible", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("result_hash", sa.String(length=64), nullable=False),
        sa.Column("provenance", sa.JSON(), nullable=True),
        sa.CheckConstraint(
            "image_kind IN ('avatar','banner')",
            name="ck_channel_feature_records_kind",
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.channel_id"],
            name="fk_channel_feature_records_channel_id", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_asset_sha256"], ["thumbnail_assets.sha256"],
            name="fk_channel_feature_records_asset", ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "channel_id", "image_kind", "feature_type", "feature_version",
            "algorithm_version", "source_hash",
            name="uq_channel_feature_records_version_source",
        ),
    )
    op.create_index(
        "ix_channel_feature_records_channel_kind_time",
        "channel_feature_records",
        ["channel_id", "image_kind", "extracted_at"],
    )

    op.create_table(
        "video_transcripts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("language", sa.String(length=16), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("segments", sa.JSON(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["video_id"], ["videos.video_id"],
            name="fk_video_transcripts_video_id", ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "video_id", "language", "source", "captured_at",
            name="uq_video_transcripts_source_version",
        ),
    )
    op.create_index(
        "ix_video_transcripts_video_captured",
        "video_transcripts",
        ["video_id", "captured_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_video_transcripts_video_captured", table_name="video_transcripts")
    op.drop_table("video_transcripts")
    op.drop_index(
        "ix_channel_feature_records_channel_kind_time",
        table_name="channel_feature_records",
    )
    op.drop_table("channel_feature_records")
    op.drop_index(
        "ix_channel_image_observations_channel_kind_observed",
        table_name="channel_image_observations",
    )
    op.drop_table("channel_image_observations")
    op.drop_index(
        "ix_channel_visual_metadata_channel_captured",
        table_name="channel_visual_metadata",
    )
    op.drop_table("channel_visual_metadata")
    with op.batch_alter_table("pattern_hypotheses", schema=None) as batch_op:
        batch_op.drop_column("evidence_tier")
        batch_op.drop_column("is_cross_niche")
        batch_op.drop_column("language_count")
        batch_op.drop_column("niche_count")
    with op.batch_alter_table("monitor_state", schema=None) as batch_op:
        batch_op.drop_column("last_common_denominator_digest")
