from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import ActorType, EventStatus, RunStatus


class RunCreate(BaseModel):
    request_text: str = Field(min_length=1)


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    request_text: str
    status: RunStatus
    created_at: datetime
    finished_at: datetime | None
    summary: dict[str, Any] | None


class TraceActor(BaseModel):
    type: ActorType
    name: str


class TraceNode(BaseModel):
    id: uuid.UUID
    seq: int
    ts: datetime
    actor: TraceActor
    event_type: str
    status: EventStatus
    inputs: Any | None
    reasoning: str | None
    output: Any | None
    metadata: Any | None
    children: list["TraceNode"]


TraceNode.model_rebuild()


class TraceOut(BaseModel):
    run_id: uuid.UUID
    event_count: int
    roots: list[TraceNode]
