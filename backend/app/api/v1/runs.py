from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.models.enums import RunStatus
from app.schemas.audit import AuditEventOut
from app.schemas.runs import RunCreate, RunOut, TraceOut
from app.services import audit_service, run_service

router = APIRouter(prefix="/runs", tags=["runs"])


@router.post("", response_model=RunOut, status_code=201)
def create_run(
    body: RunCreate, session: Session = Depends(get_session), actor: Actor = Depends(get_actor)
):
    return run_service.create_run(session, body.request_text, actor=actor)


@router.get("", response_model=list[RunOut])
def list_runs(
    status: RunStatus | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    return run_service.list_runs(session, status, limit, offset)


@router.get("/{run_id}", response_model=RunOut)
def get_run(run_id: uuid.UUID, session: Session = Depends(get_session)):
    return run_service.get_run(session, run_id)


@router.get("/{run_id}/events", response_model=list[AuditEventOut])
def run_events(run_id: uuid.UUID, session: Session = Depends(get_session)):
    run_service.get_run(session, run_id)
    return audit_service.list_events(session, run_id=run_id, limit=100_000)


@router.get("/{run_id}/trace", response_model=TraceOut)
def run_trace(run_id: uuid.UUID, session: Session = Depends(get_session)):
    run_service.get_run(session, run_id)
    events = audit_service.list_events(session, run_id=run_id, limit=100_000)
    return {
        "run_id": run_id,
        "event_count": len(events),
        "roots": audit_service.build_trace(events),
    }
