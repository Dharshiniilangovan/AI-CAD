"""The planner with the real qwen3:8b and real embeddings. Slow. Run with:

    docker compose exec backend pytest -q -m real_llm

Only structure is asserted: which agents, the dependencies, the gap fields. Never the wording."""
from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.orm import Session

from app import seed
from app.audit.actor import Actor
from app.llm import LLMClient
from app.models.plan import Plan
from app.services import planner_service

pytestmark = [pytest.mark.real_llm, pytest.mark.real_embed]

HANDLE, HEAD, CAVITY, SEAL, DFM, VALIDATION = (a.name for a in seed.AGENTS)
RESIZE = "Make the handle 28 mm in grip diameter and 160 mm long."
FULL = (
    "Design a complete new electric toothbrush: ergonomic handle, replaceable brush head coupling, a 16 mm "
    "by 90 mm motor and battery cavity, IPX7 sealing, then check manufacturability and validate the whole design."
)
UVC = "Add a UV-C sterilization chamber to the brush head holder and size its reflector."


WALL = "Increase the wall thickness of the handle."


def make_plan(session: Session, prompt: str, **kw: Any) -> Plan:
    seed.run_seed(session)
    return planner_service.create_plan(session, prompt, Actor.user("real-test"), llm=LLMClient(), **kw)


def steps_by_agent(plan: Plan) -> dict[str, dict[str, Any]]:
    return {s["agent_name"]: s for s in plan.plan["steps"]}


def test_resize_needs_few_agents(session: Session) -> None:
    plan = make_plan(session, RESIZE)
    steps = steps_by_agent(plan)
    assert plan.status == "ready" and len(steps) <= 3 and HANDLE in steps
    skipped = {s["agent_name"]: s["reason"] for s in plan.plan["skipped_agents"]}
    assert skipped.get(HEAD) and skipped.get(SEAL)


def test_full_design_needs_almost_all(session: Session) -> None:
    plan = make_plan(session, FULL)
    steps = steps_by_agent(plan)
    assert plan.status == "ready" and len(steps) >= 5 and VALIDATION in steps
    # Validation comes after every step that builds geometry.
    builders = {s["step_id"] for name, s in steps.items() if name in (HANDLE, HEAD, CAVITY, SEAL)}
    assert len(builders) >= 3 and builders <= set(steps[VALIDATION]["depends_on"])


def test_unknown_capability_is_a_confirmed_gap(session: Session) -> None:
    plan = make_plan(session, UVC)
    confirmed = [g for g in plan.plan["gaps"] if g["verdict"] == "confirmed"]
    assert plan.status == "needs_agents" and confirmed
    for g in confirmed:
        for field in ("capability", "required_inputs", "required_outputs", "tools_needed", "reason"):
            assert g[field], field
        assert g["closest_existing"]["agent_name"] and 0 < g["closest_existing"]["similarity"] < 0.73
    # The chamber itself is the gap, not work for the agent that designs the brush-head coupling.
    assert any("chamber" in g["capability"].lower() or "steriliz" in g["capability"].lower() for g in confirmed)
    assert not [r for r in plan.plan["requirements"] if r["covered_by"] and "chamber" in r["need"].lower()]


@pytest.mark.parametrize("with_design", [False, True], ids=["no-design", "existing-design"])
def test_wall_thickness_goes_to_the_agent_that_builds_the_handle(
    session: Session, fake_storage: Any, with_design: bool
) -> None:
    """The handle agent's manifest declares wall_thickness_mm; the DFM agent only reports findings,
    so it may check the change but must not be the only step."""
    kw: dict[str, Any] = {}
    if with_design:
        from tests.test_planner_db import ingest
        from tests.graph_helpers import variant

        ver = ingest(session, fake_storage, variant(wall=0.8), name="thin-wall")
        kw = {"design_id": ver.design_id, "version": ver.version}
    plan = make_plan(session, WALL, **kw)
    steps = steps_by_agent(plan)
    assert HANDLE in steps, plan.plan["requirements"]
    if with_design:
        assert plan.plan["design_context"]["summary"]
