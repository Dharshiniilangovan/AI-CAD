from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedMixin, IdMixin, pg_enum
from app.models.enums import ItemKind, ItemStatus


class RegistryItem(IdMixin, CreatedMixin, Base):
    __tablename__ = "registry_items"
    __table_args__ = (UniqueConstraint("kind", "name", name="uq_registry_items_kind_name"),)

    kind: Mapped[ItemKind] = mapped_column(pg_enum(ItemKind, "registry_item_kind"))
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, default="", server_default="")


class RegistryItemVersion(IdMixin, CreatedMixin, Base):
    __tablename__ = "registry_item_versions"
    __table_args__ = (
        UniqueConstraint("item_id", "version", name="uq_registry_item_versions_item_version"),
        CheckConstraint("version >= 1", name="ck_registry_item_versions_version_pos"),
    )

    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("registry_items.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    changelog: Mapped[str] = mapped_column(Text, default="", server_default="")
    status: Mapped[ItemStatus] = mapped_column(
        pg_enum(ItemStatus, "registry_version_status"),
        default=ItemStatus.draft,
        server_default=ItemStatus.draft.value,
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deprecated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
