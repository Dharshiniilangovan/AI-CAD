from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.models.agent_factory import FACTORY_STATUSES
from app.schemas.agent_factory import ApproveIn, FactoryRequestIn, FactoryRequestOut, RejectIn
from app.services import agent_factory_service as svc

router = APIRouter(prefix="/agent-factory", tags=["agent-factory"])

StatusFilter = Literal[FACTORY_STATUSES]  # type: ignore[valid-type]


@router.post("/requests", response_model=FactoryRequestOut, status_code=201)
def create_request(
    body: FactoryRequestIn,
    response: Response,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    """Close a capability gap with a new agent: duplicate check, draft, auto-test, then sign-off
    (or auto-approval under policy). Synchronous: about a minute with the real models. The same
    plan_id and gap_id return the existing request (200) instead of creating a second one."""
    req, created = svc.create_request(
        session, actor, plan_id=body.plan_id, gap_id=body.gap_id, gap=body.gap
    )
    if not created:
        response.status_code = 200
    return svc.to_out(session, req)


@router.get("/requests", response_model=list[FactoryRequestOut])
def list_requests(
    status: StatusFilter | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    session: Session = Depends(get_session),
):
    return [svc.to_out(session, r) for r in svc.list_requests(session, status=status, limit=limit)]


@router.get("/requests/{request_id}", response_model=FactoryRequestOut)
def get_request(request_id: uuid.UUID, session: Session = Depends(get_session)):
    return svc.to_out(session, svc.get_request(session, request_id))


@router.post("/requests/{request_id}/approve", response_model=FactoryRequestOut)
def approve(request_id: uuid.UUID, body: ApproveIn, session: Session = Depends(get_session)):
    """Publish the agent through the registry's normal gate. There is no auth yet: `approved_by`
    is a name."""
    return svc.to_out(session, svc.approve(session, request_id, body.approved_by, body.note))


@router.post("/requests/{request_id}/reject", response_model=FactoryRequestOut)
def reject(request_id: uuid.UUID, body: RejectIn, session: Session = Depends(get_session)):
    """Retire the agent for good: it is never published and stays in the registry history."""
    return svc.to_out(session, svc.reject(session, request_id, body.rejected_by, body.reason))
