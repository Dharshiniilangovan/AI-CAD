from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedMixin, IdMixin, utcnow

# pending -> duplicate_found | needs_tool | failed | testing
# testing -> test_failed | awaiting_signoff | published (auto-approved) | failed
# awaiting_signoff -> published | rejected; test_failed -> rejected
FACTORY_STATUSES = (
    "pending",
    "duplicate_found",
    "needs_tool",
    "testing",
    "test_failed",
    "awaiting_signoff",
    "published",
    "rejected",
    "failed",
)
_STATUS_SQL = ", ".join(f"'{s}'" for s in FACTORY_STATUSES)


class AgentFactoryRequest(IdMixin, CreatedMixin, Base):
    """One request to close a capability gap with a new agent. The row holds the current state;
    every change of it is also an audit event, and the audit trail is the immutable record."""

    __tablename__ = "agent_factory_requests"
    __table_args__ = (
        CheckConstraint(f"status IN ({_STATUS_SQL})", name="ck_agent_factory_requests_status"),
        CheckConstraint(
            "(plan_id IS NULL) = (gap_id IS NULL)", name="ck_agent_factory_requests_plan_gap"
        ),
        # One request (and so at most one agent) per plan gap.
        Index(
            "uq_agent_factory_requests_plan_gap",
            "plan_id",
            "gap_id",
            unique=True,
            postgresql_where=text("plan_id IS NOT NULL"),
        ),
        Index("ix_agent_factory_requests_status_created", "status", "created_at"),
        Index("ix_agent_factory_requests_created_at", "created_at"),
    )

    plan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("plans.id"), nullable=True)
    gap_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    gap_spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    agent_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duplicate_check: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    provenance: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    decision: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )
