"""Stage 5 audit: historical channel metadata snapshots and provenance column.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "channel_metadata_snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("country", sa.String(length=2), nullable=True),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.channel_id"],
            name="fk_channel_metadata_snapshots_channel_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["collection_runs.id"],
            name="fk_channel_metadata_snapshots_run_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_channel_metadata_snapshots_channel_captured",
        "channel_metadata_snapshots",
        ["channel_id", "captured_at"],
    )
    op.add_column(
        "opportunity_runs",
        sa.Column("channel_metadata_snapshot_ids", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("opportunity_runs", schema=None) as batch_op:
        batch_op.drop_column("channel_metadata_snapshot_ids")
    op.drop_index(
        "ix_channel_metadata_snapshots_channel_captured",
        table_name="channel_metadata_snapshots",
    )
    op.drop_table("channel_metadata_snapshots")
