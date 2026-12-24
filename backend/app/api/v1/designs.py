from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Response
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_session
from app.audit.actor import Actor
from app.schemas.designs import DesignOut, IngestIn, IngestOut, VersionOut
from app.services import design_service, graph_service, mesh_service

router = APIRouter(prefix="/designs", tags=["designs"])


@router.post("/ingest", response_model=IngestOut, status_code=201)
def ingest(
    body: IngestIn,
    response: Response,
    background: BackgroundTasks,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    """Register a CAD export as the next version of a design (200 if it was already registered)."""
    result = design_service.ingest_export(session, body, actor)
    out = {
        "design_id": result.version.design_id,
        "version": result.version.version,
        "created": result.created,
        "artifacts": result.version.artifacts,
    }
    if not result.created:
        response.status_code = 200
        return out
    # Commit now rather than at dependency teardown: the graph build runs in its own session
    # and must find the version (and must not wait on the audit lock this transaction holds).
    session.commit()
    background.add_task(graph_service.build_in_background, out["design_id"], out["version"])
    return out


@router.get("", response_model=list[DesignOut])
def list_designs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    return design_service.list_designs(session, limit, offset)


@router.get("/{design_id}", response_model=DesignOut)
def get_design(design_id: uuid.UUID, session: Session = Depends(get_session)):
    return design_service.get_design(session, design_id)


@router.get("/{design_id}/versions", response_model=list[VersionOut])
def list_versions(
    design_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    return design_service.list_versions(session, design_id, limit, offset)


@router.get("/{design_id}/versions/{version}", response_model=VersionOut)
def get_version(design_id: uuid.UUID, version: int, session: Session = Depends(get_session)):
    return design_service.get_version(session, design_id, version)


@router.get(
    "/{design_id}/versions/{version}/mesh",
    response_class=Response,
    responses={200: {"content": {mesh_service.STL_CONTENT_TYPE: {}}, "description": "Binary STL (mm)"}},
)
def get_mesh(
    design_id: uuid.UUID,
    version: int,
    session: Session = Depends(get_session),
    actor: Actor = Depends(get_actor),
):
    """The version's solids as a binary STL for the 3D viewer, tessellated from its STEP file.
    Made by cad-mcp on the first request (one `design.mesh.generated` audit event), then served
    from the MinIO cache. 404 without a STEP file, 503 if cad-mcp or storage is unreachable."""
    mesh = mesh_service.get_mesh(session, design_id, version, actor)
    return Response(
        mesh.content,
        media_type=mesh_service.STL_CONTENT_TYPE,
        headers={
            "Cache-Control": "public, max-age=86400",
            "ETag": f'"{mesh.sha256}"',
            "X-Mesh-Cache": mesh.cache,
        },
    )
