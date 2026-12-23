from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.schemas.validation import CheckSpecIn, CheckSpecOut
from app.services import guardrail_service

router = APIRouter(prefix="/guardrails", tags=["guardrails"])


@router.post("/check-spec", response_model=CheckSpecOut)
def check_spec(
    body: CheckSpecIn,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    """Check a proposed spec against the limits that need no geometry. Builds nothing."""
    return guardrail_service.check_spec(session, body.spec, actor)
