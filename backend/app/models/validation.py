from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedMixin, IdMixin


class ValidationRun(IdMixin, CreatedMixin, Base):
    """One pass of the gates over a design version. Insert-only: never updated or deleted."""

    __tablename__ = "validation_runs"
    __table_args__ = (
        CheckConstraint(
            "overall_status IN ('passed', 'passed_with_flags', 'failed')",
            name="ck_validation_runs_overall_status",
        ),
        Index("ix_validation_runs_design_version_created", "design_id", "version", "created_at"),
        Index("ix_validation_runs_design_version_id", "design_version_id"),
    )

    design_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("design_versions.id"))
    design_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("designs.id"))
    version: Mapped[int] = mapped_column(Integer)
    overall_status: Mapped[str] = mapped_column(Text)
    halt_on_fail: Mapped[bool] = mapped_column()
    halted_after_gate: Mapped[str | None] = mapped_column(Text, nullable=True)
    gates_not_run: Mapped[list[str]] = mapped_column(JSONB)
    baseline_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    regression_override: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    rules_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    rules_sha256: Mapped[str] = mapped_column(Text)
    # The platform run this validation is part of, if any.
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"), nullable=True)
    # An audit_events.id, written in the same transaction. Not a foreign key: referencing
    # audit_events would make Postgres answer TRUNCATE itself, ahead of the append-only trigger.
    started_event_id: Mapped[uuid.UUID] = mapped_column()
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)

    results: Mapped[list["ValidationResult"]] = relationship(
        back_populates="validation_run",
        order_by="(ValidationResult.gate_order, ValidationResult.created_at, ValidationResult.rule)",
    )


class ValidationResult(IdMixin, CreatedMixin, Base):
    """One rule evaluated in one validation run. Insert-only."""

    __tablename__ = "validation_results"
    __table_args__ = (
        CheckConstraint("status IN ('pass', 'fail', 'flag')", name="ck_validation_results_status"),
        CheckConstraint("gate_order BETWEEN 1 AND 6", name="ck_validation_results_gate_order"),
        # Also what makes the graph's node key (run id + rule) unique.
        UniqueConstraint("validation_run_id", "rule", name="uq_validation_results_run_rule"),
    )

    validation_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("validation_runs.id"))
    gate: Mapped[str] = mapped_column(Text)
    gate_order: Mapped[int] = mapped_column(Integer)
    rule: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    measured_value: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    unit: Mapped[str | None] = mapped_column(Text, nullable=True)
    threshold: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB)
    audit_event_id: Mapped[uuid.UUID] = mapped_column()  # see ValidationRun.started_event_id

    validation_run: Mapped[ValidationRun] = relationship(back_populates="results")
