from __future__ import annotations

import uuid

from sqlalchemy import CheckConstraint, ForeignKey, Integer, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedMixin, IdMixin, pg_enum
from app.models.enums import DocKind


class MarkdownDoc(IdMixin, CreatedMixin, Base):
    __tablename__ = "markdown_docs"

    name: Mapped[str] = mapped_column(Text, unique=True)
    kind: Mapped[DocKind] = mapped_column(pg_enum(DocKind, "markdown_doc_kind"))
    # NULL until the first version is added.
    active_version: Mapped[int | None] = mapped_column(Integer, nullable=True)


class MarkdownVersion(IdMixin, CreatedMixin, Base):
    __tablename__ = "markdown_versions"
    __table_args__ = (
        UniqueConstraint("doc_id", "version", name="uq_markdown_versions_doc_version"),
        CheckConstraint("version >= 1", name="ck_markdown_versions_version_pos"),
    )

    doc_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("markdown_docs.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text, default="", server_default="")
    author: Mapped[str] = mapped_column(Text, default="user", server_default="user")
