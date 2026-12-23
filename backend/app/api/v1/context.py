from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.schemas.markdown import DocCreate, DocOut, RollbackIn, VersionCreate, VersionOut
from app.services import markdown_service as svc

router = APIRouter(prefix="/context", tags=["context"])


@router.post("/docs", response_model=DocOut, status_code=201)
def create_doc(
    body: DocCreate, session: Session = Depends(get_session), actor: Actor = Depends(get_actor)
):
    return svc.create_doc(
        session, body.name, body.kind, body.content, body.message, body.author, actor=actor
    )


@router.get("/docs", response_model=list[DocOut])
def list_docs(session: Session = Depends(get_session)):
    return svc.list_docs(session)


@router.get("/docs/{doc_id}", response_model=DocOut)
def get_doc(doc_id: uuid.UUID, session: Session = Depends(get_session)):
    return svc.get_doc(session, doc_id)


@router.post("/docs/{doc_id}/versions", response_model=VersionOut, status_code=201)
def add_version(
    doc_id: uuid.UUID,
    body: VersionCreate,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    doc = svc.get_doc(session, doc_id)
    return svc.add_version(session, doc, body.content, body.message, body.author, actor=actor)


@router.get("/docs/{doc_id}/versions", response_model=list[VersionOut])
def list_versions(doc_id: uuid.UUID, session: Session = Depends(get_session)):
    return svc.list_versions(session, svc.get_doc(session, doc_id))


@router.get("/docs/{doc_id}/versions/{version}", response_model=VersionOut)
def get_version(doc_id: uuid.UUID, version: int, session: Session = Depends(get_session)):
    return svc.get_version(session, svc.get_doc(session, doc_id), version)


@router.get("/docs/{doc_id}/diff", response_class=PlainTextResponse)
def diff(
    doc_id: uuid.UUID,
    from_version: int = Query(alias="from", ge=1),
    to_version: int = Query(alias="to", ge=1),
    session: Session = Depends(get_session),
):
    return svc.diff(session, svc.get_doc(session, doc_id), from_version, to_version)


@router.post("/docs/{doc_id}/rollback", response_model=DocOut)
def rollback(
    doc_id: uuid.UUID,
    body: RollbackIn,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    return svc.rollback(session, svc.get_doc(session, doc_id), body.to_version, actor=actor)
