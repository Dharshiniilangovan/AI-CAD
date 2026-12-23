from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.models.agent import Agent
from app.models.enums import AgentStatus
from app.schemas.agents import (
    AgentCreate,
    AgentOut,
    AgentVersionCreate,
    AgentVersionOut,
    AgentVersionPatch,
    RecordTestResultIn,
    SearchHit,
    TransitionIn,
)
from app.services import agent_service as svc

router = APIRouter(prefix="/agents", tags=["agents"])


def _agent_out(row: tuple[Agent, int | None, int | None]) -> AgentOut:
    agent, latest, latest_pub = row
    return AgentOut(
        id=agent.id,
        name=agent.name,
        description=agent.description,
        domain=agent.domain,
        created_at=agent.created_at,
        latest_version=latest,
        latest_published_version=latest_pub,
    )


@router.post("", response_model=AgentOut, status_code=201)
def create_agent(
    body: AgentCreate, session: Session = Depends(get_session), actor: Actor = Depends(get_actor)
):
    agent = svc.create_agent(session, body.name, body.description, body.domain, actor=actor)
    return _agent_out(svc.agent_summary(session, agent))


@router.get("", response_model=list[AgentOut])
def list_agents(status: AgentStatus | None = None, session: Session = Depends(get_session)):
    return [_agent_out(r) for r in svc.list_agents(session, status)]


# Declared before "/{agent_id}" so "search" is never parsed as an id.
@router.get("/search", response_model=list[SearchHit])
def search_agents(
    q: str = Query(min_length=1),
    k: int = Query(default=3, ge=1, le=20),
    session: Session = Depends(get_session),
):
    hits: list[Any] = svc.search(session, q, k)
    return [
        SearchHit(
            agent_id=agent.id,
            agent_name=agent.name,
            version=ver.version,
            score=score,
            summary=ver.manifest.get("summary", ""),
            tags=ver.manifest.get("tags", []),
        )
        for ver, agent, score in hits
    ]


@router.get("/{agent_id}", response_model=AgentOut)
def get_agent(agent_id: uuid.UUID, session: Session = Depends(get_session)):
    return _agent_out(svc.agent_summary(session, svc.get_agent(session, agent_id)))


@router.post("/{agent_id}/versions", response_model=AgentVersionOut, status_code=201)
def create_version(
    agent_id: uuid.UUID,
    body: AgentVersionCreate,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    agent = svc.get_agent(session, agent_id)
    return svc.create_version(
        session,
        agent,
        body.prompt_markdown,
        body.manifest,
        body.bindings,
        body.model_tier,
        body.provenance,
        actor=actor,
    )


@router.get("/{agent_id}/versions", response_model=list[AgentVersionOut])
def list_versions(agent_id: uuid.UUID, session: Session = Depends(get_session)):
    return svc.list_versions(session, svc.get_agent(session, agent_id))


@router.get("/{agent_id}/versions/{version}", response_model=AgentVersionOut)
def get_version(agent_id: uuid.UUID, version: int, session: Session = Depends(get_session)):
    return svc.get_version(session, svc.get_agent(session, agent_id), version)


@router.patch("/{agent_id}/versions/{version}", response_model=AgentVersionOut)
def patch_version(
    agent_id: uuid.UUID,
    version: int,
    body: AgentVersionPatch,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    agent = svc.get_agent(session, agent_id)
    return svc.edit(
        session,
        agent,
        version,
        prompt_markdown=body.prompt_markdown,
        manifest=body.manifest,
        bindings=body.bindings,
        model_tier=body.model_tier,
        actor=actor,
    )


@router.post("/{agent_id}/versions/{version}/test-result", response_model=AgentVersionOut)
def record_test_result(
    agent_id: uuid.UUID,
    version: int,
    body: RecordTestResultIn,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    agent = svc.get_agent(session, agent_id)
    return svc.record_test_result(session, agent, version, body.passed, body.notes, actor=actor)


@router.post("/{agent_id}/versions/{version}/transition", response_model=AgentVersionOut)
def transition(
    agent_id: uuid.UUID,
    version: int,
    body: TransitionIn,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    return svc.transition(
        session, svc.get_agent(session, agent_id), version, body.to, actor=actor, reason=body.reason
    )


@router.post("/{agent_id}/versions/{version}/reembed", response_model=AgentVersionOut)
def reembed(
    agent_id: uuid.UUID,
    version: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    return svc.reembed(session, svc.get_agent(session, agent_id), version, actor=actor)
