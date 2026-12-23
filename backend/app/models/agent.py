from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedMixin, IdMixin, pg_enum
from app.models.enums import AgentStatus, ModelTier

EMBEDDING_DIM = 768


class Agent(IdMixin, CreatedMixin, Base):
    __tablename__ = "agents"

    name: Mapped[str] = mapped_column(Text, unique=True)
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    domain: Mapped[str] = mapped_column(
        Text, default="toothbrush_cad", server_default="toothbrush_cad"
    )


class AgentVersion(IdMixin, CreatedMixin, Base):
    __tablename__ = "agent_versions"
    __table_args__ = (
        UniqueConstraint("agent_id", "version", name="uq_agent_versions_agent_version"),
        CheckConstraint("version >= 1", name="ck_agent_versions_version_pos"),
        Index(
            "ix_agent_versions_manifest_embedding_hnsw",
            "manifest_embedding",
            postgresql_using="hnsw",
            postgresql_ops={"manifest_embedding": "vector_cosine_ops"},
        ),
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agents.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[AgentStatus] = mapped_column(
        pg_enum(AgentStatus, "agent_version_status"),
        default=AgentStatus.draft,
        server_default=AgentStatus.draft.value,
    )
    model_tier: Mapped[ModelTier] = mapped_column(
        pg_enum(ModelTier, "agent_model_tier"),
        default=ModelTier.worker,
        server_default=ModelTier.worker.value,
    )
    prompt_doc_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("markdown_docs.id"))
    # Pins a specific markdown_versions.version of the prompt doc.
    prompt_version: Mapped[int] = mapped_column(Integer)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB)
    bindings: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    test_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    provenance: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=lambda: {"origin": "human"},
        server_default=text("""'{"origin": "human"}'::jsonb"""),
    )
    manifest_embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM), nullable=True
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deprecated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def has_embedding(self) -> bool:
        return self.manifest_embedding is not None
