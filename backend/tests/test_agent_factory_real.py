"""The agent factory with the real models (qwen3:8b drafts and judges, qwen3:4b runs the auto-test)
and real embeddings. Slow. Run with:

    docker compose exec backend pytest -q -m real_llm

Only structure is asserted, never wording."""
from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.orm import Session

from app import seed
from app.audit.actor import Actor
from app.llm import LLMClient
from app.models.enums import AgentStatus
from app.schemas.agent_factory import GapSpec
from app.services import agent_factory_service as factory
from app.services import agent_service

pytestmark = [pytest.mark.real_llm, pytest.mark.real_embed]

ME = Actor.user("real-test")


def run(session: Session, gap: dict[str, Any]) -> Any:
    seed.run_seed(session)
    req, created = factory.create_request(session, ME, gap=GapSpec(**gap), llm=LLMClient())
    assert created
    return req


def test_a_duplicate_gap_is_detected_and_creates_nothing(session: Session) -> None:
    seed.run_seed(session)
    before = len(agent_service.list_agents(session))
    req = run(session, {
        "capability": "Adjust the handle wall thickness and grip diameter",
        "required_inputs": ["wall_thickness_mm", "grip_diameter_mm"],
        "required_outputs": ["handle_geometry"],
        "tools_needed": ["build_handle"],
        "reason": "The handle walls are too thin and the grip too narrow.",
    })  # fmt: skip
    assert req.status == "duplicate_found", req.duplicate_check
    assert req.duplicate_check["agent_name"] == "ergonomics_handle_agent"
    assert req.agent_id is None and len(agent_service.list_agents(session)) == before


def test_a_new_gap_gives_an_agent_that_passes_its_own_test(session: Session) -> None:
    req = run(session, {
        "capability": "Add a replaceable travel cap with ventilation slots for the brush head",
        "required_inputs": ["brush_head_geometry"],
        "required_outputs": ["travel_cap_geometry"],
        "tools_needed": ["build_travel_cap"],
        "reason": "No agent designs a travel cap for the brush head.",
    })  # fmt: skip
    assert req.status == "awaiting_signoff", (req.status, req.error, req.decision)
    agent = agent_service.get_agent(session, req.agent_id)
    ver = agent_service.get_version(session, agent, req.agent_version)
    assert ver.status == AgentStatus.testing and ver.test_result["passed"] is True
    assert {o["name"] for o in ver.manifest["outputs"]} >= {"travel_cap_geometry"}
    assert ver.provenance["origin"] == "agent-factory" and ver.provenance["test"]["passed"] is True
    details = ver.test_result["details"]
    assert details["case"]["inputs"] and all(c["ok"] for c in details["checks"])
