from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.audit.actor import Actor


@dataclass(frozen=True)
class AuditContext:
    """Where and as whom a caller (e.g. the LLM client) should record audit events."""

    session: Session
    run_id: uuid.UUID | None
    parent_event_id: uuid.UUID | None
    actor: Actor
