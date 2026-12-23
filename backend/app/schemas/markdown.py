from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import DocKind


class DocCreate(BaseModel):
    name: str = Field(min_length=1)
    kind: DocKind = DocKind.other
    # Optional first version.
    content: str | None = Field(default=None, min_length=1)
    message: str = ""
    author: str = "user"


class DocOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: DocKind
    active_version: int | None
    created_at: datetime


class VersionCreate(BaseModel):
    content: str = Field(min_length=1)
    message: str = ""
    author: str = "user"


class VersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    doc_id: uuid.UUID
    version: int
    content: str
    content_hash: str
    message: str
    author: str
    created_at: datetime


class RollbackIn(BaseModel):
    to_version: int = Field(ge=1)
