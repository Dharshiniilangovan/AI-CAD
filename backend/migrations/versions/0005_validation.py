"""validation_runs and validation_results

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-20
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "validation_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "design_version_id", sa.Uuid(), sa.ForeignKey("design_versions.id"), nullable=False
        ),
        sa.Column("design_id", sa.Uuid(), sa.ForeignKey("designs.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("overall_status", sa.Text(), nullable=False),
        sa.Column("halt_on_fail", sa.Boolean(), nullable=False),
        sa.Column("halted_after_gate", sa.Text(), nullable=True),
        sa.Column("gates_not_run", postgresql.JSONB(), nullable=False),
        sa.Column("baseline_version", sa.Integer(), nullable=True),
        sa.Column("regression_override", postgresql.JSONB(), nullable=True),
        sa.Column("rules_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("rules_sha256", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id"), nullable=True),
        sa.Column("started_event_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=True),
        _created_at(),
        sa.CheckConstraint(
            "overall_status IN ('passed', 'passed_with_flags', 'failed')",
            name="ck_validation_runs_overall_status",
        ),
    )
    op.create_index(
        "ix_validation_runs_design_version_created",
        "validation_runs",
        ["design_id", "version", "created_at"],
    )
    op.create_index(
        "ix_validation_runs_design_version_id", "validation_runs", ["design_version_id"]
    )
    op.create_table(
        "validation_results",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "validation_run_id", sa.Uuid(), sa.ForeignKey("validation_runs.id"), nullable=False
        ),
        sa.Column("gate", sa.Text(), nullable=False),
        sa.Column("gate_order", sa.Integer(), nullable=False),
        sa.Column("rule", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("measured_value", postgresql.JSONB(), nullable=True),
        sa.Column("unit", sa.Text(), nullable=True),
        sa.Column("threshold", postgresql.JSONB(), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.Column("audit_event_id", sa.Uuid(), nullable=False),
        _created_at(),
        sa.CheckConstraint(
            "status IN ('pass', 'fail', 'flag')", name="ck_validation_results_status"
        ),
        sa.CheckConstraint("gate_order BETWEEN 1 AND 6", name="ck_validation_results_gate_order"),
        sa.UniqueConstraint("validation_run_id", "rule", name="uq_validation_results_run_rule"),
    )


def downgrade() -> None:
    op.drop_table("validation_results")
    op.drop_index("ix_validation_runs_design_version_id", table_name="validation_runs")
    op.drop_index("ix_validation_runs_design_version_created", table_name="validation_runs")
    op.drop_table("validation_runs")
