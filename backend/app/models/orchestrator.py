from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, utcnow

# pending -> planning -> blocked | failed | executing
# executing -> failed | validating | succeeded (nothing to build)
# validating -> succeeded | succeeded_with_flags | failed_validation | failed
RUN_STATUSES = (
    "pending",
    "planning",
    "executing",
    "validating",
    "succeeded",
    "succeeded_with_flags",
    "failed_validation",
    "blocked",
    "failed",
)
TERMINAL_STATUSES = frozenset({"succeeded", "succeeded_with_flags", "failed_validation", "blocked", "failed"})
STEP_STATUSES = ("pending", "running", "succeeded", "failed", "skipped")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


class OrchestratorRun(Base):
    """One prompt taken from plan to validated design version. The row holds the current state;
    every change of it is also an audit event under the same run (`run_id` IS the audit run)."""

    __tablename__ = "orchestrator_runs"
    __table_args__ = (
        CheckConstraint(f"status IN ({_in(RUN_STATUSES)})", name="ck_orchestrator_runs_status"),
        CheckConstraint("base_version IS NULL OR base_design_id IS NOT NULL", name="ck_orchestrator_runs_base"),
        CheckConstraint("(design_id IS NULL) = (design_version IS NULL)", name="ck_orchestrator_runs_result"),
        Index(
            "uq_orchestrator_runs_idempotency_key",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        # A failed run is resumed at most once (asking again returns that resumed run).
        Index(
            "uq_orchestrator_runs_resumed_from",
            "resumed_from_run_id",
            unique=True,
            postgresql_where=text("resumed_from_run_id IS NOT NULL"),
        ),
        Index("ix_orchestrator_runs_status_created", "status", "created_at"),
        Index("ix_orchestrator_runs_created_at", "created_at"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    prompt: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_design_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("designs.id"), nullable=True)
    base_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("plans.id"), nullable=True)
    status: Mapped[str] = mapped_column(Text)
    current_step_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_spec: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    result_spec: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    spec_changes: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    design_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("designs.id"), nullable=True)
    design_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    validation_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("validation_runs.id"), nullable=True
    )
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    resumed_from_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("orchestrator_runs.run_id"), nullable=True
    )
    worker_boot_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(Text)
    created_by_type: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OrchestratorStep(IdMixin, Base):
    """One plan step of one run, from pending to its result."""

    __tablename__ = "orchestrator_steps"
    __table_args__ = (
        CheckConstraint(f"status IN ({_in(STEP_STATUSES)})", name="ck_orchestrator_steps_status"),
        CheckConstraint("kind IS NULL OR kind IN ('tool', 'spec_only')", name="ck_orchestrator_steps_kind"),
        UniqueConstraint("run_id", "step_id", name="uq_orchestrator_steps_run_step"),
        Index("ix_orchestrator_steps_run_position", "run_id", "group_index", "position"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orchestrator_runs.run_id"))
    step_id: Mapped[str] = mapped_column(Text)
    group_index: Mapped[int] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer)
    depends_on: Mapped[list[str]] = mapped_column(JSONB)
    purpose: Mapped[str] = mapped_column(Text)
    agent_name: Mapped[str] = mapped_column(Text)
    agent_version: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text)
    reused_from_step_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("orchestrator_steps.id"), nullable=True
    )
    request: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    output: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    spec_changes: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    tool_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # [{"code", "message"}]: consistency_check_skipped, no_effective_change. Never fail the step.
    warnings: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    llm_attempts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    llm_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
