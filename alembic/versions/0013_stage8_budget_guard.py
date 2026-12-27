"""Stage 8.2: persistent Budget Guard reservations and decision journal.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-27
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "stage8_budget_reservations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("reservation_key", sa.String(length=128), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("period_key", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reserved_resources", sa.JSON(), nullable=False),
        sa.Column("actual_resources", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('active','committed','released','expired')",
            name="ck_stage8_budget_reservations_status",
        ),
        sa.CheckConstraint(
            "(status = 'active' AND finalized_at IS NULL "
            "AND actual_resources IS NULL AND expires_at > created_at) "
            "OR (status = 'committed' AND finalized_at IS NOT NULL "
            "AND actual_resources IS NOT NULL) "
            "OR (status IN ('released','expired') AND finalized_at IS NOT NULL "
            "AND actual_resources IS NULL)",
            name="ck_stage8_budget_reservations_state",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["analysis_jobs.id"],
            name="fk_stage8_budget_reservations_job_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "reservation_key",
            name="uq_stage8_budget_reservations_key",
        ),
    )
    op.create_index(
        "ix_stage8_budget_reservations_period_status",
        "stage8_budget_reservations",
        ["period_key", "status"],
    )
    op.create_index(
        "ix_stage8_budget_reservations_job_id",
        "stage8_budget_reservations",
        ["job_id"],
    )
    op.create_index(
        "ix_stage8_budget_reservations_expires_at",
        "stage8_budget_reservations",
        ["expires_at"],
    )

    op.create_table(
        "stage8_budget_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=24), nullable=False),
        sa.Column("reservation_key", sa.String(length=128), nullable=True),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("period_key", sa.String(length=10), nullable=False),
        sa.Column("resources", sa.JSON(), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "event_type IN ("
            "'reserved','denied','committed','released','expired','renewed','consumed'"
            ")",
            name="ck_stage8_budget_events_event_type",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["analysis_jobs.id"],
            name="fk_stage8_budget_events_job_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_stage8_budget_events_period_type",
        "stage8_budget_events",
        ["period_key", "event_type"],
    )
    op.create_index(
        "ix_stage8_budget_events_reservation_key",
        "stage8_budget_events",
        ["reservation_key"],
    )
    op.create_index(
        "ix_stage8_budget_events_created_at",
        "stage8_budget_events",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_stage8_budget_events_created_at", table_name="stage8_budget_events"
    )
    op.drop_index(
        "ix_stage8_budget_events_reservation_key", table_name="stage8_budget_events"
    )
    op.drop_index(
        "ix_stage8_budget_events_period_type", table_name="stage8_budget_events"
    )
    op.drop_table("stage8_budget_events")

    op.drop_index(
        "ix_stage8_budget_reservations_expires_at",
        table_name="stage8_budget_reservations",
    )
    op.drop_index(
        "ix_stage8_budget_reservations_job_id",
        table_name="stage8_budget_reservations",
    )
    op.drop_index(
        "ix_stage8_budget_reservations_period_status",
        table_name="stage8_budget_reservations",
    )
    op.drop_table("stage8_budget_reservations")
