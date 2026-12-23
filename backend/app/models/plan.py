from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedMixin, IdMixin


class Plan(IdMixin, CreatedMixin, Base):
    """One validated planner result. Insert-only: never updated or deleted."""

    __tablename__ = "plans"
    __table_args__ = (
        CheckConstraint("status IN ('ready', 'needs_agents')", name="ck_plans_status"),
        CheckConstraint("(design_id IS NULL) = (version IS NULL)", name="ck_plans_design_version"),
        Index("ix_plans_created_at", "created_at"),
        Index("ix_plans_design_created", "design_id", "created_at"),
        Index("ix_plans_run_id", "run_id"),
    )

    prompt: Mapped[str] = mapped_column(Text)
    design_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("designs.id"), nullable=True)
    version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(Text)
    plan: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # Version of the `planner_system_prompt` Markdown doc the model was given.
    prompt_doc_version: Mapped[int] = mapped_column(Integer)
    model: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer)
    latency_ms: Mapped[int] = mapped_column(Integer)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"))
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)
