from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import ItemKind, ItemStatus


class SkillSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instructions_md: str = Field(min_length=1)


class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["python_function", "mcp_tool", "http"]
    input_schema: dict[str, Any]
    description: str


class McpServerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transport: Literal["streamable-http", "stdio"]
    url: str | None = None
    command: str | None = None
    declared_tools: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _transport_fields(self) -> "McpServerSpec":
        if self.transport == "streamable-http" and not self.url:
            raise ValueError("'url' is required when transport is 'streamable-http'")
        if self.transport == "stdio" and not self.command:
            raise ValueError("'command' is required when transport is 'stdio'")
        return self


SPEC_MODELS: dict[ItemKind, type[BaseModel]] = {
    ItemKind.skill: SkillSpec,
    ItemKind.tool: ToolSpec,
    ItemKind.mcp_server: McpServerSpec,
}


class ItemCreate(BaseModel):
    kind: ItemKind
    name: str = Field(min_length=1)
    description: str = ""


class ItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: ItemKind
    name: str
    description: str
    created_at: datetime


class ItemVersionCreate(BaseModel):
    spec: dict[str, Any]
    changelog: str = ""


class ItemVersionPatch(BaseModel):
    spec: dict[str, Any] | None = None
    changelog: str | None = None

    @model_validator(mode="after")
    def _non_empty(self) -> "ItemVersionPatch":
        if self.spec is None and self.changelog is None:
            raise ValueError("provide at least one of 'spec' or 'changelog'")
        return self


class ItemVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    item_id: uuid.UUID
    version: int
    spec: dict[str, Any]
    changelog: str
    status: ItemStatus
    created_at: datetime
    published_at: datetime | None
    deprecated_at: datetime | None
