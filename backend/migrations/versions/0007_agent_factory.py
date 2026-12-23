"""agent factory requests

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-22
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STATUSES = (
    "pending", "duplicate_found", "needs_tool", "testing", "test_failed",
    "awaiting_signoff", "published", "rejected", "failed",
)  # fmt: skip


def upgrade() -> None:
    op.create_table(
        "agent_factory_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("plan_id", sa.Uuid(), sa.ForeignKey("plans.id"), nullable=True),
        sa.Column("gap_id", sa.Text(), nullable=True),
        sa.Column("gap_spec", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), sa.ForeignKey("agents.id"), nullable=True),
        sa.Column("agent_version", sa.Integer(), nullable=True),
        sa.Column("duplicate_check", postgresql.JSONB(), nullable=True),
        sa.Column("provenance", postgresql.JSONB(), nullable=True),
        sa.Column("decision", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")",
            name="ck_agent_factory_requests_status",
        ),
        sa.CheckConstraint(
            "(plan_id IS NULL) = (gap_id IS NULL)", name="ck_agent_factory_requests_plan_gap"
        ),
    )
    op.create_index(
        "uq_agent_factory_requests_plan_gap",
        "agent_factory_requests",
        ["plan_id", "gap_id"],
        unique=True,
        postgresql_where=sa.text("plan_id IS NOT NULL"),
    )
    op.create_index(
        "ix_agent_factory_requests_status_created", "agent_factory_requests", ["status", "created_at"]
    )
    op.create_index("ix_agent_factory_requests_created_at", "agent_factory_requests", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_agent_factory_requests_created_at", table_name="agent_factory_requests")
    op.drop_index("ix_agent_factory_requests_status_created", table_name="agent_factory_requests")
    op.drop_index("uq_agent_factory_requests_plan_gap", table_name="agent_factory_requests")
    op.drop_table("agent_factory_requests")
