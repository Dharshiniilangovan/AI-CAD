from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.models.enums import ItemKind
from app.schemas.registry import (
    ItemCreate,
    ItemOut,
    ItemVersionCreate,
    ItemVersionOut,
    ItemVersionPatch,
)
from app.services import registry_service as svc

router = APIRouter(prefix="/registry", tags=["registry"])


@router.post("/items", response_model=ItemOut, status_code=201)
def create_item(
    body: ItemCreate, session: Session = Depends(get_session), actor: Actor = Depends(get_actor)
):
    return svc.create_item(session, body.kind, body.name, body.description, actor=actor)


@router.get("/items", response_model=list[ItemOut])
def list_items(kind: ItemKind | None = None, session: Session = Depends(get_session)):
    return svc.list_items(session, kind)


@router.get("/items/{item_id}", response_model=ItemOut)
def get_item(item_id: uuid.UUID, session: Session = Depends(get_session)):
    return svc.get_item(session, item_id)


@router.post("/items/{item_id}/versions", response_model=ItemVersionOut, status_code=201)
def add_version(
    item_id: uuid.UUID,
    body: ItemVersionCreate,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    item = svc.get_item(session, item_id)
    return svc.add_version(session, item, body.spec, body.changelog, actor=actor)


@router.get("/items/{item_id}/versions", response_model=list[ItemVersionOut])
def list_versions(item_id: uuid.UUID, session: Session = Depends(get_session)):
    return svc.list_versions(session, svc.get_item(session, item_id))


@router.patch("/items/{item_id}/versions/{version}", response_model=ItemVersionOut)
def patch_version(
    item_id: uuid.UUID,
    version: int,
    body: ItemVersionPatch,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    item = svc.get_item(session, item_id)
    return svc.patch_version(session, item, version, body.spec, body.changelog, actor=actor)


@router.post("/items/{item_id}/versions/{version}/publish", response_model=ItemVersionOut)
def publish(
    item_id: uuid.UUID,
    version: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    return svc.publish(session, svc.get_item(session, item_id), version, actor=actor)


@router.post("/items/{item_id}/versions/{version}/deprecate", response_model=ItemVersionOut)
def deprecate(
    item_id: uuid.UUID,
    version: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    return svc.deprecate(session, svc.get_item(session, item_id), version, actor=actor)
