from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_graph_driver, get_session
from app.schemas.graph import (
    BuildOut,
    DiffOut,
    FeatureOut,
    LineageOut,
    ProvenanceOut,
    ReconcileOut,
    StatsOut,
    SubgraphOut,
)
from app.services import graph_service

router = APIRouter(prefix="/graph", tags=["graph"])

Version = Query(ge=1)


@router.get("/stats", response_model=StatsOut)
def stats(driver: Any = Depends(get_graph_driver)):
    return graph_service.stats(driver)


@router.post("/reconcile", response_model=ReconcileOut)
def reconcile(session: Session = Depends(get_session), driver: Any = Depends(get_graph_driver)):
    """Build every design version that is in Postgres but not in the graph."""
    return graph_service.reconcile(session, driver)


@router.post("/rebuild", response_model=BuildOut)
def rebuild(
    design_id: uuid.UUID,
    version: int = Version,
    session: Session = Depends(get_session),
    driver: Any = Depends(get_graph_driver),
):
    """Rebuild one version's subgraph from Postgres."""
    return graph_service.build_design_graph(session, driver, design_id, version)


@router.get("/designs/{design_id}/versions/{version}", response_model=SubgraphOut)
def subgraph(design_id: uuid.UUID, version: int, driver: Any = Depends(get_graph_driver)):
    return graph_service.subgraph(driver, design_id, version)


@router.get("/designs/{design_id}/lineage", response_model=LineageOut)
def lineage(
    design_id: uuid.UUID,
    version: int | None = Query(default=None, ge=1, description="Start here (default: newest)"),
    driver: Any = Depends(get_graph_driver),
):
    return graph_service.lineage(driver, design_id, version)


@router.get("/designs/{design_id}/versions/{version}/features", response_model=list[FeatureOut])
def features(
    design_id: uuid.UUID,
    version: int,
    type: str | None = None,
    driver: Any = Depends(get_graph_driver),
):
    return graph_service.features(driver, design_id, version, type)


@router.get("/designs/{design_id}/diff", response_model=DiffOut)
def diff(
    design_id: uuid.UUID,
    from_version: int = Query(alias="from", ge=1),
    to_version: int = Query(alias="to", ge=1),
    driver: Any = Depends(get_graph_driver),
):
    return graph_service.diff(driver, design_id, from_version, to_version)


@router.get(
    "/designs/{design_id}/versions/{version}/features/{feature_name}/provenance",
    response_model=ProvenanceOut,
)
def provenance(
    design_id: uuid.UUID,
    version: int,
    feature_name: str,
    driver: Any = Depends(get_graph_driver),
):
    return graph_service.provenance(driver, design_id, version, feature_name)
