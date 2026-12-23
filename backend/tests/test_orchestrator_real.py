"""The orchestrator end to end on the LIVE stack, with the real models and the real cad-mcp.

cad-mcp registers exports with the dev backend (its BACKEND_URL), so an in-process run against the
test database cannot work: these tests drive the running backend over HTTP (from inside its
container: http://localhost:8000) and poll until the run ends. They leave their runs, versions and
artifacts in the dev database. Slow (one to three minutes each); selected with -m real_llm.
"""
from __future__ import annotations

import os
import time
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.real_llm

BASE = os.environ.get("LIVE_BACKEND_URL", "http://localhost:8000") + "/api/v1"
TERMINAL = {"succeeded", "succeeded_with_flags", "failed_validation", "blocked", "failed"}
DEADLINE_S = 900
# A fixed base: demo1 v4 (150 mm handle, 1.9 mm wall), its latest version when the orchestrator was
# introduced. Each run adds a version to demo1, so "the latest" would inherit the previous run's
# change (after the 0.8 mm test, a failing wall) and make these tests depend on their order.
BASE_DESIGN, BASE_VERSION = "demo1", 4


def _design(name: str = BASE_DESIGN, version: int = BASE_VERSION) -> tuple[str, int, dict[str, Any]]:
    designs = httpx.get(f"{BASE}/designs", params={"limit": 200}, timeout=10).json()
    design = next((d for d in designs if d["name"] == name), None)
    if design is None:
        pytest.skip(f"the dev database has no design named {name!r}")
    r = httpx.get(f"{BASE}/designs/{design['id']}/versions/{version}", timeout=10)
    if r.status_code == 404:
        pytest.skip(f"design {name!r} has no version {version}")
    return design["id"], version, r.json()["spec"]


def _run(prompt: str, design_id: str, version: int) -> dict[str, Any]:
    r = httpx.post(f"{BASE}/orchestrator/runs", json={"prompt": prompt, "design_id": design_id,
                                                      "design_version": version}, timeout=30)  # fmt: skip
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    started = time.monotonic()
    while time.monotonic() - started < DEADLINE_S:
        out = httpx.get(f"{BASE}/orchestrator/runs/{run_id}", timeout=10).json()
        if out["status"] in TERMINAL:
            return out
        time.sleep(3)
    raise AssertionError(f"run {run_id} did not end within {DEADLINE_S} s")


def _new_version(out: dict[str, Any]) -> dict[str, Any]:
    return httpx.get(f"{BASE}/designs/{out['design_id']}/versions/{out['design_version']}", timeout=10).json()


def _tool_steps(out: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in out["steps"] if s["kind"] == "tool"]


def test_make_the_handle_10_mm_longer() -> None:
    design_id, version, spec = _design()
    out = _run("Make the handle 10 mm longer", design_id, version)
    assert out["status"] in ("succeeded", "succeeded_with_flags"), (out["status"], out["error"])
    target = spec["handle"]["length_mm"] + 10
    # Echo-drift check: the only change, in the run and in every tool step, is the handle length.
    assert [c["path"] for c in out["spec_changes"]] == ["handle.length_mm"], out["spec_changes"]
    assert out["spec_changes"][0]["to"] == pytest.approx(target)
    for step in _tool_steps(out):
        assert {c["path"] for c in step["spec_changes"]} <= {"handle.length_mm"}, (step["step_id"], step["spec_changes"])
    new = _new_version(out)
    assert new["version"] > version and new["parent_version"] == version and new["run_id"] == out["run_id"]
    assert new["spec"]["handle"]["length_mm"] == pytest.approx(target)
    assert {a["kind"] for a in out["artifacts"]} == {"step", "iges"}
    for a in out["artifacts"]:
        assert httpx.get(f"{BASE}/artifacts/{a['id']}/download", timeout=30).status_code == 200
    assert out["outcome"]["validation"]["rule_count"] == 20
    graph = httpx.get(f"{BASE}/graph/designs/{out['design_id']}/versions/{out['design_version']}", timeout=30)
    assert graph.status_code == 200, graph.text


def test_a_0_8_mm_wall_fails_validation_and_keeps_the_version() -> None:
    design_id, version, _ = _design()
    out = _run("Set the handle wall thickness to 0.8 mm", design_id, version)
    assert out["status"] == "failed_validation", (out["status"], out["error"])
    assert "dfm.min_wall_thickness: measured 0.80 mm < minimum 1.00 mm" in out["error"].split("; ")
    assert [c["path"] for c in out["spec_changes"]] == ["handle.wall_thickness_mm"], out["spec_changes"]
    new = _new_version(out)
    assert new["spec"]["handle"]["wall_thickness_mm"] == pytest.approx(0.8)
    assert {a["kind"] for a in out["artifacts"]} == {"step", "iges"}
