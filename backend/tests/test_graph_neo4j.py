"""Graph tests against the real Neo4j and the test Postgres. Skipped (with a reason) if Neo4j is
unreachable. Every test uses fresh random design ids and removes its nodes afterwards."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app import db, main
from app.graph import schema
from app.services import graph_service
from app.services.errors import Invalid, NotFound
from tests.conftest import FakeStorage, wipe_audit
from tests.graph_helpers import (
    GROOVE_FEATURES,
    build,
    default_design,
    seed_design,
    validate,
    variant,
)

pytestmark = pytest.mark.neo4j

V1 = "/api/v1/graph/designs"


@pytest.fixture(autouse=True)
def _neo4j_and_clean(neo4j_driver: Any, clean_designs: None, fake_storage: FakeStorage) -> None:
    """Every test here needs Neo4j (else it is skipped), a clean test DB and fake object storage."""


@pytest.fixture(autouse=True)
def test_db_for_background_work(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> sessionmaker[Session]:
    """Code that opens its own sessions (audit events, background builds) uses the test DB."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(db, "get_session_factory", lambda: factory)
    monkeypatch.setattr(graph_service, "get_session_factory", lambda: factory)
    return factory


@pytest.fixture
def seed(engine: Engine, fake_storage: FakeStorage, graph_ids: list[str]) -> Any:
    def _seed(variants: list[dict[str, Any]], parents: list[int | None] | None = None) -> uuid.UUID:
        design_id = seed_design(engine, fake_storage, variants, parents=parents)
        graph_ids.append(str(design_id))
        return design_id

    return _seed


def cypher(driver: Any, query: str, **params: Any) -> list[dict[str, Any]]:
    with driver.session() as s:
        return [dict(r) for r in s.run(query, **params)]


def counts(driver: Any, design_id: uuid.UUID) -> tuple[dict[str, int], dict[str, int]]:
    nodes = {
        r["l"]: r["n"]
        for r in cypher(driver, "MATCH (n {design_id: $d}) RETURN labels(n)[0] AS l, count(*) AS n", d=str(design_id))
    }
    rels = {
        r["t"]: r["n"]
        for r in cypher(
            driver,
            "MATCH (n {design_id: $d})-[r]->() RETURN type(r) AS t, count(*) AS n",
            d=str(design_id),
        )
    }
    return nodes, rels


def audit(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    r = client.get("/api/v1/audit/events", params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------ build


def test_build_creates_the_expected_subgraph(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    d = seed([default_design()])
    out = build(engine, neo4j_driver, d, 1)
    assert out["nodes"] == 40 and out["relationships"] == 50

    nodes, rels = counts(neo4j_driver, d)
    assert nodes == {"Design": 1, "Feature": 9, "Parameter": 27, "Artifact": 2, "AgentRun": 1}
    assert rels == {"HAS_FEATURE": 9, "MATES_WITH": 4, "HAS_PARAMETER": 32, "HAS_ARTIFACT": 2, "PRODUCED_BY": 3}
    assert "DERIVED_FROM" not in rels

    (design,) = cypher(neo4j_driver, "MATCH (n:Design {design_id: $d}) RETURN properties(n) AS p", d=str(d))
    p = design["p"]
    assert p["key"] == f"{d}:1" and p["version"] == 1 and p["name"] == "graph-test"
    assert p["created_by"] == "cad-mcp"
    assert p["min_wall_thickness_mm"] == 1.6 and p["margin_percent"] == pytest.approx(16.6536)
    assert p["parts_valid"] is True and p["head_angle_deg"] == 10.0 and "parent_version" not in p  # a null is not stored

    # the AgentRun is the version's audit event
    (event,) = audit(committed_client, event_type="design.version.created")
    (run,) = cypher(neo4j_driver, "MATCH (n:AgentRun {design_id: $d}) RETURN properties(n) AS p", d=str(d))
    assert run["p"]["event_id"] == event["id"]
    assert (run["p"]["actor_type"], run["p"]["actor_name"]) == ("system", "cad-mcp")

    # ... and the build itself is audited
    (built,) = audit(committed_client, event_type="graph.design.built")
    assert (built["actor_type"], built["actor_name"], built["status"]) == ("system", "graph-builder", "ok")
    assert built["output"] == {"nodes": 40, "relationships": 50}
    assert built["subject_type"] == "design_version"
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True


def test_rebuild_is_idempotent(engine: Engine, neo4j_driver: Any, seed: Any) -> None:
    d = seed([default_design()])
    build(engine, neo4j_driver, d, 1)
    snapshot = cypher(
        neo4j_driver,
        "MATCH (n {design_id: $d}) RETURN labels(n)[0] AS l, properties(n) AS p ORDER BY l, p.key, p.artifact_id, p.event_id",
        d=str(d),
    )
    before = counts(neo4j_driver, d)
    for _ in range(2):
        build(engine, neo4j_driver, d, 1)
    assert counts(neo4j_driver, d) == before
    assert cypher(
        neo4j_driver,
        "MATCH (n {design_id: $d}) RETURN labels(n)[0] AS l, properties(n) AS p ORDER BY l, p.key, p.artifact_id, p.event_id",
        d=str(d),
    ) == snapshot


def test_rebuild_after_the_source_shrinks_leaves_nothing_stale(
    engine: Engine, neo4j_driver: Any, seed: Any
) -> None:
    d = seed([variant()])
    build(engine, neo4j_driver, d, 1)
    assert counts(neo4j_driver, d)[0]["Feature"] == 9

    smaller = variant(drop_grooves=True, wall=2.0)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE design_versions SET spec = CAST(:s AS jsonb), features = CAST(:f AS jsonb), "
                "mates = CAST(:m AS jsonb) WHERE design_id = :d AND version = 1"
            ),
            {"s": json.dumps(smaller["spec"]), "f": json.dumps(smaller["features"]), "m": json.dumps(smaller["mates"]), "d": d},
        )
        conn.execute(text(
                "DELETE FROM artifacts WHERE kind = 'iges' AND design_version_id IN "
                "(SELECT id FROM design_versions WHERE design_id = :d)"
            ), {"d": d})
    out = build(engine, neo4j_driver, d, 1)

    nodes, rels = counts(neo4j_driver, d)
    assert nodes["Feature"] == 7 and nodes["Artifact"] == 1
    assert rels["MATES_WITH"] == 2 and rels["HAS_ARTIFACT"] == 1 and rels["PRODUCED_BY"] == 2
    names = {r["n"] for r in cypher(neo4j_driver, "MATCH (f:Feature {design_id: $d}) RETURN f.name AS n", d=str(d))}
    assert not names & set(GROOVE_FEATURES)
    # the parameter nodes hold the new values, and none is orphaned
    (wall,) = cypher(neo4j_driver, "MATCH (p:Parameter {key: $k}) RETURN p.value AS v", k=f"{d}:1:handle.wall_thickness_mm")
    assert wall["v"] == 2.0
    orphans = cypher(
        neo4j_driver,
        "MATCH (p:Parameter {design_id: $d}) WHERE NOT ()-[:HAS_PARAMETER]->(p) RETURN p.key AS k",
        d=str(d),
    )
    assert orphans == []
    assert out["nodes"] == sum(nodes.values()) and out["relationships"] == sum(rels.values())


def test_lineage_over_three_versions_whatever_the_build_order(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    d = seed([variant(wall=1.6), variant(wall=1.8), variant(wall=2.0)])
    for v in (3, 1, 2):  # children before parents: the link is made when the parent arrives
        build(engine, neo4j_driver, d, v)
    edges = {
        (r["c"], r["p"])
        for r in cypher(
            neo4j_driver,
            "MATCH (c:Design {design_id: $d})-[:DERIVED_FROM]->(p:Design) RETURN c.version AS c, p.version AS p",
            d=str(d),
        )
    }
    assert edges == {(2, 1), (3, 2)}

    body = committed_client.get(f"{V1}/{d}/lineage").json()
    assert body["design_id"] == str(d) and body["from_version"] == 3
    assert [(x["version"], x["parent_version"]) for x in body["lineage"]] == [(3, 2), (2, 1), (1, None)]
    assert [x["metrics"]["min_wall_thickness_mm"] for x in body["lineage"]] == [2.0, 1.8, 1.6]
    # starting from an older version walks only its ancestors
    older = committed_client.get(f"{V1}/{d}/lineage", params={"version": 2}).json()
    assert [x["version"] for x in older["lineage"]] == [2, 1]

    # rebuilding a middle version keeps both links
    build(engine, neo4j_driver, d, 2)
    assert counts(neo4j_driver, d)[1]["DERIVED_FROM"] == 2


def test_subgraph_endpoint(engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient) -> None:
    d = seed([variant(), variant(wall=2.2)])
    build(engine, neo4j_driver, d, 1)
    build(engine, neo4j_driver, d, 2)
    r = committed_client.get(f"{V1}/{d}/versions/2")
    assert r.status_code == 200
    body = r.json()
    labels = [n["labels"][0] for n in body["nodes"]]
    assert {l: labels.count(l) for l in set(labels)} == {
        "Design": 2,  # the version and the parent it derives from
        "Feature": 9, "Parameter": 27, "Artifact": 2, "AgentRun": 1,
    }  # fmt: skip
    types = [e["type"] for e in body["edges"]]
    assert {t: types.count(t) for t in set(types)} == {
        "HAS_FEATURE": 9, "MATES_WITH": 4, "DERIVED_FROM": 1, "HAS_ARTIFACT": 2, "PRODUCED_BY": 3, "HAS_PARAMETER": 32,
    }  # fmt: skip
    ids = {n["id"] for n in body["nodes"]}
    assert len(ids) == len(body["nodes"]) and f"Design:{d}:2" in ids and f"Design:{d}:1" in ids
    assert all(e["source"] in ids and e["target"] in ids for e in body["edges"])
    assert len({e["id"] for e in body["edges"]}) == len(body["edges"])
    mate = next(e for e in body["edges"] if e["type"] == "MATES_WITH" and e["properties"]["kind"] == "insert")
    assert mate["properties"]["clearance_mm"] == 0.2
    feature = next(n for n in body["nodes"] if n["id"] == f"Feature:{d}:2:handle")
    assert feature["labels"] == ["Feature"] and feature["properties"]["p_wall_thickness_mm"] == 2.2
    assert set(feature["properties"]) >= {"key", "name", "type", "design_id", "version", "parameters_json", "metrics_json"}

    only = committed_client.get(f"{V1}/{d}/versions/1").json()
    assert sum("Design" in n["labels"] for n in only["nodes"]) == 1 and not any(e["type"] == "DERIVED_FROM" for e in only["edges"])


def test_features_endpoint_and_type_filter(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    d = seed([variant()])
    build(engine, neo4j_driver, d, 1)
    allf = committed_client.get(f"{V1}/{d}/versions/1/features").json()
    assert [f["name"] for f in allf][:3] == ["handle", "neck", "boss"] and len(allf) == 9
    handle = allf[0]
    assert handle["parameters"]["wall_thickness_mm"] == 1.6 and handle["metrics"]["min_wall_at_z_mm"] is not None
    grooves = committed_client.get(f"{V1}/{d}/versions/1/features", params={"type": "seal_groove"}).json()
    assert {f["name"] for f in grooves} == set(GROOVE_FEATURES)
    assert committed_client.get(f"{V1}/{d}/versions/1/features", params={"type": "nothing"}).json() == []


def test_diff_endpoint_between_two_real_versions(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    d = seed([variant(wall=1.6), variant(wall=2.2)])
    build(engine, neo4j_driver, d, 1)
    build(engine, neo4j_driver, d, 2)
    r = committed_client.get(f"{V1}/{d}/diff", params={"from": 1, "to": 2})
    assert r.status_code == 200
    body = r.json()
    assert (body["from_version"], body["to_version"]) == (1, 2)
    assert body["features_added"] == [] and body["features_removed"] == [] and body["mates_changed"] == []
    assert body["parameters_changed"] == [{"name": "handle.wall_thickness_mm", "from": 1.6, "to": 2.2}]
    (changed,) = body["features_changed"]
    assert changed["feature"] == "handle"
    assert changed["parameters"] == {"wall_thickness_mm": {"from": 1.6, "to": 2.2}}
    assert changed["metrics"] == {"min_wall_thickness_mm": {"from": 1.6, "to": 2.2}}
    assert body["design_metrics_changed"]["min_wall_thickness_mm"] == {"from": 1.6, "to": 2.2}
    assert body["summary"]["features_changed"] == 1 and body["summary"]["features_unchanged"] == 8
    back = committed_client.get(f"{V1}/{d}/diff", params={"from": 2, "to": 1}).json()
    assert back["parameters_changed"] == [{"name": "handle.wall_thickness_mm", "from": 2.2, "to": 1.6}]
    same = committed_client.get(f"{V1}/{d}/diff", params={"from": 1, "to": 1}).json()
    assert same["summary"]["features_changed"] == 0 and same["parameters_changed"] == []


def test_provenance_endpoint_matches_the_audit_event(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    d = seed([variant()])
    build(engine, neo4j_driver, d, 1)
    r = committed_client.get(f"{V1}/{d}/versions/1/features/boss/provenance")
    assert r.status_code == 200
    body = r.json()
    assert body["feature"] == "boss" and body["design_id"] == str(d) and body["version"] == 1
    produced = body["produced_by"]
    assert (produced["actor_type"], produced["actor_name"]) == ("system", "cad-mcp")
    assert body["audit_event_url"] == f"/api/v1/audit/events/{produced['audit_event_id']}"

    event = committed_client.get(body["audit_event_url"]).json()
    assert event["event_type"] == "design.version.created" and event["id"] == produced["audit_event_id"]
    assert (event["actor_type"], event["actor_name"]) == ("system", "cad-mcp")
    assert event["ts"].startswith(produced["ts"][:19])

    assert committed_client.get(f"{V1}/{d}/versions/1/features/nothing/provenance").status_code == 404


def test_without_an_audit_event_the_build_still_works_but_has_no_provenance(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    d = seed([variant()])
    wipe_audit(engine)  # the version's audit event is gone
    with caplog.at_level(logging.WARNING):
        out = build(engine, neo4j_driver, d, 1)
    assert "no design.version.created audit event" in caplog.text
    nodes, rels = counts(neo4j_driver, d)
    assert "AgentRun" not in nodes and out["nodes"] == 39
    assert "PRODUCED_BY" not in rels
    r = committed_client.get(f"{V1}/{d}/versions/1/features/boss/provenance")
    assert r.status_code == 404 and "no recorded provenance" in r.json()["detail"]


def test_add_validation_result(engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient) -> None:
    """The function mirrors rows of Postgres, which is the source of truth for these nodes."""
    d = seed([variant()])
    build(engine, neo4j_driver, d, 1)
    run = validate(engine, d, 1)
    rows = {r.rule: r for r in run.results}
    for r in (rows["dfm.min_wall_thickness"], rows["geometric_validity.brep_valid"]):
        key = graph_service.add_validation_result(
            neo4j_driver, d, 1, r.gate, r.rule, r.status, r.measured_value, r.threshold, r.message,
            r.audit_event_id, validation_run_id=run.id,
        )  # fmt: skip
        assert key == f"{d}:1:{run.id}:{r.rule}"
    attached = cypher(
        neo4j_driver,
        "MATCH (:Design {key: $k})-[:VALIDATED_BY]->(v:ValidationResult) RETURN properties(v) AS p ORDER BY p.rule",
        k=f"{d}:1",
    )
    assert [x["p"]["rule"] for x in attached] == ["dfm.min_wall_thickness", "geometric_validity.brep_valid"]
    wall, brep = attached[0]["p"], attached[1]["p"]
    assert wall["status"] == "pass" and wall["gate"] == "dfm" and wall["measured_value"] == 1.6
    assert json.loads(wall["threshold_json"]) == 1.0 and "measured 1.60 mm" in wall["message"]
    assert wall["audit_event_id"] == str(rows["dfm.min_wall_thickness"].audit_event_id)
    assert wall["validation_run_id"] == str(run.id) and wall["design_id"] == str(d) and wall["version"] == 1
    assert "measured_value" not in brep  # yes/no: not a number, so it is only in the message

    # a node without a row in Postgres is attached, but the next rebuild removes it
    orphan = graph_service.add_validation_result(
        neo4j_driver, str(d), 1, "dfm", "dfm.made_up", "flag", None, None, "no row", validation_run_id=uuid.uuid4()
    )
    for _ in range(2):
        build(engine, neo4j_driver, d, 1)
    sub = committed_client.get(f"{V1}/{d}/versions/1").json()
    keys = {n["properties"]["key"] for n in sub["nodes"] if n["labels"] == ["ValidationResult"]}
    assert keys == {f"{d}:1:{run.id}:{rule}" for rule in rows} and orphan not in keys
    assert sum(e["type"] == "VALIDATED_BY" for e in sub["edges"]) == len(rows) == 20

    with pytest.raises(Invalid):
        graph_service.add_validation_result(
            neo4j_driver, d, 1, "g", "r", "maybe", None, None, "m", validation_run_id=run.id
        )
    with pytest.raises(NotFound):
        graph_service.add_validation_result(
            neo4j_driver, d, 9, "g", "r", "pass", None, None, "m", validation_run_id=run.id
        )


def test_unmappable_mate_fails_the_build_with_a_readable_error(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    data = variant()
    data["mates"][0]["b"] = "handle_body.flange"
    d = seed([data])
    r = committed_client.post("/api/v1/graph/rebuild", params={"design_id": str(d), "version": 1})
    assert r.status_code == 422
    assert "handle_body.flange" in r.json()["detail"] and "brush_head.stem" in r.json()["detail"]
    assert counts(neo4j_driver, d) == ({}, {})  # nothing half-written
    (failed,) = audit(committed_client, event_type="graph.build.failed")
    assert failed["status"] == "error" and "handle_body.flange" in failed["output"]["error"]
    assert failed["actor_name"] == "graph-builder"


# ------------------------------------------------- reconcile, rebuild, stats, 404


def test_reconcile_builds_only_what_is_missing(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    d = seed([variant(wall=1.6), variant(wall=1.8), variant(wall=2.0)])
    build(engine, neo4j_driver, d, 1)
    first = committed_client.post("/api/v1/graph/reconcile").json()
    assert first["built"] == [{"design_id": str(d), "version": 2}, {"design_id": str(d), "version": 3}]
    assert first["skipped"] == 1 and first["failed"] == []
    again = committed_client.post("/api/v1/graph/reconcile").json()
    assert again == {"built": [], "skipped": 3, "failed": []}
    assert counts(neo4j_driver, d)[1]["DERIVED_FROM"] == 2


def test_reconcile_reports_failures_and_carries_on(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    bad = variant()
    bad["mates"][0]["a"] = "mystery"
    d_bad = seed([bad])
    d_ok = seed([variant()])
    body = committed_client.post("/api/v1/graph/reconcile").json()
    assert body["built"] == [{"design_id": str(d_ok), "version": 1}]
    (failure,) = body["failed"]
    assert failure["design_id"] == str(d_bad) and "mystery" in failure["error"]


def test_rebuild_endpoint(engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient) -> None:
    d = seed([variant()])
    r = committed_client.post("/api/v1/graph/rebuild", params={"design_id": str(d), "version": 1})
    assert r.status_code == 200 and r.json() == {"design_id": str(d), "version": 1, "nodes": 40, "relationships": 50}
    before = counts(neo4j_driver, d)
    assert committed_client.post("/api/v1/graph/rebuild", params={"design_id": str(d), "version": 1}).json()["nodes"] == 40
    assert counts(neo4j_driver, d) == before
    for params in ({"design_id": str(uuid.uuid4()), "version": 1}, {"design_id": str(d), "version": 7}):
        assert committed_client.post("/api/v1/graph/rebuild", params=params).status_code == 404


def test_stats_endpoint_counts_what_neo4j_has(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    d = seed([variant()])
    before = committed_client.get("/api/v1/graph/stats").json()
    build(engine, neo4j_driver, d, 1)
    after = committed_client.get("/api/v1/graph/stats").json()
    delta_nodes = {k: after["nodes"].get(k, 0) - before["nodes"].get(k, 0) for k in after["nodes"]}
    delta_nodes = {k: n for k, n in delta_nodes.items() if n}  # labels only other designs have
    delta_rels = {k: after["relationships"].get(k, 0) - before["relationships"].get(k, 0) for k in after["relationships"]}
    delta_rels = {k: n for k, n in delta_rels.items() if n}
    assert delta_nodes == {"Design": 1, "Feature": 9, "Parameter": 27, "Artifact": 2, "AgentRun": 1}
    assert delta_rels == {"HAS_FEATURE": 9, "MATES_WITH": 4, "HAS_PARAMETER": 32, "HAS_ARTIFACT": 2, "PRODUCED_BY": 3}
    direct = {r["l"]: r["n"] for r in cypher(neo4j_driver, "MATCH (n) RETURN labels(n)[0] AS l, count(*) AS n")}
    assert after["nodes"] == direct  # every node here has exactly one label


def test_unknown_design_or_version_is_404(neo4j_driver: Any, committed_client: TestClient, seed: Any) -> None:
    ghost = uuid.uuid4()
    d = seed([variant()])  # in Postgres, but never built
    for url in (
        f"{V1}/{ghost}/versions/1",
        f"{V1}/{ghost}/lineage",
        f"{V1}/{ghost}/versions/1/features",
        f"{V1}/{ghost}/diff?from=1&to=2",
        f"{V1}/{ghost}/versions/1/features/handle/provenance",
        f"{V1}/{d}/versions/1",
    ):
        r = committed_client.get(url)
        assert r.status_code == 404, url
        assert "not in the graph" in r.json()["detail"]
    assert "reconcile" in committed_client.get(f"{V1}/{d}/versions/1").json()["detail"]


# --------------------------------------------------------------------- injection


def test_hostile_names_and_filters_do_not_break_queries(
    engine: Engine, neo4j_driver: Any, seed: Any, committed_client: TestClient
) -> None:
    evil = "x'}) DETACH DELETE n //"
    evil_path = "x'}) DETACH DELETE n WITH 1 AS y MATCH (m) DETACH DELETE m RETURN {a:'"  # no "/": it is a URL segment
    bystander = seed([variant()])
    build(engine, neo4j_driver, bystander, 1)
    keep = counts(neo4j_driver, bystander)

    data = variant()
    data["features"].append({"name": evil, "type": evil, "parameters": {evil: 1}, "metrics": {"m": evil}})
    data["features"].append({"name": evil_path, "type": "gadget", "parameters": {}, "metrics": {}})
    d = seed([data])
    build(engine, neo4j_driver, d, 1)

    assert counts(neo4j_driver, bystander) == keep
    assert counts(neo4j_driver, d)[0]["Feature"] == 11
    feats = committed_client.get(f"{V1}/{d}/versions/1/features", params={"type": evil}).json()
    assert [f["name"] for f in feats] == [evil] and feats[0]["metrics"] == {"m": evil}
    assert committed_client.get(f"{V1}/{d}/versions/1/features", params={"type": "' OR 1=1 //"}).json() == []
    prov = committed_client.get(f"{V1}/{d}/versions/1/features/{quote(evil_path, safe='')}/provenance")
    assert prov.status_code == 200 and prov.json()["feature"] == evil_path
    assert committed_client.get(f"{V1}/{d}/versions/1/features/{quote(evil_path + 'z', safe='')}/provenance").status_code == 404
    assert committed_client.get(f"{V1}/{d}/versions/1").status_code == 200
    assert committed_client.get(f"{V1}/{d}/diff", params={"from": 1, "to": 1}).status_code == 200
    assert counts(neo4j_driver, bystander) == keep


# ------------------------------------------------------------------------ schema


def test_constraints_and_indexes_exist_after_the_startup_hook(neo4j_driver: Any) -> None:
    schema.forget_schema_state()
    assert asyncio.run(main.ensure_graph_schema()) is True
    assert asyncio.run(main.ensure_graph_schema()) is True  # idempotent
    constraints = {
        r["name"]: (r["labelsOrTypes"], r["properties"], r["type"])
        for r in cypher(neo4j_driver, "SHOW CONSTRAINTS YIELD name, labelsOrTypes, properties, type")
    }
    for label, prop in schema.UNIQUE_PROPERTY.items():
        assert constraints[schema.CONSTRAINT_NAMES[label]] == ([label], [prop], "UNIQUENESS")
    indexes = {r["name"] for r in cypher(neo4j_driver, "SHOW INDEXES YIELD name")}
    assert set(schema.INDEX_NAMES.values()) <= indexes


def test_unique_constraint_stops_duplicate_keys(neo4j_driver: Any, graph_ids: list[str]) -> None:
    schema.ensure_schema(neo4j_driver)
    d = str(uuid.uuid4())
    graph_ids.append(d)
    cypher(neo4j_driver, "CREATE (:Design {key: $k, design_id: $d, version: 1})", k=f"{d}:1", d=d)
    with pytest.raises(Exception, match="already exists|ConstraintValidationFailed"):
        cypher(neo4j_driver, "CREATE (:Design {key: $k, design_id: $d, version: 1})", k=f"{d}:1", d=d)
