from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import AgentStatus, ItemKind, ModelTier


class IOField(BaseModel):
    name: str = Field(min_length=1)
    type: str = Field(min_length=1)
    description: str = ""


class Manifest(BaseModel):
    """Capability manifest: what an agent accepts, produces and uses."""

    summary: str = Field(min_length=1)
    inputs: list[IOField] = Field(default_factory=list)
    outputs: list[IOField] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class Binding(BaseModel):
    kind: ItemKind
    name: str = Field(min_length=1)
    version: int = Field(ge=1)


def _default_provenance() -> dict[str, Any]:
    return {"origin": "human"}


class AgentCreate(BaseModel):
    name: str = Field(min_length=1)
    description: str = ""
    domain: str = "toothbrush_cad"


class AgentOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    domain: str
    created_at: datetime
    latest_version: int | None
    latest_published_version: int | None


class AgentVersionCreate(BaseModel):
    prompt_markdown: str = Field(min_length=1)
    manifest: Manifest
    bindings: list[Binding] = Field(default_factory=list)
    model_tier: ModelTier = ModelTier.worker
    provenance: dict[str, Any] = Field(default_factory=_default_provenance)

    @field_validator("provenance")
    @classmethod
    def _has_origin(cls, v: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(v.get("origin"), str) or not v["origin"]:
            raise ValueError("provenance must contain a non-empty string 'origin'")
        return v


class AgentVersionPatch(BaseModel):
    prompt_markdown: str | None = Field(default=None, min_length=1)
    manifest: Manifest | None = None
    bindings: list[Binding] | None = None
    model_tier: ModelTier | None = None

    @model_validator(mode="after")
    def _non_empty(self) -> "AgentVersionPatch":
        if not self.model_fields_set:
            raise ValueError(
                "provide at least one of 'prompt_markdown', 'manifest', 'bindings', 'model_tier'"
            )
        if any(getattr(self, f) is None for f in self.model_fields_set):
            raise ValueError("fields provided in a PATCH must not be null")
        return self


class AgentVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    agent_id: uuid.UUID
    version: int
    status: AgentStatus
    model_tier: ModelTier
    prompt_doc_id: uuid.UUID
    prompt_version: int
    manifest: dict[str, Any]
    bindings: list[dict[str, Any]]
    test_result: dict[str, Any] | None
    provenance: dict[str, Any]
    has_embedding: bool
    created_at: datetime
    published_at: datetime | None
    deprecated_at: datetime | None


class RecordTestResultIn(BaseModel):

    passed: bool
    notes: str = ""


class TransitionIn(BaseModel):
    to: AgentStatus
    reason: str | None = Field(default=None, max_length=1000)


class SearchHit(BaseModel):
    agent_id: uuid.UUID
    agent_name: str
    version: int
    score: float
    summary: str
    tags: list[str]
