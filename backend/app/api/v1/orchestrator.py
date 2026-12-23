from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.schemas.orchestrator import OrchestratorRunIn, OrchestratorRunOut, OrchestratorRunSummary, RunStatusName
from app.services import orchestrator_service

router = APIRouter(prefix="/orchestrator/runs", tags=["orchestrator"])


@router.post("", response_model=OrchestratorRunOut, status_code=202)
def start_run(
    body: OrchestratorRunIn,
    response: Response,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    """Plan and execute a prompt in the background (202). The same idempotency key returns the run
    it started the first time (200). Follow it with GET .../{run_id} or GET /api/v1/runs/{run_id}/trace."""
    orch, created = orchestrator_service.create_run(
        session,
        actor,
        prompt=body.prompt,
        design_id=body.design_id,
        design_version=body.design_version,
        idempotency_key=body.idempotency_key,
    )
    if created:
        orchestrator_service.submit(orch.run_id)
    else:
        response.status_code = 200
    return orchestrator_service.describe(session, orch)


@router.get("", response_model=list[OrchestratorRunSummary])
def list_runs(
    status: RunStatusName | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    session: Session = Depends(get_session),
):
    return orchestrator_service.list_runs(session, status, limit)


@router.get("/{run_id}", response_model=OrchestratorRunOut)
def get_run(run_id: uuid.UUID, session: Session = Depends(get_session)):
    return orchestrator_service.describe(session, orchestrator_service.get_run(session, run_id))


@router.post("/{run_id}/resume", response_model=OrchestratorRunOut, status_code=202)
def resume_run(
    run_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    """Continue a failed run as a new linked run, reusing its succeeded steps and any version it
    already built (202). Asking again returns that resumed run (200)."""
    orch, created = orchestrator_service.resume(session, actor, run_id)
    if created:
        orchestrator_service.submit(orch.run_id)
    else:
        response.status_code = 200
    return orchestrator_service.describe(session, orch)
