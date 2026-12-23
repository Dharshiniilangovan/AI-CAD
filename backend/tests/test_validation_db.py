"""Validation and guardrails through the API and Postgres. Neo4j is not needed here."""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app import db
from app.audit.actor import Actor
from app.models.validation import ValidationResult, ValidationRun
from app.rules import LoadedRules, Rules
from app.services import (
    audit_service,
    design_service,
    graph_service,
    guardrail_service,
    run_service,
    validation_service,
)
from app.services.errors import Invalid, NotFound
from app.validation.types import GATES, RegressionOverride
from tests.conftest import FakeStorage
from tests.graph_helpers import default_design, seed_design, validate, variant
from tests.test_validation_unit import RULE_VALUES

REAL_BUILD = graph_service.build_in_background  # before the autouse fixture replaces it
CHECK = "/api/v1/guardrails/check-spec"


@pytest.fixture(autouse=True)
def set_rules(monkeypatch: pytest.MonkeyPatch, clean_designs: None, fake_storage: FakeStorage) -> Any:
    """Fixed rules, whatever config/rules.yaml says today. Call it to change some."""

    def use(**changes: Any) -> None:
        loaded = LoadedRules(Rules.model_validate({**RULE_VALUES, **changes}), "f" * 64, "test")
        monkeypatch.setattr(validation_service, "current_rules", lambda: loaded)
        monkeypatch.setattr(guardrail_service, "current_rules", lambda: loaded)

    use()
    return use


@pytest.fixture
def seed(engine: Engine, fake_storage: FakeStorage) -> Any:
    return lambda variants: seed_design(engine, fake_storage, variants)


def url(design_id: Any, version: int, what: str = "validate") -> str:
    return f"/api/v1/designs/{design_id}/versions/{version}/{what}"


def events(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    r = client.get("/api/v1/audit/events", params={"limit": 500, **params})
    assert r.status_code == 200, r.text
    return r.json()


def by_rule(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["rule"]: r for r in run["results"]}


# ------------------------------------------------------------------ a full run


def test_validate_default_design(committed_client: TestClient, seed: Any, engine: Engine) -> None:
    d = seed([variant()])
    r = committed_client.post(url(d, 1), headers={"X-Actor": "qa", "X-Actor-Type": "policy"})
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["overall_status"] == "passed" and run["design_id"] == str(d) and run["version"] == 1
    assert run["created_by"] == "qa" and run["rules_sha256"] == "f" * 64 and run["baseline_version"] is None
    assert run["rules_snapshot"]["wall_thickness_min_mm"] == 1.0 and run["regression_override"] is None
    assert run["gates_not_run"] == [] and run["halted_after_gate"] is None and len(run["results"]) == 20
    assert list(dict.fromkeys(x["gate"] for x in run["results"])) == list(GATES)

    with Session(engine) as s:
        assert s.query(ValidationRun).count() == 1 and s.query(ValidationResult).count() == 20

    mine = events(committed_client, subject_type="validation_run", subject_id=run["id"])
    assert [e["event_type"] for e in mine] == [
        "validation.run.started", *["validation.rule.evaluated"] * 20, "validation.run.completed",
    ]  # fmt: skip
    started, completed = mine[0], mine[-1]
    assert started["id"] == run["started_event_id"] and started["inputs"] == {
        "design_id": str(d), "version": 1, "rules_sha256": "f" * 64, "regression_override": None, "halt_on_fail": False,
    }  # fmt: skip
    for result, event in zip(run["results"], mine[1:-1], strict=True):
        assert event["id"] == result["audit_event_id"] and event["parent_event_id"] == started["id"]
        assert event["inputs"] == {"gate": result["gate"], "rule": result["rule"], "threshold": result["threshold"]}
        assert event["output"] == {
            "measured_value": result["measured_value"], "unit": result["unit"], "status": result["status"],
        }  # fmt: skip
        assert event["reasoning"] == result["message"] and event["status"] == "ok"
        assert (event["actor_type"], event["actor_name"]) == ("policy", "qa")
    assert completed["output"]["overall_status"] == "passed" and completed["status"] == "ok"
    assert completed["output"]["counts"] == {"pass": 20, "fail": 0, "flag": 0}
    assert any("undercuts" in gap for gap in completed["metadata"]["known_gaps"])
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True


def test_thin_wall_fails_the_dfm_rule(committed_client: TestClient, seed: Any) -> None:
    d = seed([variant(wall=0.8)])
    run = committed_client.post(url(d, 1)).json()
    wall = by_rule(run)["dfm.min_wall_thickness"]
    assert run["overall_status"] == "failed" and len(run["results"]) == 20
    assert (wall["status"], wall["measured_value"], wall["threshold"]) == ("fail", 0.8, 1.0)
    assert wall["message"] == "dfm.min_wall_thickness: measured 0.80 mm < minimum 1.00 mm"
    blocked = events(committed_client, subject_id=run["id"], status="blocked")
    assert [e["event_type"] for e in blocked] == ["validation.rule.evaluated", "validation.run.completed"]

    halted = committed_client.post(url(d, 1), json={"halt_on_fail": True}).json()
    assert halted["halted_after_gate"] == "dfm" and halted["id"] != run["id"] and halted["halt_on_fail"] is True
    assert halted["gates_not_run"] == list(GATES[2:]) and len(halted["results"]) == 8
    assert len(events(committed_client, subject_id=halted["id"])) == 10


def test_invalid_geometry_halts_everything(committed_client: TestClient, seed: Any) -> None:
    bad = default_design()
    bad["metrics"]["parts"]["end_cap"]["is_valid"] = False
    run = committed_client.post(url(seed([bad]), 1)).json()
    assert run["halted_after_gate"] == "geometric_validity" and run["gates_not_run"] == list(GATES[1:])


# ------------------------------------------------------------------- baselines


def test_regression_against_the_last_accepted_version(committed_client: TestClient, seed: Any, set_rules: Any) -> None:
    d = seed([variant(), variant(wall=2.2), variant(wall=0.8), variant(wall=1.7)])

    def regression(version: int, **body: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        run = committed_client.post(url(d, version), json=body).json()
        return run, by_rule(run)["regression.max_deviation"]

    # nothing validated yet, so even version 2 has no baseline
    run, rule = regression(2)
    assert run["baseline_version"] is None and rule["status"] == "pass" and rule["measured_value"] is None

    regression(1)
    run, rule = regression(2)
    assert run["baseline_version"] == 1 and run["overall_status"] == "passed_with_flags"
    assert rule["status"] == "flag" and rule["threshold"] is None and rule["measured_value"] == 37.5
    assert rule["details"]["deviations"]["min_wall_thickness_mm"] == {
        "baseline": 1.6, "current": 2.2, "deviation": 37.5, "basis": "percent",
    }  # fmt: skip

    run, _ = regression(3)
    assert run["baseline_version"] == 2 and run["overall_status"] == "failed"
    run, _ = regression(4)
    assert run["baseline_version"] == 2  # version 3 failed, so it is passed over

    # only the MOST RECENT run of a version counts
    set_rules(wall_thickness_min_mm=2.0)
    regression(1)
    set_rules()
    run, _ = regression(2)
    assert run["baseline_version"] is None
    regression(1)
    run, _ = regression(2)
    assert run["baseline_version"] == 1

    set_rules(regression_deviation_threshold_percent=1.0)
    run, rule = regression(2)
    assert run["overall_status"] == "failed" and rule["status"] == "fail" and rule["threshold"] == 1.0
    override = {"reason": " intentional wall increase ", "approved_by": "operator"}
    # version 2's latest run has just failed, which does not matter for its own baseline
    run, rule = regression(2, regression_override=override)
    assert run["overall_status"] == "passed_with_flags" and rule["status"] == "flag"
    assert "accepted by override from operator: intentional wall increase" in rule["message"]
    stored = {"reason": "intentional wall increase", "approved_by": "operator"}
    assert run["regression_override"] == stored
    event = committed_client.get(f"/api/v1/audit/events/{rule['audit_event_id']}").json()
    assert "intentional wall increase" in event["reasoning"]
    started = committed_client.get(f"/api/v1/audit/events/{run['started_event_id']}").json()
    assert started["inputs"]["regression_override"] == stored


def test_halted_run_names_no_baseline(committed_client: TestClient, seed: Any) -> None:
    d = seed([variant(), variant(wall=0.8)])
    committed_client.post(url(d, 1))
    run = committed_client.post(url(d, 2), json={"halt_on_fail": True}).json()
    assert run["gates_not_run"][-1] == "regression" and run["baseline_version"] is None


def test_incomparable_version_is_flagged_not_an_error(committed_client: TestClient, seed: Any) -> None:
    broken = variant(wall=2.0)
    broken["mates"].append({"a": "mystery", "b": "handle_body.socket", "kind": "insert", "clearance_mm": 0.2})
    d = seed([variant(), broken])
    committed_client.post(url(d, 1))
    r = committed_client.post(url(d, 2))
    assert r.status_code == 201
    rule = by_rule(r.json())["regression.max_deviation"]
    assert rule["status"] == "flag" and "mystery" in rule["message"]


def test_ingested_data_without_measurements_is_flagged(
    committed_client: TestClient, fake_storage: FakeStorage, engine: Engine
) -> None:
    body = fake_storage.make_export("sparse")  # only a handful of metrics
    d = committed_client.post("/api/v1/designs/ingest", json=body).json()["design_id"]
    run = committed_client.post(url(d, 1)).json()
    assert run["overall_status"] == "passed_with_flags"
    assert by_rule(run)["ergonomics.handle_length"]["status"] == "flag"


# ------------------------------------------------------------------ read, 404, 422


def test_read_endpoints(committed_client: TestClient, seed: Any) -> None:
    d = seed([variant(), variant()])
    ids = [committed_client.post(url(d, 1)).json()["id"] for _ in range(3)]
    listed = committed_client.get(url(d, 1, "validations")).json()
    # Newest first by created_at, then id: the order is defined by the stored values, not by the
    # order of the POSTs (two runs can share a timestamp, or the clock can step).
    created = {i: committed_client.get(f"/api/v1/validation-runs/{i}").json()["created_at"] for i in ids}
    expected = sorted(ids, key=lambda i: (datetime.fromisoformat(created[i]), uuid.UUID(i)), reverse=True)
    assert [r["id"] for r in listed] == expected and "results" not in listed[0]
    assert [r["id"] for r in committed_client.get(url(d, 1, "validations"), params={"limit": 1, "offset": 1}).json()] == [expected[1]]
    assert committed_client.get(url(d, 2, "validations")).json() == []
    one = committed_client.get(f"/api/v1/validation-runs/{ids[0]}").json()
    assert one["id"] == ids[0] and len(one["results"]) == 20
    assert [r["gate_order"] for r in one["results"]] == sorted(r["gate_order"] for r in one["results"])


def test_not_found(committed_client: TestClient, seed: Any) -> None:
    d, ghost = seed([variant()]), uuid.uuid4()
    for r in (
        committed_client.post(url(ghost, 1)),
        committed_client.post(url(d, 9)),
        committed_client.get(url(ghost, 1, "validations")),
        committed_client.get(url(d, 9, "validations")),
        committed_client.get(f"/api/v1/validation-runs/{ghost}"),
    ):
        assert r.status_code == 404
        assert "not found" in r.json()["detail"] or "no version" in r.json()["detail"]
    assert events(committed_client, event_type="validation.run.started") == []


@pytest.mark.parametrize(
    "body",
    [
        {"regression_override": {"reason": "", "approved_by": "x"}},
        {"regression_override": {"reason": "  ", "approved_by": "x"}},
        {"regression_override": {"reason": "x"}},
        {"halt": True},
    ],
)
def test_bad_body_is_422(committed_client: TestClient, seed: Any, body: dict[str, Any]) -> None:
    assert committed_client.post(url(seed([variant()]), 1), json=body).status_code == 422


def test_service_checks_override_and_run(session: Session, engine: Engine, seed: Any) -> None:
    d = seed([variant()])
    actor = Actor.system("t")
    with pytest.raises(Invalid, match="non-empty reason"):
        validation_service.validate_version(session, d, 1, actor, regression_override=RegressionOverride(" ", "x"))
    with pytest.raises(NotFound, match="Run"):
        validation_service.validate_version(session, d, 1, actor, run_id=uuid.uuid4())


def test_events_carry_the_platform_run(session: Session, seed: Any) -> None:
    d = seed([variant()])
    platform_run = run_service.create_run(session, "validate it")
    run = validation_service.validate_version(session, d, 1, Actor.system("t"), run_id=platform_run.id)
    assert run.run_id == platform_run.id
    found = audit_service.list_events(session, run_id=platform_run.id, limit=100)
    assert [e.event_type for e in found][:2] == ["run.created", "validation.run.started"] and len(found) == 23
    assert found[1].parent_event_id == found[0].id


# ------------------------------------------------------------------ persistence


def test_rows_and_events_are_one_transaction(engine: Engine, seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    d = seed([variant()])
    real, calls = audit_service.record, 0

    def fail_late(*a: Any, **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 10:
            raise RuntimeError("boom")
        return real(*a, **kw)

    monkeypatch.setattr(audit_service, "record", fail_late)
    with pytest.raises(RuntimeError, match="boom"):
        validate(engine, d, 1)
    with Session(engine) as s:
        for table in ("validation_runs", "validation_results"):
            assert s.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        assert s.scalar(text("SELECT count(*) FROM audit_events WHERE event_type LIKE 'validation.%'")) == 0


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE validation_runs SET overall_status = 'great'",
        "UPDATE validation_results SET status = 'ok'",
        "UPDATE validation_results SET gate_order = 7",
        "UPDATE validation_results SET rule = 'same'",
    ],
)
def test_database_constraints(engine: Engine, seed: Any, sql: str) -> None:
    validate(engine, seed([variant()]), 1)
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(sql))


def test_migration_0005_downgrade_and_upgrade(engine: Engine) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from tests.conftest import BACKEND_DIR

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%"))
    tables = {"validation_runs", "validation_results"}
    command.downgrade(cfg, "0004")
    try:
        assert not tables & set(inspect(engine).get_table_names())
    finally:
        command.upgrade(cfg, "head")
    assert tables <= set(inspect(engine).get_table_names())


# ------------------------------------------------------------------- graph sync


def test_graph_build_is_scheduled_after_the_commit(
    committed_client: TestClient, seed: Any, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    d, seen = seed([variant()]), []

    def stand_in(design_id: uuid.UUID, version: int) -> None:
        with engine.connect() as conn:  # another connection sees the rows only once committed
            seen.append((design_id, version, conn.execute(text("SELECT count(*) FROM validation_results")).scalar()))

    monkeypatch.setattr(graph_service, "build_in_background", stand_in)
    assert committed_client.post(url(d, 1)).status_code == 201
    assert seen == [(d, 1, 20)]


def test_neo4j_outage_does_not_fail_validation(
    committed_client: TestClient, seed: Any, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Dead:
        def session(self, *a: Any, **kw: Any) -> Any:
            raise ServiceUnavailable("Couldn't connect to neo4j:7687")

    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(db, "get_session_factory", lambda: factory)
    monkeypatch.setattr(graph_service, "get_session_factory", lambda: factory)
    monkeypatch.setattr(graph_service, "get_driver", lambda: Dead())
    monkeypatch.setattr(graph_service, "build_in_background", REAL_BUILD)
    r = committed_client.post(url(seed([variant()]), 1))
    assert r.status_code == 201 and r.json()["overall_status"] == "passed"
    (failed,) = events(committed_client, event_type="graph.build.failed")
    assert failed["status"] == "error" and "Neo4j is unreachable" in failed["output"]["error"]
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True


# ------------------------------------------------------------------- guardrails


def test_check_spec_ok(committed_client: TestClient) -> None:
    r = committed_client.post(CHECK, json={"spec": default_design()["spec"]})
    assert r.status_code == 200 and r.json() == {"ok": True, "violations": []}
    (event,) = events(committed_client, event_type="guardrail.spec.checked")
    assert event["status"] == "ok" and event["output"] == {"ok": True, "violations": []}
    assert event["inputs"]["checked"]["handle.wall_thickness_mm"] == 1.6


def test_check_spec_one_violation(committed_client: TestClient) -> None:
    spec = default_design()["spec"]
    spec["handle"]["wall_thickness_mm"] = 0.5
    body = committed_client.post(CHECK, json={"spec": spec}).json()
    expected = {
        "rule": "dfm.min_wall_thickness", "spec_path": "handle.wall_thickness_mm", "value": 0.5, "limit": 1.0, "severity": "block",
    }  # fmt: skip
    assert body == {"ok": False, "violations": [expected]}
    (event,) = events(committed_client, event_type="guardrail.spec.checked")
    assert event["status"] == "blocked" and event["output"]["violations"] == [expected]
    assert "handle.wall_thickness_mm 0.50 mm < minimum 1.00 mm" in event["reasoning"]


def test_check_spec_several_violations_at_limit_and_missing(committed_client: TestClient) -> None:
    spec = default_design()["spec"]
    spec["handle"].update(wall_thickness_mm=1.0, draft_angle_deg=0.5, grip_diameter_mm=40, length_mm="long")
    del spec["head_coupling"]["socket_clearance_mm"]
    body = committed_client.post(CHECK, json={"spec": spec}).json()
    assert body["ok"] is False
    assert [(v["rule"], v["value"], v["limit"]) for v in body["violations"]] == [
        ("dfm.min_draft_angle", 0.5, 1.0),
        ("ergonomics.handle_diameter", 40, {"min": 20, "max": 35}),
        ("ergonomics.handle_length", None, {"min": 120, "max": 200}),
        ("assembly_fit.coupling_clearance", None, {"min": 0.1, "max": 0.3}),
    ]
    assert len(committed_client.post(CHECK, json={"spec": {}}).json()["violations"]) == 5


def test_guardrail_and_gates_share_their_limits(committed_client: TestClient, seed: Any, set_rules: Any) -> None:
    set_rules(wall_thickness_min_mm=2.0)
    d = seed([variant()])
    (violation,) = committed_client.post(CHECK, json={"spec": default_design()["spec"]}).json()["violations"]
    wall = by_rule(committed_client.post(url(d, 1)).json())[violation["rule"]]
    assert wall["status"] == "fail" and wall["threshold"] == violation["limit"] == 2.0


@pytest.mark.parametrize("raw", ['{"spec": {"handle": {"wall_thickness_mm": NaN}}}', '{"spec": {"x": "\\ud800"}}'])
def test_odd_json_is_not_a_server_error(committed_client: TestClient, raw: str) -> None:
    r = committed_client.post(CHECK, content=raw, headers={"Content-Type": "application/json"})
    assert r.status_code in (200, 422) and (r.status_code == 422 or r.json()["ok"] is False)


def test_guardrail_is_not_wired_into_ingest(committed_client: TestClient, seed: Any) -> None:
    seed([variant(wall=0.1)])
    assert events(committed_client, event_type="guardrail.spec.checked") == []


def test_unchanged_version_row(engine: Engine, seed: Any) -> None:
    """Validation only reads the design version."""
    d = seed([variant()])

    def stored() -> str:
        with Session(engine) as s:
            v = design_service.get_version(s, d, 1)
            return json.dumps([v.spec, v.metrics, v.features, v.mates, v.roundtrip], sort_keys=True)

    before = stored()
    validate(engine, d, 1)
    assert stored() == before
