"""Validation results in the real Neo4j (skipped with a reason if it is unreachable)."""
from __future__ import annotations

import threading
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app import db
from app.graph import builder
from app.services import graph_service
from tests.conftest import FakeStorage
from tests.graph_helpers import build, seed_design, validate, variant

pytestmark = pytest.mark.neo4j
REAL_BUILD = graph_service.build_in_background  # before the autouse fixture replaces it


@pytest.fixture
def design(
    engine: Engine, neo4j_driver: Any, clean_designs: None, fake_storage: FakeStorage, graph_ids: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> uuid.UUID:  # fmt: skip
    """A stored, not yet built design (v1 default, v2 thin wall); background builds are real."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(db, "get_session_factory", lambda: factory)
    monkeypatch.setattr(graph_service, "get_session_factory", lambda: factory)
    monkeypatch.setattr(graph_service, "build_in_background", REAL_BUILD)
    design_id = seed_design(engine, fake_storage, [variant(), variant(wall=0.8)])
    graph_ids.append(str(design_id))
    return design_id


def validation_nodes(client: TestClient, design_id: uuid.UUID, version: int) -> list[dict[str, Any]]:
    sub = client.get(f"/api/v1/graph/designs/{design_id}/versions/{version}").json()
    nodes = [n for n in sub["nodes"] if n["labels"] == ["ValidationResult"]]
    edges = {e["target"] for e in sub["edges"] if e["type"] == "VALIDATED_BY" and e["source"] == f"Design:{design_id}:{version}"}
    assert edges == {n["id"] for n in nodes}
    return [n["properties"] for n in nodes]


def test_validation_reaches_the_graph_by_itself_and_survives_rebuilds(
    design: uuid.UUID, committed_client: TestClient
) -> None:
    run = committed_client.post(f"/api/v1/designs/{design}/versions/2/validate").json()
    nodes = {n["rule"]: n for n in validation_nodes(committed_client, design, 2)}
    assert len(nodes) == len(run["results"]) == 20
    for r in run["results"]:
        n = nodes[r["rule"]]
        assert n["key"] == f"{design}:2:{run['id']}:{r['rule']}" and n["validation_run_id"] == run["id"]
        assert (n["gate"], n["status"], n["message"]) == (r["gate"], r["status"], r["message"])
        assert n["audit_event_id"] == r["audit_event_id"] and n["design_id"] == str(design) and n["version"] == 2
        assert isinstance(n["threshold_json"], str) and not isinstance(n.get("measured_value"), bool)
    wall = nodes["dfm.min_wall_thickness"]
    assert (wall["status"], wall["measured_value"], wall["threshold_json"]) == ("fail", 0.8, "1.0")

    second = committed_client.post(f"/api/v1/designs/{design}/versions/2/validate", json={"halt_on_fail": True}).json()
    before = committed_client.get("/api/v1/graph/stats").json()
    for _ in range(2):
        assert committed_client.post("/api/v1/graph/rebuild", params={"design_id": str(design), "version": 2}).status_code == 200
    assert committed_client.get("/api/v1/graph/stats").json() == before
    by_run = [n["validation_run_id"] for n in validation_nodes(committed_client, design, 2)]
    assert by_run.count(run["id"]) == 20 and by_run.count(second["id"]) == 8
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True


def test_results_belong_to_their_own_version(
    design: uuid.UUID, engine: Engine, neo4j_driver: Any, committed_client: TestClient
) -> None:
    validate(engine, design, 1)
    validate(engine, design, 2)
    build(engine, neo4j_driver, design, 1)
    build(engine, neo4j_driver, design, 2)
    for version in (1, 2):
        assert len(validation_nodes(committed_client, design, version)) == 20
    out = build(engine, neo4j_driver, design, 1)
    assert out["nodes"] == 40 + 20 and out["relationships"] == 50 + 20


def test_an_older_build_cannot_overwrite_a_newer_one(
    design: uuid.UUID, engine: Engine, neo4j_driver: Any, committed_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build A reads the source, then stalls before writing. A run is validated and build B starts.
    B must wait for A, so the graph ends with the new results."""
    read, go, b_wrote = threading.Event(), threading.Event(), threading.Event()
    real_write = builder.write_design_graph
    order: list[str] = []

    def write(driver: Any, payload: Any) -> Any:
        me = threading.current_thread().name
        if me == "A":
            read.set()
            assert go.wait(10)
        out = real_write(driver, payload)
        order.append(me)
        if me == "B":
            b_wrote.set()
        return out

    monkeypatch.setattr(builder, "write_design_graph", write)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            build(engine, neo4j_driver, design, 1)
        except BaseException as exc:
            errors.append(exc)

    a, b = (threading.Thread(target=run, name=n) for n in "AB")
    a.start()
    assert read.wait(10)
    validate(engine, design, 1)
    b.start()
    assert not b_wrote.wait(0.5)  # B is held back while A is unfinished
    go.set()
    a.join(15)
    b.join(15)
    assert errors == [] and order == ["A", "B"]
    assert len(validation_nodes(committed_client, design, 1)) == 20


def test_a_wiped_version_is_restored_from_postgres(
    design: uuid.UUID, engine: Engine, neo4j_driver: Any, committed_client: TestClient
) -> None:
    """Deleting a version's nodes and rebuilding restores every result from Postgres."""
    committed_client.post(f"/api/v1/designs/{design}/versions/1/validate")
    with neo4j_driver.session() as s:
        s.run("MATCH (n {design_id: $d}) DETACH DELETE n", d=str(design)).consume()
    build(engine, neo4j_driver, design, 1)
    assert len(validation_nodes(committed_client, design, 1)) == 20
    with Session(engine) as s:
        assert len(graph_service.payload_for(s, graph_service.design_service.get_version(s, design, 1)).validation_results) == 20
