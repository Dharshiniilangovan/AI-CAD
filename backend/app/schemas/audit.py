from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import ActorType, EventStatus


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    seq: int
    ts: datetime
    run_id: uuid.UUID | None
    parent_event_id: uuid.UUID | None
    actor_type: ActorType
    actor_name: str
    event_type: str
    subject_type: str | None
    subject_id: str | None
    status: EventStatus
    inputs: Any | None
    reasoning: str | None
    output: Any | None
    # The ORM attribute is `event_metadata` (declarative reserves `metadata`).
    metadata: Any | None = Field(validation_alias="event_metadata")
    prev_hash: str
    hash: str


class VerifyOut(BaseModel):
    ok: bool
    checked: int
    first_bad_seq: int | None
    reason: str | None
