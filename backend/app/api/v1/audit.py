from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.models.enums import EventStatus
from app.schemas.audit import AuditEventOut, VerifyOut
from app.services import audit_service

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/events", response_model=list[AuditEventOut])
def list_events(
    run_id: uuid.UUID | None = None,
    event_type: str | None = None,
    actor_name: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    status: EventStatus | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    return audit_service.list_events(
        session,
        run_id=run_id,
        event_type=event_type,
        actor_name=actor_name,
        subject_type=subject_type,
        subject_id=subject_id,
        status=status,
        limit=limit,
        offset=offset,
    )


@router.get("/events/{event_id}", response_model=AuditEventOut)
def get_event(event_id: uuid.UUID, session: Session = Depends(get_session)):
    return audit_service.get_event(session, event_id)


@router.get("/verify", response_model=VerifyOut)
def verify(session: Session = Depends(get_session)):
    return audit_service.verify_chain(session)
