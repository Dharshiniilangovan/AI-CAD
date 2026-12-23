"""The agent factory against Postgres, with scripted model replies (the real LLM client over a fake
Ollama transport) and the deterministic bag-of-words embeddings: a gap worded like a seeded manifest
is a near copy of it, a gap made of words no manifest has scores close to 0."""
from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app import seed
from app.audit import events as ev
from app.audit.actor import Actor
from app.models.agent import Agent, AgentVersion
from app.models.agent_factory import AgentFactoryRequest
from app.models.base import utcnow
from app.models.enums import AgentStatus, RunStatus
from app.models.plan import Plan
from app.rules import LoadedRules, Rules
from app.schemas.agent_factory import FactoryDraft, FactoryRequestIn, GapSpec
from app.schemas.agents import IOField
from app.services import (
    agent_factory_service as factory,
    agent_service,
    audit_service,
    markdown_service,
    run_service,
)
from app.services.errors import BadGateway, Conflict, Invalid, NotFound, Unavailable
from tests.conftest import make_llm, ollama_reply
from tests.test_validation_unit import RULE_VALUES

ME = Actor.user("operator")
REQS = "/api/v1/agent-factory/requests"
HANDLE = "ergonomics_handle_agent"

WINGS = {
    "capability": "Grow feathered wings",
    "required_inputs": ["wingspan_mm"],
    "required_outputs": ["wing_parameters"],
    "tools_needed": ["flapper"],
    "reason": "nobody makes wings",
}
GOOD_OUTPUT = {"wing_parameters": {"span_mm": 900, "rib_count": 12}, "feather_count": 120}


def draft(**changes: Any) -> dict[str, Any]:
    """A draft that passes every check for WINGS."""
    base: dict[str, Any] = {
        "reasoning": "wing parameters can be specified as numbers",
        "requires_new_tool": False,
        "missing_tools": [{"name": "build_wing", "why": "turn the parameters into geometry"}],
        "name": "feathered_wing_agent",
        "description": "Sizes feathered wings.",
        "manifest": {
            "summary": "Sizes feathered wings: span, ribs and feather count.",
            "inputs": [{"name": "wingspan_mm", "type": "number", "description": "span"}],
            "outputs": [
                {"name": "wing_parameters", "type": "object", "description": "span and ribs"},
                {"name": "feather_count", "type": "integer", "description": "feathers"},
            ],
            "tools": [],
            "skills": ["parametric_cad_basics"],
            "tags": ["wings"],
        },
        "bindings": [{"kind": "skill", "name": "parametric_cad_basics", "version": 1}],
        "instructions_markdown": "# feathered_wing_agent\nSize the wings.\nReply with JSON.",
        "test_case": {"inputs": {"wingspan_mm": 900}},
    }
    return base | changes


def manifest(**changes: Any) -> dict[str, Any]:
    return draft()["manifest"] | changes


def reply(obj: Any) -> dict[str, Any]:
    return ollama_reply(json.dumps(obj))


def gap(**changes: Any) -> GapSpec:
    return GapSpec(**(WINGS | changes))


def create(session: Session, *replies: Any, **kw: Any) -> tuple[AgentFactoryRequest, Any]:
    client, fake = make_llm(*replies)
    kw.setdefault("gap", gap())
    req, _ = factory.create_request(session, ME, llm=client, **kw)
    return req, fake


def events(session: Session, run_id: uuid.UUID | None = None, prefix: str = "factory.") -> list[str]:
    return [
        e.event_type
        for e in audit_service.list_events(session, run_id=run_id, limit=1000)
        if e.event_type.startswith(prefix)
    ]


def agent_count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Agent))


def version_of(session: Session, req: AgentFactoryRequest) -> AgentVersion:
    agent = agent_service.get_agent(session, req.agent_id)
    return agent_service.get_version(session, agent, req.agent_version)


def policy(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    loaded = LoadedRules(Rules.model_validate({**RULE_VALUES, **changes}), "f" * 64, "test")
    monkeypatch.setattr(factory, "current_rules", lambda: loaded)


def similarity(monkeypatch: pytest.MonkeyPatch, value: float) -> None:
    """Every agent scores `value` against the gap."""
    monkeypatch.setattr(factory, "_cosine", lambda a, b: value)


def plan_with_gaps(session: Session, *gaps: dict[str, Any]) -> Plan:
    run = run_service.create_run(session, "plan", actor=ME)
    plan = Plan(
        prompt="p", status="needs_agents", prompt_doc_version=1, model="m", attempts=1, latency_ms=1,
        run_id=run.id, created_by="t", created_at=utcnow(),
        plan={"gaps": [g | {"gap_id": f"g{i}"} for i, g in enumerate(gaps, start=1)]},
    )  # fmt: skip
    session.add(plan)
    session.flush()
    return plan


def planner_gap(verdict: str = "confirmed", **changes: Any) -> dict[str, Any]:
    return WINGS | changes | {"verdict": verdict, "closest_existing": {"agent_name": HANDLE, "similarity": 0.61}}


@pytest.fixture
def seeded(session: Session) -> Session:
    seed.run_seed(session)
    return session


@pytest.fixture
def use_llm(monkeypatch: pytest.MonkeyPatch) -> Any:
    def use(*replies: Any) -> Any:
        client, fake = make_llm(*replies)
        monkeypatch.setattr(factory, "get_llm_client", lambda: client)
        return fake

    return use


# ----------------------------------------------------------- the whole create path


def test_new_gap_is_drafted_tested_and_waits_for_signoff(seeded: Session) -> None:
    before = agent_count(seeded)
    req, fake = create(seeded, reply(draft()), reply(GOOD_OUTPUT))
    assert req.status == "awaiting_signoff" and agent_count(seeded) == before + 1
    assert len(fake.requests) == 2  # no judge: the gap shares no words with any agent
    draft_call, test_call = fake.requests
    assert draft_call["model"] == "qwen3:8b" and draft_call["think"] is False
    assert test_call["model"] == "qwen3:4b" and test_call["think"] is False
    # The auto-test runs the agent's own instructions, held to a schema of its declared outputs.
    assert test_call["messages"][0]["content"] == draft()["instructions_markdown"]
    assert test_call["format"]["required"] == ["wing_parameters", "feather_count"]
    assert test_call["format"]["properties"]["feather_count"]["type"] == "integer"

    ver = version_of(seeded, req)
    agent = agent_service.get_agent(seeded, req.agent_id)
    assert agent.name == "feathered_wing_agent" and ver.status == AgentStatus.testing
    assert [o["name"] for o in ver.manifest["outputs"]] == ["wing_parameters", "feather_count"]
    assert ver.bindings == [{"kind": "skill", "name": "parametric_cad_basics", "version": 1}]
    assert ver.has_embedding
    doc = markdown_service.get_doc_by_name(seeded, agent_service.prompt_doc_name(agent.name))
    assert markdown_service.get_version(seeded, doc, ver.prompt_version).content == draft()["instructions_markdown"]

    result = ver.test_result
    assert result["passed"] is True and result["notes"].startswith("agent factory auto-test: 6/6")
    d = result["details"]
    assert d["case"] == {"request": WINGS["capability"], "reason": WINGS["reason"], "inputs": {"wingspan_mm": 900}}
    assert json.loads(d["raw_output"]) == GOOD_OUTPUT and d["attempts"] == 1 and d["model"] == "qwen3:4b"
    assert {(c["field"], c["check"]) for c in d["checks"]} == {
        (f, c) for f in ("wing_parameters", "feather_count") for c in ("present", "type", "not_empty")
    }

    p = ver.provenance
    assert (p["origin"], p["created_by"], p["requested_by"]) == ("agent-factory", "agent-factory", "operator")
    assert p["gap_reason"] == WINGS["reason"] and p["gap_spec"] == WINGS and p["plan_id"] is None
    assert p["factory_prompt_doc"] == {"name": factory.FACTORY_PROMPT_DOC, "version": 1}
    assert p["model"] == "qwen3:8b" and p["missing_tools"][0]["name"] == "build_wing"
    assert p["duplicate_check"]["verdict"] == "new" and p["duplicate_check"]["band"] == "new"
    assert p["test"]["passed"] is True and p["test"]["checks_passed"] == "6/6"
    assert p["created_at"] and p["factory_request_id"] == str(req.id) and req.provenance == p

    assert events(seeded, req.run_id) == [
        ev.FACTORY_REQUEST_CREATED, ev.FACTORY_DUPLICATE_CHECKED, ev.FACTORY_DRAFT_GENERATED,
        ev.FACTORY_TEST_COMPLETED, ev.FACTORY_SIGNOFF_REQUESTED,
    ]  # fmt: skip
    registry = events(seeded, req.run_id, prefix="agent.")
    assert registry == [
        ev.AGENT_CREATED, ev.AGENT_VERSION_CREATED, ev.AGENT_VERSION_TRANSITION,
        ev.AGENT_VERSION_TEST_RESULT, ev.AGENT_VERSION_PROVENANCE_ADDED,
    ]  # fmt: skip
    assert events(seeded, req.run_id, prefix="llm.") == [ev.LLM_CALL, ev.LLM_CALL]
    created = audit_service.list_events(seeded, run_id=req.run_id, event_type=ev.FACTORY_REQUEST_CREATED)[0]
    nested = [e for e in audit_service.list_events(seeded, run_id=req.run_id, limit=1000) if e.parent_event_id == created.id]
    assert {e.event_type for e in nested} >= {ev.FACTORY_DUPLICATE_CHECKED, ev.LLM_CALL, ev.FACTORY_SIGNOFF_REQUESTED}
    assert run_service.get_run(seeded, req.run_id).status == RunStatus.running
    assert audit_service.verify_chain(seeded)["ok"]


# --------------------------------------------------------------- duplicate check


def test_duplicate_above_the_threshold_creates_nothing(seeded: Session) -> None:
    handle = next(a for a in seed.AGENTS if a.name == HANDLE).manifest
    copy = gap(
        capability=handle.summary,
        required_inputs=[f.name for f in handle.inputs],
        required_outputs=[f.name for f in handle.outputs],
        tools_needed=handle.tools + handle.skills + handle.tags,
    )
    before = agent_count(seeded)
    req, fake = create(seeded, gap=copy)
    dup = req.duplicate_check
    assert req.status == "duplicate_found" and fake.requests == []  # no model was asked
    assert (dup["verdict"], dup["method"], dup["agent_name"]) == ("duplicate", "embedding", HANDLE)
    assert dup["similarity"] >= 0.80 and dup["top"][0]["agent_name"] == HANDLE
    assert req.agent_id is None and agent_count(seeded) == before
    assert events(seeded, req.run_id) == [ev.FACTORY_REQUEST_CREATED, ev.FACTORY_DUPLICATE_CHECKED]
    assert run_service.get_run(seeded, req.run_id).status == RunStatus.succeeded
    assert f"Use the existing agent '{HANDLE}'" in factory.describe(seeded, req)


def test_the_judge_decides_in_the_band(seeded: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    similarity(monkeypatch, 0.7)
    # Equal scores: the band is the first three names.
    band = sorted(a.name for a in seed.AGENTS)[:3]
    req, fake = create(
        seeded,
        reply({"reasoning": "r", "duplicate": True, "agent_name": "ghost_agent"}),
        reply({"reasoning": "it outputs the handle", "duplicate": True, "agent_name": HANDLE}),
    )
    assert req.status == "duplicate_found" and req.agent_id is None
    dup = req.duplicate_check
    assert (dup["method"], dup["agent_name"], dup["similarity"]) == ("judge", HANDLE, 0.7)
    assert dup["judge"]["candidates"] == band and dup["judge"]["reasoning"] == "it outputs the handle"
    assert dup["judge"]["prompt_doc"] == {"name": factory.JUDGE_PROMPT_DOC, "version": 1}
    # The judge saw the three candidates' manifests, and was corrected when it named another agent.
    shown = fake.requests[0]["messages"][1]["content"]
    assert all(name in shown for name in band) and "wingspan_mm" in shown
    assert "agent_name must be one of" in fake.requests[1]["messages"][-1]["content"]
    checked = audit_service.list_events(seeded, run_id=req.run_id, event_type=ev.FACTORY_DUPLICATE_CHECKED)[0]
    assert checked.reasoning == "it outputs the handle"


def test_the_judge_can_clear_a_gap(seeded: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    similarity(monkeypatch, 0.65)
    req, fake = create(
        seeded,
        reply({"reasoning": "no agent outputs wings", "duplicate": False, "agent_name": None}),
        reply(draft()),
        reply(GOOD_OUTPUT),
    )
    assert req.status == "awaiting_signoff" and len(fake.requests) == 3
    assert req.duplicate_check["verdict"] == "new" and req.duplicate_check["method"] == "judge"


@pytest.mark.parametrize("score, band", [(0.80, "duplicate"), (0.7999, "judge"), (0.60, "judge"), (0.5999, "new")])
def test_band_edges_are_inclusive_at_the_bottom(
    seeded: Session, monkeypatch: pytest.MonkeyPatch, score: float, band: str
) -> None:
    similarity(monkeypatch, score)
    judge = reply({"reasoning": "r", "duplicate": False, "agent_name": None})
    replies = {"duplicate": [], "judge": [judge, reply(draft()), reply(GOOD_OUTPUT)], "new": [reply(draft()), reply(GOOD_OUTPUT)]}
    req, _ = create(seeded, *replies[band])
    assert req.duplicate_check["band"] == band


def test_draft_and_testing_agents_count_as_existing(seeded: Session) -> None:
    """A second identical raw gap finds the agent the first one created, though it is not published."""
    first, _ = create(seeded, reply(draft()), reply(GOOD_OUTPUT))
    m = draft()["manifest"]
    worded_like_it = gap(
        capability=m["summary"],
        required_inputs=[f["name"] for f in m["inputs"]],
        required_outputs=[f["name"] for f in m["outputs"]],
        tools_needed=m["skills"] + m["tags"],
    )
    second, fake = create(seeded, gap=worded_like_it)
    assert second.status == "duplicate_found" and fake.requests == []
    assert second.duplicate_check["agent_name"] == "feathered_wing_agent"
    assert second.duplicate_check["top"][0]["status"] == "testing"


# ------------------------------------------------------------------ draft checks


def check(d: dict[str, Any], g: GapSpec | None = None, session: Session | None = None) -> list[str]:
    assert session is not None
    return factory.check_draft(FactoryDraft.model_validate(d), g or gap(), factory.registry_view(session))


def test_a_good_draft_passes(seeded: Session) -> None:
    assert check(draft(), session=seeded) == []


def test_bindings_must_exist_and_be_published(seeded: Session) -> None:
    from tests.conftest import make_published_item
    from app.models.enums import ItemKind
    from app.services import registry_service

    item = registry_service.create_item(seeded, ItemKind.skill, "unpublished_skill")
    registry_service.add_version(seeded, item, {"instructions_md": "# x"})
    problems = check(
        draft(
            manifest=manifest(tools=["laser_cutter", "build_handle"], skills=["parametric_cad_basics", "unpublished_skill"]),
            bindings=[
                {"kind": "skill", "name": "parametric_cad_basics", "version": 1},
                {"kind": "skill", "name": "unpublished_skill", "version": 1},
                {"kind": "tool", "name": "laser", "version": 1},
                {"kind": "mcp_server", "name": "cad_mcp", "version": 9},
            ],
        ),
        session=seeded,
    )
    text_ = "\n".join(problems)
    assert "manifest.tools must be empty: agents made by the factory use no tools; move ['laser_cutter', 'build_handle'] to missing_tools" in text_
    assert "skill 'unpublished_skill' v1 is not a published registry item" in text_
    assert "tool 'laser' v1 is not a published registry item" in text_
    assert "mcp_server 'cad_mcp' v9 is not a published registry item" in text_
    assert "manifest.skills: 'unpublished_skill' is not a bound published skill" in text_
    make_published_item(seeded, ItemKind.tool, "laser")
    assert check(draft(), session=seeded) == []  # skills only: fine


def test_factory_agents_are_never_bound_to_tools(seeded: Session) -> None:
    """D5: parameter specifications only. Even a published MCP server or tool, properly declared, is
    refused; the tools the model wants go to missing_tools (follow-ups), never to manifest.tools."""
    from tests.conftest import make_published_item
    from app.models.enums import ItemKind

    make_published_item(seeded, ItemKind.tool, "laser")
    server = check(draft(manifest=manifest(tools=["build_handle"]),
                         bindings=draft()["bindings"] + [{"kind": "mcp_server", "name": "cad_mcp", "version": 1}]),
                   session=seeded)  # fmt: skip
    assert server == [
        "bindings: remove mcp_server 'cad_mcp': agents made by the factory deliver parameter specifications "
        "only and are never bound to an MCP server or a tool; name a tool the agent would need in missing_tools",
        "manifest.tools must be empty: agents made by the factory use no tools; move ['build_handle'] to "
        "missing_tools, each with why it is needed",
    ]
    tool = check(draft(bindings=draft()["bindings"] + [{"kind": "tool", "name": "laser", "version": 1}]), session=seeded)
    assert tool == [
        "bindings: remove tool 'laser': agents made by the factory deliver parameter specifications only and "
        "are never bound to an MCP server or a tool; name a tool the agent would need in missing_tools"
    ]
    unbound = check(draft(manifest=manifest(tools=["build_travel_cap"])), session=seeded)
    assert unbound == [
        "manifest.tools must be empty: agents made by the factory use no tools; move ['build_travel_cap'] to "
        "missing_tools, each with why it is needed"
    ]
    # The wanted tool as a follow-up is right.
    assert check(draft(missing_tools=[{"name": "build_travel_cap", "why": "geometry"}]), session=seeded) == []


def test_the_draft_schema_tells_the_model_there_are_no_tools() -> None:
    schema = FactoryDraft.model_json_schema()
    tools = schema["$defs"]["DraftManifest"]["properties"]["tools"]
    assert "Always an empty list" in tools["description"] and "missing_tools" in tools["description"]
    assert "never bound to an MCP server" in schema["$defs"]["DraftBinding"]["properties"]["kind"]["description"]


def test_a_tool_bound_draft_goes_back_to_the_model_and_the_spec_draft_is_created(seeded: Session) -> None:
    bound = draft(manifest=manifest(tools=["build_handle"]),
                  bindings=draft()["bindings"] + [{"kind": "mcp_server", "name": "cad_mcp", "version": 1}])  # fmt: skip
    req, fake = create(seeded, reply(bound), reply(draft(missing_tools=[{"name": "build_wing", "why": "geometry"}])), reply(GOOD_OUTPUT))
    assert req.status == "awaiting_signoff" and len(fake.requests) == 3
    feedback = fake.requests[1]["messages"][-1]["content"]
    assert "remove mcp_server 'cad_mcp'" in feedback and "manifest.tools must be empty" in feedback
    ver = agent_service.get_version(seeded, agent_service.get_agent(seeded, req.agent_id), req.agent_version)
    assert ver.manifest["tools"] == [] and [b["kind"] for b in ver.bindings] == ["skill"]
    assert ver.provenance["missing_tools"] == [{"name": "build_wing", "why": "geometry"}]


@pytest.mark.parametrize(
    "name, message",
    [
        (HANDLE, "already taken by an existing agent"),
        ("head_coupling_v2_agent", "looks like a new edition of something (v2)"),
        ("new_wing_agent", "looks like a new edition of something (new)"),
        ("wing_2_agent", "looks like a new edition of something (2)"),
        ("uvc_head_coupling_agent", "looks like a variant of the existing agent 'head_coupling_agent'"),
        ("handle_agent", "looks like a variant of the existing agent 'ergonomics_handle_agent'"),
        ("WingAgent", "must be snake_case"),
        ("wings", "must be snake_case"),
        ("wing__agent", "must be snake_case"),
    ],
)
def test_names_that_collide_or_look_like_a_new_edition(seeded: Session, name: str, message: str) -> None:
    assert any(message in p for p in check(draft(name=name), session=seeded)), check(draft(name=name), session=seeded)


def test_the_draft_must_meet_the_gap_and_be_testable(seeded: Session) -> None:
    problems = check(
        draft(
            manifest=manifest(
                inputs=[{"name": "span", "type": "number", "description": "d"}, {"name": "span", "type": "number", "description": "d"}],
                outputs=[{"name": "WingParams", "type": "object", "description": "d"}],
            ),
            test_case={"inputs": {"span": "", "extra": 1}},
        ),
        session=seeded,
    )
    text_ = "\n".join(problems)
    assert "manifest.outputs must include the gap's required output 'wing_parameters'" in text_
    assert "manifest.inputs must include the gap's required input 'wingspan_mm'" in text_
    assert "manifest.inputs: 'span' appears more than once" in text_
    assert "manifest.outputs: 'WingParams' must be snake_case" in text_
    assert "test_case.inputs has ['extra'], which are not declared inputs" in text_
    assert "test_case.inputs['span'] is empty" in text_
    empty = check(draft(manifest=manifest(inputs=[], outputs=[]), test_case={"inputs": {}}), session=seeded)
    assert "manifest.inputs is empty" in empty and "manifest.outputs is empty" in empty
    missing_case = check(draft(test_case={"inputs": {}}), session=seeded)
    assert "test_case.inputs is missing ['wingspan_mm']" in missing_case


def test_an_existing_manifest_cannot_be_copied(seeded: Session) -> None:
    existing = agent_service.create_agent(seeded, "wing_sizing_agent")
    agent_service.create_version(seeded, existing, "# p\nline", factory.to_manifest(FactoryDraft.model_validate(draft())), [])
    assert check(draft(), session=seeded) == ["the manifest is identical to an existing agent's manifest"]
    assert check(draft(manifest=manifest(tags=["wings", "feathers"])), session=seeded) == []


def test_needs_tool_draft_rules(seeded: Session) -> None:
    assert check(draft(requires_new_tool=True, missing_tools=[]), session=seeded) == [
        "requires_new_tool is true, so missing_tools must name the tools"
    ]
    exists = check(draft(missing_tools=[{"name": "build_handle", "why": "w"}]), session=seeded)
    assert exists == [
        "missing_tools: 'build_handle' exists in the registry, so it is not missing; leave it out (agents made "
        "by the factory use no tools)"
    ]
    # Nothing is created for a needs_tool draft, so its other fields are not checked.
    assert check(draft(requires_new_tool=True, name="x"), session=seeded) == []


def test_draft_errors_go_back_to_the_model_and_a_corrected_draft_is_used(seeded: Session) -> None:
    bad = draft(name="head_coupling_v2_agent", manifest=manifest(tools=["laser_cutter"]))
    req, fake = create(seeded, reply(bad), reply(draft()), reply(GOOD_OUTPUT))
    assert req.status == "awaiting_signoff" and len(fake.requests) == 3
    feedback = fake.requests[1]["messages"][-1]["content"]
    assert "manifest.tools must be empty" in feedback and "new edition" in feedback and "variant" in feedback
    call = audit_service.list_events(seeded, run_id=req.run_id, event_type=ev.LLM_CALL)[0]
    assert call.event_metadata["attempts"] == 2 and call.event_metadata["attempt_log"][0]["ok"] is False


def test_draft_retries_exhausted_fails_and_creates_nothing(seeded: Session) -> None:
    before = agent_count(seeded)
    client, fake = make_llm(*[reply(draft(manifest=manifest(tools=["laser_cutter"])))] * 3)
    with pytest.raises(BadGateway, match="no valid agent draft"):
        factory.create_request(seeded, ME, gap=gap(), llm=client)
    req = seeded.scalars(select(AgentFactoryRequest)).one()
    assert req.status == "failed" and "draft" in req.error and req.agent_id is None
    assert agent_count(seeded) == before and len(fake.requests) == 3
    assert events(seeded, req.run_id)[-1] == ev.FACTORY_REQUEST_FAILED
    assert run_service.get_run(seeded, req.run_id).status == RunStatus.failed


def test_needs_tool_creates_no_agent(seeded: Session) -> None:
    before = agent_count(seeded)
    req, _ = create(seeded, reply(draft(requires_new_tool=True, missing_tools=[{"name": "fea_solver", "why": "fatigue"}])))
    assert req.status == "needs_tool" and req.agent_id is None and agent_count(seeded) == before
    assert req.decision["missing_tools"] == [{"name": "fea_solver", "why": "fatigue"}]
    assert "fea_solver" in factory.describe(seeded, req)
    (event,) = audit_service.list_events(seeded, run_id=req.run_id, event_type=ev.FACTORY_REQUEST_NEEDS_TOOL)
    assert event.status.value == "blocked" and event.reasoning == draft()["reasoning"]
    assert run_service.get_run(seeded, req.run_id).status == RunStatus.blocked


# ---------------------------------------------------------------------- auto-test


OUTPUTS = [IOField(name="size", type="number"), IOField(name="count", type="integer"),
           IOField(name="label", type="string"), IOField(name="ok", type="boolean"),
           IOField(name="spec", type="object"), IOField(name="items", type="list")]  # fmt: skip
GOOD = {"size": 1.5, "count": 3, "label": "a", "ok": False, "spec": {"a": 0}, "items": [1]}


def failed_checks(data: dict[str, Any]) -> list[str]:
    return [c["detail"] for c in factory.check_output(OUTPUTS, data) if not c["ok"]]


def test_output_checks() -> None:
    assert failed_checks(GOOD) == [] and failed_checks(GOOD | {"count": 3.0, "size": 0}) == []
    assert failed_checks({k: v for k, v in GOOD.items() if k != "spec"}) == ["output 'spec' is missing"]
    assert failed_checks(GOOD | {"size": "1.5"}) == ["output 'size' must be number, got str"]
    assert failed_checks(GOOD | {"size": True}) == ["output 'size' must be number, got bool"]
    assert failed_checks(GOOD | {"count": 2.5}) == ["output 'count' must be integer, got float"]
    assert failed_checks(GOOD | {"spec": [1]}) == ["output 'spec' must be object, got list"]
    for empty in ("", "  ", None):
        assert "output 'label' is empty" in failed_checks(GOOD | {"label": empty})
    assert failed_checks(GOOD | {"spec": {}}) == ["output 'spec' is empty"]
    assert failed_checks(GOOD | {"spec": {"a": None}}) == ["output 'spec' is empty"]
    assert failed_checks(GOOD | {"items": []}) == ["output 'items' is empty"]


BAD_OUTPUTS = {
    "missing field": {"wing_parameters": {"span_mm": 900}},
    "wrong type": {"wing_parameters": "big", "feather_count": 120},
    "empty output": {"wing_parameters": {}, "feather_count": 120},
}


@pytest.mark.parametrize("bad", BAD_OUTPUTS.values(), ids=BAD_OUTPUTS.keys())
def test_a_failed_auto_test_blocks_publishing(client: TestClient, seeded: Session, bad: dict[str, Any]) -> None:
    req, fake = create(seeded, reply(draft()), *[reply(bad)] * 3)
    assert req.status == "test_failed" and len(fake.requests) == 4  # 3 attempts, all recorded
    ver = version_of(seeded, req)
    d = ver.test_result["details"]
    assert ver.test_result["passed"] is False and ver.status == AgentStatus.testing
    assert d["attempts"] == 3 and len(d["attempt_results"]) == 3 and d["error"]
    assert d["attempt_results"][0]["output"] == bad and not all(c["ok"] for c in d["checks"])
    assert events(seeded, req.run_id)[-1] == ev.FACTORY_TEST_COMPLETED
    assert run_service.get_run(seeded, req.run_id).status == RunStatus.failed

    # Approving goes through the registry gate, which refuses; the refusal is on record.
    r = client.post(f"{REQS}/{req.id}/approve", json={"approved_by": "operator"})
    assert r.status_code == 409 and "test result" in r.json()["detail"] and "not passing" in r.json()["detail"]
    (refused,) = audit_service.list_events(seeded, run_id=req.run_id, event_type=ev.FACTORY_AGENT_APPROVED)
    assert refused.status.value == "blocked" and refused.actor_name == "operator"
    # So does a direct publish through the agents API.
    r = client.post(f"/api/v1/agents/{req.agent_id}/versions/1/transition", json={"to": "published"})
    assert r.status_code == 409 and "not passing" in r.json()["detail"]
    assert version_of(seeded, req).status == AgentStatus.testing


def test_a_reply_that_is_not_json_fails_the_test(seeded: Session) -> None:
    req, _ = create(seeded, reply(draft()), *[ollama_reply("no json here")] * 3)
    d = version_of(seeded, req).test_result["details"]
    assert req.status == "test_failed" and d["attempt_results"] == [] and "3 attempt" in d["error"]


def test_a_test_that_passes_on_the_second_attempt(seeded: Session) -> None:
    req, _ = create(seeded, reply(draft()), reply(BAD_OUTPUTS["missing field"]), reply(GOOD_OUTPUT))
    d = version_of(seeded, req).test_result["details"]
    assert req.status == "awaiting_signoff" and d["attempts"] == 2 and len(d["attempt_results"]) == 2


# ----------------------------------------------------------------------- sign-off


def test_approve_publishes_through_the_gate(client: TestClient, seeded: Session, use_llm: Any) -> None:
    use_llm(reply(draft()), reply(GOOD_OUTPUT))
    r = client.post(REQS, json={"gap": WINGS}, headers={"X-Actor": "operator"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "awaiting_signoff" and body["agent_name"] == "feathered_wing_agent"
    assert "/approve" in body["message"] and body["created_by"] == "operator"

    r = client.post(f"{REQS}/{body['id']}/approve", json={"approved_by": "dana", "note": "ok"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "published" and out["decision"]["approved_by"] == "dana"
    versions = client.get(f"/api/v1/agents/{body['agent_id']}/versions").json()
    (v,) = versions
    assert v["status"] == "published" and v["provenance"]["signoff"]["approved_by"] == "dana"
    assert v["provenance"]["signoff"]["note"] == "ok" and v["test_result"]["passed"] is True
    run_id = uuid.UUID(body["run_id"])
    (approved,) = audit_service.list_events(seeded, run_id=run_id, event_type=ev.FACTORY_AGENT_APPROVED)
    assert approved.actor_name == "dana" and approved.output["status"] == "published"
    assert run_service.get_run(seeded, run_id).status == RunStatus.succeeded
    # The planner's shortlist only holds published agents: now it does.
    assert "feathered_wing_agent" in [c.name for c in __import__("app.services.planner_service", fromlist=["x"]).shortlist(seeded, "feathered wings", 10)]
    assert client.post(f"{REQS}/{body['id']}/approve", json={"approved_by": "dana"}).status_code == 409


def test_reject_retires_the_agent_for_good(client: TestClient, seeded: Session, use_llm: Any) -> None:
    use_llm(reply(draft()), reply(GOOD_OUTPUT))
    body = client.post(REQS, json={"gap": WINGS}).json()
    r = client.post(f"{REQS}/{body['id']}/reject", json={"rejected_by": "dana", "reason": "not needed"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    (v,) = client.get(f"/api/v1/agents/{body['agent_id']}/versions").json()
    assert v["status"] == "deprecated" and v["provenance"]["signoff"]["rejected_by"] == "dana"
    for to in ("published", "testing", "draft"):
        r = client.post(f"/api/v1/agents/{body['agent_id']}/versions/1/transition", json={"to": to})
        assert r.status_code == 409 and "deprecated" in r.json()["detail"]
    retire = [e for e in audit_service.list_events(seeded, event_type=ev.AGENT_VERSION_TRANSITION, limit=1000)
              if e.inputs.get("to_status") == "deprecated" and e.inputs["agent"] == "feathered_wing_agent"]  # fmt: skip
    assert retire[0].inputs["from_status"] == "testing" and "not needed" in retire[0].inputs["reason"]
    assert client.post(f"{REQS}/{body['id']}/approve", json={"approved_by": "x"}).status_code == 409
    assert client.post(f"{REQS}/{body['id']}/reject", json={"rejected_by": "x", "reason": "y"}).status_code == 409
    assert run_service.get_run(seeded, uuid.UUID(body["run_id"])).status == RunStatus.blocked


def test_an_ollama_500_or_timeout_in_the_auto_test_is_one_failed_attempt(seeded: Session) -> None:
    error500 = httpx.Response(500, json={"error": "prediction aborted, token repeat limit reached"})
    req, fake = create(seeded, reply(draft()), error500, httpx.ReadTimeout("slow"), reply(GOOD_OUTPUT))
    assert req.status == "awaiting_signoff" and len(fake.requests) == 4  # draft + 3 auto-test attempts
    details = version_of(seeded, req).test_result["details"]
    assert details["attempts"] == 3 and len(details["transport_errors"]) == 2
    assert "HTTP 500" in details["transport_errors"][0] and "did not answer within the timeout" in details["transport_errors"][1]


def test_a_500_after_an_invalid_reply_uses_up_the_last_attempt(seeded: Session) -> None:
    """The budget is shared: invalid reply, 500, invalid reply = 3 attempts, then the test fails."""
    error500 = httpx.Response(500, json={"error": "boom"})
    bad = reply(BAD_OUTPUTS["empty output"])
    req, fake = create(seeded, reply(draft()), bad, error500, bad)
    assert req.status == "test_failed" and len(fake.requests) == 4
    ver = version_of(seeded, req)
    assert ver.status == AgentStatus.testing and ver.test_result["details"]["attempts"] == 3


def test_three_ollama_500s_in_the_auto_test_fail_the_test_not_the_request(seeded: Session) -> None:
    req, fake = create(seeded, reply(draft()), *[httpx.Response(500, json={"error": "boom"})] * 3)
    assert req.status == "test_failed" and len(fake.requests) == 4
    details = version_of(seeded, req).test_result["details"]
    assert details["error"].startswith("no valid reply after 3 attempts; last: Ollama returned HTTP 500")


def test_a_failed_test_can_be_rejected(seeded: Session) -> None:
    req, _ = create(seeded, reply(draft()), *[reply(BAD_OUTPUTS["empty output"])] * 3)
    factory.reject(seeded, req.id, "dana", "broken")
    assert req.status == "rejected" and version_of(seeded, req).status == AgentStatus.deprecated


def test_auto_approval_under_policy(seeded: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    policy(monkeypatch, agent_factory_require_signoff=False)
    req, _ = create(seeded, reply(draft()), reply(GOOD_OUTPUT))
    ver = version_of(seeded, req)
    assert req.status == "published" and ver.status == AgentStatus.published
    assert ver.provenance["signoff"]["auto_approved_under_policy"] == "agent_factory_require_signoff=false"
    (auto,) = audit_service.list_events(seeded, run_id=req.run_id, event_type=ev.FACTORY_AGENT_AUTO_APPROVED)
    assert auto.inputs == {"policy": "agent_factory_require_signoff", "value": False}
    assert ev.FACTORY_SIGNOFF_REQUESTED not in events(seeded, req.run_id)
    assert run_service.get_run(seeded, req.run_id).status == RunStatus.succeeded
    assert "auto-approved under policy agent_factory_require_signoff=false" in factory.describe(seeded, req)


def test_auto_approval_still_needs_a_passing_test(seeded: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    policy(monkeypatch, agent_factory_require_signoff=False)
    req, _ = create(seeded, reply(draft()), *[reply(BAD_OUTPUTS["wrong type"])] * 3)
    assert req.status == "test_failed" and version_of(seeded, req).status == AgentStatus.testing


# -------------------------------------------------------- plans, idempotency, errors


def test_from_a_plan_gap_once_only(client: TestClient, seeded: Session, use_llm: Any) -> None:
    plan = plan_with_gaps(seeded, planner_gap())
    fake = use_llm(reply(draft()), reply(GOOD_OUTPUT))
    body = {"plan_id": str(plan.id), "gap_id": "g1"}
    first = client.post(REQS, json=body)
    assert first.status_code == 201 and first.json()["status"] == "awaiting_signoff"
    assert first.json()["gap_spec"]["planner"]["verdict"] == "confirmed" and first.json()["warnings"] == []
    again = client.post(REQS, json=body)
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
    assert len(fake.requests) == 2 and seeded.scalar(select(func.count()).select_from(AgentFactoryRequest)) == 1
    p = version_of(seeded, seeded.get(AgentFactoryRequest, uuid.UUID(first.json()["id"]))).provenance
    assert (p["plan_id"], p["gap_id"]) == (str(plan.id), "g1")


def test_a_failed_request_resumes_in_place(client: TestClient, seeded: Session, use_llm: Any) -> None:
    """Ollama down during the auto-test: 503, and the draft version is retired (not left in testing,
    where it would block the gap as a duplicate). Asking again drafts afresh; the retired agent's exact
    name stays taken, a name containing it is allowed."""
    plan = plan_with_gaps(seeded, planner_gap())
    body = {"plan_id": str(plan.id), "gap_id": "g1"}
    use_llm(reply(draft()), httpx.ConnectError("refused"))
    r = client.post(REQS, json=body)
    assert r.status_code == 503 and "auto-test" in r.json()["detail"]
    (req,) = seeded.scalars(select(AgentFactoryRequest))
    assert req.status == "failed" and req.agent_id is not None and "Ollama" in req.error
    first = version_of(seeded, req)
    assert first.status == AgentStatus.deprecated
    agents = agent_count(seeded)

    fake = use_llm(reply(draft(name="feathered_wing_agent")),  # taken, even though retired
                   reply(draft(name="feathered_wing_sizing_agent", manifest=manifest(tags=["wings", "sizing"]))),
                   reply(GOOD_OUTPUT))  # fmt: skip
    r = client.post(REQS, json=body)
    assert r.status_code == 201 and r.json()["status"] == "awaiting_signoff" and len(fake.requests) == 3
    assert "already taken" in fake.requests[1]["messages"][-1]["content"]
    assert r.json()["agent_name"] == "feathered_wing_sizing_agent" and agent_count(seeded) == agents + 1
    assert r.json()["id"] == str(req.id) and first.status == AgentStatus.deprecated
    (created,) = audit_service.list_events(seeded, run_id=uuid.UUID(r.json()["run_id"]), event_type=ev.FACTORY_REQUEST_CREATED)
    assert created.inputs["resumed_from_run"] is not None


def test_a_request_failing_after_its_draft_retires_the_version(seeded: Session) -> None:
    client, fake = make_llm(reply(draft()), httpx.ConnectError("refused"))
    with pytest.raises(Unavailable, match="auto-test"):
        factory.create_request(seeded, ME, gap=gap(), llm=client)
    req = seeded.scalars(select(AgentFactoryRequest)).one()
    ver = version_of(seeded, req)
    assert req.status == "failed" and ver.status == AgentStatus.deprecated
    retire = [e for e in audit_service.list_events(seeded, event_type=ev.AGENT_VERSION_TRANSITION, limit=1000)
              if e.inputs.get("to_status") == "deprecated" and e.inputs["agent"] == "feathered_wing_agent"]  # fmt: skip
    assert retire[0].inputs["from_status"] == "testing" and retire[0].actor_name == "agent-factory"
    assert retire[0].inputs["reason"].startswith("agent factory request failed at the auto-test: Could not reach Ollama")
    (failed,) = audit_service.list_events(seeded, run_id=req.run_id, event_type=ev.FACTORY_REQUEST_FAILED)
    assert failed.output["retired"] == {"agent": "feathered_wing_agent", "version": 1, "status": "deprecated"}
    # A later request for the same gap does not find it as a duplicate: it drafts again.
    client2, _ = make_llm(reply(draft(name="feathered_wing_sizing_agent", manifest=manifest(tags=["wings", "sizing"]))),
                          reply(GOOD_OUTPUT))  # fmt: skip
    again, _ = factory.create_request(seeded, ME, gap=gap(), llm=client2)
    assert again.status == "awaiting_signoff" and again.duplicate_check["verdict"] != "duplicate"


def test_a_failed_request_with_an_unreleased_version_can_be_rejected(seeded: Session) -> None:
    """Requests that failed before the version was retired automatically (older data)."""
    client, _ = make_llm(reply(draft()), reply(GOOD_OUTPUT))
    req, _ = factory.create_request(seeded, ME, gap=gap(), llm=client)
    factory._set(req, status="failed", error="auto-test: Ollama returned HTTP 500")
    assert version_of(seeded, req).status == AgentStatus.testing
    factory.reject(seeded, req.id, "dana", "left over from a failed request")
    assert req.status == "rejected" and version_of(seeded, req).status == AgentStatus.deprecated


def test_a_failed_request_whose_version_is_retired_cannot_be_rejected(seeded: Session) -> None:
    down, _ = make_llm(reply(draft()), httpx.ConnectError("refused"))
    with pytest.raises(Unavailable):
        factory.create_request(seeded, ME, gap=gap(), llm=down)
    failed = seeded.scalars(select(AgentFactoryRequest)).one()
    assert failed.status == "failed" and version_of(seeded, failed).status == AgentStatus.deprecated
    with pytest.raises(Conflict, match="never released"):
        factory.reject(seeded, failed.id, "dana", "again")


def test_the_name_rule_ignores_deprecated_agents_for_containment_not_for_exact_names(seeded: Session) -> None:
    retired = agent_service.create_agent(seeded, "travel_cap_agent")
    v = agent_service.create_version(seeded, retired, "# p\nline", factory.to_manifest(FactoryDraft.model_validate(draft())), [])
    agent_service.retire_unreleased(seeded, retired, v.version, "rejected")
    view = factory.registry_view(seeded)
    assert "travel_cap_agent" in view.retired_agent_names and "ergonomics_handle_agent" not in view.retired_agent_names
    assert factory.name_problems("travel_cap_ventilation_slots_agent", view.agent_names, view.retired_agent_names) == []
    assert factory.name_problems("travel_cap_agent", view.agent_names, view.retired_agent_names) == [
        "name 'travel_cap_agent' is already taken by an existing agent; choose a name for the new capability"]
    # A live agent still blocks names that contain it.
    assert "variant of the existing agent 'ergonomics_handle_agent'" in "".join(
        factory.name_problems("ergonomics_handle_grip_agent", view.agent_names, view.retired_agent_names))
    # Through the draft check as well.
    assert check(draft(name="travel_cap_vent_agent", manifest=manifest(tags=["caps"])), session=seeded) == []


def test_likely_covered_gap_is_allowed_with_a_warning(client: TestClient, seeded: Session, use_llm: Any) -> None:
    plan = plan_with_gaps(seeded, planner_gap("likely_covered"))
    use_llm(reply(draft()), reply(GOOD_OUTPUT))
    out = client.post(REQS, json={"plan_id": str(plan.id), "gap_id": "g1"}).json()
    assert out["status"] == "awaiting_signoff" and "likely_covered" in out["warnings"][0]


def test_not_found_and_bad_input_create_nothing(client: TestClient, seeded: Session, use_llm: Any) -> None:
    fake = use_llm()
    plan = plan_with_gaps(seeded, planner_gap())
    for body, status in (
        ({"plan_id": str(uuid.uuid4()), "gap_id": "g1"}, 404),
        ({"plan_id": str(plan.id), "gap_id": "g9"}, 404),
        ({"plan_id": str(plan.id)}, 422),
        ({"gap_id": "g1"}, 422),
        ({"plan_id": str(plan.id), "gap_id": "g1", "gap": WINGS}, 422),
        ({}, 422),
        ({"gap": WINGS | {"required_outputs": []}}, 422),
        ({"gap": WINGS | {"capability": "  "}}, 422),
    ):
        r = client.post(REQS, json=body)
        assert r.status_code == status, (body, r.text)
    assert fake.requests == [] and seeded.scalar(select(func.count()).select_from(AgentFactoryRequest)) == 0
    missing = uuid.uuid4()
    assert client.get(f"{REQS}/{missing}").status_code == 404
    assert client.post(f"{REQS}/{missing}/approve", json={"approved_by": "x"}).status_code == 404
    assert client.post(f"{REQS}/{missing}/reject", json={"rejected_by": "x", "reason": "y"}).status_code == 404
    assert client.post(f"{REQS}/{missing}/approve", json={}).status_code == 422
    assert client.post(f"{REQS}/{missing}/reject", json={"rejected_by": "x"}).status_code == 422


def test_embedding_service_down_creates_nothing(client: TestClient, seeded: Session, use_llm: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import embedding_service

    use_llm()
    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    r = client.post(REQS, json={"gap": WINGS})
    assert r.status_code == 503 and client.get(REQS).json() == []


def test_missing_prompt_document(client: TestClient, session: Session, use_llm: Any) -> None:
    use_llm()
    r = client.post(REQS, json={"gap": WINGS})
    assert r.status_code == 503 and "python -m app.seed" in r.json()["detail"]


def test_list_and_filter(client: TestClient, seeded: Session, use_llm: Any) -> None:
    use_llm(reply(draft()), reply(GOOD_OUTPUT))
    first = client.post(REQS, json={"gap": WINGS}).json()
    use_llm()
    handle = next(a for a in seed.AGENTS if a.name == HANDLE).manifest
    dup = {"capability": handle.summary, "required_inputs": [f.name for f in handle.inputs],
           "required_outputs": [f.name for f in handle.outputs], "tools_needed": handle.tools + handle.tags, "reason": "r"}  # fmt: skip
    second = client.post(REQS, json={"gap": dup}).json()
    assert [r["id"] for r in client.get(REQS).json()] == [second["id"], first["id"]]
    assert [r["id"] for r in client.get(REQS, params={"status": "duplicate_found"}).json()] == [second["id"]]
    assert client.get(REQS, params={"status": "bogus"}).status_code == 422
    assert client.get(f"{REQS}/{first['id']}").json()["status"] == "awaiting_signoff"


# ------------------------------------------------- registry service additions


def test_registry_additions(seeded: Session) -> None:
    from tests.conftest import make_agent_version

    agent, ver = make_agent_version(seeded, "plain_agent")
    agent_service.record_test_result(seeded, agent, 1, True, "ok")
    assert "details" not in ver.test_result  # unchanged for existing callers
    agent_service.record_test_result(seeded, agent, 1, True, "ok", details={"case": 1})
    assert ver.test_result["details"] == {"case": 1}

    agent_service.add_provenance(seeded, agent, 1, {"note": "a"})
    with pytest.raises(Conflict, match="add-only"):
        agent_service.add_provenance(seeded, agent, 1, {"note": "b"})
    with pytest.raises(Invalid):
        agent_service.add_provenance(seeded, agent, 1, {})
    assert ver.provenance == {"origin": "human", "note": "a"} and ver.test_result["passed"] is True
    with pytest.raises(Invalid):
        agent_service.retire_unreleased(seeded, agent, 1, "  ")

    published = agent_service.list_versions(seeded, agent_service.find_agent(seeded, HANDLE))[0]
    handle = agent_service.find_agent(seeded, HANDLE)
    with pytest.raises(Conflict, match="only draft or testing"):
        agent_service.retire_unreleased(seeded, handle, published.version, "x")
    with pytest.raises(Conflict, match="only be added while draft or testing"):
        agent_service.add_provenance(seeded, handle, published.version, {"x": 1})
    agent_service.retire_unreleased(seeded, agent, 1, "not wanted")
    assert ver.status == AgentStatus.deprecated and ver.deprecated_at is not None
    # The transition table is unchanged: the endpoint still refuses draft -> deprecated.
    other, _ = make_agent_version(seeded, "other_agent")
    with pytest.raises(Conflict, match="illegal transition draft -> deprecated"):
        agent_service.transition(seeded, other, 1, AgentStatus.deprecated)


def test_seed_creates_the_factory_prompts_once(session: Session) -> None:
    created = seed.run_seed(session).created["docs"]
    assert factory.FACTORY_PROMPT_DOC in created and factory.JUDGE_PROMPT_DOC in created
    assert not seed.run_seed(session).changed
    for name in (factory.FACTORY_PROMPT_DOC, factory.JUDGE_PROMPT_DOC):
        doc = markdown_service.get_doc_by_name(session, name)
        assert doc.kind.value == "orchestration" and doc.active_version == 1


def test_prompt_documents_name_no_registered_agent() -> None:
    texts = [p.read_text() for _, p in seed.ORCHESTRATION_DOCS[1:]]
    for a in seed.AGENTS:
        assert all(a.name not in t for t in texts), a.name


def test_rules_need_a_consistent_band() -> None:
    with pytest.raises(Exception, match="must not exceed"):
        Rules.model_validate({**RULE_VALUES, "agent_factory_judge_min_similarity": 0.9})
    for key in ("agent_factory_require_signoff", "agent_factory_duplicate_similarity", "agent_factory_judge_min_similarity"):
        with pytest.raises(Exception):
            Rules.model_validate({k: v for k, v in RULE_VALUES.items() if k != key})


# --------------------------------------------------------------- real transactions


@pytest.fixture
def committed_seed(engine: Engine, clean_audit: None) -> Iterator[sessionmaker[Session]]:
    def wipe() -> None:
        with engine.begin() as conn:
            for table in (
                "agent_factory_requests", "agent_versions", "agents", "registry_item_versions",
                "registry_items", "markdown_versions", "markdown_docs",
            ):  # fmt: skip
                conn.execute(text(f"DELETE FROM {table}"))

    wipe()
    maker = sessionmaker(bind=engine, expire_on_commit=False)
    with maker() as s:
        seed.run_seed(s)
        s.commit()
    yield maker
    wipe()


def test_audit_lock_is_free_during_every_model_call(
    committed_seed: sessionmaker[Session], committed_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    similarity(monkeypatch, 0.7)  # so the judge is called too
    client, fake = make_llm(
        reply({"reasoning": "r", "duplicate": False, "agent_name": None}), reply(draft()), reply(GOOD_OUTPUT)
    )
    original = client._post
    writes: list[str] = []

    def post(payload: dict[str, Any], **kw: Any) -> dict[str, Any]:
        audit_service.record_committed("test.other_writer", session_factory=committed_seed, lock_timeout_ms=500)
        writes.append(payload["model"])
        return original(payload, **kw)

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(factory, "get_llm_client", lambda: client)
    r = committed_client.post(REQS, json={"gap": WINGS})
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "awaiting_signoff" and writes == ["qwen3:8b", "qwen3:8b", "qwen3:4b"]
    trace = committed_client.get(f"/api/v1/runs/{r.json()['run_id']}/trace").json()
    assert trace["event_count"] > 10
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True


def test_migration_0007_downgrade_and_upgrade(engine: Engine) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from tests.conftest import BACKEND_DIR

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%"))
    command.downgrade(cfg, "0006")
    try:
        assert "agent_factory_requests" not in inspect(engine).get_table_names()
    finally:
        command.upgrade(cfg, "head")
    assert "agent_factory_requests" in inspect(engine).get_table_names()
