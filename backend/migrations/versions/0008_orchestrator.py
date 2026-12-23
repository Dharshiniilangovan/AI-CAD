"""runtime orchestrator: runs and their step executions

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-22
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RUN_STATUSES = (
    "pending", "planning", "executing", "validating", "succeeded", "succeeded_with_flags",
    "failed_validation", "blocked", "failed",
)  # fmt: skip
STEP_STATUSES = ("pending", "running", "succeeded", "failed", "skipped")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _ts(name: str, nullable: bool = True) -> sa.Column:
    if nullable:
        return sa.Column(name, sa.DateTime(timezone=True), nullable=True)
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    op.create_table(
        "orchestrator_runs",
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id"), primary_key=True),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("base_design_id", sa.Uuid(), sa.ForeignKey("designs.id"), nullable=True),
        sa.Column("base_version", sa.Integer(), nullable=True),
        sa.Column("plan_id", sa.Uuid(), sa.ForeignKey("plans.id"), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("current_step_id", sa.Text(), nullable=True),
        sa.Column("base_spec", postgresql.JSONB(), nullable=True),
        sa.Column("result_spec", postgresql.JSONB(), nullable=True),
        sa.Column("spec_changes", postgresql.JSONB(), nullable=True),
        sa.Column("design_id", sa.Uuid(), sa.ForeignKey("designs.id"), nullable=True),
        sa.Column("design_version", sa.Integer(), nullable=True),
        sa.Column("validation_run_id", sa.Uuid(), sa.ForeignKey("validation_runs.id"), nullable=True),
        sa.Column("outcome", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "resumed_from_run_id", sa.Uuid(), sa.ForeignKey("orchestrator_runs.run_id"), nullable=True
        ),
        sa.Column("worker_boot_id", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_by_type", sa.Text(), nullable=False),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
        _ts("started_at"),
        _ts("finished_at"),
        sa.CheckConstraint(_in("status", RUN_STATUSES), name="ck_orchestrator_runs_status"),
        sa.CheckConstraint(
            "base_version IS NULL OR base_design_id IS NOT NULL", name="ck_orchestrator_runs_base"
        ),
        sa.CheckConstraint(
            "(design_id IS NULL) = (design_version IS NULL)", name="ck_orchestrator_runs_result"
        ),
    )
    op.create_index(
        "uq_orchestrator_runs_idempotency_key",
        "orchestrator_runs",
        ["idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_orchestrator_runs_resumed_from",
        "orchestrator_runs",
        ["resumed_from_run_id"],
        unique=True,
        postgresql_where=sa.text("resumed_from_run_id IS NOT NULL"),
    )
    op.create_index("ix_orchestrator_runs_status_created", "orchestrator_runs", ["status", "created_at"])
    op.create_index("ix_orchestrator_runs_created_at", "orchestrator_runs", ["created_at"])

    op.create_table(
        "orchestrator_steps",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("orchestrator_runs.run_id"), nullable=False),
        sa.Column("step_id", sa.Text(), nullable=False),
        sa.Column("group_index", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("depends_on", postgresql.JSONB(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("agent_name", sa.Text(), nullable=False),
        sa.Column("agent_version", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("tool_name", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "reused_from_step_id", sa.Uuid(), sa.ForeignKey("orchestrator_steps.id"), nullable=True
        ),
        sa.Column("request", postgresql.JSONB(), nullable=True),
        sa.Column("output", postgresql.JSONB(), nullable=True),
        sa.Column("spec_changes", postgresql.JSONB(), nullable=True),
        sa.Column("tool_result", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("llm_attempts", sa.Integer(), nullable=True),
        sa.Column("llm_latency_ms", sa.Integer(), nullable=True),
        sa.Column("tool_latency_ms", sa.Integer(), nullable=True),
        _ts("started_at"),
        _ts("finished_at"),
        sa.CheckConstraint(_in("status", STEP_STATUSES), name="ck_orchestrator_steps_status"),
        sa.CheckConstraint(
            "kind IS NULL OR kind IN ('tool', 'spec_only')", name="ck_orchestrator_steps_kind"
        ),
        sa.UniqueConstraint("run_id", "step_id", name="uq_orchestrator_steps_run_step"),
    )
    op.create_index("ix_orchestrator_steps_run_position", "orchestrator_steps", ["run_id", "group_index", "position"])


def downgrade() -> None:
    op.drop_index("ix_orchestrator_steps_run_position", table_name="orchestrator_steps")
    op.drop_table("orchestrator_steps")
    op.drop_index("ix_orchestrator_runs_created_at", table_name="orchestrator_runs")
    op.drop_index("ix_orchestrator_runs_status_created", table_name="orchestrator_runs")
    op.drop_index("uq_orchestrator_runs_resumed_from", table_name="orchestrator_runs")
    op.drop_index("uq_orchestrator_runs_idempotency_key", table_name="orchestrator_runs")
    op.drop_table("orchestrator_runs")
