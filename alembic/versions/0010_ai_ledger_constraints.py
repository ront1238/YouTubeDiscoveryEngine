"""Stage 6.2: database CHECK constraints for AI ledger and cost bounds.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AI_CALL_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "ck_ai_llm_calls_status",
        "status IN ('reserved','expired_consumed','completed','failed','rate_limited','invalid_response')",
    ),
    (
        "ck_ai_llm_calls_non_negative",
        "reserved_requests >= 1 AND reserved_input_tokens >= 0 AND reserved_output_tokens >= 0 "
        "AND overrun_input_tokens >= 0 AND overrun_output_tokens >= 0 "
        "AND duplicate_late_response_count >= 0 "
        "AND (actual_requests IS NULL OR actual_requests >= 0) "
        "AND (actual_input_tokens IS NULL OR actual_input_tokens >= 0) "
        "AND (actual_output_tokens IS NULL OR actual_output_tokens >= 0) "
        "AND (duration_ms IS NULL OR duration_ms >= 0) "
        "AND (http_status IS NULL OR http_status >= 0)",
    ),
    (
        "ck_ai_llm_calls_money_range",
        "(reserved_cost IS NULL OR (reserved_cost >= 0 AND reserved_cost < 1000000000000)) "
        "AND (actual_cost IS NULL OR (actual_cost >= 0 AND actual_cost < 1000000000000)) "
        "AND (overrun_cost IS NULL OR (overrun_cost >= 0 AND overrun_cost < 1000000000000))",
    ),
    (
        "ck_ai_llm_calls_actual_ge_reserved",
        "(actual_requests IS NULL OR actual_requests >= reserved_requests) "
        "AND (actual_input_tokens IS NULL OR actual_input_tokens >= reserved_input_tokens) "
        "AND (actual_output_tokens IS NULL OR actual_output_tokens >= reserved_output_tokens) "
        "AND (actual_cost IS NULL OR reserved_cost IS NULL OR actual_cost >= reserved_cost)",
    ),
    (
        "ck_ai_llm_calls_overrun_consistency",
        "(reservation_overrun = 1 AND actual_input_tokens IS NOT NULL AND actual_output_tokens IS NOT NULL "
        "AND overrun_input_tokens = actual_input_tokens - reserved_input_tokens "
        "AND overrun_output_tokens = actual_output_tokens - reserved_output_tokens "
        "AND ((reserved_cost IS NULL AND actual_cost IS NULL AND (overrun_cost IS NULL OR overrun_cost = 0)) "
        "OR (reserved_cost IS NOT NULL AND actual_cost IS NOT NULL AND overrun_cost = actual_cost - reserved_cost))) "
        "OR (reservation_overrun = 0 AND overrun_input_tokens = 0 AND overrun_output_tokens = 0 "
        "AND (overrun_cost IS NULL OR overrun_cost = 0))",
    ),
    (
        "ck_ai_llm_calls_state_consistency",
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
    ),
)


def upgrade() -> None:
    with op.batch_alter_table("ai_llm_calls") as batch_op:
        for name, expression in AI_CALL_CHECKS:
            batch_op.create_check_constraint(name, expression)
    with op.batch_alter_table("ai_runs") as batch_op:
        batch_op.create_check_constraint(
            "ck_ai_runs_estimated_cost_range",
            "estimated_cost IS NULL OR (estimated_cost >= 0 AND estimated_cost < 1000000000000)",
        )


def downgrade() -> None:
    with op.batch_alter_table("ai_runs") as batch_op:
        batch_op.drop_constraint("ck_ai_runs_estimated_cost_range", type_="check")
    with op.batch_alter_table("ai_llm_calls") as batch_op:
        for name, _expression in reversed(AI_CALL_CHECKS):
            batch_op.drop_constraint(name, type_="check")
