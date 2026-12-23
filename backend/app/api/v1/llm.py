from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.audit.context import AuditContext
from app.llm import LLMError
from app.llm import client as llm_client
from app.schemas.llm import LLMTestIn, LLMTestOut, LLMUsage
from app.services import run_service
from app.services.errors import Unavailable

router = APIRouter(prefix="/llm", tags=["llm"])


@router.post("/test", response_model=LLMTestOut)
def llm_test(
    body: LLMTestIn,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    """Diagnostic: one chat call; audited when `run_id` is given."""
    audit = None
    if body.run_id is not None:
        run_service.get_run(session, body.run_id)  # 404 if unknown
        # Parent the call under the run's root event so the run's trace nests.
        audit = AuditContext(session, body.run_id, run_service.root_event_id(session, body.run_id), actor)
    try:
        result = llm_client.get_llm_client().chat(
            [{"role": "user", "content": body.prompt}], body.tier, think=body.think, audit=audit
        )
    except LLMError as exc:
        # The session dependency rolls back on exceptions; commit first so the error event
        # (status 'error') is kept.
        session.commit()
        raise Unavailable(str(exc)) from exc
    return LLMTestOut(
        content=result.content,
        thinking=result.thinking,
        model=result.model,
        usage=LLMUsage(
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            duration_ms=result.total_duration_ms,
        ),
    )
