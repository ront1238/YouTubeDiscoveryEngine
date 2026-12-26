"""Stage 5: Opportunity Engine storage.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "opportunity_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_key", sa.String(length=64), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("algorithm_version", sa.String(length=32), nullable=False),
        sa.Column("trend_run_id", sa.Integer(), nullable=True),
        sa.Column("analytics_run_id", sa.Integer(), nullable=True),
        sa.Column("parameters", sa.JSON(), nullable=True),
        sa.Column("input_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("trend_ids", sa.JSON(), nullable=True),
        sa.Column("snapshot_ids", sa.JSON(), nullable=True),
        sa.Column("metadata_snapshot_ids", sa.JSON(), nullable=True),
        sa.Column("channel_snapshot_ids", sa.JSON(), nullable=True),
        sa.Column("trends_evaluated", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("opportunities_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="completed"),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(
            ["trend_run_id"],
            ["trend_runs.id"],
            name="fk_opportunity_runs_trend_run_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["analytics_run_id"],
            ["analytics_runs.id"],
            name="fk_opportunity_runs_analytics_run_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_key", name="uq_opportunity_runs_run_key"),
    )
    op.create_index("ix_opportunity_runs_as_of", "opportunity_runs", ["as_of"])

    op.create_table(
        "opportunities",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("opportunity_run_id", sa.Integer(), nullable=False),
        sa.Column("trend_id", sa.Integer(), nullable=False),
        sa.Column("trend_key", sa.String(length=64), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("opportunity_score", sa.Float(), nullable=True),
        sa.Column("potential_score", sa.Float(), nullable=True),
        sa.Column(
            "evidence_confidence",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("trend_score", sa.Float(), nullable=True),
        sa.Column("components", sa.JSON(), nullable=True),
        sa.Column("weights", sa.JSON(), nullable=True),
        sa.Column("explanation", sa.JSON(), nullable=True),
        sa.Column("raw_metrics", sa.JSON(), nullable=True),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["opportunity_run_id"],
            ["opportunity_runs.id"],
            name="fk_opportunities_opportunity_run_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trend_id"],
            ["trends.id"],
            name="fk_opportunities_trend_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "opportunity_run_id", "trend_id", name="uq_opportunities_run_trend"
        ),
    )
    op.create_index("ix_opportunities_trend_key", "opportunities", ["trend_key"])
    op.create_index("ix_opportunities_category", "opportunities", ["category"])
    op.create_index("ix_opportunities_score", "opportunities", ["opportunity_score"])

    op.create_table(
        "opportunity_score_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("opportunity_id", sa.Integer(), nullable=False),
        sa.Column("opportunity_run_id", sa.Integer(), nullable=False),
        sa.Column("trend_id", sa.Integer(), nullable=False),
        sa.Column("trend_key", sa.String(length=64), nullable=False),
        sa.Column("trend_run_id", sa.Integer(), nullable=True),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("algorithm_version", sa.String(length=32), nullable=False),
        sa.Column("opportunity_score", sa.Float(), nullable=True),
        sa.Column("potential_score", sa.Float(), nullable=True),
        sa.Column("evidence_confidence", sa.Float(), nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("components", sa.JSON(), nullable=True),
        sa.Column("weights", sa.JSON(), nullable=True),
        sa.Column("explanation", sa.JSON(), nullable=True),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["opportunity_id"],
            ["opportunities.id"],
            name="fk_opportunity_score_history_opportunity_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["opportunity_run_id"],
            ["opportunity_runs.id"],
            name="fk_opportunity_score_history_opportunity_run_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trend_id"],
            ["trends.id"],
            name="fk_opportunity_score_history_trend_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trend_run_id"],
            ["trend_runs.id"],
            name="fk_opportunity_score_history_trend_run_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "opportunity_id", name="uq_opportunity_score_history_opportunity_id"
        ),
    )
    op.create_index(
        "ix_opportunity_score_history_trend_key_as_of",
        "opportunity_score_history",
        ["trend_key", "as_of"],
    )
    op.create_index(
        "ix_opportunity_score_history_run_id",
        "opportunity_score_history",
        ["opportunity_run_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_opportunity_score_history_run_id",
        table_name="opportunity_score_history",
    )
    op.drop_index(
        "ix_opportunity_score_history_trend_key_as_of",
        table_name="opportunity_score_history",
    )
    op.drop_table("opportunity_score_history")

    op.drop_index("ix_opportunities_score", table_name="opportunities")
    op.drop_index("ix_opportunities_category", table_name="opportunities")
    op.drop_index("ix_opportunities_trend_key", table_name="opportunities")
    op.drop_table("opportunities")

    op.drop_index("ix_opportunity_runs_as_of", table_name="opportunity_runs")
    op.drop_table("opportunity_runs")
