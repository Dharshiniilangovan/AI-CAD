"""plans

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-20
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "plans",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("design_id", sa.Uuid(), sa.ForeignKey("designs.id"), nullable=True),
        sa.Column("version", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("plan", postgresql.JSONB(), nullable=False),
        sa.Column("prompt_doc_version", sa.Integer(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("status IN ('ready', 'needs_agents')", name="ck_plans_status"),
        sa.CheckConstraint(
            "(design_id IS NULL) = (version IS NULL)", name="ck_plans_design_version"
        ),
    )
    op.create_index("ix_plans_created_at", "plans", ["created_at"])
    op.create_index("ix_plans_design_created", "plans", ["design_id", "created_at"])
    op.create_index("ix_plans_run_id", "plans", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_plans_run_id", table_name="plans")
    op.drop_index("ix_plans_design_created", table_name="plans")
    op.drop_index("ix_plans_created_at", table_name="plans")
    op.drop_table("plans")
