from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import events as ev
from app.models.audit import Run
from app.models.base import utcnow
from app.models.enums import RunStatus
from app.services import audit_service
from app.services.audit_service import SYSTEM, Actor
from app.services.errors import Conflict, Invalid, NotFound

TERMINAL = {RunStatus.succeeded, RunStatus.failed, RunStatus.blocked}


def create_run(session: Session, request_text: str, *, actor: Actor = SYSTEM) -> Run:
    run = Run(request_text=request_text, status=RunStatus.pending)
    session.add(run)
    session.flush()
    audit_service.record(
        session,
        ev.RUN_CREATED,
        actor,
        run_id=run.id,
        subject_type="run",
        subject_id=str(run.id),
        inputs={"request_text": request_text},
        output={"status": run.status.value},
    )
    return run


def get_run(session: Session, run_id: uuid.UUID) -> Run:
    run = session.get(Run, run_id)
    if run is None:
        raise NotFound(f"Run {run_id} not found")
    return run


def root_event_id(session: Session, run_id: uuid.UUID) -> uuid.UUID | None:
    """The run's `run.created` event: the conventional parent of a run's top-level events."""
    found = audit_service.list_events(session, run_id=run_id, event_type=ev.RUN_CREATED, limit=1)
    return found[0].id if found else None


def list_runs(
    session: Session, status: RunStatus | None = None, limit: int = 50, offset: int = 0
) -> list[Run]:
    q = select(Run).order_by(Run.created_at.desc(), Run.id)
    if status is not None:
        q = q.where(Run.status == status)
    return list(session.scalars(q.limit(limit).offset(offset)))


def set_status(session: Session, run_id: uuid.UUID, status: RunStatus) -> Run:
    """pending -> running. Terminal statuses go through finish_run."""
    run = get_run(session, run_id)
    if status != RunStatus.running:
        raise Invalid("set_status only moves a run to 'running'; use finish_run for the end state")
    if run.status != RunStatus.pending:
        raise Conflict(f"Run {run_id} is {run.status.value}; only pending runs can start")
    run.status = RunStatus.running
    session.flush()
    return run


def finish_run(
    session: Session,
    run_id: uuid.UUID,
    status: RunStatus,
    summary: dict[str, Any] | None = None,
    *,
    actor: Actor = SYSTEM,
) -> Run:
    run = get_run(session, run_id)
    if status not in TERMINAL:
        raise Invalid("finish_run needs a terminal status: succeeded, failed or blocked")
    if run.status in TERMINAL:
        raise Conflict(f"Run {run_id} is already {run.status.value} and cannot change")
    from_status = run.status
    run.status = status
    run.finished_at = utcnow()
    run.summary = summary
    session.flush()
    audit_service.record(
        session,
        ev.RUN_FINISHED,
        actor,
        run_id=run.id,
        subject_type="run",
        subject_id=str(run.id),
        inputs={"from_status": from_status.value, "to_status": status.value},
        output={"status": status.value, "summary": summary},
        status="ok" if status == RunStatus.succeeded else ("blocked" if status == RunStatus.blocked else "error"),
    )
    return run
