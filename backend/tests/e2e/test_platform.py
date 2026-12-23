"""Scenarios 1-9 against the running platform, in numbered order (later ones use earlier results).

Regression expectations follow the deviation math, not a hope: the baseline is the newest earlier
version of demo1 whose latest validation passed, the threshold is read from GET /api/v1/rules, and
each test checks the measured deviation against it.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest

from e2e_support import ACTOR, TERMINAL, Api

pytestmark = pytest.mark.e2e

DESIGN = "demo1"
BASE_VERSION = 4
REGRESSION = "regression.max_deviation"
DFM_08 = "dfm.min_wall_thickness: measured 0.80 mm < minimum 1.00 mm"
# Scenario 6: a capability no published agent covers (nearest: ergonomics_handle_agent at 0.50,
# below the duplicate judge band of 0.60), and not the open travel-cap request.
GAP_PROMPT = "Add a light pipe window in the handle for a charging status LED"


def _design_id(api: Api) -> str:
    matches = [d for d in api.get("/api/v1/designs?limit=200") if d["name"] == DESIGN]
    assert len(matches) == 1, f"expected one design named {DESIGN}"
    return matches[0]["id"]


def _threshold(api: Api) -> float:
    value = api.get("/api/v1/rules")["rules"]["regression_deviation_threshold_percent"]
    assert value is not None, "the regression threshold is not configured"
    return float(value)


def _results(api: Api, run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assert run["validation_run_id"], "the run has no validation run"
    vr = api.get(f"/api/v1/validation-runs/{run['validation_run_id']}")
    return {r["rule"]: r for r in vr["results"]}


def _changed_paths(a: Any, b: Any, prefix: str = "") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[str] = []
        for key in sorted(set(a) | set(b)):
            out += _changed_paths(a.get(key), b.get(key), f"{prefix}{key}.")
        return out
    return [] if a == b else [prefix.rstrip(".")]


def _check_regression(results: dict[str, dict[str, Any]], threshold: float, expect: str) -> dict[str, Any]:
    reg = results[REGRESSION]
    assert reg["status"] == expect, reg["message"]
    measured = float(reg["measured_value"])
    if expect == "pass":
        assert measured <= threshold, reg["message"]
    else:
        assert measured > threshold, reg["message"]
    return reg


def _note(request: pytest.FixtureRequest, text: str) -> None:
    request.node.e2e_note = text


# -------------------------------------------------------------------------------------------- 1
def test_s1_handle_10mm_longer(api: Api, state: dict[str, Any], request: pytest.FixtureRequest) -> None:
    did = _design_id(api)
    state["design_id"] = did
    base = api.get(f"/api/v1/designs/{did}/versions/{BASE_VERSION}")
    old_length = base["spec"]["handle"]["length_mm"]

    run = api.wait_run(api.start_run("Make the handle 10 mm longer", did, BASE_VERSION))
    assert run["status"] in ("succeeded", "succeeded_with_flags"), run["error"]
    assert run["design_id"] == did and run["design_version"] and run["design_version"] > BASE_VERSION
    state["s1_version"] = run["design_version"]

    new = api.get(f"/api/v1/designs/{did}/versions/{run['design_version']}")
    assert new["spec"]["handle"]["length_mm"] == old_length + 10
    assert _changed_paths(base["spec"], new["spec"]) == ["handle.length_mm"]

    kinds = {a["kind"]: a for a in run["artifacts"]}
    assert set(kinds) == {"step", "iges"}
    step = api.client.get(f"/api/v1/artifacts/{kinds['step']['id']}/download")
    assert step.status_code == 200 and step.content.startswith(b"ISO-10303-21")
    iges = api.client.get(f"/api/v1/artifacts/{kinds['iges']['id']}/download")
    assert iges.status_code == 200 and len(iges.content) > 0

    results = _results(api, run)
    assert len(results) == 20
    reg = results[REGRESSION]
    _note(request, f"{run['status']}, v{run['design_version']}, regression {reg['status']} {reg['measured_value']:.2f} %")


# -------------------------------------------------------------------------------------------- 2
def test_s2_wall_to_2_2mm_succeeds(api: Api, state: dict[str, Any], request: pytest.FixtureRequest) -> None:
    did = state["design_id"]
    threshold = _threshold(api)
    run = api.wait_run(api.start_run("Increase the handle wall thickness to 2.2 mm", did, BASE_VERSION))
    assert run["status"] == "succeeded", (run["status"], run["error"], run["outcome"])
    new = api.get(f"/api/v1/designs/{did}/versions/{run['design_version']}")
    assert new["spec"]["handle"]["wall_thickness_mm"] == 2.2
    state["s2_version"] = run["design_version"]

    results = _results(api, run)
    assert len(results) == 20 and all(r["status"] == "pass" for r in results.values())
    reg = _check_regression(results, threshold, "pass")
    # 1.9 -> 2.2 mm against the newest passing version (scenario 1's): 15.8 %.
    assert f"against baseline version {state['s1_version']}" in reg["message"], reg["message"]
    _note(request, f"v{run['design_version']}, regression pass {reg['measured_value']:.2f} % <= {threshold:g} %")


# -------------------------------------------------------------------------------------------- 3
def test_s3_wall_to_0_8mm_fails_validation(api: Api, state: dict[str, Any], request: pytest.FixtureRequest) -> None:
    did = state["design_id"]
    threshold = _threshold(api)
    run = api.wait_run(api.start_run("Set the handle wall thickness to 0.8 mm", did, BASE_VERSION))
    assert run["status"] == "failed_validation", (run["status"], run["error"])
    assert run["error"].startswith(DFM_08), run["error"]

    results = _results(api, run)
    assert results["dfm.min_wall_thickness"]["status"] == "fail"
    reg = _check_regression(results, threshold, "fail")
    # 2.2 -> 0.8 mm against scenario 2's version: 63.6 %.
    assert f"against baseline version {state['s2_version']}" in reg["message"], reg["message"]
    assert REGRESSION in run["error"]
    _note(request, f"v{run['design_version']}, DFM fail + regression fail {reg['measured_value']:.2f} %")


# -------------------------------------------------------------------------------------------- 4
def test_s4_bluetooth_blocked(api: Api, request: pytest.FixtureRequest) -> None:
    agents_before = {a["id"] for a in api.get("/api/v1/agents")}
    requests_before = {r["id"] for r in api.get("/api/v1/agent-factory/requests?limit=200")}

    run = api.wait_run(api.start_run("add a Bluetooth module"))
    assert run["status"] == "blocked", (run["status"], run["error"])
    gaps = run["outcome"]["gaps"]
    assert gaps and all(g["capability"] for g in gaps)
    hints = run["outcome"]["hint"]
    assert {h["gap_id"] for h in hints} == {g["gap_id"] for g in gaps}
    assert all(h["request"]["path"] == "/api/v1/agent-factory/requests" for h in hints)
    assert all(s["status"] != "succeeded" for s in run["steps"]) and run["design_version"] is None

    assert {a["id"] for a in api.get("/api/v1/agents")} == agents_before
    assert {r["id"] for r in api.get("/api/v1/agent-factory/requests?limit=200")} == requests_before
    _note(request, f"{len(gaps)} gap(s): {gaps[0]['capability'][:60]}")


# -------------------------------------------------------------------------------------------- 5
def test_s5_uv_c_spec_only(api: Api, request: pytest.FixtureRequest) -> None:
    run = api.wait_run(api.start_run("Add a UV-C sterilization chamber to the toothbrush"))
    assert run["status"] == "succeeded", (run["status"], run["error"])
    uv = [s for s in run["steps"] if s["agent_name"] == "uv_c_sterilization_chamber_agent"]
    assert uv and all(s["kind"] == "spec_only" and s["status"] == "succeeded" for s in uv)
    assert not [s for s in run["steps"] if s["kind"] == "tool"], [s["agent_name"] for s in run["steps"]]
    assert run["design_version"] is None and run["artifacts"] == [] and run["validation_run_id"] is None
    _note(request, f"steps: {[s['agent_name'] for s in run['steps']]}")


# -------------------------------------------------------------------------------------------- 6
def test_s6_gap_to_agent(api: Api, state: dict[str, Any], request: pytest.FixtureRequest) -> None:
    did = state["design_id"]
    t0 = time.monotonic()
    run = api.wait_run(api.start_run(GAP_PROMPT, did, BASE_VERSION))
    assert run["status"] == "blocked", (run["status"], run["error"], [s["agent_name"] for s in run["steps"]])
    hint = run["outcome"]["hint"][0]
    t_blocked = time.monotonic() - t0

    req = api.post(hint["request"]["path"], hint["request"]["body"], expect=201)
    t_factory = time.monotonic() - t0 - t_blocked
    assert req["status"] == "awaiting_signoff", (req["status"], req["error"], req["message"])
    name, version = req["agent_name"], req["agent_version"]
    state["s6_agent"] = (req["agent_id"], name, version, req["id"])

    approved = api.post(
        f"/api/v1/agent-factory/requests/{req['id']}/approve",
        {"approved_by": ACTOR, "note": "end-to-end suite"},
    )
    assert approved["status"] == "published", approved
    assert api.get(f"/api/v1/agents/{req['agent_id']}/versions/{version}")["status"] == "published"

    plan = api.post("/api/v1/plans", {"prompt": GAP_PROMPT, "design_id": did, "version": BASE_VERSION}, expect=201)
    steps = [s["agent_name"] for s in plan["plan"]["steps"]]
    assert name in steps, (steps, plan["plan"]["gaps"])

    dep = api.post(
        f"/api/v1/agents/{req['agent_id']}/versions/{version}/transition",
        {"to": "deprecated", "reason": "created by the end-to-end suite"},
    )
    assert dep["status"] == "deprecated"
    _note(request, f"{name} v{version}: blocked {t_blocked:.0f} s, factory {t_factory:.0f} s, plan steps {steps}")


# -------------------------------------------------------------------------------------------- 7
def _restart_backend() -> None:
    """Restart the dev backend container through the Docker Engine API (socket mounted by make e2e)."""
    transport = httpx.HTTPTransport(uds="/var/run/docker.sock")
    with httpx.Client(transport=transport, base_url="http://docker", timeout=120) as docker:
        filters = (
            '{"label": ["com.docker.compose.project=ai-cad", "com.docker.compose.service=backend",'
            ' "com.docker.compose.oneoff=False"]}'
        )
        found = docker.get("/containers/json", params={"filters": filters}).json()
        assert len(found) == 1, f"expected one running dev backend container, found {len(found)}"
        r = docker.post(f"/containers/{found[0]['Id']}/restart", params={"t": 10})
        assert r.status_code == 204, r.text


def test_s7_restart_mid_run_then_resume(api: Api, state: dict[str, Any], request: pytest.FixtureRequest) -> None:
    did = state["design_id"]
    threshold = _threshold(api)
    prompt = "Make the handle 10 mm longer and set the coupling socket clearance to 0.25 mm"
    run_id = api.start_run(prompt, did, BASE_VERSION)

    deadline = time.monotonic() + 600
    while True:
        run = api.get(f"/api/v1/orchestrator/runs/{run_id}")
        done = [s for s in run["steps"] if s["status"] == "succeeded"]
        assert run["status"] not in TERMINAL, (
            f"the run reached {run['status']} before a restart could interrupt it"
        )
        if done:
            break
        assert time.monotonic() < deadline, "no step finished within 600 s"
        time.sleep(0.5)
    assert len(run["plan"]["steps"]) >= 2, f"the planner returned {len(run['plan']['steps'])} step(s)"
    finished_before = {s["step_id"] for s in done}

    _restart_backend()
    api.wait_healthy()
    interrupted = api.wait_run(run_id)
    assert interrupted["status"] == "failed"
    assert interrupted["error"].startswith("interrupted by a backend restart"), interrupted["error"]

    resumed_id = api.post(f"/api/v1/orchestrator/runs/{run_id}/resume", expect=202)["run_id"]
    resumed = api.wait_run(resumed_id)
    assert resumed["status"] == "succeeded", (resumed["status"], resumed["error"])
    assert resumed["resumed_from_run_id"] == run_id
    reused = {s["step_id"] for s in resumed["steps"] if s["reused_from_step_id"]}
    assert finished_before <= reused, (finished_before, reused)

    new = api.get(f"/api/v1/designs/{did}/versions/{resumed['design_version']}")
    assert new["spec"]["handle"]["length_mm"] == 160 and new["spec"]["head_coupling"]["socket_clearance_mm"] == 0.25
    reg = _check_regression(_results(api, resumed), threshold, "pass")
    state["s7_version"] = resumed["design_version"]
    _note(
        request,
        f"interrupted after {sorted(finished_before)}; resumed {resumed_id[:8]} reused {sorted(reused)}, "
        f"v{resumed['design_version']}, regression {reg['measured_value']:.2f} %",
    )


# -------------------------------------------------------------------------------------------- 8
def test_s8_audit_verify(api: Api, request: pytest.FixtureRequest) -> None:
    v = api.get("/api/v1/audit/verify")
    assert v["ok"] is True and v["first_bad_seq"] is None, v
    _note(request, f"{v['checked']} events")


# -------------------------------------------------------------------------------------------- 9
def test_s9_graph_rebuild_matches_postgres(api: Api, state: dict[str, Any], request: pytest.FixtureRequest) -> None:
    did = state["design_id"]
    newest = max(v["version"] for v in api.get(f"/api/v1/designs/{did}/versions?limit=200"))
    row = api.get(f"/api/v1/designs/{did}/versions/{newest}")

    built = api.post(f"/api/v1/graph/rebuild?design_id={did}&version={newest}")
    assert built["nodes"] > 0 and built["relationships"] > 0

    features = api.get(f"/api/v1/graph/designs/{did}/versions/{newest}/features")
    sub = api.get(f"/api/v1/graph/designs/{did}/versions/{newest}")
    prefix = f"Feature:{did}:{newest}:"
    mates = [e for e in sub["edges"] if e["type"] == "MATES_WITH" and e["source"].startswith(prefix)]
    design_node = next(n for n in sub["nodes"] if n["id"] == f"Design:{did}:{newest}")["properties"]

    assert len(features) == len(row["features"]), (len(features), len(row["features"]))
    assert len(mates) == len(row["mates"]), (len(mates), len(row["mates"]))
    assert design_node["spec_sha256"] == row["spec_sha256"]
    assert design_node["min_wall_thickness_mm"] == row["metrics"]["handle"]["min_wall_thickness_mm"]
    _note(request, f"v{newest}: {len(features)} features, {len(mates)} mates, {built['nodes']} nodes")
