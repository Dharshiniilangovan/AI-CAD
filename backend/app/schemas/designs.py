from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import ArtifactKind

FILENAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
SHA256_PATTERN = r"^[0-9a-fA-F]{64}$"


class ArtifactIn(BaseModel):
    artifact_id: uuid.UUID
    kind: ArtifactKind
    filename: str = Field(pattern=FILENAME_PATTERN)
    object_key: str
    sha256: str = Field(pattern=SHA256_PATTERN)
    size_bytes: int = Field(ge=0)
    content_type: str = Field(min_length=1, max_length=200)

    @field_validator("sha256")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()

    @model_validator(mode="after")
    def _key_matches_id(self) -> "ArtifactIn":
        expected = f"artifacts/{self.artifact_id}/{self.filename}"
        if self.object_key != expected:
            raise ValueError(f"object_key must be {expected!r} (got {self.object_key!r})")
        return self


class IngestIn(BaseModel):
    design_id: uuid.UUID | None = None
    design_name: str = Field(min_length=1, max_length=200)
    parent_version: int | None = Field(default=None, ge=1)
    run_id: uuid.UUID | None = None
    spec: dict[str, Any]
    spec_sha256: str = Field(pattern=SHA256_PATTERN)
    metrics: dict[str, Any]
    features: list[Any]
    mates: list[Any]
    roundtrip: dict[str, Any]
    artifacts: list[ArtifactIn] = Field(min_length=1)

    @field_validator("design_name")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("design_name must not be blank")
        return value

    @model_validator(mode="after")
    def _unique_artifacts(self) -> "IngestIn":
        ids = [a.artifact_id for a in self.artifacts]
        if len(set(ids)) != len(ids):
            raise ValueError("artifacts must not repeat an artifact_id")
        return self


class ArtifactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    artifact_id: uuid.UUID = Field(validation_alias="id")
    design_id: uuid.UUID
    version: int
    kind: ArtifactKind
    filename: str
    object_key: str
    sha256: str
    size_bytes: int
    content_type: str
    created_at: datetime


class IngestOut(BaseModel):
    design_id: uuid.UUID
    version: int
    created: bool
    artifacts: list[ArtifactOut]


class DesignOut(BaseModel):
    id: uuid.UUID
    name: str
    created_by: str | None
    created_at: datetime
    latest_version: int | None
    version_count: int


class VersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    design_id: uuid.UUID
    version: int
    parent_version: int | None
    run_id: uuid.UUID | None
    spec_sha256: str
    spec: dict[str, Any]
    metrics: dict[str, Any]
    features: list[Any]
    mates: list[Any]
    roundtrip: dict[str, Any]
    created_by: str | None
    created_at: datetime
    artifacts: list[ArtifactOut]
