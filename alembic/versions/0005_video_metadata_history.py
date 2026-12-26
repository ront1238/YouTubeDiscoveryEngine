"""Stage 3.1: historical versions of video metadata for point-in-time analytics.

Existing videos intentionally receive no fabricated metadata history. New rows are
created by the repository when metadata is first observed or actually changes.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "video_metadata_snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("format", sa.String(length=16), nullable=False, server_default="unknown"),
        sa.Column(
            "format_is_estimate",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("default_language", sa.String(length=16), nullable=True),
        sa.Column("default_audio_language", sa.String(length=16), nullable=True),
        sa.Column("category_id", sa.String(length=16), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("channel_id", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["video_id"], ["videos.video_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["collection_runs.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_video_metadata_snapshots_video_captured",
        "video_metadata_snapshots",
        ["video_id", "captured_at"],
    )

    op.add_column(
        "video_metrics",
        sa.Column("metadata_snapshot_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "video_metrics",
        sa.Column(
            "metadata_known",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("video_metrics", schema=None) as batch_op:
        batch_op.drop_column("metadata_known")
        batch_op.drop_column("metadata_snapshot_id")

    op.drop_index(
        "ix_video_metadata_snapshots_video_captured",
        table_name="video_metadata_snapshots",
    )
    op.drop_table("video_metadata_snapshots")
