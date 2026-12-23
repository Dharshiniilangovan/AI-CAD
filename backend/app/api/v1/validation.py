from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.schemas.validation import ValidateIn, ValidationRunOut, ValidationRunSummary
from app.services import graph_service, validation_service
from app.validation.types import RegressionOverride

router = APIRouter(tags=["validation"])


@router.post(
    "/designs/{design_id}/versions/{version}/validate",
    response_model=ValidationRunOut,
    status_code=201,
)
def validate(
    design_id: uuid.UUID,
    version: int,
    background: BackgroundTasks,
    body: ValidateIn | None = None,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    """Run the validation gates on a stored design version. Every call creates a new run."""
    body = body or ValidateIn()
    o = body.regression_override
    run = validation_service.validate_version(
        session,
        design_id,
        version,
        actor,
        halt_on_fail=body.halt_on_fail,
        regression_override=None if o is None else RegressionOverride(o.reason, o.approved_by),
    )
    out = ValidationRunOut.model_validate(run)
    # As for ingest: commit first, the graph build reads the results in its own session.
    session.commit()
    background.add_task(graph_service.build_in_background, design_id, version)
    return out


@router.get(
    "/designs/{design_id}/versions/{version}/validations",
    response_model=list[ValidationRunSummary],
)
def list_validations(
    design_id: uuid.UUID,
    version: int,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    return validation_service.list_runs(session, design_id, version, limit, offset)


@router.get("/validation-runs/{run_id}", response_model=ValidationRunOut)
def get_validation_run(run_id: uuid.UUID, session: Session = Depends(get_session)):
    return validation_service.get_run(session, run_id)
