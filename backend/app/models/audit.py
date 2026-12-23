from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Text,
    UniqueConstraint,
    event,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.models.base import Base, CreatedMixin, IdMixin, pg_enum, utcnow
from app.models.enums import ActorType, EventStatus, RunStatus


class Run(IdMixin, CreatedMixin, Base):
    __tablename__ = "runs"

    request_text: Mapped[str] = mapped_column(Text)
    status: Mapped[RunStatus] = mapped_column(
        pg_enum(RunStatus, "run_status"),
        default=RunStatus.pending,
        server_default=RunStatus.pending.value,
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )


class AuditEvent(Base):
    """Append-only, hash-chained event. UPDATE/DELETE/TRUNCATE are blocked by DB triggers."""

    __tablename__ = "audit_events"
    __table_args__ = (
        UniqueConstraint("id", name="uq_audit_events_id"),
        # One successor per event: the chain cannot fork.
        UniqueConstraint("prev_hash", name="uq_audit_events_prev_hash"),
        # Deferred so a span's children may name the span's id before the span row is written.
        ForeignKeyConstraint(
            ["parent_event_id"],
            ["audit_events.id"],
            name="fk_audit_events_parent_event_id",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index("ix_audit_events_run_id", "run_id"),
        Index("ix_audit_events_event_type", "event_type"),
        Index("ix_audit_events_subject", "subject_type", "subject_id"),
        Index("ix_audit_events_ts", "ts"),
    )

    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(default=uuid.uuid4)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"), nullable=True)
    parent_event_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    actor_type: Mapped[ActorType] = mapped_column(pg_enum(ActorType, "audit_actor_type"))
    actor_name: Mapped[str] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    subject_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[EventStatus] = mapped_column(
        pg_enum(EventStatus, "audit_event_status"),
        default=EventStatus.ok,
        server_default=EventStatus.ok.value,
    )
    inputs: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    output: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # "metadata" is reserved on declarative classes, hence the attribute name.
    event_metadata: Mapped[Any | None] = mapped_column(
        "metadata", JSONB(none_as_null=True), nullable=True
    )
    prev_hash: Mapped[str] = mapped_column(Text)
    hash: Mapped[str] = mapped_column(Text)


@event.listens_for(Session, "before_flush")
def _audit_events_are_append_only(session: Session, flush_context: Any, instances: Any) -> None:
    """Defence in depth: the application never updates or deletes audit rows."""
    for obj in session.deleted:
        if isinstance(obj, AuditEvent):
            raise RuntimeError("audit_events is append-only: refusing to delete an audit event")
    for obj in session.dirty:
        if isinstance(obj, AuditEvent) and session.is_modified(obj):
            raise RuntimeError("audit_events is append-only: refusing to update an audit event")
