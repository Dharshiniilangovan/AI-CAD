from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.schemas.designs import ArtifactOut
from app.services import design_service

router = APIRouter(prefix="/artifacts", tags=["artifacts"])


@router.get("/{artifact_id}", response_model=ArtifactOut)
def get_artifact(artifact_id: uuid.UUID, session: Session = Depends(get_session)):
    return design_service.get_artifact(session, artifact_id)


@router.get("/{artifact_id}/download")
def download_artifact(artifact_id: uuid.UUID, session: Session = Depends(get_session)):
    """Stream the file straight from MinIO."""
    artifact, stream = design_service.open_download(session, artifact_id)
    # The filename was validated at ingest; strip anything that could break the header anyway.
    filename = "".join(c for c in artifact.filename if c not in '"\\\r\n')
    return StreamingResponse(
        iter(stream),
        media_type=artifact.content_type,
        headers={
            "Content-Length": str(stream.size),
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )
