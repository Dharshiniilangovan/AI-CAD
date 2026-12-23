from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedMixin, IdMixin, pg_enum
from app.models.enums import ArtifactKind


class Design(IdMixin, CreatedMixin, Base):
    __tablename__ = "designs"

    name: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)


class DesignVersion(IdMixin, CreatedMixin, Base):
    __tablename__ = "design_versions"
    __table_args__ = (
        UniqueConstraint("design_id", "version", name="uq_design_versions_design_version"),
        CheckConstraint("version >= 1", name="ck_design_versions_version_pos"),
        CheckConstraint(
            "parent_version IS NULL OR parent_version < version",
            name="ck_design_versions_parent_before_version",
        ),
    )

    # No ON DELETE CASCADE anywhere: a design with versions cannot be deleted by accident.
    design_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("designs.id"))
    version: Mapped[int] = mapped_column(Integer)
    parent_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    spec_sha256: Mapped[str] = mapped_column(Text)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB)
    features: Mapped[list[Any]] = mapped_column(JSONB)
    mates: Mapped[list[Any]] = mapped_column(JSONB)
    roundtrip: Mapped[dict[str, Any]] = mapped_column(JSONB)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"), nullable=True)
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)

    artifacts: Mapped[list["Artifact"]] = relationship(
        back_populates="design_version", order_by="Artifact.kind", lazy="selectin"
    )


class Artifact(CreatedMixin, Base):
    """A file in MinIO. `id` is the artifact_id cad-mcp generated: it is part of the object key."""

    __tablename__ = "artifacts"
    __table_args__ = (
        UniqueConstraint("object_key", name="uq_artifacts_object_key"),
        Index("ix_artifacts_design_version_id", "design_version_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    design_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("design_versions.id"))
    kind: Mapped[ArtifactKind] = mapped_column(pg_enum(ArtifactKind, "artifact_kind"))
    filename: Mapped[str] = mapped_column(Text)
    object_key: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    content_type: Mapped[str] = mapped_column(Text)

    design_version: Mapped[DesignVersion] = relationship(
        back_populates="artifacts", lazy="joined"
    )

    @property
    def design_id(self) -> uuid.UUID:
        return self.design_version.design_id

    @property
    def version(self) -> int:
        return self.design_version.version
