from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel


class StatsOut(BaseModel):
    nodes: dict[str, int]
    relationships: dict[str, int]


class NodeOut(BaseModel):
    id: str
    labels: list[str]
    properties: dict[str, Any]


class EdgeOut(BaseModel):
    id: str
    type: str
    source: str
    target: str
    properties: dict[str, Any]


class SubgraphOut(BaseModel):
    nodes: list[NodeOut]
    edges: list[EdgeOut]


class LineageEntry(BaseModel):
    version: int
    key: str
    parent_version: int | None
    name: str | None
    created_by: str | None
    created_at: str | None
    metrics: dict[str, Any]


class LineageOut(BaseModel):
    design_id: uuid.UUID
    from_version: int
    lineage: list[LineageEntry]


class FeatureOut(BaseModel):
    name: str
    type: str
    parameters: dict[str, Any]
    metrics: dict[str, Any]


class DiffOut(BaseModel):
    design_id: uuid.UUID
    from_version: int
    to_version: int
    features_added: list[dict[str, Any]]
    features_removed: list[dict[str, Any]]
    features_changed: list[dict[str, Any]]
    mates_changed: list[dict[str, Any]]
    parameters_changed: list[dict[str, Any]]
    design_metrics_changed: dict[str, Any]
    summary: dict[str, int]


class ProducedBy(BaseModel):
    audit_event_id: uuid.UUID
    actor_type: str
    actor_name: str
    run_id: uuid.UUID | None
    ts: str


class ProvenanceOut(BaseModel):
    feature: str
    design_id: uuid.UUID
    version: int
    produced_by: ProducedBy
    audit_event_url: str


class VersionRef(BaseModel):
    design_id: uuid.UUID
    version: int


class BuildFailure(VersionRef):
    error: str


class ReconcileOut(BaseModel):
    built: list[VersionRef]
    skipped: int
    failed: list[BuildFailure]


class BuildOut(VersionRef):
    nodes: int
    relationships: int
