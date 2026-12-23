"""Shared builders for the graph tests: the real default design, and variants of it."""
from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.audit.actor import Actor
from app.graph import builder
from app.schemas.designs import IngestIn
from app.models.validation import ValidationRun
from app.services import design_service, graph_service, validation_service
from tests.conftest import FakeStorage

# spec / metrics / features / mates / roundtrip of a real export (default design, version 1).
DEFAULT_DESIGN_FILE = Path(__file__).parent / "data" / "default_design.json"
GROOVE_FEATURES = ("end_cap_o_ring_groove", "coupling_shaft_seal_groove")


def default_design() -> dict[str, Any]:
    return json.loads(DEFAULT_DESIGN_FILE.read_text())


def variant(
    wall: float | None = None, head_angle: float | None = None, drop_grooves: bool = False
) -> dict[str, Any]:
    """The default design with a few things changed, kept consistent across spec and features."""
    data = default_design()
    by_name = {f["name"]: f for f in data["features"]}
    if wall is not None:
        data["spec"]["handle"]["wall_thickness_mm"] = wall
        by_name["handle"]["parameters"]["wall_thickness_mm"] = wall
        by_name["handle"]["metrics"]["min_wall_thickness_mm"] = wall
        data["metrics"]["handle"]["min_wall_thickness_mm"] = wall
    if head_angle is not None:
        data["spec"]["neck"]["head_angle_deg"] = head_angle
        by_name["boss"]["parameters"]["head_angle_deg"] = head_angle
        by_name["boss"]["metrics"]["head_angle_deg"] = head_angle
        data["metrics"]["head"]["head_angle_deg"] = head_angle
    if drop_grooves:
        data["spec"]["seal"]["ipx7_required"] = False
        data["features"] = [f for f in data["features"] if f["type"] != "seal_groove"]
        data["mates"] = [m for m in data["mates"] if m["kind"] != "seal"]
    return data


def source_from_data(
    data: dict[str, Any],
    *,
    design_id: str = "d1",
    version: int = 1,
    parent_version: int | None = None,
    with_run: bool = True,
) -> builder.DesignSource:
    return builder.DesignSource(
        design_id=design_id,
        version=version,
        name="demo",
        parent_version=parent_version,
        spec_sha256="s" * 64,
        created_by="cad-mcp",
        created_at="2026-12-20T00:00:00+00:00",
        spec=data["spec"],
        key_metrics={"total_volume_mm3": 49912.6, "parts_valid": True, "head_angle_deg": None},
        features=copy.deepcopy(data["features"]),
        mates=copy.deepcopy(data["mates"]),
        artifacts=[
            builder.ArtifactSource(f"a-{kind}", kind, f"x.{kind}", "0" * 64, 10, f"artifacts/a-{kind}/x.{kind}")
            for kind in ("step", "iges")
        ],
        agent_run=(
            builder.AgentRunSource("evt-1", "system", "cad-mcp", None, "2026-12-20T00:00:01+00:00", "design.version.created")
            if with_run
            else None
        ),
    )


def export_body(
    fake: FakeStorage,
    data: dict[str, Any],
    *,
    design_id: uuid.UUID | None = None,
    parent_version: int | None = None,
    name: str = "graph-test",
) -> dict[str, Any]:
    """An ingest request (with its objects in the fake storage) carrying `data`."""
    body = fake.make_export(name, design_id=design_id, parent_version=parent_version)
    body.update({k: copy.deepcopy(data[k]) for k in ("spec", "metrics", "features", "mates", "roundtrip")})
    return body


def seed_design(
    engine: Engine,
    fake: FakeStorage,
    variants: list[dict[str, Any]],
    *,
    parents: list[int | None] | None = None,
) -> uuid.UUID:
    """Ingest each variant as the next version of one new design (committed, via the service)."""
    design_id: uuid.UUID | None = None
    for i, data in enumerate(variants, start=1):
        parent = parents[i - 1] if parents is not None else (i - 1 or None)
        body = export_body(fake, data, design_id=design_id, parent_version=parent)
        with Session(engine) as session:
            result = design_service.ingest_export(session, IngestIn.model_validate(body), Actor.system("cad-mcp"))
            session.commit()
            design_id = result.version.design_id
    assert design_id is not None
    return design_id


def build(engine: Engine, driver: object, design_id: uuid.UUID, version: int) -> dict[str, Any]:
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        return graph_service.build_design_graph(
            session, driver, design_id, version, audit_session_factory=factory
        )


def validate(engine: Engine, design_id: uuid.UUID, version: int, **kw: Any) -> ValidationRun:
    """Validate a stored version and commit (no graph build)."""
    with sessionmaker(bind=engine, expire_on_commit=False)() as session:
        run = validation_service.validate_version(session, design_id, version, Actor.system("tester"), **kw)
        session.commit()
        return run
