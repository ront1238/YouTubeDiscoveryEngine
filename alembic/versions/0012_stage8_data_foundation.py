"""Stage 8.1: data foundation for pattern intelligence.

Adds historical content metadata (description/topic categories), local
content-addressed thumbnail storage metadata, generic versioned feature records
and a durable analysis-job queue. Existing rows are preserved; new metadata
columns stay NULL for historical rows and no backfill is performed.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-27
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "video_metadata_snapshots",
        sa.Column("description", sa.Text(), nullable=True),
    )
    op.add_column(
        "video_metadata_snapshots",
        sa.Column("topic_categories", sa.JSON(), nullable=True),
    )

    op.create_table(
        "thumbnail_assets",
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("relative_path", sa.Text(), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("mime_type", sa.String(length=64), nullable=False),
        sa.Column("image_format", sa.String(length=16), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "byte_size > 0 AND width > 0 AND height > 0",
            name="ck_thumbnail_assets_positive_dimensions",
        ),
        sa.CheckConstraint(
            "mime_type IN ('image/jpeg','image/png','image/webp')",
            name="ck_thumbnail_assets_mime_type",
        ),
        sa.PrimaryKeyConstraint("sha256"),
        sa.UniqueConstraint("relative_path"),
    )

    op.create_table(
        "video_thumbnail_observations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("variant", sa.String(length=32), nullable=False),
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
        sa.Column("etag", sa.String(length=256), nullable=True),
        sa.Column("last_modified", sa.String(length=128), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ("
            "'url_observed','available','not_modified','missing','blocked_url',"
            "'too_large','unsupported_mime','invalid_image','network_error','http_error'"
            ")",
            name="ck_video_thumbnail_observations_status",
        ),
        sa.CheckConstraint(
            "(status = 'url_observed' AND fetched_at IS NULL AND asset_sha256 IS NULL) "
            "OR (status IN ('available','not_modified') AND fetched_at IS NOT NULL "
            "AND asset_sha256 IS NOT NULL) "
            "OR (status IN ('missing','blocked_url','too_large','unsupported_mime',"
            "'invalid_image','network_error','http_error') AND fetched_at IS NOT NULL "
            "AND asset_sha256 IS NULL)",
            name="ck_video_thumbnail_observations_state",
        ),
        sa.CheckConstraint(
            "http_status IS NULL OR (http_status >= 100 AND http_status <= 599)",
            name="ck_video_thumbnail_observations_http_status",
        ),
        sa.CheckConstraint(
            "byte_size IS NULL OR byte_size > 0",
            name="ck_video_thumbnail_observations_byte_size",
        ),
        sa.CheckConstraint(
            "width IS NULL OR width > 0",
            name="ck_video_thumbnail_observations_width",
        ),
        sa.CheckConstraint(
            "height IS NULL OR height > 0",
            name="ck_video_thumbnail_observations_height",
        ),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.video_id"],
            name="fk_video_thumbnail_observations_video_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["collection_runs.id"],
            name="fk_video_thumbnail_observations_run_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["asset_sha256"],
            ["thumbnail_assets.sha256"],
            name="fk_video_thumbnail_observations_asset_sha256",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_video_thumbnail_observations_video_observed",
        "video_thumbnail_observations",
        ["video_id", "observed_at"],
    )
    op.create_index(
        "ix_video_thumbnail_observations_video_variant_observed",
        "video_thumbnail_observations",
        ["video_id", "variant", "observed_at"],
    )
    op.create_index(
        "ix_video_thumbnail_observations_asset_sha256",
        "video_thumbnail_observations",
        ["asset_sha256"],
    )

    op.create_table(
        "video_feature_records",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("feature_type", sa.String(length=64), nullable=False),
        sa.Column("feature_version", sa.String(length=32), nullable=False),
        sa.Column("algorithm_version", sa.String(length=64), nullable=False),
        sa.Column("source_kind", sa.String(length=32), nullable=False),
        sa.Column("source_ref", sa.String(length=160), nullable=True),
        sa.Column("source_hash", sa.String(length=64), nullable=False),
        sa.Column("thumbnail_asset_sha256", sa.String(length=64), nullable=True),
        sa.Column("thumbnail_observation_id", sa.Integer(), nullable=True),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("input_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "strict_as_of_eligible",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("result_hash", sa.String(length=64), nullable=False),
        sa.Column("provenance", sa.JSON(), nullable=True),
        sa.CheckConstraint(
            "confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)",
            name="ck_video_feature_records_confidence",
        ),
        sa.CheckConstraint(
            "source_kind IN ("
            "'thumbnail_asset','metadata_snapshot','video_snapshot',"
            "'content_artifact','external','manual'"
            ")",
            name="ck_video_feature_records_source_kind",
        ),
        sa.CheckConstraint(
            "(source_kind = 'thumbnail_asset' AND thumbnail_asset_sha256 IS NOT NULL "
            "AND thumbnail_observation_id IS NOT NULL AND strict_as_of_eligible = 1) "
            "OR (source_kind <> 'thumbnail_asset' AND thumbnail_asset_sha256 IS NULL "
            "AND thumbnail_observation_id IS NULL)",
            name="ck_video_feature_records_source_asset",
        ),
        sa.CheckConstraint(
            "strict_as_of_eligible = 0 OR "
            "(input_as_of IS NOT NULL AND input_as_of <= extracted_at)",
            name="ck_video_feature_records_strict_as_of",
        ),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.video_id"],
            name="fk_video_feature_records_video_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["thumbnail_asset_sha256"],
            ["thumbnail_assets.sha256"],
            name="fk_video_feature_records_thumbnail_asset_sha256",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["thumbnail_observation_id"],
            ["video_thumbnail_observations.id"],
            name="fk_video_feature_records_thumbnail_observation_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "video_id",
            "feature_type",
            "feature_version",
            "algorithm_version",
            "source_hash",
            name="uq_video_feature_records_version_source",
        ),
    )
    op.create_index(
        "ix_video_feature_records_video_type_extracted",
        "video_feature_records",
        ["video_id", "feature_type", "extracted_at"],
    )
    op.create_index(
        "ix_video_feature_records_thumbnail_asset",
        "video_feature_records",
        ["thumbnail_asset_sha256"],
    )
    op.create_index(
        "ix_video_feature_records_thumbnail_observation",
        "video_feature_records",
        ["thumbnail_observation_id"],
    )

    op.create_table(
        "analysis_jobs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("job_type", sa.String(length=64), nullable=False),
        sa.Column("dedupe_key", sa.String(length=128), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_owner", sa.String(length=64), nullable=True),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending','leased','completed','failed','cancelled')",
            name="ck_analysis_jobs_status",
        ),
        sa.CheckConstraint(
            "attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts",
            name="ck_analysis_jobs_attempts",
        ),
        sa.CheckConstraint(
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
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_key", name="uq_analysis_jobs_dedupe_key"),
    )
    op.create_index(
        "ix_analysis_jobs_status_priority_created",
        "analysis_jobs",
        ["status", "priority", "created_at"],
    )
    op.create_index(
        "ix_analysis_jobs_job_type_status",
        "analysis_jobs",
        ["job_type", "status"],
    )
    op.create_index(
        "ix_analysis_jobs_lease_expires_at",
        "analysis_jobs",
        ["lease_expires_at"],
    )
    op.create_index(
        "ix_analysis_jobs_next_attempt_at",
        "analysis_jobs",
        ["next_attempt_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_analysis_jobs_next_attempt_at", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_lease_expires_at", table_name="analysis_jobs")
    op.drop_index("ix_analysis_jobs_job_type_status", table_name="analysis_jobs")
    op.drop_index(
        "ix_analysis_jobs_status_priority_created", table_name="analysis_jobs"
    )
    op.drop_table("analysis_jobs")

    op.drop_index(
        "ix_video_feature_records_thumbnail_observation",
        table_name="video_feature_records",
    )
    op.drop_index(
        "ix_video_feature_records_thumbnail_asset",
        table_name="video_feature_records",
    )
    op.drop_index(
        "ix_video_feature_records_video_type_extracted",
        table_name="video_feature_records",
    )
    op.drop_table("video_feature_records")

    op.drop_index(
        "ix_video_thumbnail_observations_asset_sha256",
        table_name="video_thumbnail_observations",
    )
    op.drop_index(
        "ix_video_thumbnail_observations_video_variant_observed",
        table_name="video_thumbnail_observations",
    )
    op.drop_index(
        "ix_video_thumbnail_observations_video_observed",
        table_name="video_thumbnail_observations",
    )
    op.drop_table("video_thumbnail_observations")

    op.drop_table("thumbnail_assets")

    with op.batch_alter_table("video_metadata_snapshots", schema=None) as batch_op:
        batch_op.drop_column("topic_categories")
        batch_op.drop_column("description")
