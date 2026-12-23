from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_graph_driver, get_session
from app.audit.actor import Actor
from app.schemas.plans import PlanIn, PlanOut
from app.services import planner_service

router = APIRouter(prefix="/plans", tags=["plans"])


@router.post("", response_model=PlanOut, status_code=201)
def create_plan(
    body: PlanIn,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
    driver: Any = Depends(get_graph_driver),
):
    """Plan a design request: which registered agents are needed, in what order, and what is
    missing. Runs the planner model (tens of seconds). Executes nothing."""
    return planner_service.create_plan(
        session, body.prompt, actor, design_id=body.design_id, version=body.version, driver=driver
    )


@router.get("", response_model=list[PlanOut])
def list_plans(
    design_id: uuid.UUID | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    session: Session = Depends(get_session),
):
    return planner_service.list_plans(session, limit=limit, design_id=design_id)


@router.get("/{plan_id}", response_model=PlanOut)
def get_plan(plan_id: uuid.UUID, session: Session = Depends(get_session)):
    return planner_service.get_plan(session, plan_id)
