"""Legacy MVP baseline.

This revision captures the schema that existed before the SQLAlchemy migration.
On a fresh database it creates the legacy tables (revision 0002 immediately
normalizes them). On an existing legacy database without alembic_version it
detects the already present tables and leaves their data untouched, so that
0002 can perform the data migration.

Revision ID: 0001
Revises:
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _create_legacy_channels() -> None:
    op.create_table(
        "channels",
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("published_at", sa.Text(), nullable=True),
        sa.Column("subscriber_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("video_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("view_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("updated_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("channel_id"),
    )


def _create_legacy_videos() -> None:
    op.create_table(
        "videos",
        sa.Column("video_id", sa.Text(), nullable=False),
        sa.Column("channel_id", sa.Text(), nullable=True),
        sa.Column("channel_title", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("published_at", sa.Text(), nullable=True),
        sa.Column("duration", sa.Text(), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("view_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("like_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("comment_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("subscriber_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("updated_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("video_id"),
    )


def _create_legacy_snapshots() -> None:
    op.create_table(
        "snapshots",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("video_id", sa.Text(), nullable=False),
        sa.Column("captured_at", sa.Text(), nullable=False),
        sa.Column("view_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("like_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("comment_count", sa.Integer(), nullable=True, server_default="0"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_snapshots_video_time", "snapshots", ["video_id", "captured_at"])


def _create_legacy_search_runs() -> None:
    op.create_table(
        "search_runs",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("query", sa.Text(), nullable=False),
        sa.Column("searched_at", sa.Text(), nullable=False),
        sa.Column("results_count", sa.Integer(), nullable=True, server_default="0"),
        sa.PrimaryKeyConstraint("id"),
    )


def upgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())

    # Only create tables that are absent. Existing legacy tables are preserved
    # verbatim for revision 0002 to migrate.
    if "channels" not in existing:
        _create_legacy_channels()
    if "videos" not in existing:
        _create_legacy_videos()
    if "snapshots" not in existing:
        _create_legacy_snapshots()
    if "search_runs" not in existing:
        _create_legacy_search_runs()


def downgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for table_name in ("snapshots", "search_runs", "videos", "channels"):
        if table_name in existing:
            op.drop_table(table_name)
